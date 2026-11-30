# 文件用途：覆盖 PR 出稿保留、逐条引用验收和冻结评测预算。
import json

import pytest
from devflow.analysis.agent import AnalysisRunner, model_configuration
from devflow.analysis.model_gateway import ModelReply, ScriptedModel, Usage, tool_call
from devflow.analysis.pr_report import ACCEPTED_DRAFT, PR_PIPELINE, build_pr_draft, load_object
from devflow.analysis.report_v2 import finalize_report
from devflow.analysis.tool_gateway import ToolGateway
from devflow.budget.runtime_policy import PUBLIC_PR_EVAL_POLICY, public_pr_eval_budget
from devflow.core.config import Settings
from test_agent import config, evidence, final

BASE = "a" * 40
HEAD = "b" * 40


def patch():
    return evidence(
        "@@ -19,2 +19 @@\n-\x60\x60\x60\n A useful pattern here...\n",
        source_type="diff",
        version=f"{BASE}..{HEAD}",
        path="docs/advanced/transports.md.diff",
    )


def context(item):
    return ToolGateway(
        "registered",
        [item],
        {"input_version": {"resources": [{"base_sha": BASE, "head_sha": HEAD}]}},
    )


def flags(**overrides):
    return {
        **config(),
        "pr_report_pipeline": PR_PIPELINE,
        "report_version": "2",
        "budget_policy": PUBLIC_PR_EVAL_POLICY,
        "budget": public_pr_eval_budget(),
        "context_input_tokens": 120000,
        "max_output_tokens": 20000,
        **overrides,
    }


def citation(item, n=2):
    return {"evidence_id": item["id"], "start_line": n, "end_line": n}


def finding(item, **options):
    return {
        "title": "文档示例缺少结束围栏",
        "severity": "low",
        "nature": "fact",
        "explanation": "改动删除了示例的结束围栏。",
        "root_cause": "缺少结束围栏",
        "prerequisites": ["渲染受影响的 Markdown 示例。"],
        "local_impact": "正文继续按代码块渲染。",
        "severity_reason": "影响文档展示。",
        "suggestion": "恢复结束围栏。",
        "key_evidence": [citation(item)],
        **options,
    }


def test_keep_httpx_3774_finding_drop_malformed_support_and_demote_unread_claim():
    item = patch()
    gateway = context(item)
    gateway.execute(
        "read_evidence",
        json.dumps({"repo_id": "registered", "evidence_id": item["id"], "limit": 3}),
    )
    report = finalize_report(
        build_pr_draft(
            {
                "findings": [
                    finding(item, supporting_evidence=[citation(item, 9), {"bad": True}]),
                    finding(item, title="未经核实的运输层错误", key_evidence=[citation(item, 9)]),
                ],
            },
            gateway,
        ),
        gateway,
        "pr_review",
    )
    assert [f.title for f in report.findings] == ["文档示例缺少结束围栏"]
    assert [e.quote for e in report.findings[0].direct_evidence] == ["-\x60\x60\x60"]
    assert "未经核实的运输层错误" not in report.summary
    assert "第 9–9 行" in report.unconfirmed[0]


def test_missing_call_chain_keeps_local_impact_only():
    item = patch()
    gateway = context(item)
    gateway.execute(
        "read_evidence", json.dumps({"repo_id": "registered", "evidence_id": item["id"]})
    )
    report = build_pr_draft(
        {"findings": [finding(item, severity="high", system_impact="影响整条运行链路。")]},
        gateway,
    )
    issue = report.findings[0]
    assert issue.reachability == "local"
    assert issue.severity == "low"
    assert issue.consequences == ["正文继续按代码块渲染。"]
    assert "缺少当前版本的调用方" in issue.unconfirmed_conditions[0]


@pytest.mark.parametrize("repeat", [False, True])
def test_token_or_loop_cutover_reserves_structured_draft_and_repair(repeat):
    item = patch()
    gateway = context(item)
    read = tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]})
    replies = (
        [read] * 3
        if repeat
        else [ModelReply(read.message, Usage(prompt_tokens=955000, total_tokens=955000))]
    )
    replies.extend([final({"invalid": True}), final({"findings": [finding(item)]})])
    model = ScriptedModel(replies)
    journal = {}
    runner = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        flags(),
        journal_read=journal.get,
        journal_write=journal.__setitem__,
    )
    report = runner.run()
    assert [c["phase"] for c in runner.trace["calls"]][-2:] == ["draft", "repair"]
    assert all(not c["tools"] for c in model.calls[-2:])
    assert runner.tool_calls == (2 if repeat else 1)
    assert report["report"]["findings"][0]["title"] == finding(item)["title"]
    assert journal[ACCEPTED_DRAFT]["result"]["report"] == report["report"]


def test_optional_review_failure_leaves_accepted_report():
    item = patch()
    gateway = context(item)
    model = ScriptedModel(
        [
            tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
            final({"findings": [finding(item)], "unconfirmed": ["依赖环境未验证。"]}),
            final({"malformed_review": True}),
        ]
    )
    settings = flags()
    from devflow.analysis.report_review import review_configuration

    settings["report_review"] = review_configuration()
    journal = {}
    result = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        settings,
        journal_read=journal.get,
        journal_write=journal.__setitem__,
    ).run()
    review = result["report_review"]
    assert review["status"] == "review_unavailable"
    assert result["report"] == journal[ACCEPTED_DRAFT]["result"]["report"]


@pytest.mark.parametrize("mode", ["valid", "context_line", "unread", "hypothesis"])
def test_review_can_add_a_missed_finding_with_current_changed_evidence(mode):
    from devflow.analysis.report_review import review_configuration

    item = patch()
    head = evidence("example\nno end fence\nbody continues", version=HEAD)
    gateway = ToolGateway("registered", [item, head], context(item).metadata)
    changed = citation(item, 3 if mode == "context_line" else 2)
    decision = {
        "action": "keep",
        "category": "none",
        "reason": "原报告准确说明已读范围。",
        "evidence": [],
        "metadata_evidence": ["reads"],
    }
    review = {
        "decisions": [
            {"target": target, **decision} for target in ("summary", "verification_steps", "scope")
        ],
        "reads": [
            {
                "tool": "read_evidence",
                "arguments": {
                    "repo_id": "registered",
                    "evidence_id": head["id"],
                    "end_line": 2 if mode == "unread" else 3,
                },
                "reason": "读取结束围栏后原始内容。",
            }
        ],
        "missed_checks": [
            {
                "trigger": "渲染示例",
                "before": "示例闭合",
                "after": "正文进入围栏",
                "change": changed,
            }
        ],
    }
    empty = {"findings": []}
    candidate = finding(
        item,
        key_evidence=[changed, citation(head, 3)],
        nature="hypothesis" if mode == "hypothesis" else "fact",
    )
    replies = [
        tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
        final(empty),
        final(review),
    ]
    if mode != "context_line":
        replies.append(
            final(
                {
                    "report": empty,
                    "finding_origins": [],
                    "recovered": [{"check_index": 0, "finding": candidate}],
                }
            )
        )
    model = ScriptedModel(replies)
    journal = {}
    result = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        flags(report_review=review_configuration(recover_missed_pr_findings=True)),
        journal_read=journal.get,
        journal_write=journal.__setitem__,
    ).run()
    output = result["report"]
    record = result["report_review"]
    assert journal[ACCEPTED_DRAFT]["result"]["report"]["findings"] == []
    assert record["status"] == "completed"
    assert "no_confirmed_finding" in record["triggers"]
    assert record["revision_calls"] == (0 if mode == "context_line" else 1)
    assert record["supplement_rounds"] == (0 if mode == "context_line" else 1)
    if mode == "valid":
        assert len(output["findings"]) == 1
        assert output["findings"][0]["nature"] == "fact"
        assert output["findings"][0]["title"] in output["summary"]
    else:
        assert not output["findings"]


def test_single_fenced_report_object_can_be_normalized():
    fence = chr(96) * 3
    assert load_object(f'{fence}json\n{{"findings":[]}}\n{fence}') == {"findings": []}
    with pytest.raises(ValueError):
        load_object(f'preface\n{fence}json\n{{"findings":[]}}\n{fence}')


def test_pr_replays_recorded_reply_for_same_graph_state():
    item = patch()
    model = ScriptedModel(
        [
            tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
        ]
    )
    runner = AnalysisRunner(model, context(item), "pr_review", "固定 PR", flags())
    state = {"messages": [{"role": "user", "content": "read"}], "calls": [], "done": False}
    first = runner.decide(state)
    second = runner.decide(state)
    assert first == second
    assert len(model.calls) == 1 and runner.model_calls == 1


def test_failed_revision_preserves_draft_and_records_phase():
    from devflow.analysis.report_review import review_configuration

    item = patch()
    gateway = context(item)
    decision_list = [
        {
            "target": target,
            "action": "need_evidence" if target == "finding:0" else "keep",
            "category": "missing_context" if target == "finding:0" else "none",
            "reason": "仍需核对调用条件。",
            "evidence": [],
            "metadata_evidence": ["reads"],
        }
        for target in ("finding:0", "summary", "verification_steps", "scope", "unconfirmed")
    ]
    model = ScriptedModel(
        [
            tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
            final({"findings": [finding(item)], "unconfirmed": ["调用环境未验证。"]}),
            final({"decisions": decision_list, "reads": []}),
            final({"invalid_revision": True}),
        ]
    )
    journal = {}
    result = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        flags(report_review=review_configuration()),
        journal_read=journal.get,
        journal_write=journal.__setitem__,
    ).run()
    assert result["stop_phase"] == "revision"
    assert result["report_review"]["revision"]["status"] == "unavailable"
    assert result["report"] == journal[ACCEPTED_DRAFT]["result"]["report"]


@pytest.mark.parametrize("enabled", [True, False])
def test_verified_pr_default_thinking_is_used_only_for_the_independent_draft(enabled):
    settings_options = {} if enabled else {"pr_review_thinking": False}
    settings = Settings(_env_file=None, **settings_options)
    item = patch()
    model = ScriptedModel(
        [
            tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
            final({"invalid_draft": True}),
            final({"findings": [finding(item)], "unconfirmed": []}),
        ]
    )
    model.provider = "aliyun"
    budget = config(max_model_calls=3, max_total_tokens=300000, timeout_seconds=1200)["budget"]
    runner = AnalysisRunner(
        model,
        context(item),
        "pr_review",
        "Review the fixed PR",
        {
            **model_configuration(settings),
            "budget": budget,
            "pr_report_pipeline": settings.pr_report_pipeline,
            "report_review": {"enabled": False},
        },
    )

    assert runner.run()["report"]["findings"]
    assert [call["phase"] for call in runner.trace["calls"]] == ["analysis", "draft", "repair"]
    assert [call.get("thinking", False) for call in model.calls] == [False, enabled, False]
    traced_thinking = [call.get("thinking", False) for call in runner.trace["calls"]]
    assert traced_thinking == [False, enabled, False]
    assert not model.calls[1]["tools"]
