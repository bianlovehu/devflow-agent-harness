# 文件用途：CI 专用坐标出稿与逐项核验流程（verified-ci-v1），回填原文并降级非法条目。
from typing import Literal

from pydantic import Field, ValidationError

from devflow.analysis.pr_report import load_object, read_citation
from devflow.analysis.report_v2 import (
    DirectEvidence,
    FindingV2,
    ReportDraftV2,
    ci_location_source,
    ci_run_metadata,
    current_evidence,
    evidence_excerpt,
)
from devflow.analysis.reports import Citation, ReportContract

CI_PIPELINE = "verified-ci-v1"

CI_PIPELINE_INSTRUCTIONS = (
    "CI 报告须严格区分“失败位置”与“失败原因”，只输出一个符合 JSON schema 的对象"
    "（不要前言或额外解释）：\n"
    "1. failure_stage 写失败的 job、步骤及状态（无法定位写“未知”）；"
    "若 GitHub 标记失败的步骤与底层报错不同，分别说明。\n"
    "2. location_evidence 引用证明失败位置的已读 GitHub Actions 元数据（ci_run-*.json）"
    "或本次运行日志坐标（仅 evidence_id/start_line/end_line）。\n"
    "3. findings 只写有已读日志、工作流配置或源码支撑的原因分析；"
    "纯 skipped 状态、采集超时警告不要单列为根因，放入 failure_stage、scope 或 unconfirmed。\n"
    "4. 每条 finding 的 direct_evidence 只需写 citation（evidence_id、start_line、end_line）"
    "与 observation，勿抄录原文 quote，服务端按已读行自动回填原文并同步引用列表。\n"
    "5. 缺少当前日志或源码证实原因时，将 nature 设为 hypothesis 并写清 unconfirmed_conditions；"
    "若当前材料只能证明失败位置而无法确认原因，允许 findings 为空，"
    "并在 unconfirmed 说明要补读什么及如何区分。\n"
    "6. suggestion 写明改动位置与具体操作（保留原检查，不删测试/不跳过门禁）；"
    "verification_steps 写明复跑命令/原 job 及预期成功信号。"
)


class CiDirectRef(ReportContract):
    citation: Citation
    observation: str = Field(min_length=1, max_length=2000)


class CiFindingDraft(ReportContract):
    title: str = Field(min_length=1, max_length=200)
    severity: Literal["critical", "high", "medium", "low", "info"]
    nature: Literal["fact", "hypothesis", "suggestion"]
    explanation: str = Field(min_length=1, max_length=4000)
    root_cause: str = Field(min_length=1, max_length=300)
    direct_evidence: list[CiDirectRef] = Field(min_length=1, max_length=20)
    prerequisites: list[str] = Field(default_factory=list, max_length=30)
    unconfirmed_conditions: list[str] = Field(default_factory=list, max_length=30)
    severity_reason: str = Field(min_length=1, max_length=2000)
    consequences: list[str] = Field(min_length=1, max_length=20)
    suggestion: str = Field(min_length=1, max_length=2000)


class CiDraft(ReportContract):
    task_type: Literal["ci_debug"] = "ci_debug"
    summary: str = Field(min_length=1, max_length=4000)
    failure_stage: str = Field(min_length=1, max_length=300)
    location_evidence: list[Citation] = Field(default_factory=list, max_length=12)
    findings: list[CiFindingDraft] = Field(default_factory=list, max_length=20)
    verification_steps: list[str] = Field(min_length=1, max_length=12)
    suggestions: list[str] = Field(default_factory=list, max_length=12)
    unconfirmed: list[str] = Field(default_factory=list, max_length=20)
    scope: list[str] = Field(min_length=1, max_length=30)


class CiRevision(ReportContract):
    report: CiDraft
    finding_origins: list[int] = Field(max_length=20)


def ci_schema():
    return CiDraft.model_json_schema()


def _unique(items):
    result = []
    for item in items:
        if item not in result:
            result.append(item)
    return result


def _read_direct_refs(raw_refs, gateway):
    if not isinstance(raw_refs, list) or not raw_refs:
        return [], ["缺少直接证据引用"]
    direct = []
    errors = []
    seen = set()
    for entry in raw_refs[:20]:
        if not isinstance(entry, dict):
            errors.append("直接证据格式无效")
            continue
        raw_citation = entry.get("citation") if "citation" in entry else entry
        ref, err = read_citation(raw_citation, gateway)
        if err:
            errors.append(err)
            continue
        obs = entry.get("observation")
        observation = (
            obs.strip()[:2000] if isinstance(obs, str) and obs.strip() else "服务端按已读行提取原文"
        )
        key = (ref.citation.evidence_id, ref.citation.start_line, ref.citation.end_line)
        if key in seen:
            continue
        seen.add(key)
        item = gateway.evidence[str(ref.citation.evidence_id)]
        quote = evidence_excerpt(item, ref.citation)[:2000]
        if not quote.strip():
            span = f"{ref.citation.start_line}–{ref.citation.end_line}"
            errors.append(f"{item['path']} 第 {span} 行没有可展示正文")
            continue
        direct.append(DirectEvidence(citation=ref.citation, quote=quote, observation=observation))
    return direct, errors


def _read_location_citations(raw_list, gateway):
    if not isinstance(raw_list, list):
        return [], []
    valid, errors = [], []
    for entry in raw_list[:12]:
        ref, err = read_citation(entry, gateway)
        if err:
            errors.append(err)
            continue
        item = gateway.evidence[str(ref.citation.evidence_id)]
        if not ci_location_source(item, gateway):
            errors.append(f"{item['path']} 不能作为当前运行的失败位置证据")
            continue
        if ref.citation not in valid:
            valid.append(ref.citation)
    return valid, errors


def _clean_text_list(value, *, limit=20, default=None):
    if not isinstance(value, list):
        return list(default or ())
    cleaned = [str(item).strip() for item in value if isinstance(item, str) and item.strip()]
    return _unique(cleaned)[:limit]


def _normalize_finding(raw, gateway):
    if not isinstance(raw, dict):
        return None, "候选发现缺少结构化内容。"
    raw_title = raw.get("title")
    label = (
        raw_title.strip()[:200] if isinstance(raw_title, str) and raw_title.strip() else "候选发现"
    )
    suggestion = raw.get("suggestion")
    if not isinstance(suggestion, str) or not suggestion.strip():
        return None, f"待确认「{label}」。缺少可执行的修复或核对建议（suggestion）。"
    explanation = raw.get("explanation")
    if not isinstance(explanation, str) or not explanation.strip():
        return None, f"待确认「{label}」。缺少发现说明（explanation）。"

    direct, direct_errors = _read_direct_refs(raw.get("direct_evidence"), gateway)
    if not direct and isinstance(raw.get("evidence"), list):
        direct, direct_errors = _read_direct_refs(raw.get("evidence"), gateway)
    if not direct:
        detail = "，".join(direct_errors[:2]) or "未提供已读证据"
        return None, f"待确认「{label}」。{detail}。"

    # 补充辅助 evidence 中已读的引用，但不因无效辅助引用拒绝整条。
    extra_citations = []
    if isinstance(raw.get("evidence"), list):
        for entry in raw["evidence"][:20]:
            ref, err = read_citation(entry, gateway)
            if not err and ref.citation not in extra_citations:
                extra_citations.append(ref.citation)

    sources = [gateway.evidence[str(d.citation.evidence_id)] for d in direct]
    input_version = gateway.metadata.get("input_version", {})
    has_current_log = any(
        s["source_type"] == "log" and current_evidence(s, gateway, "ci_debug") for s in sources
    )
    has_current_code = any(
        s["source_type"] in {"file", "diff"} and current_evidence(s, gateway, "ci_debug")
        for s in sources
    )
    only_ci_metadata = all(ci_run_metadata(s, input_version) is not None for s in sources)
    has_reference_only = not has_current_log and not has_current_code and not only_ci_metadata

    # 纯运行元数据（如 skipped job / 采集超时警告 / 无日志状态）只能证明位置或范围，不作为根因发现。
    if only_ci_metadata:
        return (
            None,
            f"状态与范围说明（仅元数据，非已证实根因）：{label}。{explanation.strip()[:260]}",
        )

    raw_nature = raw.get("nature")
    nature = raw_nature if raw_nature in {"fact", "hypothesis", "suggestion"} else "hypothesis"
    severity = (
        raw.get("severity")
        if raw.get("severity") in {"critical", "high", "medium", "low", "info"}
        else "medium"
    )
    unconfirmed_conditions = _clean_text_list(raw.get("unconfirmed_conditions"), limit=30)
    prerequisites = _clean_text_list(raw.get("prerequisites"), limit=30)
    consequences = _clean_text_list(raw.get("consequences"), limit=100) or [
        explanation.strip()[:300]
    ]
    root_cause = (
        raw.get("root_cause").strip()[:300]
        if isinstance(raw.get("root_cause"), str) and raw.get("root_cause").strip()
        else label[:300]
    )
    severity_reason = (
        raw.get("severity_reason").strip()[:2000]
        if isinstance(raw.get("severity_reason"), str) and raw.get("severity_reason").strip()
        else "依据当前 CI 运行日志与失败步骤影响定级。"
    )

    # 若部分 direct_evidence 无效被剔除，记录为待确认条件而不是整稿报错。
    if direct_errors:
        unconfirmed_conditions = _unique(
            [*unconfirmed_conditions, "部分引用未通过已读范围校验：" + "；".join(direct_errors[:2])]
        )[:30]

    # 由服务端按实际已读证据类型推导 basis / claim_type，消除模型枚举误配导致的整稿拒收。
    if has_current_log:
        basis = "current"
        claim_type = "run_result"
    elif has_current_code:
        basis = "current"
        claim_type = "code_behavior"
    else:
        basis = "reference"
        claim_type = "follow_up"
        if nature == "fact":
            nature = "hypothesis"
            unconfirmed_conditions = _unique(
                [
                    *unconfirmed_conditions,
                    "仅有历史或对照资料，尚缺本次运行日志或当前代码直接证实。",
                ]
            )[:30]

    if raw.get("claim_type") == "follow_up" and nature == "fact":
        nature = "suggestion"
        claim_type = "follow_up"
    if nature == "suggestion":
        severity = "info"
        claim_type = "follow_up"
    if nature == "hypothesis" and not unconfirmed_conditions:
        unconfirmed_conditions = ["该原因或触发前提尚需补充对应日志或源码进一步核实。"]

    # CI 中仅当 call_chain 全部为当前代码文件时才允许保留 system 可达性；日志行不作为代码调用链。
    valid_chain = []
    if isinstance(raw.get("call_chain"), list):
        for entry in raw["call_chain"][:20]:
            ref, err = read_citation(entry, gateway)
            if err:
                continue
            item = gateway.evidence[str(ref.citation.evidence_id)]
            if item["source_type"] == "file" and current_evidence(item, gateway, "ci_debug"):
                if ref.citation not in valid_chain:
                    valid_chain.append(ref.citation)
    reachability = "system" if valid_chain and raw.get("reachability") == "system" else (
        "unknown" if nature == "hypothesis" or has_reference_only else "local"
    )

    evidence = _unique([*[d.citation for d in direct], *extra_citations])
    try:
        finding = FindingV2(
            title=label,
            severity=severity,
            nature=nature,
            basis=basis,
            claim_type=claim_type,
            explanation=explanation.strip()[:4000],
            root_cause=root_cause,
            direct_evidence=direct,
            prerequisites=prerequisites,
            unconfirmed_conditions=unconfirmed_conditions,
            severity_reason=severity_reason,
            consequences=consequences,
            reachability=reachability,
            call_chain=valid_chain,
            evidence=evidence,
            suggestion=suggestion.strip()[:2000],
        )
    except ValidationError as exc:
        fields = "、".join(dict.fromkeys(str(e["loc"][0]) for e in exc.errors() if e["loc"]))
        return None, f"待确认「{label}」。发现字段校验未通过（{fields}）。"
    return finding, None


def build_ci_draft(value, gateway, *, strict_items=False, allow_empty_findings=False):
    if not isinstance(value, dict):
        raise ValueError("CI 草稿必须是 JSON 对象")
    task_type = value.get("task_type", "ci_debug")
    if task_type != "ci_debug":
        raise ValueError("报告任务类型不匹配")
    summary = value.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("CI 报告缺少摘要 summary")
    failure_stage = value.get("failure_stage")
    if not isinstance(failure_stage, str) or not failure_stage.strip():
        raise ValueError("CI 报告需要失败阶段 failure_stage，无法判断时填写“未知”")

    raw_findings = value.get("findings")
    if not isinstance(raw_findings, list) or len(raw_findings) > 20:
        raise ValueError("CI 草稿需要包含 findings 列表，最多 20 项")

    raw_loc = value.get("location_evidence")
    if raw_loc is None:
        raw_loc = value.get("answer_evidence", [])
    location_evidence, loc_errors = _read_location_citations(raw_loc, gateway)

    findings, degraded = [], []
    for item in raw_findings:
        finding, gap = _normalize_finding(item, gateway)
        if gap:
            if strict_items:
                raise ValueError(gap)
            degraded.append(gap)
        else:
            findings.append(finding)

    # 若位置证据未显式列出，但已有通过校验的当前日志/元数据发现，则补充日志坐标。
    if not location_evidence and findings:
        for finding in findings:
            for d in finding.direct_evidence:
                item = gateway.evidence[str(d.citation.evidence_id)]
                if ci_location_source(item, gateway) and d.citation not in location_evidence:
                    location_evidence.append(d.citation)
                    break
            if location_evidence:
                break

    unconfirmed = _unique(
        [*degraded, *_clean_text_list(value.get("unconfirmed"), limit=20)]
    )[:20]
    if loc_errors and not location_evidence:
        unconfirmed = _unique(
            [*unconfirmed, "部分失败位置引用无效：" + "；".join(loc_errors[:2])]
        )[:20]

    # 区分证据不足与空壳报告：
    # 1) 没有任何已读有效证据 -> 拒绝并触发修正；
    # 2) 模型提交了根因但全部被核验剔除 -> 除非已处于末次容错且具备有效位置+缺口，否则拒绝触发修正。
    if not location_evidence and not findings:
        raise ValueError("CI 报告缺少任何已读的有效位置或根因证据")
    if (
        raw_findings
        and not findings
        and not (allow_empty_findings and location_evidence and unconfirmed)
    ):
        raise ValueError(
            "提交的根因发现均未通过核验：" + "；".join(degraded[:3])
        )
    if not findings and not unconfirmed:
        raise ValueError("未确认根因时必须在 unconfirmed 说明证据缺口与下一步检查")

    verification_steps = _clean_text_list(value.get("verification_steps"), limit=12) or [
        "按引用回查固定运行的失败步骤日志并复跑原检查。"
    ]
    suggestions = _clean_text_list(value.get("suggestions"), limit=12)
    scope = _clean_text_list(value.get("scope"), limit=30) or [
        "仅分析固定提交与指定 GitHub Actions attempt 中本任务实际读取的证据。"
    ]

    return ReportDraftV2(
        task_type="ci_debug",
        report_version="2",
        summary=summary.strip()[:4000],
        failure_stage=failure_stage.strip()[:300],
        answer=None,
        answer_evidence=location_evidence[:12],
        findings=findings,
        verification_steps=verification_steps,
        suggestions=suggestions,
        unconfirmed=unconfirmed,
        scope=scope,
        boundary_claims=[],
    ), degraded


def parse_ci_draft_text(content, gateway, *, strict_items=False, allow_empty_findings=False):
    value = load_object(content or "")
    return build_ci_draft(
        value,
        gateway,
        strict_items=strict_items,
        allow_empty_findings=allow_empty_findings,
    )
