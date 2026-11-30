# 文件用途：定义会话、消息、任务及证据接口的输入输出结构。
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from devflow.budget.runtime_policy import (
    MAX_MODEL_CALLS,
    MAX_TIMEOUT_SECONDS,
    MAX_TOOL_CALLS,
    MAX_TOTAL_TOKENS,
)
from devflow.repositories.schemas import Contract

NonEmptyText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)
]
RepoId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]+$", max_length=80)]
TaskType = Literal["pr_review", "ci_debug", "knowledge_qa"]
RunStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "needs_attention"]
RunFailureCode = Literal[
    "model_error",
    "tool_error",
    "budget_exceeded",
    "timeout",
    "input_changed",
    "artifact_missing",
    "artifact_corrupt",
    "report_evidence_mismatch",
    "worker_lost",
    "internal_error",
    "evidence_unavailable",
    "model_auth_error",
    "model_balance_error",
    "model_rate_limited",
    "model_network_error",
    "model_timeout",
    "model_interrupted",
    "model_format_error",
    "model_configuration_error",
    "loop_detected",
    "cost_budget_exceeded",
    "pricing_not_configured",
    "budget_unavailable",
]


class RecordResponse(Contract):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class ConversationCreate(Contract):
    repo_id: RepoId
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ConversationResponse(RecordResponse):
    id: UUID
    repo_id: str
    title: str
    created_at: datetime


class MessageCreate(Contract):
    content: NonEmptyText


class MessageResponse(RecordResponse):
    id: UUID
    conversation_id: UUID
    sequence: int
    role: Literal["user", "assistant", "system"]
    content: str
    created_at: datetime


class RunBudget(Contract):
    max_model_calls: int = Field(default=MAX_MODEL_CALLS, ge=1, le=MAX_MODEL_CALLS)
    max_tool_calls: int = Field(default=MAX_TOOL_CALLS, ge=1, le=MAX_TOOL_CALLS)
    max_total_tokens: int = Field(default=MAX_TOTAL_TOKENS, ge=1000, le=MAX_TOTAL_TOKENS)
    timeout_seconds: int = Field(default=MAX_TIMEOUT_SECONDS, ge=10, le=MAX_TIMEOUT_SECONDS)


class RunCreate(Contract):
    repo_id: RepoId
    conversation_id: UUID
    task_type: TaskType
    target_id: str | None = Field(default=None, max_length=120)
    question: NonEmptyText
    use_knowledge: bool = True
    budget: RunBudget = Field(default_factory=RunBudget)

    @model_validator(mode="after")
    def target_matches_task(self):
        if self.task_type == "knowledge_qa":
            if self.target_id is not None:
                raise ValueError("knowledge_qa 不指定 target_id")
        elif (
            self.target_id is None or not self.target_id.isascii() or not self.target_id.isdecimal()
        ):
            raise ValueError("PR 或 CI 任务需要数字形式的 target_id")
        elif int(self.target_id) <= 0:
            raise ValueError("target_id 必须为正数")
        else:
            self.target_id = str(int(self.target_id))
        return self


class RunResponse(RecordResponse):
    id: UUID
    repo_id: str
    conversation_id: UUID
    message_id: UUID
    task_type: TaskType
    target_id: str | None
    status: RunStatus
    input_version: dict
    configuration: dict
    configuration_version: str
    error_code: RunFailureCode | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    execution_available: bool = True
    attempt: int
    recovery_count: int
    retry_of: UUID | None
    cancel_requested_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    heartbeat_at: datetime | None
    result: dict | None

    @model_validator(mode="after")
    def execution_capability(self):
        self.execution_available = self.configuration.get("executor") in {"simulation", "agent"}
        return self


class RunEventResponse(RecordResponse):
    run_id: UUID
    sequence: int
    event_type: str
    payload: dict
    created_at: datetime


class ArtifactResponse(RecordResponse):
    id: UUID
    repo_id: str
    sha256: str
    size_bytes: int
    media_type: str
    created_at: datetime


class EvidenceResponse(RecordResponse):
    id: UUID
    repo_id: str
    resource_snapshot_id: UUID
    artifact_id: UUID
    source_type: str
    path: str
    version: str
    start_line: int
    end_line: int
    retrieved_at: datetime


class ArtifactContent(Contract):
    artifact: ArtifactResponse
    content: str
