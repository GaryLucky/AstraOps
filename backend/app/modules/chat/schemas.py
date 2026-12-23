"""Request and response types for the Web v0.1 contract."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints

from backend.app.agent.engines.skills.catalog import SkillSummary

ThreadID = Annotated[str, StringConstraints(min_length=1)]
SessionTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)]
PermissionMode = Literal["read_only", "auto", "auto_review", "ai_full"]


class Health(BaseModel):
    status: Literal["ok", "setup_required"]
    version: str
    workspace: str
    workspace_id: str = "default"
    workspace_path: str = ""
    model_id: str


class ErrorBody(BaseModel):
    code: str
    message: str


class CreateSession(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionRequest(CreateSession):
    thread_id: ThreadID


class RenameSession(SessionRequest):
    title: SessionTitle


class ChatRequest(CreateSession):
    thread_id: ThreadID | None = None
    prompt: Prompt


class ApprovalRequest(SessionRequest):
    interrupt_id: ThreadID
    approved: StrictBool
    scope: Literal["once", "file", "task"] = "once"


class PermissionDecision(SessionRequest):
    request_id: ThreadID
    approved: StrictBool
    scope: Literal["once", "file", "task"] = "once"


class GrantRevoke(SessionRequest):
    grant_id: ThreadID


class PermissionModeUpdate(SessionRequest):
    mode: PermissionMode


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class Approval(BaseModel):
    id: str
    tool: str
    intent: str | None = None
    review_note: str | None = None
    reason: str
    args: dict[str, Any]
    request_id: str = ""
    role: str = "lead"
    actor: str = "agent"
    cwd: str = ""
    task_id: str | None = None
    version: int = 0
    target: str | None = None
    grantable: bool = False
    directory: str | None = None
    sensitive: bool = False
    diff: str = ""
    created: float = 0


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
    "approval_allow", "approval_reject", "review_allow", "review_reject", "review_escalate",
    "tool_blocked", "tool_start", "tool_result",
    "tool_error", "goal_check", "turn_end", "turn_limit",
]


class ActivityEvent(BaseModel):
    kind: ActivityKind
    actor: str | None = None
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


class GoalEvent(BaseModel):
    condition: str
    state: Literal["active", "achieved", "failed", "cleared", "replaced", "error"]
    iterations: int
    duration: int
    tokens: int
    reason: str


class GoalPanel(BaseModel):
    message_index: int | None = None
    events: list[GoalEvent]


class CommandCard(BaseModel):
    name: str
    prompt: str
    summary: str
    model_id: str = ""
    message_count: int = 0
    status: str | None = None
    turns: int = 0
    tokens: int = 0
    scheduled_jobs: int = 0
    goal: GoalPanel | None = None
    history: list[Message] = Field(default_factory=list)
    sessions: list[SessionSummary] = Field(default_factory=list)
    skills: list[SkillSummary] = Field(default_factory=list)
    events: list[ActivityEvent] = Field(default_factory=list)
    graph: dict[str, list[str]] = Field(default_factory=dict)
    mermaid: str = ""
    enabled: bool | None = None


class CommandRecord(BaseModel):
    id: int
    position: int
    card: CommandCard


class Session(SessionSummary):
    messages: list[Message]
    goal: str | None
    permission_mode: PermissionMode = "auto"
    pending_approval: Approval | None
    scheduled_jobs: int = 0
    team_sync: bool = False
    activity: list[TurnActivity] = Field(default_factory=list)
    plans: list[TurnPlan] = Field(default_factory=list)
    commands: list[CommandRecord] = Field(default_factory=list)
    goals: list[GoalPanel] = Field(default_factory=list)


class Outcome(BaseModel):
    status: str
    reply_text: str
    tokens: int
    turns: int


class TurnResult(BaseModel):
    session: Session
    outcome: Outcome | None
