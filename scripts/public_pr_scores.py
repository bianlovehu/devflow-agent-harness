# 文件用途：生成隐藏组别的复核包，并校验逐条评分和配对汇总。
import argparse
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from devflow.analysis.tool_gateway import original_lines
from devflow.core.config import CHAT_MODEL
from devflow.evaluation.evaluation import digest, read_json
from devflow.evaluation.public_pr_cli import INDEX, REFERENCES
from devflow.evaluation.public_pr_material import frozen_record, write_record
from devflow.evaluation.public_pr_runner import fragments


def attached(execution, citations):
    evidence = {e["id"]: e for e in execution["evidence"]}
    return [
        {
            "path": evidence[c["evidence_id"]]["path"],
            "version": evidence[c["evidence_id"]]["version"],
            "start_line": c["start_line"],
            "end_line": c["end_line"],
            "text": original_lines(evidence[c["evidence_id"]]["content"])[
                c["start_line"] - 1 : c["end_line"]
            ],
        }
        for c in citations
    ]


def report_for_review(execution, report):
    if not report:
        return None
    findings = []
    for finding in report["findings"]:
        findings.append(
            {
                **{
                    k: finding[k]
                    for k in (
                        "title",
                        "severity",
                        "explanation",
                        "nature",
                        "root_cause",
                        "prerequisites",
                        "unconfirmed_conditions",
                        "severity_reason",
                        "reachability",
                    )
                },
                "references": attached(execution, finding["evidence"]),
                "supporting_observations": [
                    {"quote": d["quote"], "observation": d["observation"]}
                    for d in finding["direct_evidence"]
                ],
                "call_chain": attached(execution, finding["call_chain"]),
            }
        )
    return {
        **{k: report[k] for k in ("summary", "answer", "unconfirmed", "suggestions")},
        "findings": findings,
    }


def blind(directory, output, stage, *, index=INDEX, reference_path=REFERENCES):
    data = {"reviewer": CHAT_MODEL, "entries": {}}
    lookup = {}
    output.mkdir(parents=True, exist_ok=False)
    cases = {c["id"]: c for c in read_json(index)["cases"]}
    references = read_json(reference_path)["cases"]
    profile = frozen_record(directory / "profile.json")
    if profile["offline"] or profile["reference_sha256"] != digest(references):
        raise ValueError("盲审需要真实运行及运行前冻结标注")
    for path in sorted((directory / "trials").glob("*.json")):
        trial = frozen_record(path)
        split = cases[trial["case_id"]]["split"]
        number = trial["round"]
        if (
            stage == "repeats"
            and not number
            or stage in {"pilot", "dev", "holdout"}
            and (number or split != stage)
        ):
            continue
        identity = uuid4().hex[:12]
        execution = trial["execution"]
        report = (execution["result"] or {}).get("report")
        data["entries"][identity] = {
            "case": cases[trial["case_id"]],
            "reference": references[trial["case_id"]],
            "output_sha256": digest(report),
            "report": report_for_review(execution, report),
            "initial_report": report_for_review(execution, execution.get("initial_report")),
        }
        if profile.get("schema_version", 0) >= 3:
            data["entries"][identity]["initial_sha256"] = digest(execution.get("initial_report"))
        lookup[identity] = path.name
    if not lookup:
        raise ValueError("这个阶段还没有已完成的运行")
    data["entries"] = dict(sorted(data["entries"].items()))
    write_record(output / "blind.json", data)
    write_record(output / "unblind-local.json", dict(sorted(lookup.items())))


def model_visible_lines(calls):
    # 工具结果落库后，可能因次数耗尽或上下文压缩而没有进入供应商请求。
    visible = set()
    for call in calls:
        if "response" not in call:
            continue
        for message in call["request"]:
            if message["role"] not in {"tool", "user"} or not message.get("content"):
                continue
            try:
                payload = json.loads(message["content"])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            packets = (payload.get("evidence") or []) if message["role"] == "user" else []
            for part in [*fragments(payload.get("data")), *packets]:
                identifier = (
                    part.get("id")
                    or part.get("evidence_id")
                    or call.get("source_ids", {}).get(str(part.get("source")))
                )
                visible.update(
                    (identifier, line["line"])
                    for line in part["lines"]
                    if identifier and isinstance(line, dict) and "line" in line
                )
    return visible


def grade_run(trial, score, reference):
    execution = trial["execution"]
    report = (execution["result"] or {}).get("report")
    if score["output_sha256"] != digest(report):
        raise ValueError("评分与原始报告哈希不匹配")
    report_findings = report["findings"] if report else []
    expected = {f["id"] for f in reference["expected"]}
    found, supported_found = set(), set()
    counts = Counter()
    severity_supported = 0
    serious_false_positives = []
    if len(score["findings"]) != len(report_findings) or not score["reason"].strip():
        raise ValueError("必须覆盖每条发现项并记录报告级判断")
    if score["uncertainty"] not in {"specific", "generic", "missing", "not_needed", "no_report"}:
        raise ValueError("不确定性评分无效")
    if (score["uncertainty"] == "no_report") != (report is None):
        raise ValueError("无报告状态必须对应真实输出")
    for i, rating in enumerate(score["findings"]):
        verdict = rating["verdict"]
        if verdict not in {
            "correct",
            "false_positive",
            "unconfirmed",
            "duplicate",
            "informational",
        }:
            raise ValueError("无效的发现项判断")
        if not rating["reason"].strip() or not rating["evidence_refs"]:
            raise ValueError("每条发现均需原文位置及判断依据")
        if rating["supported"] not in {True, False} or rating["severity_supported"] not in {
            True,
            False,
        }:
            raise ValueError("证据与严重程度必须分别判定")
        match = rating.get("match")
        if match:
            if verdict != "correct" or match not in expected or match in found:
                raise ValueError("参考缺陷 ID 不匹配、重复或结论未成立")
            found.add(match)
            if rating["supported"]:
                supported_found.add(match)
        counts[verdict] += 1
        counts["supported_correct"] += verdict == "correct" and rating["supported"]
        counts["evidence_supported"] += int(rating["supported"])
        severity_supported += int(rating["severity_supported"])
        if verdict == "false_positive" and report_findings[i]["severity"] in {"high", "critical"}:
            serious_false_positives.append(i)
    billing = execution["billing"]
    assert billing is not None
    calls = execution["trace"].get("calls", [])
    dispatched = [
        charge
        for charge in billing["requests"]
        if charge["status"] in {"inflight", "uncertain", "settled"}
    ]
    tool_events = [
        event["payload"]
        for event in execution.get("events", [])
        if event["type"] == "tool.completed" and "ok" in event["payload"]
    ]
    mcp_calls = execution["trace"].get("code_mcp", {}).get("calls", [])
    observed_case_material = execution["engineering"].get("additional_file_fragments", [])
    decisive_paths = set(reference.get("decisive_files", []))
    visible = model_visible_lines(calls)
    mcp_visible = {
        (f["path"], f["version"], n)
        for f in observed_case_material
        for n in range(f["start_line"], f["end_line"] + 1)
        if (f["id"], n) in visible
    }
    return {
        "findings": len(report_findings),
        "correct_detections": counts["correct"],
        "supported_correct_detections": counts["supported_correct"],
        "false_positives": counts["false_positive"],
        "duplicates": counts["duplicate"],
        "informational_findings": counts["informational"],
        "misses": sorted(expected - found),
        "supported_matches": sorted(supported_found),
        "unsupported_matches": sorted(found - supported_found),
        "unconfirmed_findings": counts["unconfirmed"],
        "evidence_supported": counts["evidence_supported"],
        "severity_supported": severity_supported,
        "uncertainty": score["uncertainty"],
        "serious_false_positives": serious_false_positives,
        "no_report": report is None,
        "valid_report": bool(report and execution["engineering"].get("verified_report_citations")),
        "uncertainty_entries": len(report.get("unconfirmed", [])) if report else 0,
        "initial_lost": bool(execution.get("initial_report") and not report),
        "engineering_failed": bool(execution["engineering"].get("error")),
        "error_code": execution["error_code"],
        "stop_phase": execution.get("stop_phase"),
        "stop_reason": execution.get("stop_reason") or execution["error_code"],
        "duration_ms": execution["duration_ms"],
        "cost_cny": billing["settled_cny"],
        "reserved_cny": billing["reserved_cny"],
        "unknown_usage": billing["unknown_requests"],
        "model_requests": len(dispatched),
        "model_attempts": len(calls),
        "unknown_tokens_reserved": sum(
            c["estimated_input"] + c["output_limit"] for c in dispatched if c["usage"] is None
        ),
        "tool_executions": len(tool_events),
        "successful_tools": sum(event["ok"] for event in tool_events),
        "snapshot_gaps": [
            {"commit": snap["commit"], "status": snap["status"]}
            for snap in execution.get("input_version", {})
            .get("code_access", {})
            .get("snapshots", [])
            if snap["status"] != "ready"
        ],
        "prompt_tokens": sum(c.get("usage", {}).get("prompt_tokens", 0) for c in calls),
        "completion_tokens": sum(c.get("usage", {}).get("completion_tokens", 0) for c in calls),
        "mcp_calls": len(mcp_calls),
        "mcp_error_codes": dict(Counter(c["error_code"] for c in mcp_calls if c.get("error_code"))),
        "successful_mcp_requests": sum(
            c.get("source") == "protocol" and c.get("error_code") is None for c in mcp_calls
        ),
        "additional_file_fragments": len(observed_case_material),
        "additional_model_visible_lines": len(mcp_visible),
        "decisive_paths_read": sorted({path for path, _, _ in mcp_visible} & decisive_paths),
    }


def total(rows):
    numeric = (
        "findings",
        "correct_detections",
        "supported_correct_detections",
        "false_positives",
        "duplicates",
        "informational_findings",
        "unconfirmed_findings",
        "evidence_supported",
        "severity_supported",
        "no_report",
        "valid_report",
        "uncertainty_entries",
        "initial_lost",
        "engineering_failed",
        "unknown_usage",
        "model_requests",
        "model_attempts",
        "unknown_tokens_reserved",
        "tool_executions",
        "successful_tools",
        "prompt_tokens",
        "completion_tokens",
        "mcp_calls",
        "successful_mcp_requests",
        "additional_file_fragments",
        "additional_model_visible_lines",
    )
    result = {key: sum(row[key] for row in rows) for key in numeric}
    result["misses"] = sum(len(row["misses"]) for row in rows)
    result["total_duration_ms"] = sum(row["duration_ms"] or 0 for row in rows)
    result["stop_reasons"] = dict(Counter(row["stop_reason"] for row in rows if row["stop_reason"]))
    mcp_errors = Counter()
    for row in rows:
        mcp_errors.update(row["mcp_error_codes"])
    result["mcp_error_codes"] = dict(mcp_errors)
    result["specific_uncertainty"] = sum(row["uncertainty"] == "specific" for row in rows)
    for key in ("cost_cny", "reserved_cny"):
        result[key] = str(sum((Decimal(row[key]) for row in rows), Decimal(0)))
    result["evidence_support_rate"] = (
        result["evidence_supported"] / result["findings"] if result["findings"] else None
    )
    return result


def initial_coverage(run, expected):
    request = None
    if (initial := run.get("initial_report")) is not None:
        calls = [
            c
            for c in run["trace"]["calls"]
            if c.get("request_key") == run.get("initial_report_request_key")
            and c.get("request_key")
            and "response" in c
        ]
        if len(calls) != 1 or digest(initial) != run.get("initial_report_sha256"):
            raise ValueError("首稿未绑定唯一实际模型请求")
        request = calls[0]
    visible = model_visible_lines([request]) if request else set()
    metadata = {i["id"]: i for i in run.get("evidence", [])}
    seen = {(metadata[k]["path"], metadata[k]["version"], n) for k, n in visible if k in metadata}
    observed = run.get("journal", {}).get("report:accepted-initial", {}).get("observed", {})
    returned = {
        (r["path"], r["version"], n)
        for k, ranges in observed.items()
        if (r := metadata.get(k))
        for start, end in ranges
        for n in range(start, end + 1)
    }
    checks = {}
    for ref in expected:
        spans = [
            {(r["path"], r["version"], n) for n in range(r["start_line"], r["end_line"] + 1)}
            for r in ref["spans"]
        ]
        checks[ref["id"]] = {
            "tool_returned": [sorted(mark & returned) for mark in spans],
            "draft_visible": [sorted(mark & seen) for mark in spans],
            "complete_returned": bool(spans) and all(mark <= returned for mark in spans),
            "complete_visible": bool(spans) and all(mark <= seen for mark in spans),
        }
    return request["phase"] if request else None, checks


def attribute_case(group):
    b, c = group.get("curated"), group.get("mcp")
    diagnosis = []
    for arm, row in group.items():
        for defect in set(row["initial"]["supported_matches"]) - set(
            row["final"]["supported_matches"]
        ):
            diagnosis.append({"defect": defect, "arm": arm, "reason": "review_regression"})
    if b and c:
        for defect, seen in c["coverage"].items():
            if (
                defect in c["final"]["supported_matches"]
                or defect in c["initial"]["supported_matches"]
            ):
                continue
            if not b["coverage"][defect]["complete_visible"]:
                diagnosis.append(
                    {"defect": defect, "arm": "curated", "reason": "insufficient_exposure"}
                )
            elif defect in b["initial"]["supported_matches"] and c["initial_phase"]:
                reason = (
                    "retrieval"
                    if not seen["complete_returned"]
                    else "draft_context"
                    if not seen["complete_visible"]
                    else "reasoning"
                )
                diagnosis.append({"defect": defect, "arm": "mcp", "reason": reason})
            elif defect not in b["initial"]["supported_matches"]:
                diagnosis.append({"defect": defect, "arm": "curated", "reason": "reasoning"})
    return diagnosis


def diagnose_trials(directory, profile, inputs, lookup, ratings):
    batch = frozen_record(directory / f"batch-{profile.get('experiment', 'diagnose')}.json")
    if batch["profile_sha256"] != digest(profile):
        raise ValueError("批次清单与运行配置不一致")
    trials = {}
    for key, row in inputs["entries"].items():
        trial = frozen_record(directory / "trials" / lookup[key])
        name = lookup[key].removesuffix(".json")
        run = trial["execution"]
        initial = run.get("initial_report")
        final_score, initial_score = (
            ratings["entries"][key][part] for part in ("final", "initial")
        )
        if (
            name not in batch["completed"]
            or name in trials
            or trial["profile_sha256"] != digest(profile)
            or row["case"]["id"] != trial["case_id"]
            or row["initial_sha256"] != initial_score["output_sha256"]
            or row["output_sha256"] != final_score["output_sha256"]
        ):
            raise ValueError("评分、首稿或任务身份与冻结记录不符")
        final = grade_run(trial, final_score, row["reference"])
        initial_run = {**run, "result": {"report": initial} if initial else None}
        first = grade_run({**trial, "execution": initial_run}, initial_score, row["reference"])
        phase, checks = initial_coverage(run, row["reference"]["expected"])
        trials[name] = {
            "case_id": trial["case_id"],
            "arm": trial["arm"],
            "material": trial["material_sha256"],
            "supplemental_sha256": trial.get("supplemental_sha256"),
            "initial_phase": phase,
            "behavior_scan": run.get("journal", {}).get("report:behavior-scan"),
            "initial": first,
            "final": final,
            "coverage": checks,
        }
    if set(trials) != set(batch["completed"]):
        raise ValueError("评分必须覆盖全部已封存的诊断记录")
    cases = {}
    for row in trials.values():
        group = cases.setdefault(row["case_id"], {})
        if row["arm"] in group or any(
            other["material"] != row["material"] for other in group.values()
        ):
            raise ValueError("诊断存在重复组或不同公共材料")
        group[row["arm"]] = row
    ranked = Counter()
    attribution = {}
    for case_id, group in cases.items():
        diagnosis = attribute_case(group)
        attribution[case_id] = diagnosis
        ranked.update({d["reason"] for d in diagnosis if d["reason"] != "insufficient_exposure"})
    arms = {}
    for arm in profile["arms"]:
        group = [r for r in trials.values() if r["arm"] == arm]
        rows = [r["final"] for r in group]
        initial_rows = [r["initial"] for r in group]
        metrics = total(rows)
        planned = sum(name.endswith("." + arm) for name in batch["planned"])
        metrics.update(
            planned_runs=planned,
            completed_runs=len(rows),
            supported_matches=sum(len(r["supported_matches"]) for r in rows),
            initial_supported_matches=sum(len(r["supported_matches"]) for r in initial_rows),
            initial_false_positives=sum(r["false_positives"] for r in initial_rows),
            initial_serious_false_positives=sum(
                len(r["serious_false_positives"]) for r in initial_rows
            ),
            serious_false_positives=sum(len(r["serious_false_positives"]) for r in rows),
            without_report_to_date=planned - len(rows) + metrics["no_report"],
        )
        arms[arm] = metrics
    if profile.get("experiment"):
        gate = behavior_gate(cases, batch, arms)
    else:
        gate = None
    return {
        "reviewer": ratings["reviewer_detail"],
        "profile_sha256": digest(profile),
        "baseline_commit": profile["baseline_commit"],
        **({"behavior_gate": gate} if gate is not None else {}),
        "planned": batch["planned"],
        "waiting": batch["waiting"],
        "stop_reason": batch["stop_reason"],
        "arms": arms,
        "cases": cases,
        "attribution": attribution,
        "affected_cases": dict(ranked),
    }


def behavior_gate(cases, batch, arms):
    improved, regressed = {}, {}
    for case_id, group in cases.items():
        if set(group) != {"baseline", "candidate"}:
            continue
        baseline, candidate = group["baseline"], group["candidate"]
        if (
            baseline["supplemental_sha256"] != candidate["supplemental_sha256"]
            or baseline["behavior_scan"] is not None
        ):
            raise ValueError("行为核对两组的配置或补充证据不一致")
        old_first = set(baseline["initial"]["supported_matches"])
        old_final = set(baseline["final"]["supported_matches"])
        new_first = set(candidate["initial"]["supported_matches"])
        new_final = set(candidate["final"]["supported_matches"])
        if hits := (new_first & new_final) - (old_first | old_final):
            improved[case_id] = sorted(hits)
        if misses := (old_first - new_first) | (old_final - new_final):
            regressed[case_id] = sorted(misses)
    candidate = arms["candidate"]
    reports_complete = all(
        arms[arm]["valid_report"] == arms[arm]["planned_runs"] for arm in ("baseline", "candidate")
    )
    return {
        "passed": not batch["waiting"]
        and not batch["stop_reason"]
        and len(improved) >= 2
        and not regressed
        and reports_complete
        and not candidate["serious_false_positives"],
        "improved_cases": improved,
        "regressed_cases": regressed,
        "minimum_improved_cases": 2,
        "candidate_scan_statuses": dict(
            Counter(
                (group["candidate"]["behavior_scan"] or {}).get("status", "not_reached")
                for group in cases.values()
                if "candidate" in group
            )
        ),
    }


def summarize(directory, review_dir, ratings):
    profile = frozen_record(directory / "profile.json")
    if profile["offline"]:
        raise ValueError("离线检查不能用于质量汇总")
    inputs = read_json(review_dir / "blind.json")
    lookup = read_json(review_dir / "unblind-local.json")
    reviewers = {"human", CHAT_MODEL}
    if inputs.get("reviewer") == "GPT":
        reviewers.add("GPT")
    if (
        ratings["reviewer"] not in reviewers
        or not ratings["reviewer_detail"].strip()
        or ratings["blind_sha256"] != digest(inputs)
        or set(ratings["entries"]) != set(inputs["entries"])
        or set(ratings["entries"]) != set(lookup)
    ):
        raise ValueError("评分必须绑定盲审材料、逐条覆盖并注明复核者")
    if profile.get("schema_version", 0) >= 3:
        return diagnose_trials(directory, profile, inputs, lookup, ratings)
    pairs = {}
    for sample, score in ratings["entries"].items():
        trial = frozen_record(directory / "trials" / lookup[sample])
        item = inputs["entries"][sample]
        key = (trial["case_id"], trial["round"])
        if (
            trial["profile_sha256"] != digest(profile)
            or item["case"]["id"] != trial["case_id"]
            or item["output_sha256"] != score["output_sha256"]
        ):
            raise ValueError("运行版本与盲审包不匹配")
        entry = pairs.setdefault(key, {"material_sha256": trial["material_sha256"], "scores": {}})
        if entry["material_sha256"] != trial["material_sha256"]:
            raise ValueError("同一配对的冻结材料不匹配")
        if trial["arm"] in entry["scores"]:
            raise ValueError("配对出现重复运行")
        entry["scores"][trial["arm"]] = grade_run(trial, score, item["reference"])
    by_round = {"primary": {}, "repeats": {}}
    cases = {c["id"]: c for c in read_json(INDEX)["cases"]}
    for (case, number), pair in sorted(pairs.items()):
        arms = pair["scores"]
        if set(arms) != {"mcp", "precollected"}:
            raise ValueError(f"缺少配对运行：{case} 第 {number} 轮")
        target = by_round["repeats" if number else "primary"]
        target[f"{case}.r{number}"] = {"split": cases[case]["split"], **pair}
    aggregations = {}
    for split in ("pilot", "development", "holdout", "repeats", "formal"):
        selected = [
            pair["scores"]
            for pair in by_round["repeats" if split == "repeats" else "primary"].values()
            if split in {"repeats", "formal"}
            or (split == "development" and pair["split"] in {"pilot", "dev"})
            or pair["split"] == split
        ]
        if selected:
            aggregations[split] = {
                "pairs": len(selected),
                **{arm: total([pair[arm] for pair in selected]) for arm in ("precollected", "mcp")},
            }
    pilot = aggregations.get("pilot")
    gate = None
    if pilot and profile.get("schema_version") == 2:
        arms = [pilot[arm] for arm in ("precollected", "mcp")]
        verified = sum(arm["valid_report"] for arm in arms)
        gate = {
            "planned_runs": 8,
            "completed_runs": pilot["pairs"] * 2,
            "valid_reports": verified,
            "passed": pilot["pairs"] == 4
            and verified >= 7
            and all(
                arm["valid_report"] >= 3
                and not arm["initial_lost"]
                and not arm["engineering_failed"]
                for arm in arms
            ),
        }
    return {
        "reviewer": ratings["reviewer_detail"],
        "pilot_gate": gate,
        "profile_sha256": digest(profile),
        "pairs": len(pairs),
        "trials": len(lookup),
        "aggregations": aggregations,
        **by_round,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("blind", "summarize"))
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument(
        "--stage", choices=("all", "pilot", "dev", "holdout", "repeats"), default="all"
    )
    parser.add_argument("--index", type=Path, default=INDEX)
    parser.add_argument("--references", type=Path, default=REFERENCES)
    parser.add_argument("--ratings", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.action == "blind":
        blind(args.runs, args.review, args.stage, index=args.index, reference_path=args.references)
    else:
        if args.ratings is None or args.output is None:
            parser.error("汇总需要 --ratings 与 --output")
        write_record(args.output, summarize(args.runs, args.review, read_json(args.ratings)))


if __name__ == "__main__":
    main()
