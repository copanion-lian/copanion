"""API request and response models."""

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class ToolCallModel(BaseModel):
    """Tool call model."""

    tool_name: str
    tool_input: Dict[str, Any]
    tool_output: Optional[str] = None
    error: Optional[str] = None
    execution_time: float = 0.0


class MessageModel(BaseModel):
    """Message model."""

    role: str
    content: str
    timestamp: str
    metadata: Dict[str, Any] = {}


class AgentStateModel(BaseModel):
    """Agent state model."""

    current_task: Optional[str] = None
    current_step: int = 0
    total_steps: Optional[int] = None
    is_running: bool = False
    is_completed: bool = False
    error: Optional[str] = None
    metadata: Dict[str, Any] = {}


class ContextModel(BaseModel):
    """Context model."""

    conversation_history: List[MessageModel]
    action_history: List[ToolCallModel]
    state: AgentStateModel
    environment_state: Dict[str, Any] = {}
    long_term_memory: Dict[str, Any] = {}


class RunTaskRequest(BaseModel):
    """Request to run a task."""

    task: str = Field(..., description="Task description")
    max_steps: Optional[int] = Field(None, description="Maximum steps")
    timeout: Optional[int] = Field(None, description="Timeout in seconds")
    temperature: Optional[float] = Field(None, description="LLM temperature")
    session_id: Optional[str] = Field(None, description="Session id to bind this run to")
    model: Optional[str] = Field(
        None,
        description="Model for this run only; one of the ids from GET /api/models",
    )
    reasoning_effort: Optional[str] = Field(
        None,
        description=(
            "Reasoning effort for this run only; one of the model's own "
            "`reasoning_efforts` from GET /api/models, or of the general list "
            "there when the model has none of its own"
        ),
    )
    images: Optional[List[Any]] = Field(
        None,
        description=(
            "Optional native image attachments for the user turn. Each item is "
            "a path / URL string, or an object with a `source` (path, http(s) "
            "URL, or data: URL) plus optional `mime_type`/`detail`/`alt_text`. "
            "Delivered to the model as native image input."
        ),
    )


class SideChatMessage(BaseModel):
    """One message of a side chat."""

    role: Literal["user", "assistant"]
    content: str


class SideChatRequest(BaseModel):
    """A question about a conversation, asked beside it."""

    question: str = Field(..., min_length=1)
    earlier: List[SideChatMessage] = Field(
        default_factory=list, description="The side chat so far, oldest first"
    )
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None


class RunTaskResponse(BaseModel):
    """Response from running a task."""

    result: str
    context: ContextModel
    success: bool
    error: Optional[str] = None


class ToolInfo(BaseModel):
    """Tool information."""

    name: str
    description: str
    input_schema: Dict[str, Any]


class ToolsListResponse(BaseModel):
    """Response with list of tools."""

    tools: List[ToolInfo]
    total: int


class ContextResponse(BaseModel):
    """Response with context."""

    context: ContextModel


class ClearContextRequest(BaseModel):
    """Request to clear context."""

    pass


class ClearContextResponse(BaseModel):
    """Response from clearing context."""

    success: bool
    message: str


class RegisterToolRequest(BaseModel):
    """Request to register a tool."""

    name: str
    description: str
    input_schema: Dict[str, Any]
    category: str = "custom"


class RegisterToolResponse(BaseModel):
    """Response from registering a tool."""

    success: bool
    message: str
    tool_name: str


class HealthCheckResponse(BaseModel):
    """Health check response."""

    status: str
    version: str
    tools_count: int
    llm_configured: bool
    active_tasks: int = 0
    stalled_tasks: int = 0
    oldest_progress_age_seconds: float = 0.0


# File Upload Models
class FileInfo(BaseModel):
    """Information about an uploaded file."""
    
    name: str
    size: int
    path: str
    uploaded_at: str


class FileListResponse(BaseModel):
    """Response with list of uploaded files."""
    
    files: List[FileInfo]
    total: int
    session_id: str


class FileUploadResponse(BaseModel):
    """Response from uploading a file."""
    
    success: bool
    message: str
    file: Optional[FileInfo] = None


class FileClearResponse(BaseModel):
    """Response from clearing files."""
    
    success: bool
    message: str
    deleted_count: int


# Token Usage Models
class DailyTokenUsage(BaseModel):
    """Token usage for a single day."""

    date: str
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0
    request_count: int
    estimated_cost: float = 0.0


class TokenUsageTotals(BaseModel):
    """All-time token usage totals."""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0
    request_count: int
    estimated_cost: float = 0.0


class TokenUsageResponse(BaseModel):
    """Response with token usage statistics."""

    daily: List[DailyTokenUsage]
    total: TokenUsageTotals
