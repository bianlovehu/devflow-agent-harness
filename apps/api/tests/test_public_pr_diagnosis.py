import json
from itertools import permutations

import pytest
from devflow.analysis.behavior_evidence import focus_evidence
from devflow.analysis.context_budget import estimate_tokens
from devflow.analysis.pr_report import restore_draft_refs
from devflow.evaluation.evaluation import digest
from devflow.evaluation.public_pr_cli import DIAGNOSTIC_ARMS, schedule

from scripts.public_pr_scores import attribute_case, behavior_gate, initial_coverage


def test_focus_evidence_keeps_original_line_coordinates_within_budget():
    def packet(source, path, version, kind, start, lines):
        return {
            "source": source,
            "path": path,
            "version": version,
            "source_type": kind,
            "lines": [{"line": i, "text": line} for i, line in enumerate(lines, start)],
        }

    diff = packet(
        1,
        "module.py.diff",
        "base..head",
        "diff",
        1,
        [
            "@@ -10,1 +10,1 @@ def handle_input():",
            "-    return read_input(stream)",
            "+    return transform_input(read_input(stream))",
        ],
    )
    base = packet(2, "module.py", "base", "file", 10, ["    return read_input(stream)"])
    head = packet(
        3, "module.py", "head", "file", 10, ["    return transform_input(read_input(stream))"]
    )
    duplicate = {**head, "source": 4}
    large = packet(5, "unrelated.py", "head", "file", 1, ["unused data " * 14] * 100)
    packets = [diff, base, head, duplicate, large]

    selected = focus_evidence(packets, 640)

    assert estimate_tokens(selected) <= 640
    assert selected[:3] == [diff, base, head]
    assert all(p["source"] != 4 for p in selected)
    assert focus_evidence(packets, 640) == selected


def test_long_diffs_cannot_crowd_out_both_versions_of_compact_original_code():
    def packet(source, kind, path, version, lines):
        return {
            "source": source,
            "source_type": kind,
            "path": path,
            "version": version,
            "lines": [{"line": number, "text": value} for number, value in lines],
        }

    diffs = [
        packet(
            number,
            "diff",
            f"module{number}.py.diff",
            "base..head",
            [(line, "+    return changed_value_from_metadata()" * 2) for line in range(1, 97)],
        )
        for number in range(1, 5)
    ]
    original = [
        packet(5, "file", "module1.py", "base", [(25, "token = Text"), (57, "return name")]),
        packet(6, "file", "module1.py", "head", [(25, "token = White"), (57, "return name")]),
    ]
    tokens = 3500
    prior = focus_evidence([*diffs, *original], tokens, preserve_compact=False)
    selected = focus_evidence([*diffs, *original], tokens)

    assert all(packet["source_type"] == "diff" for packet in prior)
    assert selected[-2:] == original
    assert estimate_tokens(selected) <= tokens


@pytest.mark.parametrize(
    "packet_change, expected_source",
    [
        ({}, "same-file"),
        ({"version": "base"}, None),
        ({"path": "another.py"}, None),
        ({"source_type": "diff"}, None),
        ({"lines": [{"line": 20, "text": "other source text"}]}, None),
        ({"lines": []}, None),
    ],
)
def test_draft_reference_to_deduplicated_range_requires_identical_sent_lines(
    packet_change, expected_source
):
    original = {
        "source": 1,
        "source_type": "file",
        "path": "module.py",
        "version": "head",
        "lines": [{"line": 20, "text": "return original()"}],
    }
    visible = [
        {**original, "lines": [{"line": 21, "text": "another line"}]},
        {**original, "source": 2, **packet_change},
    ]
    citation = {"source": 1, "start_line": 20, "end_line": 20}
    finding = {"key_evidence": [citation]}

    restore_draft_refs(
        {"findings": [finding]},
        {1: "shortened", 2: "same-file"},
        visible_packets=visible,
        original_packets=[original],
    )

    assert finding["key_evidence"] == [
        {"evidence_id": expected_source, "start_line": 20, "end_line": 20}
        if expected_source
        else {}
    ]


@pytest.mark.parametrize("numbered", [False, True])
def test_initial_coverage_uses_only_the_accepted_model_request(numbered):
    span = {"path": "caller.go", "version": "head", "start_line": 10, "end_line": 11}
    item = {"id": "evidence", "path": span["path"], "version": span["version"]}
    report = {"findings": []}

    def call(key, lines):
        packet = {
            **({"source": 1} if numbered else {"evidence_id": item["id"]}),
            "lines": [{"line": n} for n in lines],
        }
        return {
            "request_key": key,
            "phase": "draft",
            "request": [{"role": "user", "content": json.dumps({"evidence": [packet]})}],
            "response": {},
            **({"source_ids": {"1": item["id"]}} if numbered else {}),
        }

    run = {
        "initial_report": report,
        "initial_report_sha256": digest(report),
        "initial_report_request_key": "accepted",
        "trace": {"calls": [call("earlier", [10, 11]), call("accepted", [10])]},
        "evidence": [item],
        "journal": {"report:accepted-initial": {"observed": {item["id"]: [[10, 11]]}}},
    }
    phase, coverage = initial_coverage(run, [{"id": "defect", "spans": [span]}])
    assert phase == "draft"
    assert coverage["defect"]["complete_returned"]
    assert not coverage["defect"]["complete_visible"]
    assert coverage["defect"]["draft_visible"] == [[("caller.go", "head", 10)]]

    with pytest.raises(ValueError, match="实际模型请求"):
        initial_coverage({**run, "initial_report_request_key": "missing"}, [])


@pytest.mark.parametrize(
    "returned,visible,diagnosis",
    [(False, False, "retrieval"), (True, False, "draft_context"), (True, True, "reasoning")],
)
def test_review_regression_and_mcp_miss_are_attributed_separately(returned, visible, diagnosis):
    found = {"supported_matches": ["defect"]}
    missed = {"supported_matches": []}
    group = {
        "curated": {
            "initial": found,
            "final": missed,
            "initial_phase": "draft",
            "coverage": {"defect": {"complete_visible": True}},
        },
        "mcp": {
            "initial": missed,
            "final": missed,
            "initial_phase": "analysis",
            "coverage": {"defect": {"complete_returned": returned, "complete_visible": visible}},
        },
    }
    assert attribute_case(group) == [
        {"defect": "defect", "arm": "curated", "reason": "review_regression"},
        {"defect": "defect", "arm": "mcp", "reason": diagnosis},
    ]


def test_six_diagnostic_prs_use_each_arm_order_once():
    cases = [{"id": str(number)} for number in range(6)]
    runs = schedule(cases, "diagnose")
    orders = []
    for index, case in enumerate(cases):
        group = runs[index * 3 : (index + 1) * 3]
        assert all(entry == case and round_number == 0 for entry, _, round_number in group)
        orders.append(tuple(arm for _, arm, _ in group))
    assert set(orders) == set(permutations(DIAGNOSTIC_ARMS))


def test_behavior_gate_requires_two_new_initial_hits_retained_in_final():
    def attempt(initial=(), final=(), scan=None):
        return {
            "initial": {"supported_matches": initial},
            "final": {"supported_matches": final},
            "behavior_scan": scan,
            "supplemental_sha256": "same material",
        }

    batch = {"waiting": [], "stop_reason": None}
    attempts = {
        "baseline": {"valid_report": 2, "planned_runs": 2},
        "candidate": {"valid_report": 2, "planned_runs": 2, "serious_false_positives": 0},
    }
    checks = {"status": "completed"}
    cases = {
        key: {"baseline": attempt(), "candidate": attempt([key], [key], checks)}
        for key in ("one", "two")
    }
    assert behavior_gate(cases, batch, attempts)["passed"]
    attempts["baseline"]["valid_report"] = 1
    assert not behavior_gate(cases, batch, attempts)["passed"]
    attempts["baseline"]["valid_report"] = 2
    cases["two"]["candidate"] = attempt(["two"], scan=checks)
    outcome = behavior_gate(cases, batch, attempts)
    assert outcome["improved_cases"] == {"one": ["one"]}
    assert not outcome["passed"]
