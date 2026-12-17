"""ACP (Agent Communication Protocol) v0.2.0 Pydantic models.

Implements the data models defined in the ACP OpenAPI specification.
See https://agentcommunicationprotocol.dev/ for the full spec.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Union
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator


# ─── Enums ──────────────────────────────────────────────────────────────

class RunStatus(str, Enum):
    CREATED = "created"
    IN_PROGRESS = "in-progress"
    AWAITING = "awaiting"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"


class RunMode(str, Enum):
    SYNC = "sync"
    ASYNC = "async"
    STREAM = "stream"


class ACPErrorCode(str, Enum):
    SERVER_ERROR = "server_error"
    INVALID_INPUT = "invalid_input"
    NOT_FOUND = "not_found"


# ─── Metadata ───────────────────────────────────────────────────────────

class CitationMetadata(BaseModel):
    kind: Literal["citation"] = "citation"
    start_index: Optional[int] = None
    end_index: Optional[int] = None
    url: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None


class TrajectoryMetadata(BaseModel):
    kind: Literal["trajectory"] = "trajectory"
    message: Optional[str] = None
    tool_name: Optional[str] = None
    tool_input: Optional[Dict[str, Any]] = None
    tool_output: Optional[Dict[str, Any]] = None
    # True when this part carries a `think`-tool thought (model reasoning)
    # rather than a regular tool call. Surfaces should render it as a muted,
    # collapsible reasoning block, not a tool-call card.
    thought: Optional[bool] = None


# ─── Message ────────────────────────────────────────────────────────────

class MessagePart(BaseModel):
    name: Optional[str] = None
    content_type: str = "text/plain"
    content: Optional[str] = None
    content_encoding: Optional[Literal["plain", "base64"]] = "plain"
    content_url: Optional[str] = None
    metadata: Optional[Union[CitationMetadata, TrajectoryMetadata]] = None

    @model_validator(mode="after")
    def _not_both_content_sources(self) -> "MessagePart":
        if self.content is not None and self.content_url is not None:
            raise ValueError("Only one of 'content' or 'content_url' may be provided")
        return self


class Message(BaseModel):
    role: str = Field(
        ...,
        pattern=r"^(user|agent(\/[a-zA-Z0-9_\-]+)?)$",
        description="Message sender: 'user', 'agent', or 'agent/{name}'",
    )
    parts: List[MessagePart] = Field(..., min_length=1)
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


# ─── Agent Manifest ─────────────────────────────────────────────────────

class Capability(BaseModel):
    name: str
    description: str


class Person(BaseModel):
    name: str
    email: Optional[str] = None
    url: Optional[str] = None


class Link(BaseModel):
    type: Literal["source-code", "container-image", "homepage", "documentation"]
    url: str


class AgentDependency(BaseModel):
    type: Literal["agent", "tool", "model"]
    name: str


class AgentMetadata(BaseModel):
    annotations: Optional[Dict[str, Any]] = None
    documentation: Optional[str] = None
    license: Optional[str] = None
    programming_language: Optional[str] = None
    natural_languages: Optional[List[str]] = None
    framework: Optional[str] = None
    capabilities: Optional[List[Capability]] = None
    domains: Optional[List[str]] = None
    tags: Optional[List[str]] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    author: Optional[Person] = None
    contributors: Optional[List[Person]] = None
    links: Optional[List[Link]] = None
    dependencies: Optional[List[AgentDependency]] = None
    recommended_models: Optional[List[str]] = None


class AgentStatus(BaseModel):
    avg_run_tokens: Optional[float] = None
    avg_run_time_seconds: Optional[float] = None
    success_rate: Optional[float] = None


class AgentManifest(BaseModel):
    name: str
    description: str
    input_content_types: List[str]
    output_content_types: List[str]
    metadata: Optional[AgentMetadata] = None
    status: Optional[AgentStatus] = None


class AgentsListResponse(BaseModel):
    agents: List[AgentManifest]


# ─── Session ────────────────────────────────────────────────────────────

class Session(BaseModel):
    id: UUID
    history: List[str] = Field(default_factory=list)
    state: Optional[str] = None


# ─── Run ────────────────────────────────────────────────────────────────

class ACPError(BaseModel):
    code: ACPErrorCode
    message: str
    data: Optional[Dict[str, Any]] = None


class Run(BaseModel):
    agent_name: str
    run_id: UUID = Field(default_factory=uuid4)
    session_id: Optional[UUID] = None
    status: RunStatus = RunStatus.CREATED
    await_request: Optional[Dict[str, Any]] = None
    output: List[Message] = Field(default_factory=list)
    error: Optional[ACPError] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: Optional[datetime] = None


class RunCreateRequest(BaseModel):
    agent_name: str
    input: List[Message] = Field(..., min_length=1)
    session_id: Optional[UUID] = None
    session: Optional[Session] = None
    mode: Optional[RunMode] = RunMode.SYNC


class RunResumeRequest(BaseModel):
    run_id: UUID
    await_resume: Optional[Dict[str, Any]] = None
    mode: Optional[RunMode] = RunMode.SYNC


# ─── Events (SSE) ──────────────────────────────────────────────────────

class RunCreatedEvent(BaseModel):
    type: Literal["run.created"] = "run.created"
    run: Run


class RunInProgressEvent(BaseModel):
    type: Literal["run.in-progress"] = "run.in-progress"
    run: Run


class RunCompletedEvent(BaseModel):
    type: Literal["run.completed"] = "run.completed"
    run: Run


class RunFailedEvent(BaseModel):
    type: Literal["run.failed"] = "run.failed"
    run: Run


class RunCancelledEvent(BaseModel):
    type: Literal["run.cancelled"] = "run.cancelled"
    run: Run


class RunAwaitingEvent(BaseModel):
    type: Literal["run.awaiting"] = "run.awaiting"
    run: Run


class MessageCreatedEvent(BaseModel):
    type: Literal["message.created"] = "message.created"
    message: Message


class MessagePartEvent(BaseModel):
    type: Literal["message.part"] = "message.part"
    part: MessagePart


class MessageCompletedEvent(BaseModel):
    type: Literal["message.completed"] = "message.completed"
    message: Message


class GenericEvent(BaseModel):
    type: Literal["generic"] = "generic"
    generic: Dict[str, Any]


class ErrorEvent(BaseModel):
    type: Literal["error"] = "error"
    error: ACPError


class RunEventsListResponse(BaseModel):
    events: List[
        Union[
            RunCreatedEvent,
            RunInProgressEvent,
            RunCompletedEvent,
            RunFailedEvent,
            RunCancelledEvent,
            RunAwaitingEvent,
            MessageCreatedEvent,
            MessagePartEvent,
            MessageCompletedEvent,
            GenericEvent,
            ErrorEvent,
        ]
    ]
