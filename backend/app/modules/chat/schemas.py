"""Request and response types for the Web v0.1 contract."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints

ThreadID = Annotated[str, StringConstraints(min_length=1)]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)]


class Health(BaseModel):
    status: Literal["ok", "setup_required"]
    version: str
    workspace: str
    model_id: str


class ErrorBody(BaseModel):
    code: str
    message: str


class CreateSession(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionRequest(CreateSession):
    thread_id: ThreadID


class ChatRequest(SessionRequest):
    prompt: Prompt


class ApprovalRequest(SessionRequest):
    interrupt_id: ThreadID
    approved: StrictBool


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class Approval(BaseModel):
    id: str
    tool: str
    intent: str | None = None
    reason: str
    args: dict[str, Any]


class SessionSummary(BaseModel):
    thread_id: str
    title: str
    status: str
    tokens: int
    message_count: int


class SessionList(BaseModel):
    sessions: list[SessionSummary]


ActivityKind = Literal[
    "context", "model_start", "model_result", "model_error", "approval_wait",
    "approval_allow", "approval_reject", "tool_blocked", "tool_start", "tool_result",
    "tool_error", "goal_check", "turn_end", "turn_limit",
]


class ActivityEvent(BaseModel):
    kind: ActivityKind
    tool: str | None = None
    duration_ms: int | None = None
    tokens: int | None = None


class TurnActivity(BaseModel):
    message_index: int | None
    events: list[ActivityEvent]


class TodoItem(BaseModel):
    content: str
    status: Literal["pending", "in_progress", "completed"]


class TurnPlan(BaseModel):
    message_index: int
    items: list[TodoItem]


class Session(SessionSummary):
    messages: list[Message]
    goal: str | None
    pending_approval: Approval | None
    scheduled_jobs: int = 0
    team_sync: bool = False
    activity: list[TurnActivity] = Field(default_factory=list)
    plans: list[TurnPlan] = Field(default_factory=list)


class Outcome(BaseModel):
    status: str
    reply_text: str
    tokens: int
    turns: int


class TurnResult(BaseModel):
    session: Session
    outcome: Outcome | None
