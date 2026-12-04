# 文件用途：覆盖 verified-ci-v1 坐标出稿、逐条核验降级、证据不足区分与复核改稿。
import json

import pytest
from devflow.analysis.agent import AnalysisRunner
from devflow.analysis.ci_report import (
    CI_PIPELINE,
    build_ci_draft,
    parse_ci_draft_text,
)
from devflow.analysis.model_gateway import ScriptedModel, tool_call
from devflow.analysis.report_review import BoundedReportReview, review_configuration, targets
from devflow.analysis.report_v2 import finalize_report, json_digest
from devflow.analysis.tool_gateway import ToolGateway
from langgraph.checkpoint.memory import InMemorySaver
from test_agent import config, evidence, final

RUN_ID = "46664194248"
HEAD = "9" * 40
META_PAYLOAD = {
    "kind": "ci_run",
    "external_id": RUN_ID,
    "run_id": int(RUN_ID),
    "run_attempt": 1,
    "head_sha": HEAD,
    "conclusion": "failure",
    "jobs": [
        {
            "job_id": 142701537437,
            "name": "changelog",
            "conclusion": "failure",
            "failed_steps": [{"number": 3, "name": "Grep CHANGES.md for PR number"}],
        }
    ],
}
META_SHA = json_digest(META_PAYLOAD)


def ci_meta():
    return evidence(
        json.dumps(META_PAYLOAD, ensure_ascii=False, indent=2),
        source_type="document",
        version=META_SHA,
        path=f"github/ci_run-{RUN_ID}.json",
    )


def ci_log():
    return evidence(
        "\n".join(
            [
                "Step 3: Grep CHANGES.md for PR number",
                "Please add (#5778) to CHANGES.md",
                "Process completed with exit code 1.",
            ]
        ),
        source_type="log",
        version=f"{HEAD}:attempt-1:job-142701537437",
        path="job-142701537437.log",
    )


def ci_metadata():
    return {
        "input_version": {
            "data_source": "github",
            "resources": [
                {
                    "kind": "ci_run",
                    "external_id": RUN_ID,
                    "run_id": RUN_ID,
                    "run_attempt": 1,
                    "head_sha": HEAD,
                    "content_sha256": META_SHA,
                }
            ],
        }
    }


def ci_gateway(items):
    gw = ToolGateway("registered", items, ci_metadata())
    for item in items:
        gw.execute(
            "read_evidence",
            json.dumps({"repo_id": "registered", "evidence_id": item["id"], "limit": 50}),
        )
    return gw


def cite(item, start=1, end=1):
    return {"evidence_id": item["id"], "start_line": start, "end_line": end}


def ci_finding(log_item, **overrides):
    return {
        "title": "changelog 检查缺少 (#5778) 条目",
        "severity": "medium",
        "nature": "fact",
        "explanation": "Grep CHANGES.md 步骤因未匹配到 (#5778) 退出码为 1。",
        "root_cause": "CHANGES.md 缺少 (#5778) 变更条目",
        "direct_evidence": [cite(log_item, 2, 3)],
        "prerequisites": ["PR 未打 ci: skip news 标签"],
        "unconfirmed_conditions": [],
        "severity_reason": "阻塞 changelog 检查合入。",
        "consequences": ["changelog job 失败"],
        "suggestion": "在 CHANGES.md 顶部 Unreleased 小节补充 (#5778) 条目。",
        **overrides,
    }


def test_slim_ci_draft_backfills_quotes_and_preserves_location_evidence():
    meta = ci_meta()
    log = ci_log()
    gw = ci_gateway([meta, log])
    raw = {
        "summary": "changelog job 在第 3 步失败，原因是 CHANGES.md 缺少 (#5778)。",
        "failure_stage": "changelog / Grep CHANGES.md for PR number",
        "location_evidence": [cite(meta, 1, 5)],
        "findings": [ci_finding(log)],
        "verification_steps": ["重跑 changelog workflow，确认第 3 步返回 0。"],
        "unconfirmed": [],
    }
    draft, degraded = build_ci_draft(raw, gw)
    assert degraded == []
    report = finalize_report(draft, gw, "ci_debug")
    assert report.task_type == "ci_debug"
    assert report.failure_stage == "changelog / Grep CHANGES.md for PR number"
    assert len(report.findings) == 1
    assert "Please add (#5778) to CHANGES.md" in report.findings[0].direct_evidence[0].quote
    assert report.findings[0].basis == "current"
    assert report.findings[0].claim_type == "run_result"
    assert len(report.answer_evidence) == 1


def test_metadata_only_and_unread_items_degrade_without_dropping_valid_finding():
    meta = ci_meta()
    log = ci_log()
    gw = ci_gateway([meta, log])
    raw = {
        "summary": "测试逐条降级。",
        "failure_stage": "changelog / step 3",
        "location_evidence": [cite(meta, 1, 4)],
        "findings": [
            ci_finding(log),
            ci_finding(
                meta,
                title="仅凭 run 元数据声称根因",
                direct_evidence=[cite(meta, 1, 4)],
            ),
            ci_finding(
                log,
                title="引用未读行号",
                direct_evidence=[cite(log, 99, 99)],
            ),
        ],
        "verification_steps": ["重跑 changelog workflow。"],
    }
    draft, degraded = build_ci_draft(raw, gw)
    report = finalize_report(draft, gw, "ci_debug")
    assert [f.title for f in report.findings] == ["changelog 检查缺少 (#5778) 条目"]
    assert len(degraded) == 2
    assert any("仅元数据" in item for item in report.unconfirmed)
    assert any("引用未读行号" in item for item in report.unconfirmed)


def test_all_rejected_findings_trigger_repair_then_allow_location_only_report():
    meta = ci_meta()
    gw = ci_gateway([meta])
    raw = {
        "summary": "仅定位到失败步骤，未采集到作业日志。",
        "failure_stage": "changelog / Grep CHANGES.md for PR number",
        "location_evidence": [cite(meta, 1, 5)],
        "findings": [
            ci_finding(meta, title="仅元数据结论", direct_evidence=[cite(meta, 1, 5)]),
        ],
        "verification_steps": ["补采失败作业原始日志。"],
    }
    with pytest.raises(ValueError, match="提交的根因发现均未通过核验"):
        build_ci_draft(raw, gw, allow_empty_findings=False)

    draft, degraded = build_ci_draft(raw, gw, allow_empty_findings=True)
    report = finalize_report(draft, gw, "ci_debug")
    assert report.findings == []
    assert len(report.answer_evidence) == 1
    assert len(degraded) == 1
    assert any("仅元数据" in item for item in report.unconfirmed)


def test_empty_report_without_any_evidence_is_always_rejected():
    meta = ci_meta()
    gw = ci_gateway([meta])
    raw = {
        "summary": "空壳报告",
        "failure_stage": "未知",
        "location_evidence": [],
        "findings": [],
        "verification_steps": [],
    }
    with pytest.raises(ValueError, match="缺少任何已读的有效位置或根因证据"):
        build_ci_draft(raw, gw, allow_empty_findings=True)


def test_fenced_json_and_follow_up_claim_normalization():
    meta = ci_meta()
    log = ci_log()
    gw = ci_gateway([meta, log])
    payload = {
        "summary": "围栏包裹与 follow_up 归一化测试。",
        "failure_stage": "changelog / step 3",
        "location_evidence": [cite(meta, 1, 3)],
        "findings": [
            ci_finding(log),
            ci_finding(
                log,
                title="待核对 CHANGES.md 原文格式",
                root_cause="CHANGES.md 原文格式待核实",
                nature="fact",
                severity="medium",
                claim_type="follow_up",
            ),
        ],
        "verification_steps": ["检查 CHANGES.md。"],
    }
    fenced = f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```"
    draft, _ = parse_ci_draft_text(fenced, gw)
    report = finalize_report(draft, gw, "ci_debug")
    assert len(report.findings) == 2
    follow_up = report.findings[1]
    assert follow_up.nature == "suggestion"
    assert follow_up.severity == "info"


def test_runner_verified_ci_repairs_invalid_draft_and_legacy_mode_still_works():
    meta = ci_meta()
    log = ci_log()
    quote_text = "Please add (#5778) to CHANGES.md\nProcess completed with exit code 1."
    for pipeline in (CI_PIPELINE, "legacy"):
        gw = ToolGateway("registered", [meta, log], ci_metadata())
        read_meta = tool_call(
            "read_evidence", {"repo_id": "registered", "evidence_id": meta["id"], "limit": 50}
        )
        read_log = tool_call(
            "read_evidence", {"repo_id": "registered", "evidence_id": log["id"], "limit": 50}
        )
        if pipeline == CI_PIPELINE:
            valid_draft = {
                "summary": "changelog 检查因缺少 (#5778) 失败。",
                "failure_stage": "changelog / Grep CHANGES.md for PR number",
                "location_evidence": [cite(meta, 1, 4)],
                "findings": [ci_finding(log)],
                "verification_steps": ["重跑 changelog workflow。"],
            }
        else:
            valid_draft = {
                "task_type": "ci_debug",
                "report_version": "2",
                "summary": "changelog 检查因缺少 (#5778) 失败。",
                "failure_stage": "changelog / Grep CHANGES.md for PR number",
                "answer_evidence": [cite(meta, 1, 4)],
                "findings": [
                    {
                        **ci_finding(log),
                        "basis": "current",
                        "claim_type": "run_result",
                        "direct_evidence": [
                            {
                                "citation": cite(log, 2, 3),
                                "quote": quote_text,
                                "observation": "日志显示缺少 (#5778) 并退出码为 1。",
                            }
                        ],
                        "reachability": "local",
                        "call_chain": [],
                        "evidence": [cite(log, 2, 3)],
                    }
                ],
                "verification_steps": ["重跑 changelog workflow。"],
                "suggestions": ["在 CHANGES.md 补充 (#5778) 条目。"],
                "unconfirmed": [],
                "scope": ["已读取运行元数据与 changelog job 日志。"],
                "boundary_claims": [],
            }
        replies = [read_meta, read_log, final({"bad": True}), final(valid_draft)]
        runner = AnalysisRunner(
            ScriptedModel(replies),
            gw,
            "ci_debug",
            "排查 CI 失败原因",
            {**config(), "report_version": "2", "ci_report_pipeline": pipeline},
            checkpointer=InMemorySaver(),
        )
        result = runner.run()
        assert result["report"]["task_type"] == "ci_debug"
        assert len(result["report"]["findings"]) == 1


def test_bounded_report_review_uses_verified_ci_revision_pipeline():
    meta = ci_meta()
    log = ci_log()
    gw = ci_gateway([meta, log])
    initial_draft, _ = build_ci_draft(
        {
            "summary": "初稿摘要。",
            "failure_stage": "changelog / step 3",
            "location_evidence": [cite(meta, 1, 4)],
            "findings": [ci_finding(log, severity="high")],
            "verification_steps": ["重跑 changelog。"],
        },
        gw,
    )
    initial_report = finalize_report(initial_draft, gw, "ci_debug")

    review_reply = final(
        {
            "decisions": [
                {
                    "target": target,
                    "action": "downgrade" if target == "verification_steps" else "keep",
                    "category": "unsupported_advice"
                    if target == "verification_steps"
                    else "none",
                    "reason": "补充具体的复验预期信号。"
                    if target == "verification_steps"
                    else "已读原文支持保留本段。",
                    "evidence": [cite(log, 2, 3)],
                    "metadata_evidence": [],
                }
                for target in targets(initial_report)
            ],
            "reads": [],
        }
    )
    revision_reply = final(
        {
            "report": {
                "summary": "复核改稿摘要：changelog 因缺少 (#5778) 失败。",
                "failure_stage": "changelog / Grep CHANGES.md for PR number",
                "location_evidence": [cite(meta, 1, 4)],
                "findings": [
                    ci_finding(
                        log,
                        severity="high",
                        suggestion="在 CHANGES.md 补充 (#5778) 条目并确认 grep 退出码为 0。",
                    )
                ],
                "verification_steps": ["重跑 changelog workflow，预期第 3 步通过且退出码为 0。"],
                "unconfirmed": [],
            },
            "finding_origins": [0],
        }
    )
    runner = AnalysisRunner(
        ScriptedModel([review_reply, revision_reply]),
        gw,
        "ci_debug",
        "排查 CI 失败原因",
        {
            **config(),
            "report_version": "2",
            "ci_report_pipeline": CI_PIPELINE,
            "report_review": review_configuration(),
        },
        checkpointer=InMemorySaver(),
    )
    runner.report = initial_report
    reviewer = BoundedReportReview(runner)
    trace = reviewer.run()
    assert trace["status"] == "completed"
    assert trace["revision"]["status"] == "completed"
    assert "退出码为 0" in runner.report.verification_steps[0]
    assert runner.report.findings[0].direct_evidence[0].quote
