# 文件用途：分阶段执行真实 PR 配对评测，逐次保存费用、报告与工程记录。
import argparse
import json
import uuid
from datetime import UTC, datetime
from itertools import permutations
from pathlib import Path

from devflow.analysis.agent import model_configuration
from devflow.analysis.pr_report import PR_PIPELINE
from devflow.budget.runtime_policy import PUBLIC_PR_EVAL_POLICY, public_pr_eval_budget
from devflow.budget.service import get_budget_ledger
from devflow.code.service import rg_path
from devflow.core.config import CHAT_MODEL, PROJECT_ROOT, get_settings
from devflow.core.errors import DomainError
from devflow.evaluation.evaluation import digest, read_json
from devflow.evaluation.public_pr_material import (
    freeze,
    frozen_record,
    load_snapshot,
    seal,
    write_record,
)
from devflow.evaluation.public_pr_runner import (
    QUESTION,
    check_probe,
    execute,
    failed_execution,
    isolated_database,
    prepare_material,
    queue_run,
    resolve_supplements,
    smoke_model,
)
from devflow.storage.artifact_store import ArtifactStore

INDEX = PROJECT_ROOT / "evals/public-pr-mcp/index.json"
REFERENCES = INDEX.with_name("references.json")
MATERIAL = PROJECT_ROOT / "data/evals/public-pr-mcp/material"
ARMS = ("precollected", "mcp")
DIAGNOSTIC_ARMS = ("precollected", "curated", "mcp")
BEHAVIOR_ARMS = ("baseline", "candidate")
BEHAVIOR_STAGES = {"behavior", "behavior-check", "behavior-mcp"}
BASELINE_REVISION = "7082487b12fd8bd5836a81dbe1feb6374accb9bd"
INFRASTRUCTURE_STOPS = {
    "budget_unavailable",
    "cost_budget_exceeded",
    "model_auth_error",
    "model_balance_error",
    "model_configuration_error",
    "pricing_not_configured",
}


def schedule(cases, stage):
    def pair(case, ordinal, round_number):
        arms = ARMS if ordinal % 2 == 0 else ARMS[::-1]
        return [(case, arm, round_number) for arm in arms]

    if stage in {"diagnose", "diagnose-check"}:
        order = list(permutations(DIAGNOSTIC_ARMS))
        return [(case, arm, 0) for i, case in enumerate(cases) for arm in order[i % len(order)]]
    if stage in BEHAVIOR_STAGES:
        return [
            (case, arm, 0)
            for ordinal, case in enumerate(cases)
            for arm in (BEHAVIOR_ARMS if ordinal % 2 == 0 else BEHAVIOR_ARMS[::-1])
        ]
    if stage == "repeat":
        repeated = [
            next(c for c in cases if c["id"] == name) for name in ("httpx-3757", "chi-1201")
        ]
        return [
            trial
            for round_number in (1, 2)
            for ordinal, case in enumerate(repeated)
            for trial in pair(case, ordinal + round_number - 1, round_number)
        ]
    return [
        trial
        for ordinal, case in enumerate(cases)
        if stage == "check"
        and case["split"] == "pilot"
        or stage == case["split"]
        or stage == "rerun-dev"
        and case["split"] in {"pilot", "dev"}
        for trial in pair(case, ordinal, 0)
    ]


def load_material(root, case):
    frozen = frozen_record(root / "cases" / (case["id"] + ".json"))
    if frozen["case"] != case:
        raise ValueError(f"索引与冻结材料不一致：{case['id']}")
    return frozen


def check_reference(root, frozen, reference):
    case = frozen["case"]
    head = load_snapshot(root, case["repo"], case["head"])
    files = head.get("files", {})
    precollected = {s["path"] for s in frozen["sources"]}
    if case["category"] == "cross_file":
        paths = set(reference["decisive_files"])
        if not paths or paths & precollected or paths - files.keys():
            raise ValueError(f"{case['id']} 缺少预采集之外可读取的决定性代码")
    if not reference.get("conditions") or not reference.get("evidence"):
        raise ValueError(f"{case['id']} 缺少运行前参考标注")
    return head


def run(args, cases, settings):
    stages = schedule(cases, args.action)
    root = args.material
    offline = args.action in {"check", "diagnose-check", "behavior-check"}
    diagnostic = args.action in {"diagnose", "diagnose-check"}
    behavior = args.action in BEHAVIOR_STAGES
    curated = diagnostic or args.action in {"behavior", "behavior-check"}
    investigate = getattr(args, "investigate_existing_usage", False)
    thinking_before_draft = getattr(args, "thinking_before_draft_comparison", False)
    compare_behavior = getattr(args, "compare_behavior_before_draft", False)
    paginate_file_reads = getattr(args, "paginate_file_reads_comparison", False)
    verify_evidence_gap = getattr(args, "verify_evidence_gap_comparison", False)
    gap_follow_through = getattr(args, "evidence_gap_follow_through_comparison", False)
    adaptive_gap = getattr(args, "adaptive_gap_follow_through_comparison", False)
    draft_thinking_in_both_arms = (
        thinking_before_draft
        or compare_behavior
        or paginate_file_reads
        or verify_evidence_gap
        or gap_follow_through
        or adaptive_gap
    )
    thinking_comparison = getattr(args, "thinking_comparison", False) or draft_thinking_in_both_arms
    if not offline and (
        settings.model_provider == "fake" or not model_configuration(settings)["pricing_snapshot"]
    ):
        raise ValueError("真实回放需要已配置、具备核定报价的模型")
    references = read_json(getattr(args, "references", REFERENCES))["cases"]
    selections = read_json(args.supplements)["cases"] if curated else {}
    if curated and set(selections) != {case["id"] for case in cases}:
        raise ValueError("补充原文清单必须逐题对应")
    if args.action == "diagnose" and len(cases) != 6:
        raise ValueError("正式三组诊断需要六个冻结 PR")
    materials, invalid, supplemental = {}, {}, {}
    for case in {case["id"]: case for case, _, _ in stages}.values():
        name = case["id"]
        try:
            frozen = load_material(root, case)
            check_reference(root, frozen, references[name])
            if curated:
                supplemental[name] = resolve_supplements(root, frozen, selections[name])
                if not supplemental[name]:
                    raise ValueError("人工原文组需要已核验片段")
            materials[name] = frozen
        except (DomainError, OSError, ValueError, KeyError) as error:
            if offline:
                raise
            invalid[name] = str(error)

    output = args.output
    profile_file = output / "profile.json"
    if diagnostic or behavior:
        settings = settings.model_copy(
            update={"pr_review_recover_missed_findings": False, "pr_review_behavior_scan": False}
        )
    if thinking_comparison:
        settings = settings.model_copy(update={"pr_review_thinking": False})
    configuration = model_configuration(settings)
    budget = public_pr_eval_budget()
    if thinking_comparison:
        budget["max_model_calls"] = 12
    profile = {
        "schema_version": 2,
        "offline": offline,
        "model_configuration": configuration,
        "runtime_source_sha256": configuration["code_sha256"],
        "index_sha256": digest(cases),
        "reference_sha256": digest(references),
        "question": QUESTION,
        "budget": budget,
        "budget_policy": PUBLIC_PR_EVAL_POLICY,
        "report_pipeline": PR_PIPELINE,
        "snapshot_policy": {
            "code_rg": bool(rg_path(settings)),
            "startup_seconds": settings.mcp_startup_timeout_seconds,
            "tool_seconds": settings.mcp_tool_timeout_seconds,
            "prepare_seconds": settings.code_prepare_seconds,
        },
        "memory_recall_strategy": "none",
        "use_knowledge": False,
    }
    if diagnostic:
        profile.update(
            schema_version=3,
            baseline_commit=BASELINE_REVISION,
            arms=list(DIAGNOSTIC_ARMS),
            supplements_sha256=digest(selections),
        )
    if behavior:
        profile.update(
            schema_version=4,
            experiment=args.action,
            baseline_commit=BASELINE_REVISION,
            arms=list(BEHAVIOR_ARMS),
            evidence_mode="curated" if curated else "mcp",
            **({"investigate_existing_usage": True} if investigate else {}),
            **(
                {
                    "thinking_comparison": {
                        "baseline": ["draft"] if draft_thinking_in_both_arms else [],
                        "candidate": ["draft"],
                    }
                }
                if thinking_comparison
                else {}
            ),
            **({"thinking_before_draft_candidate": True} if thinking_before_draft else {}),
            **({"compare_behavior_before_draft": True} if compare_behavior else {}),
            **({"paginate_file_reads_comparison": True} if paginate_file_reads else {}),
            **({"verify_evidence_gap_comparison": True} if verify_evidence_gap else {}),
            **({"evidence_gap_follow_through_comparison": True} if gap_follow_through else {}),
            **({"adaptive_gap_follow_through_comparison": True} if adaptive_gap else {}),
            **({"supplements_sha256": digest(selections)} if curated else {}),
            **(
                {"draft_evidence_check": True}
                if getattr(args, "draft_evidence_check", False)
                else {}
            ),
            **(
                {"draft_evidence_budget": args.draft_evidence_budget}
                if getattr(args, "draft_evidence_budget", None) is not None
                else {}
            ),
        )
    if profile_file.exists():
        if frozen_record(profile_file) != profile:
            raise ValueError("代码、材料索引、配置或评分材料有变化，请使用新目录")
    else:
        seal(profile_file, profile)
    if not profile["snapshot_policy"]["code_rg"]:
        raise ValueError("真实 MCP 搜索需要可执行的 ripgrep")
    ledger = None if offline else get_budget_ledger()
    database = (
        "devflow_eval_pr_" + uuid.uuid5(uuid.NAMESPACE_URL, str(output.resolve()).casefold()).hex
    )
    with isolated_database(
        settings, database, retain=lambda: any((output / "trials").glob("*.pending"))
    ) as (engine, isolated):
        return run_trials(
            args,
            stages,
            profile,
            materials,
            invalid,
            references,
            engine,
            isolated,
            ledger,
            supplemental=supplemental,
        )


def check_offline(execution, arm, path, *, extended=False):
    if arm in {"curated", *BEHAVIOR_ARMS}:
        facts = execution["engineering"]
        ids = execution.get("configuration", {}).get("evaluation_evidence_ids")
        if not (
            ids
            and facts.get("verified_baseline_isolation")
            and facts.get("verified_report_citations")
        ):
            raise ValueError("人工原文组离线报告、片段或权限校验失败")
        key = execution["initial_report_request_key"]
        calls = [
            c
            for c in execution["trace"]["calls"]
            if c.get("request_key") == key and "response" in c
        ]
        if len(calls) != 1:
            raise ValueError("未能绑定生成有效首稿的请求")
        payload = json.loads(calls[0]["request"][1]["content"])
        if not set(ids) <= {x["evidence_id"] for x in payload.get("evidence", [])}:
            raise ValueError("人工原文未进入首稿请求")
        scan = execution["journal"].get("report:behavior-scan")
        if arm == "candidate" and (not scan or scan["status"] != "completed"):
            raise ValueError("候选组未完成首稿候选扫描")
        if arm == "baseline" and scan:
            raise ValueError("基线组意外启用了候选扫描")
    else:
        check_probe(execution, arm, path, extended=extended)


def run_trials(
    args,
    stages,
    profile,
    materials,
    invalid,
    references,
    engine,
    isolated,
    ledger,
    *,
    supplemental=None,
):
    output, root = args.output, args.material
    offline = profile["offline"]
    fingerprint = digest(profile)
    pending = []
    planned, completed = [], []
    for case, arm, number in stages:
        name = f"{case['id']}.r{number}.{arm}"
        planned.append(name)
        path = output / "trials" / (name + ".json")
        marker = output / "trials" / (name + ".pending")
        if path.exists():
            old = frozen_record(path)
            if old["profile_sha256"] != fingerprint or old["material_sha256"] != digest(
                materials.get(case["id"])
            ):
                raise ValueError(f"试验材料或配置有变化：{name}")
            marker.unlink(missing_ok=True)
            if offline:
                check_offline(
                    old["execution"],
                    arm,
                    old["probe_path"],
                    extended=case["id"] == "httpx-3757" and arm == "precollected",
                )
            completed.append(name)
        else:
            pending.append((name, case, arm, number, path, marker))

    def save_batch(reason=None):
        seal(
            output / f"batch-{args.action}.json",
            {
                "profile_sha256": fingerprint,
                "planned": planned,
                "completed": completed,
                "waiting": [name for name in planned if name not in completed],
                "stop_reason": reason,
            },
        )

    save_batch()
    if not pending:
        return 0
    if ledger:
        try:
            before = ledger.summary()
        except DomainError as error:
            save_batch(error.code)
            return 1
        previous = output / "budget-before.json"
        if not previous.exists():
            write_record(previous, before)
        # Seal any interrupted trials before stopping new requests on the shared ledger.
        if before["status"] == "blocked":
            pending = [p for p in pending if p[-1].exists()]
            if not pending:
                save_batch("cost_budget_exceeded")
                return 1
    store = ArtifactStore(output / "artifacts")
    prepared = None
    for name, case, arm, number, path, marker in pending:
        case_id = case["id"]
        frozen = materials.get(case_id)
        snapshots, model, probe_path = {}, None, None
        run_id = None
        resume = marker.exists()
        extended = case_id == "httpx-3757" and arm == "precollected"
        scope = profile.get("evidence_mode", arm)
        thinking = profile.get("thinking_comparison")
        adaptive_gap = profile.get("adaptive_gap_follow_through_comparison", False)
        investigate = thinking is not None or (
            arm == "candidate" and profile.get("investigate_existing_usage", False)
        )
        scan = arm == "candidate" and not investigate
        permitted = (
            {"supplemental": supplemental[case_id]}
            if supplemental and scope == "curated" and case_id not in invalid
            else {}
        )
        try:
            if resume:
                receipt = read_json(marker)
                if receipt.get("profile_sha256") != fingerprint or receipt.get(
                    "material_sha256"
                ) != digest(frozen):
                    raise ValueError("中断记录和冻结配置不一致")
                run_id = uuid.UUID(receipt["run_id"])
            if case_id in invalid:
                execution = failed_execution(
                    "material_unavailable", invalid[case_id], ledger, run_id
                )
            else:
                if prepared != case_id:
                    snapshots = prepare_material(engine, root, frozen, store)
                    prepared = case_id
                if offline:
                    reference = references[case_id]
                    probe_path = (reference.get("decisive_files") or [reference["offline_probe"]])[
                        0
                    ]
                    model = smoke_model(
                        case,
                        probe_path,
                        reference["offline_query"],
                        extended=extended,
                        behavior_scan=scan,
                    )
                if not resume:
                    run_id = queue_run(
                        engine,
                        isolated,
                        store,
                        root,
                        frozen,
                        scope,
                        **permitted,
                        **({"behavior_scan": True} if scan else {}),
                        **({"investigate_existing_usage": True} if investigate else {}),
                        **(
                            {
                                "model_call_limit": profile["budget"]["max_model_calls"],
                                "thinking_phases": thinking[arm],
                                "thinking_last_analysis": (
                                    bool(profile.get("paginate_file_reads_comparison"))
                                    or (
                                        arm == "candidate"
                                        and profile.get("thinking_before_draft_candidate", False)
                                    )
                                ),
                                "paginate_file_reads": arm == "candidate"
                                and profile.get("paginate_file_reads_comparison", False),
                                "verify_evidence_gap": adaptive_gap
                                or profile.get("evidence_gap_follow_through_comparison", False)
                                or (
                                    arm == "candidate"
                                    and profile.get("verify_evidence_gap_comparison", False)
                                ),
                                "gap_follow_through": adaptive_gap
                                or (
                                    arm == "candidate"
                                    and profile.get("evidence_gap_follow_through_comparison", False)
                                ),
                                "gap_switch_scenario": arm == "candidate" and adaptive_gap,
                                "compare_behavior_before_draft": arm == "candidate"
                                and profile.get("compare_behavior_before_draft", False),
                            }
                            if thinking is not None
                            else {}
                        ),
                        **(
                            {"draft_evidence_check": True}
                            if scan and profile.get("draft_evidence_check")
                            else {}
                        ),
                        **(
                            {"draft_evidence_budget": profile["draft_evidence_budget"]}
                            if scan and "draft_evidence_budget" in profile
                            else {}
                        ),
                    )
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    write_record(
                        marker,
                        {
                            "run_id": str(run_id),
                            "profile_sha256": fingerprint,
                            "material_sha256": digest(frozen),
                        },
                    )
                print(f"开始 {args.action} {name} {run_id}", flush=True)
                execution = execute(
                    engine,
                    isolated,
                    store,
                    frozen,
                    run_id,
                    ledger,
                    model,
                    resume=resume,
                    **permitted,
                )
        except (DomainError, OSError, ValueError, KeyError) as error:
            if offline or resume:
                raise
            code = error.code if isinstance(error, DomainError) else "material_unavailable"
            execution = failed_execution(code, str(error), ledger, run_id)
        trial = {
            "case_id": case_id,
            "arm": arm,
            "round": number,
            "captured_at": datetime.now(UTC).isoformat(),
            "profile_sha256": fingerprint,
            "material_sha256": digest(frozen),
            **({"supplemental_sha256": digest(permitted["supplemental"])} if permitted else {}),
            "snapshot_manifest_sha256": {
                commit: snap.get("manifest_sha256") for commit, snap in snapshots.items()
            },
            "probe_path": probe_path,
            "execution": execution,
        }
        seal(path, trial)
        marker.unlink(missing_ok=True)
        completed.append(name)
        save_batch()
        report = (execution.get("result") or {}).get("report")
        extra = len(execution["engineering"].get("additional_file_fragments", []))
        print(
            f"结束 {name} {execution['status']} {execution['stop_reason'] or ''} "
            f"发现 {len(report['findings']) if report else '-'} 补查片段 {extra}",
            flush=True,
        )
        if offline:
            check_offline(execution, arm, probe_path, extended=extended)
        if execution["engineering"].get("error"):
            save_batch("engineering_validation_failed")
            raise ValueError(execution["engineering"]["error"])
        codes = {execution["error_code"], execution["stop_reason"]} | {
            call.get("error_code") for call in execution["trace"].get("calls", [])
        }
        if ledger:
            try:
                budget = ledger.summary()
                write_record(output / "budget-latest.json", budget)
                if budget["status"] == "blocked":
                    codes.add("cost_budget_exceeded")
            except DomainError as error:
                codes.add(error.code)
        if codes & INFRASTRUCTURE_STOPS:
            reason = sorted(codes & INFRASTRUCTURE_STOPS)[0]
            save_batch(reason)
            print(f"共享运行条件受阻：{reason}", flush=True)
            return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="公开 GitHub PR 的冻结回放与 MCP 配对评测")
    parser.add_argument(
        "action",
        choices=(
            "freeze",
            "check",
            "pilot",
            "dev",
            "repeat",
            "rerun-dev",
            "holdout",
            "diagnose",
            "diagnose-check",
            *sorted(BEHAVIOR_STAGES),
        ),
    )
    parser.add_argument("--material", type=Path, default=MATERIAL)
    parser.add_argument("--index", type=Path, default=INDEX)
    parser.add_argument("--references", type=Path, default=REFERENCES)
    parser.add_argument("--supplements", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--split", choices=("pilot", "dev", "holdout", "all"), default="all")
    parser.add_argument("--real", action="store_true")
    parser.add_argument(
        "--draft-evidence-check", action="store_true", help="在候选组用编号引用并核对变更范围"
    )
    parser.add_argument("--draft-evidence-budget", type=int, help="候选组首稿的原文 token 上限")
    parser.add_argument(
        "--investigate-existing-usage",
        action="store_true",
        help="两组开放相同 MCP 工具，候选组仅补查一个旧用法",
    )
    parser.add_argument(
        "--thinking-comparison",
        action="store_true",
        help="两组都查旧用法并最多请求模型 12 次，候选组只为独立首稿开启思考",
    )
    parser.add_argument(
        "--thinking-before-draft-comparison",
        action="store_true",
        help="Enable thinking on the final tool request for the candidate only.",
    )
    parser.add_argument(
        "--compare-behavior-before-draft",
        action="store_true",
        help="Add a request to verify the same behavior in base and head using the existing tools.",
    )
    parser.add_argument(
        "--paginate-file-reads-comparison",
        action="store_true",
        help="Split a slightly oversized file-read request into two legal pages in the candidate.",
    )
    parser.add_argument(
        "--verify-evidence-gap-comparison",
        action="store_true",
        help="在同一预算内比较出稿前的计划和定向补证",
    )
    parser.add_argument(
        "--evidence-gap-follow-through-comparison",
        action="store_true",
        help="两组均使用定向补证，在相同请求预算内比较一次与两次补查",
    )
    parser.add_argument(
        "--adaptive-gap-follow-through-comparison",
        action="store_true",
        help="两组均补查两次，候选组可按首次结果决定继续查证或切换旧用法",
    )
    args = parser.parse_args()
    phase_comparisons = sum(
        (
            args.thinking_comparison,
            args.thinking_before_draft_comparison,
            args.compare_behavior_before_draft,
            args.paginate_file_reads_comparison,
            args.verify_evidence_gap_comparison,
            args.evidence_gap_follow_through_comparison,
            args.adaptive_gap_follow_through_comparison,
        )
    )
    if phase_comparisons and (
        phase_comparisons > 1
        or args.action != "behavior-mcp"
        or args.draft_evidence_check
        or args.supplements is not None
        or args.investigate_existing_usage
    ):
        parser.error("--thinking-comparison 只用于无人工原文的 MCP 思考阶段对照")
    if args.investigate_existing_usage and (
        args.action != "behavior-mcp" or args.draft_evidence_check or args.supplements is not None
    ):
        parser.error("--investigate-existing-usage 只用于无人工补充原文的单项 MCP 对照")
    if args.draft_evidence_check and args.action not in {"behavior", "behavior-mcp"}:
        parser.error("--draft-evidence-check 仅用于真实行为对照")
    if args.draft_evidence_budget is not None and (
        not args.draft_evidence_check or args.draft_evidence_budget < 1
    ):
        parser.error("--draft-evidence-budget 需要正整数及 --draft-evidence-check")
    cases = read_json(args.index)["cases"]
    settings = get_settings()
    if (args.draft_evidence_check or phase_comparisons) and (
        settings.model_provider != "aliyun" or settings.dashscope_model != CHAT_MODEL
    ):
        parser.error(f"该对照需要阿里云 {CHAT_MODEL}")
    if args.action == "freeze":
        freeze(
            args.material,
            [c for c in cases if args.split == "all" or c["split"] == args.split],
            settings,
        )
        return 0
    if args.output is None:
        parser.error("运行时需要 --output")
    if (
        args.action in {"diagnose", "diagnose-check", "behavior", "behavior-check"}
        and args.supplements is None
    ):
        parser.error("人工原文评测需要 --supplements")
    if args.real != (args.action not in {"check", "diagnose-check", "behavior-check"}):
        parser.error("只有真实分析分阶段运行需要 --real")
    return run(args, cases, settings)


if __name__ == "__main__":
    raise SystemExit(main())
