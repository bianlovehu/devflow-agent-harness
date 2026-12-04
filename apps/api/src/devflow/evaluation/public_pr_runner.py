# 文件用途：在隔离 PostgreSQL 与制品目录中用真实 worker 回放冻结 PR。
import json
import re
import uuid
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256

from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from devflow.analysis.model_gateway import ModelReply, Usage, tool_call
from devflow.analysis.pr_report import ACCEPTED_DRAFT, PR_PIPELINE
from devflow.analysis.report_v2 import parse_report, validate_report_v2
from devflow.analysis.tool_gateway import ToolGateway, original_lines
from devflow.budget.runtime_policy import PUBLIC_PR_EVAL_POLICY, public_pr_eval_budget
from devflow.code import service
from devflow.core.config import PROJECT_ROOT
from devflow.core.security import redact
from devflow.evaluation.public_pr_material import captured, checked_blobs, load_bytes, load_snapshot
from devflow.repositories.import_fixtures import json_digest
from devflow.storage.artifact_store import ArtifactStore
from devflow.storage.database import create_database_engine
from devflow.storage.models import (
    ArtifactRecord,
    CodeFile,
    EvidenceRecord,
    RepositoryRecord,
    ResourceSnapshot,
    RunEventRecord,
    RunEvidenceRecord,
    RunJournal,
    RunRecord,
)
from devflow.workflows.evidence_capture import bind_capture
from devflow.workflows.schemas import ConversationCreate, RunCreate
from devflow.workflows.service import create_conversation, create_run, run_evidence
from devflow.workflows.worker import Worker

QUESTION = (
    "审阅此固定版本 PR。核查改动新引入的实际缺陷及触发条件，"
    "用已读原文支持每条结论，说明严重程度依据。必要时按可用工具核查调用方、"
    "反证或依赖约束。区分已确认缺陷、已有问题和因材料缺失尚不能判断的事项。"
)


@contextmanager
def isolated_database(settings, name, *, retain):
    if not re.fullmatch(r"devflow_eval_pr_[0-9a-f]{32}", name) or name == settings.postgres_db:
        raise ValueError("评测库名称无效")
    admin = create_database_engine(settings).execution_options(isolation_level="AUTOCOMMIT")
    isolated = settings.model_copy(
        update={
            "postgres_db": name,
            "data_source": "github",
            "analysis_executor": "agent",
            "memory_recall_strategy": "none",
            "simulation_step_seconds": 0,
        }
    )
    engine = create_database_engine(isolated)
    try:
        with admin.connect() as connection:
            lock = text("SELECT pg_try_advisory_lock(hashtextextended(:name, 170))")
            if not connection.scalar(lock, {"name": name}):
                raise ValueError("此评测批次已在运行")
            try:
                if not connection.scalar(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
                ):
                    connection.execute(text(f'CREATE DATABASE "{name}"'))
                migration = Config(str(PROJECT_ROOT / "alembic.ini"))
                with engine.begin() as bound:
                    migration.attributes["connection"] = bound
                    command.upgrade(migration, "head")
                yield engine, isolated
            finally:
                engine.dispose()
                if not retain():
                    connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        admin.dispose()


def repo_id(case):
    return "eval-" + case["repo"].replace("/", "--")


def prepare_material(engine, root, frozen, store):
    case = frozen["case"]
    source = ArtifactStore(root / "blobs")
    repo = repo_id(case)
    revisions = sorted({case["base"], case["head"], frozen["payload"]["merge_base_sha"]})
    snapshots = {sha: load_snapshot(root, case["repo"], sha) for sha in revisions}
    with Session(engine) as session, session.begin():
        if session.get(RepositoryRecord, repo) is None:
            session.add(
                RepositoryRecord(
                    id=repo,
                    data_source="github",
                    full_name=case["repo"],
                    description="",
                    language=case["language"],
                    default_branch="",
                    default_commit=case["base"],
                    source_updated_at=datetime.fromisoformat(frozen["payload"]["captured_at"]),
                )
            )
            session.flush()
        session.get(RepositoryRecord, repo).sync_state = {
            "pull_request": {
                "items": [
                    {
                        "number": case["number"],
                        "base_sha": case["base"],
                        "head_sha": case["head"],
                    }
                ]
            }
        }
        for sha, snapshot in snapshots.items():
            row = service.request_snapshot(session, repo, sha)
            if row.status != "queued":
                continue
            if "error" in snapshot:
                row.status = "failed"
                row.error_code = snapshot["error"]
                row.error_message = snapshot["message"]
                continue
            for entry, raw in checked_blobs(snapshot, source):
                saved = service.artifact(session, repo, raw, store) if raw is not None else None
                session.add(
                    CodeFile(
                        snapshot_id=row.id,
                        repo_id=repo,
                        artifact_id=saved.id if saved else None,
                        **entry,
                    )
                )
            row.manifest_sha256 = snapshot["manifest_sha256"]
            row.coverage = snapshot["coverage"]
            row.status = "ready" if row.coverage["eligible_complete"] else "partial"
    return snapshots


def resolve_supplements(root, frozen, spans):
    case = frozen["case"]
    versions = {case["base"], case["head"], frozen["payload"]["merge_base_sha"]}
    source = ArtifactStore(root / "blobs")
    permitted = set()
    result = []
    for span in spans:
        path, version = span["path"], span["version"]
        start, end = span["start_line"], span["end_line"]
        identity = (path, version, start, end)
        if identity in permitted or version not in versions or not 1 <= start <= end < start + 100:
            raise ValueError("补充原文的版本、行范围或身份无效")
        ref = load_snapshot(root, case["repo"], version)["files"][path]
        if ref["sha256"] != span["source_sha256"]:
            raise ValueError("补充片段的源文件哈希不匹配")
        lines = original_lines(load_bytes(source, ref).decode("utf-8"))
        if end > len(lines):
            raise ValueError("补充片段超出原始文件")
        # 工具按原始行号索引内容，前置空行只作索引且不在可读范围内。
        content = "\n" * (start - 1) + "\n".join(lines[start - 1 : end]) + "\n"
        if len(content) - start >= 5500:
            raise ValueError("补充片段超过单次读取范围，应拆成更短的窗口")
        result.append(
            {
                "path": path,
                "version": version,
                "start_line": start,
                "end_line": end,
                "content": content,
                "content_sha256": sha256(content.encode()).hexdigest(),
            }
        )
        permitted.add(identity)
    return result


def bind_supplements(session, run, store, resource, supplemental):
    payload = {
        "source_snapshot_id": resource["snapshot_id"],
        "spans": [
            {key: value for key, value in span.items() if key != "content"} for span in supplemental
        ],
    }
    # Keep scoped evidence out of the shared PR snapshot used by bind_capture.
    snapshot = ResourceSnapshot(
        repo_id=run.repo_id,
        kind="document",
        external_id=f"eval-supplement:{run.id}",
        content_sha256=json_digest(payload),
        payload=payload,
    )
    session.add(snapshot)
    session.flush()
    identifiers = []
    for span in supplemental:
        raw = span["content"].encode()
        key, checksum, size = store.put_bytes(raw)
        artifact = session.scalar(
            select(ArtifactRecord).where(
                ArtifactRecord.repo_id == run.repo_id, ArtifactRecord.sha256 == checksum
            )
        )
        if artifact is None:
            artifact = ArtifactRecord(
                repo_id=run.repo_id,
                sha256=checksum,
                size_bytes=size,
                media_type="text/plain; charset=utf-8",
                storage_key=key,
            )
            session.add(artifact)
            session.flush()
        item = EvidenceRecord(
            repo_id=run.repo_id,
            resource_snapshot_id=snapshot.id,
            artifact_id=artifact.id,
            source_type="file",
            path=span["path"],
            version=span["version"],
            start_line=span["start_line"],
            end_line=span["end_line"],
            retrieved_at=run.created_at,
        )
        session.add(item)
        session.flush()
        session.add(RunEvidenceRecord(run_id=run.id, evidence_id=item.id, repo_id=run.repo_id))
        identifiers.append(str(item.id))
    return identifiers


def queue_run(
    engine,
    settings,
    store,
    root,
    frozen,
    arm,
    *,
    supplemental=(),
    behavior_scan=False,
    investigate_existing_usage=False,
    model_call_limit=None,
    thinking_phases=(),
    thinking_last_analysis=False,
    compare_behavior_before_draft=False,
    paginate_file_reads=False,
    verify_evidence_gap=False,
    gap_follow_through=False,
    gap_switch_scenario=False,
    draft_evidence_check=False,
    draft_evidence_budget=None,
):
    case = frozen["case"]
    repo = repo_id(case)
    initial = captured(frozen, ArtifactStore(root / "blobs"))
    with Session(engine, expire_on_commit=False) as session:
        conversation = create_conversation(
            session, ConversationCreate(repo_id=repo, title="固定 PR 评测"), settings
        )
        run, _ = create_run(
            session,
            RunCreate(
                repo_id=repo,
                conversation_id=conversation.id,
                task_type="pr_review",
                target_id=str(case["number"]),
                question=QUESTION,
                use_knowledge=False,
            ),
            settings,
            store,
        )
        with session.begin():
            bind_capture(session, run, initial, store)
            resource = run.input_version["resources"][0]
            merge_base = frozen["payload"]["merge_base_sha"]
            if merge_base != resource["base_sha"]:
                run.input_version = {
                    **run.input_version,
                    "resources": [
                        {**resource, "base_sha": merge_base, "pr_base_sha": case["base"]}
                    ],
                }
                run.input_version = {
                    **run.input_version,
                    "code_access": {
                        **run.input_version["code_access"],
                        "allowed_commits": sorted({case["base"], merge_base, case["head"]}),
                    },
                }
            run.configuration = {
                **run.configuration,
                "pr_report_pipeline": PR_PIPELINE,
                "budget_policy": PUBLIC_PR_EVAL_POLICY,
                "budget": {
                    **public_pr_eval_budget(),
                    **({"max_model_calls": model_call_limit} if model_call_limit else {}),
                },
                **({"pr_review_thinking_phases": list(thinking_phases)} if thinking_phases else {}),
                **({"pr_review_thinking_last_analysis": True} if thinking_last_analysis else {}),
                **({"pr_paginate_file_reads": True} if paginate_file_reads else {}),
                **({"pr_verify_evidence_gap": True} if verify_evidence_gap else {}),
                **({"pr_gap_follow_through": True} if gap_follow_through else {}),
                **({"pr_gap_switch_scenario": True} if gap_switch_scenario else {}),
                **(
                    {"pr_compare_behavior_before_draft": True}
                    if compare_behavior_before_draft
                    else {}
                ),
                **({"pr_behavior_scan": True} if behavior_scan else {}),
                "pr_investigate_existing_usage": investigate_existing_usage,
                **({"pr_draft_evidence_check": True} if draft_evidence_check else {}),
                **(
                    {"pr_draft_evidence_budget": draft_evidence_budget}
                    if draft_evidence_budget is not None
                    else {}
                ),
            }
            if arm in {"precollected", "curated"}:
                run.input_version = {
                    k: v for k, v in run.input_version.items() if k != "code_access"
                }
                run.configuration = {
                    **run.configuration,
                    "precollected_code_only": True,
                }
            if arm == "curated":
                identifiers = bind_supplements(session, run, store, resource, supplemental)
                run.configuration = {**run.configuration, "evaluation_evidence_ids": identifiers}
            run.configuration_version = json_digest(run.configuration)
        return run.id


def fragments(value):
    if isinstance(value, dict):
        if "id" in value and "lines" in value:
            yield value
        for child in value.values():
            yield from fragments(child)
    elif isinstance(value, list):
        for child in value:
            yield from fragments(child)


def engineering_check(run, frozen, items, journal, trace, *, supplemental=()):
    initial = {(s["path"], s["version"], s["type"]): s["sha256"] for s in frozen["sources"]}
    baseline = run.configuration.get("precollected_code_only", False)
    allowed = {
        (s["path"], s["version"], s["start_line"], s["end_line"], s["content_sha256"])
        for s in supplemental
    }
    curated_ids = set(run.configuration.get("evaluation_evidence_ids", ()))
    actual = {
        (s["path"], s["version"], s["start_line"], s["end_line"], s["content_sha256"])
        for s in items
        if s["id"] in curated_ids
    }
    if actual != allowed:
        raise ValueError("补充原文超出经过冻结的授权范围")
    if baseline and (
        "code_access" in run.input_version
        or "code_mcp" in trace
        or any(key.startswith(("code-tool:", "mcp:", "code-prepared")) for key in journal)
        or any(
            item["content_sha256"]
            != initial.get((item["path"], item["version"], item["source_type"]))
            for item in items
            if item["id"] not in curated_ids
        )
    ):
        raise ValueError("预采集组走到了代码快照路径，或证据超过冻结预采集范围")
    gateway = ToolGateway(run.repo_id, items, {"input_version": run.input_version})
    read_fragments = []
    for key, value in journal.items():
        if not key.startswith("tool:") or not value.get("ok"):
            continue
        for fragment in fragments(value):
            item = gateway.evidence[fragment["id"]]
            if any(fragment.get(k) != item[k] for k in ("path", "version", "source_type")):
                raise ValueError("工具片段的文件、版本或类型不匹配")
            start, end = fragment["start_line"], fragment["end_line"]
            lines = original_lines(item["content"])
            if not item["start_line"] <= start <= end <= min(item["end_line"], len(lines)):
                raise ValueError("工具片段超出已绑定范围")
            expected = [{"line": n, "text": lines[n - 1]} for n in range(start, end + 1)]
            if redact(expected) != fragment["lines"]:
                raise ValueError("工具实际返回的正文与冻结制品不一致")
            read_fragments.append(fragment)
            gateway._mark_observed(fragment)
    report = (run.result or {}).get("report")
    if report:
        validate_report_v2(parse_report(report), gateway, "pr_review")
        for read in report["evidence_facts"]["reads"]:
            if not {tuple(r) for r in read["read_ranges"]} <= {
                tuple(r) for r in gateway.observed.get(read["evidence_id"], [])
            }:
                raise ValueError("最终报告的已读范围与工具日志不一致")
    return {
        "observed_fragments": read_fragments,
        "verified_report_citations": report is not None,
        "verified_baseline_isolation": baseline,
        "additional_file_fragments": [
            f
            for f in read_fragments
            if (f["path"], f["version"], "file") not in initial and f["source_type"] == "file"
        ],
    }


def no_live_source(*_):
    raise RuntimeError("冻结回放禁止访问实时 GitHub")


def execute(
    engine,
    settings,
    store,
    frozen,
    run_id,
    ledger,
    model_factory=None,
    *,
    resume=False,
    supplemental=(),
):
    worker = Worker(
        engine,
        settings,
        store,
        client_factory=no_live_source,
        budget_ledger=ledger,
        model_factory=model_factory,
    )
    with Session(engine) as session:
        prior = session.get(RunRecord, run_id)
        if prior is None:
            return failed_execution("interrupted", "评测任务的数据库记录已不可用", ledger, run_id)
        queued = prior.status == "queued" and prior.started_at is None
    if not resume or queued:
        worker.execute(*worker.claim(run_id))
    with Session(engine) as session:
        run = session.get(RunRecord, run_id)
        events = [
            {"type": row.event_type, "payload": row.payload, "at": row.created_at.isoformat()}
            for row in session.scalars(
                select(RunEventRecord)
                .where(RunEventRecord.run_id == run_id)
                .order_by(RunEventRecord.sequence)
            )
        ]
        journal = {
            row.key: row.payload
            for row in session.scalars(select(RunJournal).where(RunJournal.run_id == run_id))
        }
        trace_event = next(
            (e for e in reversed(events) if e["type"] == "analysis.trace_saved"), None
        )
        trace = journal.get("runtime", {}).get("trace", {})
        interrupted = run.status in {"running", "queued"}
        if interrupted:
            saved = worker._saved_pr_result(session, run, "interrupted")
            if saved is not None:
                run.result = saved
            run.status = "succeeded" if saved else "failed"
            run.error_code = None if saved else "interrupted"
        if trace_event:
            artifact = session.get(ArtifactRecord, uuid.UUID(trace_event["payload"]["artifact_id"]))
            trace = json.loads(store.read_text(artifact.storage_key, artifact.sha256))
        items = []
        for row in run_evidence(session, run_id):
            artifact = session.get(ArtifactRecord, row.artifact_id)
            items.append(
                {
                    "id": str(row.id),
                    "artifact_id": str(artifact.id),
                    "path": row.path,
                    "version": row.version,
                    "source_type": row.source_type,
                    "start_line": row.start_line,
                    "end_line": row.end_line,
                    "content_sha256": artifact.sha256,
                    "content": store.read_text(artifact.storage_key, artifact.sha256),
                }
            )
        try:
            engineering = engineering_check(
                run, frozen, items, journal, trace, supplemental=supplemental
            )
        except (KeyError, ValueError) as exc:
            engineering = {"error": str(exc)}
        current = journal.get("runtime", {}).get("review_state", {})
        acceptance = journal.get(ACCEPTED_DRAFT, {})
        accepted = acceptance.get("result", {}).get("report")
        return {
            "run_id": str(run_id),
            "status": run.status,
            "error_code": run.error_code,
            "error_message": run.error_message,
            "error_category": (
                "none"
                if run.error_code is None
                else "lease_lost"
                if interrupted and run.heartbeat_at is not None
                else "interrupted"
                if run.error_code == "interrupted"
                else "format_validation"
                if run.error_code == "model_format_error"
                else "budget"
                if run.error_code in {"budget_exceeded", "cost_budget_exceeded"}
                else "timeout"
                if run.error_code in {"timeout", "model_timeout"}
                else "provider"
                if run.error_code.startswith("model_")
                else "runtime"
            ),
            "heartbeat_at": run.heartbeat_at.isoformat() if run.heartbeat_at else None,
            "lease_expires_at": run.lease_expires_at.isoformat() if run.lease_expires_at else None,
            "duration_ms": round((run.finished_at - run.started_at).total_seconds() * 1000)
            if run.finished_at and run.started_at
            else None,
            "stop_phase": (run.result or {}).get("stop_phase")
            or (
                trace["calls"][-1]["phase"]
                if run.error_code and trace.get("calls")
                else "setup"
                if run.error_code
                else None
            ),
            "stop_reason": (run.result or {}).get("stop_reason") or run.error_code,
            "input_version": run.input_version,
            "configuration": run.configuration,
            "initial_report": accepted or current.get("initial_report"),
            "initial_report_request_key": acceptance.get("request_key"),
            "initial_report_sha256": acceptance.get("sha256"),
            "review_state": current,
            "result": run.result,
            "trace": trace,
            "events": events,
            "journal": journal,
            "evidence": items,
            "engineering": engineering,
            "billing": ledger.snapshot(run_id=run_id) if ledger else None,
        }


def failed_execution(code, message, ledger=None, run_id=None):
    return {
        "status": "failed",
        "error_code": code,
        "error_message": message,
        "stop_phase": "setup",
        "stop_reason": code,
        "duration_ms": None,
        "result": None,
        "trace": {},
        "evidence": [],
        "engineering": {},
        "billing": ledger.snapshot(run_id=run_id)
        if ledger and run_id
        else {
            "settled_cny": "0",
            "reserved_cny": "0",
            "unknown_requests": 0,
            "requests": [],
        },
    }


def smoke_model(case, path, query, *, extended=False, behavior_scan=False):
    report = {"findings": [], "unconfirmed": ["离线复核触发检查。"]}

    class ProbeModel:
        name = "offline-isolation-probe"
        provider = "fake"

        rounds = 0
        scanned = False

        def complete(self, messages, tools, **_):
            request = json.loads(messages[1]["content"])
            phase = request.get("phase")
            if phase == "revision":
                return ModelReply(
                    {
                        "role": "assistant",
                        "content": json.dumps({"report": report, "finding_origins": []}),
                    }
                )
            repo = request["repo_id"]
            args = {"repo_id": repo, "commit": case["head"]}
            if phase == "review":
                draft = {
                    "decisions": [
                        {
                            "target": target,
                            "action": "need_evidence" if target == "summary" else "keep",
                            "category": "missing_context" if target == "summary" else "none",
                            "reason": "离线检查",
                            "evidence": [],
                            "metadata_evidence": ["reads"],
                        }
                        for target in request["targets"]
                    ],
                    "reads": [
                        {
                            "tool": name,
                            "arguments": {**args, **query_args, "limit": 2},
                            "reason": "离线复核阶段访问隔离验证",
                        }
                        for name, query_args in (
                            ("list_code_tree", {}),
                            ("search_code", {"query": query}),
                            ("read_file", {"path": path}),
                        )
                    ],
                }
            elif self.rounds == 0 and tools:
                self.rounds += 1
                requests = {
                    "list_code_tree": {**args, "limit": 1},
                    "search_code": {**args, "query": query, "limit": 1},
                    "read_file": {**args, "path": path, "limit": 1},
                    "read_evidence": {
                        "repo_id": repo,
                        "evidence_id": next(
                            i["id"] for i in request["catalog"] if i["source_type"] == "diff"
                        ),
                        "limit": 2,
                    },
                }
                return ModelReply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            tool_call(name, arguments, f"offline-{n}").message["tool_calls"][0]
                            for n, (name, arguments) in enumerate(requests.items())
                        ],
                    },
                    Usage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100),
                )
            elif extended and self.rounds < 14 and tools:
                self.rounds += 1
                calls = []
                for tool, offset in (("get_pr", self.rounds), ("get_ci", self.rounds)):
                    calls.extend(
                        tool_call(
                            tool,
                            {"repo_id": repo, "offset": offset, "limit": 1},
                            f"offline-{self.rounds}-{tool}",
                        ).message["tool_calls"]
                    )
                return ModelReply(
                    {"role": "assistant", "content": None, "tool_calls": calls},
                    Usage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100),
                )
            elif behavior_scan and not self.scanned and phase != "draft":
                self.scanned = True
                draft = {"checks": []}
            else:
                draft = report
            return ModelReply(
                {"role": "assistant", "content": json.dumps(draft, ensure_ascii=False)}
            )

    return lambda _: ProbeModel()


def check_probe(execution, arm, path, *, extended=False):
    from devflow.code.mcp_contract import BACKEND

    engineering = execution["engineering"]
    review = execution["review_state"]
    if execution["status"] != "succeeded" or execution["stop_reason"] or "error" in engineering:
        raise ValueError(
            f"离线 run 未通过：{execution['error_code']} {engineering.get('error', '')}"
        )
    result = execution["result"]
    if extended and (result["model_calls"] <= 10 or result["tool_calls"] <= 24):
        raise ValueError("离线探针未超过旧请求次数上限")
    supplements = review["supplement"]["results"]
    precollected = arm == "precollected"
    succeeded = [s["result"].get("ok", False) for s in supplements]
    if succeeded != [not precollected] * 3:
        raise ValueError("复核补查未按组别隔离")
    if precollected:
        errors = {
            v["error"]["code"]
            for k, v in execution["journal"].items()
            if k.startswith("tool:") and not v.get("ok") and "error" in v
        }
        if not {"tool_evidence_not_found", "code_snapshot_not_ready"} <= errors:
            raise ValueError("预采集组未验证搜索和未采集文件实际被拒绝")
        if any(
            t["function"]["name"] in {"list_code_tree", "search_code"}
            for t in execution["trace"]["tools"]
        ):
            raise ValueError("预采集组暴露了代码目录或搜索工具")
        return
    mcp = execution["trace"].get("code_mcp") or {}
    calls = {
        e["payload"]["tool"]
        for e in execution["events"]
        if e["type"] == "tool.completed" and e["payload"].get("ok")
    }
    if mcp.get("backend") != BACKEND or not {"list_code_tree", "search_code", "read_file"} <= calls:
        raise ValueError("未通过真实 MCP 完成目录、搜索和读取")
    if not any(f["path"] == path for f in engineering["additional_file_fragments"]):
        raise ValueError("MCP 未持久化未采集文件的已读片段")
