"""Loop-runtime seam types.

This package is the first, additive slice of the pluggable runtime refactor.
It defines request/state/service vocabulary while preserving the current
``Agent``/``ReActLoop`` behavior through compatibility adapters.
"""

from copanion.core.runtime.guards import (
    AgentRuntimeGuards,
    DefaultRuntimeGuards,
    GuardDecision,
    PlanningUpdate,
    RuntimeGuards,
    UsageSnapshot,
)
from copanion.core.runtime.lifecycle import (
    AgentRunLifecycle,
    DefaultRunLifecycle,
    FinalOutcome,
    RunLifecycle,
    RunRuntime,
    SetupResult,
)
from copanion.core.runtime.completion_runtime import AgentCompletionRuntime
from copanion.core.runtime.model import AgentBackboneModelRuntime
from copanion.core.runtime.planning import AgentPlanRuntime
from copanion.core.runtime.prompts import (
    PromptFrame,
    PromptPolicy,
    provider_cache_frame,
)
from copanion.core.runtime.profiles import (
    AgentProfile,
    ToolPack,
    allowed_tool_names_for_profile,
    get_profile,
    parse_profile_switch,
    select_profile,
)
from copanion.core.runtime.request import RunRequest
from copanion.core.runtime.services import (
    AgentCompletionService,
    AgentLoopControlService,
    AgentModelService,
    AgentOutputService,
    AgentRunFactory,
    AgentToolRuntime,
    AgentSteeringService,
    CompletionService,
    ConversationService,
    DefaultConversationService,
    DefaultPlanningService,
    DefaultSteeringService,
    DefaultToolPlanService,
    LoopServices,
    LoopControlService,
    ModelService,
    OutputService,
    PlanningService,
    PromptService,
    RunFactory,
    SteeringInput,
    SteeringService,
    ToolPlanService,
    ToolRuntime,
    WorkflowRuntime,
)
from copanion.core.runtime.state import RunState

__all__ = [
    "AgentCompletionService",
    "AgentCompletionRuntime",
    "AgentBackboneModelRuntime",
    "AgentLoopControlService",
    "AgentModelService",
    "AgentOutputService",
    "AgentProfile",
    "AgentRunFactory",
    "AgentRuntimeGuards",
    "AgentSteeringService",
    "AgentRunLifecycle",
    "AgentPlanRuntime",
    "AgentToolRuntime",
    "CompletionService",
    "ConversationService",
    "DefaultConversationService",
    "DefaultPlanningService",
    "DefaultRunLifecycle",
    "DefaultRuntimeGuards",
    "DefaultSteeringService",
    "DefaultToolPlanService",
    "FinalOutcome",
    "GuardDecision",
    "LoopServices",
    "LoopControlService",
    "ModelService",
    "OutputService",
    "PlanningService",
    "PlanningUpdate",
    "PromptFrame",
    "PromptPolicy",
    "PromptService",
    "RunFactory",
    "RunLifecycle",
    "RunRequest",
    "RunRuntime",
    "RunState",
    "RuntimeGuards",
    "SetupResult",
    "SteeringInput",
    "SteeringService",
    "ToolPlanService",
    "ToolRuntime",
    "ToolPack",
    "UsageSnapshot",
    "WorkflowRuntime",
    "allowed_tool_names_for_profile",
    "get_profile",
    "parse_profile_switch",
    "provider_cache_frame",
    "select_profile",
]
