# 文件用途：接收只包含行坐标的 PR 草稿，逐项核验后生成兼容的 V2 报告。
import json
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from devflow.analysis.behavior_evidence import focus_evidence
from devflow.analysis.report_v2 import (
    DirectEvidence,
    FindingV2,
    MergeRecommendation,
    ReportDraftV2,
    current_evidence,
)
from devflow.analysis.reports import Citation, ReportContract
from devflow.analysis.tool_gateway import original_lines
from devflow.core.security import redact

PR_PIPELINE = "verified-pr-v1"
ACCEPTED_DRAFT = "report:accepted-initial"
PR_INSTRUCTIONS = (
    "只报告本次 PR 新引入的问题。finding 的 explanation 和 local_impact 仅写关键证据"
    "支持的局部结论。系统影响单独写在 system_impact 并提供当前 head 的调用链；"
    "缺证据时写 unconfirmed 或 unconfirmed_conditions，明确要补的文件、行号或触发条件。"
    "key_evidence 是缺一就不能成立的引用，supporting_evidence 是可去掉的辅助引用。"
    "每个引用只写 evidence_id、start_line、end_line，勿抄录原文。"
    "先读 diff 或变更文件正文，证据足以评价当前改动时立即出稿。"
    "正常改动可以没有发现。不重复读已覆盖的片段。只输出一个 JSON 对象。"
)


PR_SCAN_INSTRUCTIONS = (
    "先读 diff 和关联原文，按改动查找可达的行为回归候选。"
    "从实际变动的分支条件、默认值或实参出发，找出跨分支的合法输入、状态或版本。"
    "对同一个触发条件分别推导 base 和 head 的可观察结果，检查更早的分支和兜底。"
    "每项用 change 指向实际新增或删除行，用 evidence 引用已读的行为或调用方原文，"
    "关键环节缺失写在 missing。相同结果、既有问题和预期行为变化不列为候选。"
    "有必要可用任务允许的工具读取；材料足够时只输出候选扫描 JSON，允许 checks 为空。"
)
PR_SCAN_BOUNDARY_INSTRUCTIONS = (
    "改动新增集合大小分支或元素访问时，检查空、单个和多个元素之间的边界。"
    "从两版共有的公开入口核对输入如何生成该集合，避免仅假定内部状态。"
    "用触发条件写明具体入口和输入，引用集合的生成与消费，分别核对外层调用方的实际结果。"
)
PR_CHECK_INSTRUCTIONS = (
    "behavior_checks 是待核对的候选。逐项对照同一个合法触发条件下 base 和 head 的实际路径。"
    "检查更早分支、兜底和调用方反证，核实变化造成的可观察影响。"
    "确认回归时在 explanation 写清修改前后结果，引用本任务实际读到的变更行及关键原文。"
    "可补充证据充分的其他发现，证据不足写具体缺口，已有行为或被反证的候选省略。"
)


PR_INTENT_SCOPE_INSTRUCTIONS = (
    "判定 intent 时，分别核对 PR 宣布要改变的用法和本次实际核对的用法。"
    "只有文档、契约或测试明确要求该用法出现新的具体结果，才能用它证明 intended_change。"
    "删掉成功断言、忽略额外输出或在注释记录失败，只证明结果发生了变化。"
    "若同一既有用法从成功变为失败，旧断言保护过成功行为且变更说明未涵盖这个用法，"
    "按 regression 判定，并引用证明范围差异和实际失败的原文。"
)


class UsageCitation(ReportContract):
    source: int = Field(ge=1)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)


class PrBehaviorCheck(ReportContract):
    change: Citation
    trigger: str = Field(min_length=1, max_length=500)
    before: str = Field(min_length=1, max_length=500)
    after: str = Field(min_length=1, max_length=500)
    evidence: list[Citation] = Field(default_factory=list, max_length=6)
    missing: str | None = Field(default=None, max_length=400)


class PrBehaviorScan(ReportContract):
    checks: list[PrBehaviorCheck] = Field(max_length=4)


class PrHandoffCheck(PrBehaviorCheck):
    verdict: Literal["regression", "intended_change", "unchanged", "insufficient_evidence"]


class PrEvidenceGap(ReportContract):
    trigger: str = Field(min_length=1, max_length=400)
    base_result: str = Field(min_length=1, max_length=400)
    head_result: str = Field(min_length=1, max_length=400)
    missing_evidence: str = Field(min_length=1, max_length=400)


class PrBehaviorHandoff(PrBehaviorScan):
    checks: list[PrHandoffCheck] = Field(max_length=4)


class PrFinding(ReportContract):
    title: str = Field(min_length=1, max_length=200)
    severity: Literal["critical", "high", "medium", "low", "info"]
    nature: Literal["fact", "hypothesis", "suggestion"]
    explanation: str = Field(min_length=1, max_length=4000)
    root_cause: str = Field(min_length=1, max_length=300)
    prerequisites: list[str] = Field(min_length=1, max_length=30)
    local_impact: str = Field(min_length=1, max_length=2000)
    system_impact: str | None = Field(default=None, max_length=2000)
    severity_reason: str = Field(min_length=1, max_length=2000)
    suggestion: str = Field(min_length=1, max_length=2000)
    key_evidence: list[Citation] = Field(min_length=1, max_length=10)
    supporting_evidence: list[Citation] = Field(default_factory=list, max_length=10)
    call_chain: list[Citation] = Field(default_factory=list, max_length=10)
    unconfirmed_conditions: list[str] = Field(default_factory=list, max_length=30)


class PrMergeAdvice(ReportContract):
    decision: Literal["hold", "merge", "insufficient"]
    reason: str = Field(min_length=1, max_length=1000)
    blocking_finding: int | None = Field(default=None, ge=0, lt=20)

    @model_validator(mode="after")
    def validate_blocker(self):
        if self.decision == "hold" and self.blocking_finding is None:
            raise ValueError(
                "建议暂缓（hold）必须指定 blocking_finding（从 0 开始的 findings 下标）"
            )
        if self.decision != "hold":
            self.blocking_finding = None
        return self


class PrDraft(ReportContract):
    findings: list[PrFinding] = Field(max_length=20)
    unconfirmed: list[str] = Field(default_factory=list, max_length=20)
    merge_recommendation: PrMergeAdvice


class PrRevision(ReportContract):
    report: PrDraft
    finding_origins: list[int] = Field(max_length=20)


class PrRecoveredFinding(ReportContract):
    check_index: int = Field(ge=0)
    finding: PrFinding


class PrRecoveryRevision(PrRevision):
    recovered: list[PrRecoveredFinding] = Field(default_factory=list, max_length=2)


def summarize_pr(findings, gaps):
    confirmed = [f.title[:130] for f in findings if f.nature == "fact" and f.severity != "info"]
    if confirmed:
        summary = f"已读范围内确认 {len(confirmed)} 项新增问题。" + "、".join(confirmed)
    else:
        summary = "在已读范围内未确认新增缺陷。"
    if gaps or any(f.unconfirmed_conditions or f.nature == "hypothesis" for f in findings):
        summary += "仍有待确认事项，见发现项的条件说明和未确认事项。"
    return summary


def pr_schema():
    return PrDraft.model_json_schema()


PR_MERGE_INSTRUCTIONS = (
    "终稿必须用 merge_recommendation 给出明确、限定在已审范围内的合入建议（不可省略）。"
    "hold 用于有当前代码支持且足以暂缓的回归，"
    "blocking_finding 必填对应已确认 finding 从 0 开始的下标。"
    "merge 用于已检查关键路径、行为符合设计且无阻塞风险，reason 说明支撑判断的具体行为。"
    "insufficient 用于决定合入所需的关键调用方或上下文仍未读到，reason 写明缺哪段证据及补查方法。"
    "一般性的补测建议和未覆盖的边缘场景无需阻塞合入。"
)


def numbered_draft_messages(messages, payload, *, evidence_budget=None, preserve_compact=True):
    packets, source_ids = [], {}
    for source, packet in enumerate(payload["evidence"], 1):
        source_ids[source] = packet["evidence_id"]
        packets.append(
            {
                "source": source,
                **{key: packet[key] for key in ("source_type", "path", "version", "lines")},
            }
        )
    if evidence_budget is not None:
        packets = focus_evidence(packets, evidence_budget, preserve_compact=preserve_compact)
        source_ids = {packet["source"]: source_ids[packet["source"]] for packet in packets}
    numbers = {identifier: source for source, identifier in source_ids.items()}
    visible = (
        {packet["source"]: {line["line"] for line in packet["lines"]} for packet in packets}
        if evidence_budget is not None
        else None
    )

    def usable(ref):
        source = numbers.get(ref["evidence_id"])
        return source is not None and (
            visible is None
            or all(
                line in visible[source] for line in range(ref["start_line"], ref["end_line"] + 1)
            )
        )

    instructions, marker, raw_schema = messages[0]["content"].rpartition("\nJSON schema:\n")
    if not marker:
        raise ValueError("原首稿请求缺少 JSON 格式定义")
    schema = json.loads(raw_schema)
    schema["$defs"]["Citation"] = UsageCitation.model_json_schema()
    request = {**payload, "evidence": packets}
    if "behavior_checks" in request:
        request["behavior_checks"] = [
            {
                **check,
                "change": number_draft_ref(check["change"], numbers),
                "evidence": [
                    number_draft_ref(ref, numbers) for ref in check["evidence"] if usable(ref)
                ],
            }
            for check in request["behavior_checks"]
            if usable(check["change"])
        ]
    return [
        {
            **messages[0],
            "content": instructions.replace("evidence_id、", "整数 source、")
            + marker
            + json.dumps(schema, ensure_ascii=False),
        },
        {**messages[1], "content": json.dumps(request, ensure_ascii=False)},
        *messages[2:],
    ], source_ids


def number_draft_ref(ref, numbers):
    return {
        "source": numbers[ref["evidence_id"]],
        "start_line": ref["start_line"],
        "end_line": ref["end_line"],
    }


def restore_draft_refs(value, source_ids, *, visible_packets=None, original_packets=()):
    visible = (
        {
            packet["source"]: {line["line"]: line["text"] for line in packet["lines"]}
            for packet in visible_packets
        }
        if visible_packets is not None
        else None
    )

    def resolve_source(source, start, end):
        if (
            source not in visible
            or type(start) is not int
            or type(end) is not int
            or not 1 <= start <= end
        ):
            return None
        numbers = range(start, end + 1)
        width = end - start + 1
        lines = visible[source]
        if width <= len(lines) and all(number in lines for number in numbers):
            return source
        if not 1 <= source <= len(original_packets):
            return None
        # Window selection may retain a duplicate under another packet of the same file.
        # Recover only an identical complete range that was actually sent under that number.
        original = original_packets[source - 1]
        originals = {line["line"]: line["text"] for line in original["lines"]}
        if width > len(originals) or not all(number in originals for number in numbers):
            return None
        for packet in visible_packets:
            if any(packet[key] != original[key] for key in ("source_type", "path", "version")):
                continue
            sent = visible[packet["source"]]
            if all(number in sent and sent[number] == originals[number] for number in numbers):
                return packet["source"]
        return None

    findings = value.get("findings")
    if not isinstance(findings, list):
        return value
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        for field in ("key_evidence", "supporting_evidence", "call_chain"):
            refs = finding.get(field)
            if not isinstance(refs, list):
                continue
            for index, ref in enumerate(refs):
                if not isinstance(ref, dict) or type(ref.get("source")) is not int:
                    refs[index] = {}
                    continue
                source = ref["source"]
                start, end = ref.get("start_line"), ref.get("end_line")
                if visible is not None:
                    source = resolve_source(source, start, end)
                    if source is None:
                        refs[index] = {}
                        continue
                refs[index] = {
                    "evidence_id": source_ids.get(source),
                    "start_line": start,
                    "end_line": end,
                }
    return value


def load_object(content):
    # 只剥离包裹整个对象的 Markdown 围栏，其余正文必须通过严格 JSON 和字段校验。
    text = content.strip()
    lines = text.splitlines()
    if (
        len(lines) >= 3
        and lines[0].strip().lower() in {"\x60\x60\x60json", "\x60\x60\x60"}
        and (lines[-1].strip() == "\x60\x60\x60")
    ):
        text = "\n".join(lines[1:-1])
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("PR 草稿必须是 JSON 对象")
    return value


def read_citation(raw, gateway):
    try:
        ref = Citation.model_validate(raw)
    except ValidationError:
        return None, "引用编号或行号格式无效"
    key = str(ref.evidence_id)
    item = gateway.evidence.get(key)
    if item is None:
        matched = [
            eid for eid, entry in gateway.evidence.items() if entry.get("artifact_id") == key
        ]
        if matched:
            return (
                None,
                f"引用误填了 artifact_id {key}，请改用该证据的 evidence_id（{'、'.join(matched)}）",
            )
        return None, f"当前任务缺少证据 {key}"
    start, end = ref.start_line, ref.end_line
    lines = original_lines(item["content"])
    if not item["start_line"] <= start <= end <= min(
        item["end_line"], len(lines)
    ) or not gateway.has_read(key, start, end):
        return None, f"未读取 {item['path']}@{item['version']} 的第 {start}–{end} 行"
    quote = redact("\n".join(lines[start - 1 : end]))[:2000]
    if not quote.strip():
        return None, f"{item['path']} 第 {start}–{end} 行没有可引用的正文"
    return DirectEvidence(citation=ref, quote=quote, observation="服务端按已读行提取原文"), None


def _read_list(raw, gateway, *, maximum=10):
    if not isinstance(raw, list) or len(raw) > maximum:
        return [], ["引用列表格式或数量无效"]
    evidence, errors = [], []
    for entry in raw:
        direct, error = read_citation(entry, gateway)
        if error:
            errors.append(error)
        elif all(direct.citation != item.citation for item in evidence):
            evidence.append(direct)
    return evidence, errors


def _head_source(item, gateway, *, file_only=False):
    kinds = {"file"} if file_only else {"file", "diff"}
    return item["source_type"] in kinds and current_evidence(item, gateway, "pr_review")


def is_changed_line(citation, gateway):
    ref, error = read_citation(citation, gateway)
    if error:
        return False
    item = gateway.evidence[str(ref.citation.evidence_id)]
    if item["source_type"] != "diff" or not _head_source(item, gateway):
        return False
    hunk = False
    for number, line in enumerate(original_lines(item["content"]), 1):
        if number > ref.citation.end_line:
            break
        if line.startswith("@@ "):
            hunk = True
        elif line.startswith("diff --git "):
            hunk = False
        elif hunk and number >= ref.citation.start_line and line.startswith(("+", "-")):
            return True
    return False


def validated_behavior_checks(value, gateway, *, handoff=False, visible_packets=()):
    schema = PrBehaviorHandoff if handoff else PrBehaviorScan
    scan = schema.model_validate(value)
    visible = {
        (packet["evidence_id"], line["line"])
        for packet in visible_packets
        for line in packet["lines"]
    }
    checks = []
    for check in scan.checks:
        if isinstance(check, PrHandoffCheck) and check.verdict != "regression":
            continue
        if not is_changed_line(check.change, gateway):
            continue
        evidence = [ref for ref in check.evidence if read_citation(ref, gateway)[0] is not None]
        if handoff and (
            len(evidence) != len(check.evidence)
            or any(
                (str(ref.evidence_id), line) not in visible
                for ref in (check.change, *evidence)
                for line in range(ref.start_line, ref.end_line + 1)
            )
        ):
            continue
        checks.append(
            check.model_copy(update={"evidence": evidence}).model_dump(
                mode="json", exclude={"verdict"}
            )
        )
    return checks


def recover_pr_finding(candidate, change, gateway):
    finding = candidate.finding
    if (
        finding.nature != "fact"
        or not any(
            ref.evidence_id == change.evidence_id
            and ref.start_line <= change.start_line <= change.end_line <= ref.end_line
            for ref in finding.key_evidence
        )
        or not any(
            (item := gateway.evidence.get(str(ref.evidence_id)))
            and _head_source(item, gateway, file_only=True)
            and read_citation(ref, gateway)[0] is not None
            for ref in [*finding.key_evidence, *finding.call_chain]
        )
    ):
        return None
    result, _ = _finding(finding.model_dump(mode="json"), gateway)
    return result


def _finding(raw, gateway):
    if not isinstance(raw, dict):
        return None, "候选发现缺少结构化内容。"
    title = raw.get("title")
    label = title[:200] if isinstance(title, str) and title.strip() else "候选发现"
    key, errors = _read_list(raw.get("key_evidence"), gateway)
    if errors or not key:
        missing = "，".join(errors[:3]) or "未提供已读的关键代码或 diff"
        return None, f"待确认「{label}」。{missing}。"
    if not any(_head_source(gateway.evidence[str(d.citation.evidence_id)], gateway) for d in key):
        return None, f"待确认「{label}」。缺少当前改动版本的关键代码或 diff。"
    auxiliary, _ = _read_list(raw.get("supporting_evidence", []), gateway)
    chain, chain_errors = _read_list(raw.get("call_chain", []), gateway)
    invalid_chain = [
        gateway.evidence[str(d.citation.evidence_id)]["path"]
        for d in chain
        if not _head_source(gateway.evidence[str(d.citation.evidence_id)], gateway, file_only=True)
    ]
    valid_chain = bool(chain and not chain_errors and not invalid_chain)
    try:
        parsed = PrFinding.model_validate(
            {
                **raw,
                "key_evidence": [d.citation for d in key],
                "supporting_evidence": [d.citation for d in auxiliary],
                "call_chain": [d.citation for d in chain] if valid_chain else [],
            }
        )
    except ValidationError as error:
        fields = "、".join(dict.fromkeys(str(e["loc"][0]) for e in error.errors() if e["loc"]))
        return None, f"待确认「{label}」。缺少有效的发现字段 {fields}。"
    gaps = list(parsed.unconfirmed_conditions)
    severity, severity_reason = parsed.severity, parsed.severity_reason
    consequences = [parsed.local_impact]
    if parsed.system_impact:
        if valid_chain:
            consequences.append(parsed.system_impact)
        else:
            missing = "，".join([*chain_errors, *invalid_chain][:3]) or "缺少当前版本的调用方原文"
            gaps.insert(0, f"待确认系统影响。{missing}。")
            if severity not in {"info", "low"}:
                severity = "low"
            severity_reason = "当前等级只覆盖已读证据支持的局部影响。"
    if parsed.nature == "hypothesis" and not gaps:
        gaps.append("该触发条件或影响仍需对照实际调用方核验。")
    if parsed.nature == "suggestion":
        severity = "info"
    direct = [*key, *(d for d in auxiliary if d.citation not in parsed.key_evidence)]
    return FindingV2(
        title=parsed.title,
        nature=parsed.nature,
        basis="current",
        claim_type="code_behavior",
        severity=severity,
        explanation=parsed.explanation,
        evidence=[d.citation for d in direct],
        suggestion=parsed.suggestion,
        root_cause=parsed.root_cause,
        direct_evidence=direct,
        prerequisites=parsed.prerequisites,
        unconfirmed_conditions=gaps[:30],
        severity_reason=severity_reason,
        consequences=consequences,
        reachability="system" if parsed.system_impact and valid_chain else "local",
        call_chain=[d.citation for d in chain] if valid_chain else [],
    ), None


def _has_changed_text(gateway):
    paths = set(gateway.metadata.get("changed_paths", []))
    for key, item in gateway.evidence.items():
        if not gateway.observed.get(key):
            continue
        if item["source_type"] == "diff" and _head_source(item, gateway):
            return True
        if item["source_type"] == "file" and (
            item["path"] in paths or not paths and key in gateway.initial_evidence
        ):
            return True
    return False


def build_pr_draft(value, gateway, *, strict_items=False):
    if set(value) - PrDraft.model_fields.keys():
        raise ValueError("PR 草稿包含不支持的顶层字段")
    raw = value.get("findings")
    if not isinstance(raw, list) or len(raw) > 20:
        raise ValueError("PR 草稿需要包含 findings 列表，最多 20 项")
    envelope = PrDraft.model_validate({**value, "findings": []})
    if not _has_changed_text(gateway):
        raise ValueError("尚未读取可审阅的固定代码正文")
    findings, gaps = [], []
    advice = envelope.merge_recommendation
    blocking_cause = None
    for index, item in enumerate(raw):
        finding, gap = _finding(item, gateway)
        if gap:
            if strict_items:
                raise ValueError(gap)
            gaps.append(gap)
        else:
            findings.append(finding)
            if (
                advice
                and advice.decision == "hold"
                and advice.blocking_finding == index
                and finding.nature != "suggestion"
                and finding.severity != "info"
            ):
                blocking_cause = finding.root_cause
    gaps = list(dict.fromkeys([*gaps, *envelope.unconfirmed]))[:20]
    recommendation = None
    if advice:
        recommendation = (
            MergeRecommendation(
                decision="insufficient",
                reason="建议暂缓仍需对应一条有当前证据支撑的阻塞发现。",
            )
            if advice.decision == "hold" and not blocking_cause
            else MergeRecommendation(
                decision=advice.decision, reason=advice.reason, blocking_cause=blocking_cause
            )
        )
    return ReportDraftV2(
        task_type="pr_review",
        report_version="2",
        summary=summarize_pr(findings, gaps),
        scope=["仅审阅固定提交中本任务实际读到的证据。"],
        verification_steps=["按引用回查固定版本和触发条件。"],
        suggestions=[],
        findings=findings,
        unconfirmed=gaps,
        boundary_claims=[],
        merge_recommendation=recommendation,
    )
