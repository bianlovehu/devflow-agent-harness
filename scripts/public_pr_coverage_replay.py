"""Compare candidate search with and without an explicit coverage stop rule."""

import argparse
import json
import time
from pathlib import Path
from typing import Literal
from uuid import uuid4

from devflow.analysis.agent import PR_SCAN_OUTPUT, PR_SCAN_SECONDS, AnalysisRunner
from devflow.analysis.context_budget import compress_context, estimate_tokens
from devflow.analysis.model_gateway import DeepSeekModel, ModelError, measured_call
from devflow.analysis.pr_report import (
    ACCEPTED_DRAFT,
    PR_INTENT_SCOPE_INSTRUCTIONS,
    PrBehaviorScan,
    load_object,
    validated_behavior_checks,
)
from devflow.analysis.reports import ReportContract
from devflow.analysis.tool_gateway import ToolGateway
from devflow.budget.service import get_budget_ledger
from devflow.core.config import CHAT_MODEL, get_settings
from devflow.core.errors import DomainError
from devflow.core.security import redact
from devflow.evaluation.evaluation import digest
from devflow.evaluation.public_pr_material import frozen_record, seal
from pydantic import Field

COVERAGE_LOG = (
    "coverage 记录本轮涉及的公开入口和具体用法，包含已核对结果或未核对原因。"
    "没有形成回归候选的用法也可以记录。简明填写，最多六项。"
)
STOP_RULE = (
    "结束搜索前，先从 diff 列出主要改动所影响的公开入口。"
    "对每个入口核对至少一个两版共有的合法用法，沿调用路径对照改动实际生效的条件。"
    "找到首个候选后仍检查其余入口。对证据不足或预算内未能核对的入口，"
    "在 coverage 记录具体用法与缺口，再结束搜索。"
)
PAIRED_USAGE_RULE = (
    "以 diff 中真正改变的操作或判定为起点。先写出这一改动服务的正常用法，"
    "再找同一公开入口的另一种既有合法用法，只改变会影响该操作的一项输入或状态。"
    "两种用法都必须在 base 和 head 的接口允许范围内，不能借用新增参数。"
    "优先选会进入同一改动但落在新增测试之外的条件。"
    "遇到共享包装器、输入来源变化、对象类型判断、重复操作或调用顺序变化，"
    "核对另一种用法在同一对象上的实际步骤，查清最后由哪个调用者观察到结果。"
    "在 coverage 连续记录每组两种用法、决定差异的条件、两版结果或具体证据缺口。"
    "只将具体输入和前后结果均有依据、且超出变更预期范围的用法写入 checks。"
)
SCAN_RULES = {
    "baseline": "",
    "coverage": STOP_RULE,
    "paired_usages": PAIRED_USAGE_RULE,
    "paired_intent": PAIRED_USAGE_RULE + PR_INTENT_SCOPE_INSTRUCTIONS,
}


class CoverageEntry(ReportContract):
    usage: str = Field(min_length=1, max_length=240)
    status: Literal["checked", "unchecked"]
    detail: str = Field(min_length=1, max_length=320)


class CoverageScan(PrBehaviorScan):
    coverage: list[CoverageEntry] = Field(max_length=6)


def scan_input(run):
    calls = run["trace"]["calls"]
    initial = json.loads(calls[0]["original_request"][1]["content"])
    draft = next(call for call in calls if call["phase"] == "draft")
    request = json.loads(draft["original_request"][1]["content"])
    gateway = ToolGateway(
        request["repo_id"], run["evidence"], initial["metadata"], precollected_code_only=True
    )
    gateway.observed = run["journal"][ACCEPTED_DRAFT]["observed"]
    runner = AnalysisRunner(None, gateway, "pr_review", request["question"], run["configuration"])
    messages = redact(runner._pr_messages(scan=True))
    if run["configuration"].get("context_mode") != "uncompressed":
        messages, _ = compress_context(messages, [], runner.input_limit() - 1024)
    instructions, schema_marker, _ = messages[0]["content"].partition("\nJSON schema:\n")
    if not schema_marker:
        raise ValueError("候选扫描缺少输出 schema")
    schema = schema_marker + json.dumps(CoverageScan.model_json_schema(), ensure_ascii=False)
    return gateway, messages[1:], instructions + COVERAGE_LOG, schema


def run_arm(path, facts, messages, gateway, settings):
    if path.exists():
        saved = frozen_record(path)
        if any(saved[key] != value for key, value in facts.items()):
            raise ValueError(f"已归档的回放输入发生变化：{path}")
        return saved
    pending = path.with_suffix(".pending")
    if pending.exists():
        raise ValueError(f"请先核对已有派发记录：{pending}")
    ledger = get_budget_ledger()
    probe_id = uuid4()
    model = DeepSeekModel(settings, ledger=ledger, run_id=probe_id, purpose="probe")
    seal(pending, {"probe_id": str(probe_id), **facts})
    reply, scan, checks, error = None, None, [], None
    started = time.monotonic()
    try:
        response, _ = measured_call(
            model, messages, [], max_tokens=PR_SCAN_OUTPUT, timeout=PR_SCAN_SECONDS
        )
        reply = response.message
        scan = CoverageScan.model_validate(load_object(reply.get("content") or ""))
        checks = validated_behavior_checks(
            scan.model_dump(mode="json", include={"checks"}), gateway
        )
    except (DomainError, ModelError, ValueError) as exc:
        error = getattr(exc, "code", "model_format_error")
    packets = json.loads(messages[1]["content"])["evidence"]
    visible = {
        (packet["evidence_id"], line["line"]) for packet in packets for line in packet["lines"]
    }
    checks = [
        check
        for check in checks
        if all(
            (ref["evidence_id"], number) in visible
            for ref in [check["change"], *check["evidence"]]
            for number in range(ref["start_line"], ref["end_line"] + 1)
        )
    ]
    result = {
        "probe_id": str(probe_id),
        **facts,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "error": error,
        "checks": checks,
        "coverage": scan.model_dump(mode="json")["coverage"] if scan else [],
        "response": reply,
        "billing": ledger.snapshot(run_id=probe_id),
    }
    seal(path, result)
    pending.unlink()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", nargs="+", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--real", action="store_true")
    parser.add_argument(
        "--paired-usages", action="store_true", help="围绕改动核对成对的既有合法用法"
    )
    parser.add_argument(
        "--check-intent", action="store_true", help="单独核对改动意图是否覆盖该用法"
    )
    args = parser.parse_args()
    if args.check_intent and not args.paired_usages:
        parser.error("--check-intent 需要 --paired-usages")
    settings = get_settings()
    if settings.model_provider == "fake":
        parser.error("覆盖对照需要配置真实模型")
    failed = False
    if args.check_intent:
        arms = ("paired_usages", "paired_intent")
    elif args.paired_usages:
        arms = ("baseline", "paired_usages")
    else:
        arms = ("baseline", "coverage")
    for index, trial_path in enumerate(args.trials):
        trial = frozen_record(trial_path)
        run = trial["execution"]
        gateway, user, instructions, schema = scan_input(run)
        for arm in arms if index % 2 == 0 else reversed(arms):
            content = instructions + SCAN_RULES[arm] + schema
            messages = [{"role": "system", "content": content}, *user]
            facts = {
                "case_id": trial["case_id"],
                "arm": arm,
                "model": CHAT_MODEL,
                "provider": settings.model_provider,
                "source_run_id": run["run_id"],
                "user_request_sha256": digest(user),
                "request_sha256": digest(messages),
                "estimated_input_tokens": estimate_tokens(messages),
                "output_limit": PR_SCAN_OUTPUT,
                "timeout_seconds": min(PR_SCAN_SECONDS, settings.model_timeout_seconds),
            }
            if args.real:
                path = args.output / f"{trial['case_id']}.{arm}.json"
                result = run_arm(path, facts, messages, gateway, settings)
                print(trial["case_id"], arm, result["error"], len(result["checks"]), flush=True)
                failed |= result["error"] is not None
            else:
                print(json.dumps(facts, ensure_ascii=False))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
