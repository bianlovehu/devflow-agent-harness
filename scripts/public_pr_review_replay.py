"""Replay an archived PR review with the experimental local evidence prompt."""

import argparse
import json
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from devflow.analysis.model_gateway import DeepSeekModel, ModelError, measured_call
from devflow.analysis.report_review import (
    PR_LOCAL_EVIDENCE_REVIEW,
    BoundedReportReview,
    PrReviewDraft,
    ReviewDraft,
)
from devflow.analysis.report_v2 import parse_report
from devflow.analysis.tool_gateway import ToolGateway
from devflow.budget.service import get_budget_ledger
from devflow.core.config import CHAT_MODEL, get_settings
from devflow.core.errors import DomainError
from devflow.evaluation.evaluation import digest
from devflow.evaluation.public_pr_material import frozen_record, seal


def validate_response(response, execution, request, schema):
    payload = json.loads(request[1]["content"])
    gateway = ToolGateway(
        payload["repo_id"], execution["evidence"], payload["metadata"], precollected_code_only=True
    )
    gateway.observed = {
        packet["evidence_id"]: [(line["line"], line["line"]) for line in packet["lines"]]
        for packet in payload["evidence"]
    }
    runner = SimpleNamespace(
        gateway=gateway, configuration=execution["configuration"], review_state={}
    )
    contract = PrReviewDraft if json.loads(schema).get("title") == "PrReviewDraft" else ReviewDraft
    result = contract.model_validate_json(response.get("content") or "")
    BoundedReportReview(runner).validate_review(result, parse_report(payload["report"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    trial = frozen_record(args.trial)
    execution = trial["execution"]
    call = next((c for c in execution["trace"]["calls"] if c["phase"] == "review"), None)
    if not call or call["tools_enabled"]:
        raise ValueError("需提供归档中的无工具 PR 复核请求")
    system, *rest = call["request"]
    prompt, marker, schema = system["content"].rpartition("\njson schema:\n")
    if not marker or PR_LOCAL_EVIDENCE_REVIEW in prompt:
        raise ValueError("复核请求已使用实验提示或缺少 schema")
    messages = [
        {**system, "content": prompt + "\n" + PR_LOCAL_EVIDENCE_REVIEW + marker + schema},
        *rest,
    ]
    saved = frozen_record(args.output) if args.output.exists() else None
    output_limit = call["max_output_tokens"]
    receipt = {
        "case_id": trial["case_id"],
        "source_request_sha256": digest(call["request"]),
        "request_sha256": digest(messages),
        "model": saved["model"] if saved else CHAT_MODEL,
        "output_limit": output_limit,
    }
    pending = args.output.with_suffix(".pending")
    if pending.exists():
        raise ValueError("请先核对已有派发记录")
    if saved is not None:
        if any(saved.get(key) != value for key, value in receipt.items()):
            raise ValueError("同名回放结果与请求不一致")
        if saved.get("error"):
            return 1
        try:
            validate_response(saved["response"], execution, messages, schema)
        except ValueError:
            print("归档回复未通过复核格式或证据校验")
            return 1
        return 0

    ledger = get_budget_ledger()
    probe_id = uuid4()
    seal(pending, {"id": str(probe_id), **receipt})
    model = DeepSeekModel(get_settings(), ledger=ledger, run_id=probe_id, purpose="probe")
    started = time.monotonic()
    response, error = None, None
    try:
        reply, _ = measured_call(model, messages, [], max_tokens=output_limit)
        response = reply.message
        validate_response(response, execution, messages, schema)
    except (DomainError, ModelError, ValueError) as exc:
        error = getattr(exc, "code", "model_format_error")
    seal(
        args.output,
        {
            "id": str(probe_id),
            **receipt,
            "response": response,
            "error": error,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "billing": ledger.snapshot(run_id=probe_id),
        },
    )
    pending.unlink()
    return int(bool(error))


if __name__ == "__main__":
    raise SystemExit(main())
