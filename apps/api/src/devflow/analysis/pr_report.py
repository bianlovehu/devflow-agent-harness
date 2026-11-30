# 文件用途：接收只包含行坐标的 PR 草稿，逐项核验后生成兼容的 V2 报告。
import json
from typing import Literal

from pydantic import Field, ValidationError

from devflow.analysis.report_v2 import (
    DirectEvidence,
    FindingV2,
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


class PrDraft(ReportContract):
    findings: list[PrFinding] = Field(max_length=20)
    unconfirmed: list[str] = Field(default_factory=list, max_length=20)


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
    if set(value) - {"findings", "unconfirmed"}:
        raise ValueError("PR 草稿包含不支持的顶层字段")
    raw = value.get("findings")
    if not isinstance(raw, list) or len(raw) > 20:
        raise ValueError("PR 草稿需要包含 findings 列表，最多 20 项")
    envelope = PrDraft.model_validate({**value, "findings": []})
    if not _has_changed_text(gateway):
        raise ValueError("尚未读取可审阅的固定代码正文")
    findings, gaps = [], []
    for item in raw:
        finding, gap = _finding(item, gateway)
        if gap:
            if strict_items:
                raise ValueError(gap)
            gaps.append(gap)
        else:
            findings.append(finding)
    gaps = list(dict.fromkeys([*gaps, *envelope.unconfirmed]))[:20]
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
    )
