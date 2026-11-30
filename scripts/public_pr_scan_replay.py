"""Replay a frozen tool-stage scan that ended with unusable candidate formatting."""

import argparse
import json
import time
from pathlib import Path
from uuid import uuid4

from devflow.analysis.agent import PR_SCAN_OUTPUT, PR_SCAN_SECONDS, AnalysisRunner
from devflow.analysis.context_budget import compress_context
from devflow.analysis.model_gateway import DeepSeekModel, ModelError, measured_call
from devflow.analysis.pr_report import ACCEPTED_DRAFT, load_object, validated_behavior_checks
from devflow.analysis.tool_gateway import ToolGateway
from devflow.budget.service import get_budget_ledger
from devflow.core.config import CHAT_MODEL, get_settings
from devflow.core.errors import DomainError
from devflow.core.security import redact
from devflow.evaluation.evaluation import digest
from devflow.evaluation.public_pr_material import frozen_record, seal


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    trial = frozen_record(args.trial)
    run = trial["execution"]
    calls = run["trace"]["calls"]
    first_draft = next((i for i, row in enumerate(calls) if row["phase"] == "draft"), 0)
    if not first_draft or ACCEPTED_DRAFT not in run["journal"]:
        raise ValueError("需提供归档中已接纳的 PR 首稿")
    source = calls[first_draft - 1]
    notes = (source.get("response") or {}).get("content") or ""
    if (
        run["journal"]["report:behavior-scan"]["status"] != "invalid"
        or source["phase"] != "analysis"
        or not notes.strip()
    ):
        raise ValueError("需提供归档中无效的带工具阶段候选回复和已接纳出稿")
    initial = json.loads(calls[0]["original_request"][1]["content"])
    original = json.loads(calls[first_draft]["original_request"][1]["content"])
    gateway = ToolGateway(
        original["repo_id"],
        run["evidence"],
        initial["metadata"],
        precollected_code_only=True,
    )
    gateway.observed = run["journal"][ACCEPTED_DRAFT]["observed"]
    existing = frozen_record(args.output) if args.output.exists() else None
    settings = get_settings()
    ledger = get_budget_ledger()
    trial_id = uuid4()
    model = DeepSeekModel(settings, ledger=ledger, run_id=trial_id, purpose="probe")
    runner = AnalysisRunner(model, gateway, "pr_review", original["question"], run["configuration"])
    messages = redact(runner._pr_messages(scan=True, scan_handoff=notes[:2400]))
    if run["configuration"].get("context_mode") != "uncompressed":
        messages, _ = compress_context(messages, [], runner.input_limit())
    packets = json.loads(messages[1]["content"])["evidence"]
    summary = {
        "case_id": trial["case_id"],
        "model": existing["model"] if existing else CHAT_MODEL,
        "source_run_id": run["run_id"],
        "source_request_key": source["request_key"],
        "source_reply_sha256": digest(source["response"]),
        "request_sha256": digest(messages),
        "output_limit": PR_SCAN_OUTPUT,
        "timeout_seconds": PR_SCAN_SECONDS,
    }
    pending = args.output.with_suffix(".pending")
    if pending.exists():
        raise ValueError("请先核对已有派发记录")
    if existing is not None:
        if any(existing.get(k) != v for k, v in summary.items()):
            raise ValueError("同名结果的输入已变化")
        if existing["error"] is not None:
            return 1
        saved_checks = validated_behavior_checks(
            load_object(existing["response"]["content"]),
            gateway,
            handoff=True,
            visible_packets=packets,
        )
        if saved_checks != existing["checks"]:
            raise ValueError("归档候选不符合当前回放的可见行校验")
        return 0
    seal(pending, {"probe_id": str(trial_id), **summary})
    error, response, checks = None, None, []
    started = time.monotonic()
    try:
        reply, _ = measured_call(
            model, messages, [], max_tokens=PR_SCAN_OUTPUT, timeout=PR_SCAN_SECONDS
        )
        response = reply.message
        checks = validated_behavior_checks(
            load_object(response.get("content") or ""),
            gateway,
            handoff=True,
            visible_packets=packets,
        )
    except (DomainError, ModelError, ValueError) as exc:
        error = getattr(exc, "code", "model_format_error")
    seal(
        args.output,
        {
            "probe_id": str(trial_id),
            **summary,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "error": error,
            "checks": checks,
            "response": response,
            "billing": ledger.snapshot(run_id=trial_id),
        },
    )
    pending.unlink()
    return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
