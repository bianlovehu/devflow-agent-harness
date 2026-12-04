# 文件用途：覆盖 PR 出稿保留、逐条引用验收和冻结评测预算。
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from devflow.analysis.agent import (
    PR_COMPARE_BEHAVIOR_INSTRUCTIONS,
    PR_EXISTING_USAGE_INSTRUCTIONS,
    AnalysisRunner,
)
from devflow.analysis.model_gateway import ModelError, ModelReply, ScriptedModel, Usage, tool_call
from devflow.analysis.pr_report import ACCEPTED_DRAFT, PR_PIPELINE, build_pr_draft, load_object
from devflow.analysis.report_v2 import finalize_report
from devflow.analysis.tool_gateway import ToolGateway
from devflow.budget.runtime_policy import PUBLIC_PR_EVAL_POLICY, public_pr_eval_budget
from langgraph.checkpoint.memory import InMemorySaver
from test_agent import config, evidence, final

BASE = "a" * 40
HEAD = "b" * 40


DEFAULT_ADVICE = {"decision": "merge", "reason": "已审范围内无阻塞风险。"}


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
                "merge_recommendation": DEFAULT_ADVICE,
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
        {
            "findings": [finding(item, severity="high", system_impact="影响整条运行链路。")],
            "merge_recommendation": DEFAULT_ADVICE,
        },
        gateway,
    )
    issue = report.findings[0]
    assert issue.reachability == "local"
    assert issue.severity == "low"
    assert issue.consequences == ["正文继续按代码块渲染。"]
    assert "缺少当前版本的调用方" in issue.unconfirmed_conditions[0]


@pytest.mark.parametrize(("index", "decision"), [(0, "insufficient"), (1, "hold")])
def test_merge_advice_resolves_original_index_before_filtering(index, decision):
    item = patch()
    gateway = context(item)
    gateway.execute(
        "read_evidence", json.dumps({"repo_id": "registered", "evidence_id": item["id"]})
    )
    value = {
        "findings": [
            finding(item, title="未读证据", key_evidence=[citation(item, 9)]),
            finding(item, severity="medium"),
        ],
        "merge_recommendation": {
            "decision": "hold",
            "reason": "旧用法出现回归",
            "blocking_finding": index,
        },
    }
    report = finalize_report(build_pr_draft(value, gateway), gateway, "pr_review")
    assert report.merge_recommendation.decision == decision
    if decision == "hold":
        assert report.merge_recommendation.blocking_cause == report.findings[0].root_cause


@pytest.mark.parametrize("repeat", [False, True])
def test_token_or_loop_cutover_reserves_structured_draft_and_repair(repeat):
    item = patch()
    gateway = context(item)
    read = tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]})
    replies = (
        [read] * 3
        if repeat
        else [ModelReply(read.message, Usage(prompt_tokens=1455000, total_tokens=1455000))]
    )
    replies.extend(
        [
            final({"invalid": True}),
            final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE}),
        ]
    )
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


def test_existing_usage_experiment_only_changes_exploration_prompt():
    item = patch()
    read = tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]})

    def run(investigate):
        model = ScriptedModel(
            [read, read, read, final({"findings": [], "merge_recommendation": DEFAULT_ADVICE})]
        )
        AnalysisRunner(
            model,
            context(item),
            "pr_review",
            "固定 PR",
            flags(pr_investigate_existing_usage=investigate),
        ).run()
        return model.calls

    baseline, candidate = run(False), run(True)
    assert len(baseline) == len(candidate) == 4
    for old, new in zip(baseline[:3], candidate[:3], strict=True):
        assert new["tools"] == old["tools"]
        assert PR_EXISTING_USAGE_INSTRUCTIONS in new["messages"][0]["content"]
        assert (
            new["messages"][0]["content"].replace(PR_EXISTING_USAGE_INSTRUCTIONS, "")
            == old["messages"][0]["content"]
        )
        assert new["messages"][1:] == old["messages"][1:]
    assert candidate[-1] == baseline[-1]


def test_numbered_pr_draft_preserves_canonical_evidence_on_timeout_retry():
    item = patch()
    gateway = context(item)
    read = tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]})
    issue = finding(item, key_evidence=[{"source": 1, "start_line": 2, "end_line": 2}])
    invalid = finding(
        item,
        title="缺少实际阅读行的发现",
        key_evidence=[{"source": 1, "start_line": 2, "end_line": 99}],
    )
    model = ScriptedModel(
        [
            read,
            read,
            read,
            ModelError("model_timeout", "超时"),
            final({"findings": [issue, invalid], "merge_recommendation": DEFAULT_ADVICE}),
        ]
    )
    model.provider = "aliyun"
    runner = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        flags(pr_draft_evidence_check=True, pr_draft_evidence_budget=640, pr_review_thinking=False),
    )

    report = runner.run()["report"]

    draft, repair = runner.trace["calls"][-2:]
    assert draft["phase"] == "draft" and draft["thinking"] and model.calls[-2]["thinking"]
    assert draft["evidence_budget"] == 640 and "evidence_budget" not in repair
    assert repair["phase"] == "repair" and "thinking" not in model.calls[-1]
    assert draft["source_ids"] == repair["source_ids"] == {"1": item["id"]}
    assert json.loads(repair["request"][1]["content"])["evidence"][0]["source"] == 1
    assert (
        json.loads(repair["original_request"][1]["content"])["evidence"][0]["evidence_id"]
        == (item["id"])
    )
    assert [f["title"] for f in report["findings"]] == [issue["title"]]
    assert report["findings"][0]["evidence"] == [citation(item)]
    assert any(invalid["title"] in note for note in report["unconfirmed"])


@pytest.mark.parametrize(
    "phase", ["analysis", "behavior_scan", "draft", "repair", "review", "revision"]
)
@pytest.mark.parametrize("profile", ["default", "override", "disabled"])
def test_pr_review_enables_thinking_only_for_independent_draft(phase, profile):
    item = patch()
    model = ScriptedModel([final({"findings": [], "merge_recommendation": DEFAULT_ADVICE})])
    model.provider = "aliyun"
    options = {
        "default": {},
        "override": {"pr_review_thinking": False, "pr_review_thinking_phases": ["draft"]},
        "disabled": {"pr_review_thinking": False},
    }
    runner = AnalysisRunner(model, context(item), "pr_review", "固定 PR", flags(**options[profile]))

    runner._request_model([{"role": "user", "content": "{}"}], [], phase=phase)

    expected = phase == "draft" and profile != "disabled"
    assert model.calls[0].get("thinking", False) is expected
    assert runner.trace["calls"][0].get("thinking", False) is expected


@pytest.mark.parametrize("enabled", [False, True])
def test_last_analysis_thinking_keeps_the_draft_settings_in_both_arms(enabled):
    item = patch()
    read = tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]})
    model = ScriptedModel(
        [read, read, final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE})]
    )
    model.provider = "aliyun"
    budget = dict(public_pr_eval_budget(), max_model_calls=4)
    runner = AnalysisRunner(
        model,
        context(item),
        "pr_review",
        "Review the fixed PR",
        flags(budget=budget, pr_review_thinking_last_analysis=enabled),
    )
    assert runner.run()["report"]["findings"]
    assert [call["phase"] for call in runner.trace["calls"]] == ["analysis", "analysis", "draft"]
    assert [call.get("thinking", False) for call in model.calls] == [False, enabled, True]
    assert model.calls[1]["tools"] and not model.calls[2]["tools"]


@pytest.mark.parametrize("enabled", [False, True])
def test_behavior_comparison_prompt_is_added_once_with_tools_available(enabled):
    item = patch()
    model = ScriptedModel(
        [
            tool_call(
                "read_evidence",
                {"repo_id": "registered", "evidence_id": item["id"], "start_line": line},
                str(line),
            )
            for line in (1, 2, 3)
        ]
        + [final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE})]
    )
    model.provider = "aliyun"
    budget = dict(public_pr_eval_budget(), max_model_calls=5)
    runner = AnalysisRunner(
        model,
        context(item),
        "pr_review",
        "Review the fixed PR",
        flags(budget=budget, pr_compare_behavior_before_draft=enabled),
    )
    assert runner.run()["report"]["findings"]
    assert [call["phase"] for call in runner.trace["calls"]] == [
        "analysis",
        "analysis",
        "analysis",
        "draft",
    ]
    occurrences = [
        sum(message["content"] == PR_COMPARE_BEHAVIOR_INSTRUCTIONS for message in call["messages"])
        for call in model.calls
    ]
    assert occurrences == [0, int(enabled), int(enabled), 0]
    assert [call.get("thinking", False) for call in model.calls] == [False, False, False, True]


@pytest.mark.parametrize(
    "follow_through,switch_scenario",
    [(False, False), (True, False), (True, True)],
)
def test_evidence_gap_reads_are_carried_to_draft_within_same_model_budget(
    follow_through, switch_scenario
):
    item = patch()
    locator = evidence(
        "from render import render",
        source_type="file",
        version=HEAD,
        path="caller.py",
    )
    caller = evidence(
        "def render(example):\n    return format_block(example)\n",
        source_type="file",
        version=HEAD,
        path="render.py",
    )
    alternate = evidence(
        "def render_inline(example):\n    return format_inline(example)\n",
        source_type="file",
        version=HEAD,
        path="inline.py",
    )
    gap = {
        "trigger": "回放文档示例",
        "base_result": "围栏闭合",
        "head_result": "围栏未闭合",
        "missing_evidence": "render.py 调用 format_block 的位置",
    }

    def read(item, **kwargs):
        return tool_call(
            "read_evidence", {"repo_id": "registered", "evidence_id": item["id"], **kwargs}
        )

    investigation = [read(item)] if follow_through else [read(item), read(item, start_line=2)]
    final_read = alternate if switch_scenario else caller
    verification = [read(locator), read(final_read)] if follow_through else [read(caller)]
    model = ScriptedModel(
        [
            *investigation,
            final(gap),
            *verification,
            final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE}),
        ]
    )
    model.provider = "aliyun"
    gateway = ToolGateway("registered", [item, locator, caller, alternate], context(item).metadata)
    runner = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "Review the fixed PR",
        flags(
            budget=dict(public_pr_eval_budget(), max_model_calls=6),
            pr_verify_evidence_gap=True,
            pr_gap_follow_through=follow_through,
            pr_gap_switch_scenario=switch_scenario,
        ),
    )

    assert runner.run()["report"]["findings"]
    phases = [call["phase"] for call in runner.trace["calls"]]
    assert phases == [
        *(["analysis"] * len(investigation)),
        "evidence_gap",
        *(["evidence_gap_read"] * len(verification)),
        "draft",
    ]
    assert [bool(c["tools"]) for c in model.calls] == [
        phase in {"analysis", "evidence_gap_read"} for phase in phases
    ]
    assert [c.get("thinking", False) for c in model.calls] == [
        phase in {"evidence_gap", "draft"} for phase in phases
    ]
    draft = json.loads(runner.trace["calls"][-1]["request"][1]["content"])
    assert draft["evidence_gap"] == gap
    packets = {packet["evidence_id"]: packet for packet in draft["evidence"]}
    expected_line = (
        "    return format_inline(example)"
        if switch_scenario
        else "    return format_block(example)"
    )
    assert packets[final_read["id"]]["lines"][-1]["text"] == expected_line
    if follow_through:
        follow_up = runner.trace["calls"][-2]["original_request"]
        assert any(
            "from render import render" in (message.get("content") or "") for message in follow_up
        )
        assert "完整分支" in follow_up[-1]["content"]
        if switch_scenario:
            assert "切换到另一个受改动影响的旧用法" in follow_up[-1]["content"]
        else:
            assert "保留原触发条件" in follow_up[-1]["content"]
        assert locator["id"] in packets
    else:
        assert list(packets)[0] == caller["id"]


def test_invalid_gap_plan_uses_remaining_investigation_and_draft_requests():
    item = patch()
    model = ScriptedModel(
        [
            tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
            final({"trigger": "方案未填写完整"}),
            tool_call(
                "read_evidence",
                {"repo_id": "registered", "evidence_id": item["id"], "start_line": 2},
            ),
            tool_call(
                "read_evidence",
                {"repo_id": "registered", "evidence_id": item["id"], "start_line": 3},
            ),
            final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE}),
        ]
    )
    runner = AnalysisRunner(
        model,
        ToolGateway("registered", [item], context(item).metadata),
        "pr_review",
        "Review the fixed PR",
        flags(
            budget=dict(public_pr_eval_budget(), max_model_calls=6),
            pr_verify_evidence_gap=True,
            pr_gap_follow_through=True,
        ),
    )

    assert runner.run()["report"]["findings"]
    assert [call["phase"] for call in runner.trace["calls"]] == [
        "analysis",
        "evidence_gap",
        "analysis",
        "analysis",
        "draft",
    ]


@pytest.mark.parametrize(
    "enabled,budget_calls,returned",
    [
        (False, 2, []),
        (True, 1, [(4, 103)]),
        (True, 2, [(4, 103), (104, 183)]),
    ],
)
def test_exp_oversized_file_read_uses_legal_pages_and_counts_each_read(
    enabled, budget_calls, returned
):
    item = evidence(
        "\n".join(f"line {line}" for line in range(1, 250)),
        source_type="file",
        version=HEAD,
        path="sample.py",
    )
    access = {
        "resources": [{"base_sha": BASE, "head_sha": HEAD}],
        "code_access": {"allowed_commits": [BASE, HEAD]},
    }
    gateway = ToolGateway("registered", [item], {"input_version": access})
    journal = {}
    runner = AnalysisRunner(
        ScriptedModel([]),
        gateway,
        "pr_review",
        "Review the fixed PR",
        flags(
            budget={
                "max_model_calls": 5,
                "max_tool_calls": budget_calls,
                "max_total_tokens": 200000,
                "timeout_seconds": 1200,
            },
            budget_policy=None,
            pr_paginate_file_reads=enabled,
        ),
        journal_read=journal.get,
        journal_write=journal.__setitem__,
    )
    reply = tool_call(
        "read_file",
        {
            "repo_id": "registered",
            "path": item["path"],
            "commit": HEAD,
            "start_line": 4,
            "limit": 180,
        },
    )
    state = {"messages": [], "calls": reply.message["tool_calls"]}
    first = runner.execute_tools(state)
    assert first == runner.execute_tools(state)
    assert runner.tool_calls == max(1, len(returned))
    assert gateway.observed.get(item["id"], [])[: len(returned)] == returned
    response = json.loads(first["messages"][0]["content"])
    assert response["ok"] is enabled
    if len(returned) == 2:
        assert len(response["data"]["fragments"]) == 2


@pytest.mark.parametrize("scan_enabled", [False, True])
def test_optional_review_failure_leaves_accepted_report(scan_enabled):
    from devflow.analysis.report_review import PR_LOCAL_EVIDENCE_REVIEW, review_configuration

    item = patch()
    gateway = context(item)
    model = ScriptedModel(
        [
            tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
            *([final({"checks": []})] if scan_enabled else []),
            final(
                {
                    "findings": [finding(item)],
                    "unconfirmed": ["依赖环境未验证。"],
                    "merge_recommendation": DEFAULT_ADVICE,
                }
            ),
            final({"malformed_review": True}),
        ]
    )
    settings = flags(pr_behavior_scan=scan_enabled, report_review=review_configuration())
    journal = {}
    runner = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        settings,
        journal_read=journal.get,
        journal_write=journal.__setitem__,
    )
    result = runner.run()
    review = result["report_review"]
    review_call = next(call for call in runner.trace["calls"] if call["phase"] == "review")
    assert (PR_LOCAL_EVIDENCE_REVIEW in review_call["request"][0]["content"]) is scan_enabled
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
    empty = {"findings": [], "merge_recommendation": DEFAULT_ADVICE}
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
            final(
                {
                    "findings": [finding(item)],
                    "unconfirmed": ["调用环境未验证。"],
                    "merge_recommendation": DEFAULT_ADVICE,
                }
            ),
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


def test_pilot_continues_local_timeout_pauses_shared_budget_and_resumes(tmp_path, monkeypatch):
    from devflow.evaluation import public_pr_cli as cli

    args = SimpleNamespace(output=tmp_path, material=tmp_path, action="pilot")
    case = {"id": "pr-demo"}
    stages = [(case, "precollected", 0), (case, "mcp", 0), (case, "precollected", 1)]
    profile = {"offline": False, "budget": public_pr_eval_budget()}
    materials = {"pr-demo": {"case": case}}
    outcomes = iter(["timeout", "cost_budget_exceeded", "model_timeout"])
    sent = []

    class Ledger:
        def summary(self):
            return {"status": "ok"}

    def execute(*args, resume):
        assert not resume
        result = next(outcomes)
        sent.append(result)
        return cli.failed_execution(result, result)

    monkeypatch.setattr(cli, "prepare_material", lambda *_: {})
    monkeypatch.setattr(cli, "queue_run", lambda *_: uuid4())
    monkeypatch.setattr(cli, "execute", execute)
    common = (args, stages, profile, materials, {}, {}, None, None, Ledger())
    assert cli.run_trials(*common) == 1
    batch = cli.frozen_record(tmp_path / "batch-pilot.json")
    assert sent == ["timeout", "cost_budget_exceeded"]
    assert batch["waiting"] == ["pr-demo.r1.precollected"]
    assert batch["stop_reason"] == "cost_budget_exceeded"
    assert cli.run_trials(*common) == 0
    assert sent == ["timeout", "cost_budget_exceeded", "model_timeout"]


@pytest.mark.parametrize("mode", ["valid", "invalid", "handoff", "near_budget", "forced"])
def test_behavior_scan_hands_off_to_a_separate_draft_and_preserves_fallback(mode):
    item = patch()
    gateway = context(item)
    first_read = tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]})
    check = {
        "change": citation(item),
        "trigger": "渲染该示例",
        "before": "示例结束后渲染为正文",
        "after": "后续正文留在代码块内",
        "evidence": [citation(item, 3), citation(item, 99)],
    }
    snapshot = final({"checks": [check, {**check, "change": citation(item, 1)}]})
    if mode == "near_budget":
        replies = [
            ModelReply(first_read.message, Usage(prompt_tokens=1455000, total_tokens=1455000)),
        ]
    elif mode == "forced":
        replies = [first_read] * 3 + [snapshot]
    elif mode in {"invalid", "handoff"}:
        prose = ModelReply({"role": "assistant", "content": "可能的候选：正文留在代码块内。"})
        handoff = final(
            {
                "checks": [
                    {**check, "evidence": [citation(item, 3)], "verdict": "regression"},
                    {**check, "verdict": "intended_change"},
                    {**check, "verdict": "insufficient_evidence"},
                ]
            }
        )
        replies = [first_read, prose, handoff if mode == "handoff" else final({"bad": "scan"})]
    else:
        replies = [first_read, snapshot]
    replies.append(final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE}))
    model = ScriptedModel(replies)
    journal = {}
    runner = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        flags(pr_behavior_scan=True),
        journal_read=journal.get,
        journal_write=journal.__setitem__,
    )
    result = runner.run()
    scan = journal["report:behavior-scan"]
    expected = {
        "valid": "completed",
        "forced": "completed",
        "handoff": "completed",
        "invalid": "invalid",
        "near_budget": "skipped_budget",
    }[mode]
    assert scan["status"] == expected
    call = runner.trace["calls"][-1]
    assert not call["tools_enabled"]
    assert call["phase"] == "draft"
    assert journal[ACCEPTED_DRAFT]["request_key"] == call["request_key"]
    assert result["format_repairs"] == 0
    assert result["report"]["findings"][0]["title"] == finding(item)["title"]
    draft_input = json.loads(call["request"][1]["content"])
    assert draft_input["behavior_checks"] == scan["checks"]
    if expected == "completed":
        assert len(scan["checks"]) == 1
        assert scan["checks"][0]["evidence"] == [citation(item, 3)]
        assert draft_input["evidence"][0]["evidence_id"] == item["id"]
    else:
        assert not scan["checks"]
    if mode in {"forced", "handoff", "invalid"}:
        end_scan = runner.trace["calls"][-2]
        assert end_scan["phase"] == "behavior_scan"
        assert not end_scan["tools_enabled"]
        if mode != "forced":
            handoff = json.loads(end_scan["request"][1]["content"])
            assert handoff["unverified_scan_notes"] == prose.message["content"]
            assert "unverified_scan_notes" not in draft_input


@pytest.mark.parametrize("omitted_line", [2, 3])
def test_behavior_handoff_rejects_citations_omitted_from_its_request(monkeypatch, omitted_line):
    item = patch()
    gateway = context(item)

    def crop(packets, _budget):
        return [
            {**packet, "lines": [line for line in packet["lines"] if line["line"] != omitted_line]}
            for packet in packets
        ]

    monkeypatch.setattr("devflow.analysis.agent.focus_evidence", crop)
    model = ScriptedModel(
        [
            tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
            ModelReply({"role": "assistant", "content": "疑似遗漏围栏。"}),
            final(
                {
                    "checks": [
                        {
                            "change": citation(item),
                            "trigger": "渲染受影响示例",
                            "before": "渲染为正文",
                            "after": "留在代码块",
                            "evidence": [citation(item, 3)],
                            "verdict": "regression",
                        }
                    ]
                }
            ),
            final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE}),
        ]
    )
    runner = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        flags(pr_behavior_scan=True, pr_draft_evidence_budget=1),
    )
    result = runner.run()
    assert gateway.has_read(item["id"], omitted_line, omitted_line)
    handoff, draft = runner.trace["calls"][-2:]
    assert handoff["phase"] == "behavior_scan"
    assert draft["phase"] == "draft"
    assert json.loads(draft["request"][1]["content"])["behavior_checks"] == []
    assert result["report"]["findings"][0]["title"] == finding(item)["title"]


def test_behavior_handoff_reuses_saved_reply_near_call_limit():
    item = patch()
    configuration = flags(
        pr_behavior_scan=True,
        budget_policy=None,
        budget={**public_pr_eval_budget(), "max_model_calls": 5, "max_tool_calls": 6},
    )
    replies = [
        tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]}),
        ModelReply({"role": "assistant", "content": "疑似遗漏围栏。"}),
        final(
            {
                "checks": [
                    {
                        "change": citation(item),
                        "trigger": "渲染受影响示例",
                        "before": "渲染为正文",
                        "after": "留在代码块",
                        "verdict": "regression",
                    }
                ]
            }
        ),
    ]
    journal = {}

    def stop_after_reply(key, value):
        journal[key] = value
        if key == "runtime":
            calls = value["trace"]["calls"]
            if calls and calls[-1]["phase"] == "behavior_scan" and "response" in calls[-1]:
                raise InterruptedError("模拟保存交接回复后中断")

    resume = {
        "checkpointer": InMemorySaver(),
        "thread_id": "scan-handoff-replay",
        "journal_read": journal.get,
    }
    with pytest.raises(InterruptedError):
        AnalysisRunner(
            ScriptedModel(replies),
            context(item),
            "pr_review",
            "固定 PR",
            configuration,
            journal_write=stop_after_reply,
            **resume,
        ).run()
    assert journal["runtime"]["counters"]["model_calls"] == 3
    assert "report:behavior-scan" not in journal

    resumed = AnalysisRunner(
        ScriptedModel(
            [final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE})]
        ),
        context(item),
        "pr_review",
        "固定 PR",
        configuration,
        journal_write=journal.__setitem__,
        **resume,
    )
    result = resumed.run()
    assert result["model_calls"] == 4
    scan = journal["report:behavior-scan"]
    assert scan["status"] == "completed"
    assert [check["change"] for check in scan["checks"]] == [citation(item)]
    request = json.loads(resumed.trace["calls"][-1]["request"][1]["content"])
    assert request["behavior_checks"] == scan["checks"]


def test_scoped_file_windows_keep_full_precollected_file_access():
    path = "src/example.py"
    complete = evidence("a\nb\nc\nd\n", path=path, version=HEAD)
    excerpt = evidence("\nb\nc\n", path=path, version=HEAD, start_line=2, end_line=3)
    args = {"repo_id": "registered", "path": path, "commit": HEAD, "start_line": 2}
    gateway = ToolGateway("registered", [excerpt, complete], {}, precollected_code_only=True)
    result = gateway.execute("read_file", json.dumps(args))
    assert result["ok"] and result["data"]["id"] == complete["id"]
    assert result["data"]["end_line"] == 4

    gateway = ToolGateway("registered", [excerpt], {}, precollected_code_only=True)
    result = gateway.execute("read_file", json.dumps(args))
    assert result["ok"] and result["data"]["end_line"] == 3
    assert not gateway.execute("read_file", json.dumps({**args, "start_line": 1}))["ok"]


def test_pr_draft_requires_merge_recommendation_and_hold_blocker():
    from pydantic import ValidationError

    item = patch()
    gateway = context(item)
    gateway.execute(
        "read_evidence", json.dumps({"repo_id": "registered", "evidence_id": item["id"]})
    )
    with pytest.raises(ValidationError):
        build_pr_draft({"findings": [finding(item)]}, gateway)
    with pytest.raises(ValidationError):
        build_pr_draft(
            {
                "findings": [finding(item)],
                "merge_recommendation": {"decision": "hold", "reason": "缺少阻塞下标"},
            },
            gateway,
        )


def test_review_downgrades_hold_to_insufficient_when_blocker_downgraded():
    from devflow.analysis.report_review import BoundedReportReview, review_configuration, targets

    item = patch()
    gateway = context(item)
    gateway.execute(
        "read_evidence", json.dumps({"repo_id": "registered", "evidence_id": item["id"]})
    )
    initial_draft = build_pr_draft(
        {
            "findings": [finding(item, severity="high")],
            "merge_recommendation": {
                "decision": "hold",
                "reason": "确认新增回归",
                "blocking_finding": 0,
            },
        },
        gateway,
    )
    initial_report = finalize_report(initial_draft, gateway, "pr_review")
    assert initial_report.merge_recommendation.decision == "hold"

    review_reply = final(
        {
            "decisions": [
                {
                    "target": target,
                    "action": "downgrade" if target == "finding:0" else "keep",
                    "category": "missing_context" if target == "finding:0" else "none",
                    "reason": "缺少关键调用方确认" if target == "finding:0" else "保留",
                    "evidence": [citation(item)],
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
                "findings": [finding(item, severity="high")],
                "merge_recommendation": {
                    "decision": "hold",
                    "reason": "确认新增回归",
                    "blocking_finding": 0,
                },
            },
            "finding_origins": [0],
        }
    )
    runner = AnalysisRunner(
        ScriptedModel([review_reply, revision_reply]),
        gateway,
        "pr_review",
        "固定 PR",
        flags(report_review=review_configuration()),
        checkpointer=InMemorySaver(),
    )
    runner.report = initial_report
    BoundedReportReview(runner).run()
    assert runner.report.findings[0].nature == "hypothesis"
    assert runner.report.merge_recommendation.decision == "insufficient"


def test_pr_draft_closeout_closes_tools_and_falls_back_on_draft_timeout():
    item = patch()
    gateway = context(item)
    read = tool_call("read_evidence", {"repo_id": "registered", "evidence_id": item["id"]})
    model = ScriptedModel(
        [
            read,
            ModelError("model_timeout", "思考首稿超时"),
            final({"findings": [finding(item)], "merge_recommendation": DEFAULT_ADVICE}),
        ]
    )
    runner = AnalysisRunner(
        model,
        gateway,
        "pr_review",
        "固定 PR",
        flags(pr_draft_evidence_check=False),
        checkpointer=InMemorySaver(),
    )
    # 触发进入 closing -> draft -> timeout -> repair
    runner.budget["max_model_calls"] = 3
    result = runner.run()
    assert result["report"]["merge_recommendation"]["decision"] == "merge"
    assert model.calls[1]["tools"] == []
    assert "调查阶段已结束，当前已关闭工具调用" in model.calls[1]["messages"][0]["content"]
    assert not model.calls[2].get("thinking")
