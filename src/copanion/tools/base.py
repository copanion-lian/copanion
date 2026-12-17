"""Base tool class and utilities."""

from abc import ABC, abstractmethod
from typing import Any, Dict, Iterable, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from copanion.core.execution_context import ExecutionContext


class BaseTool(ABC):
    """Base class for all tools."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Tool name."""
        pass

    @property
    @abstractmethod
    def description(self) -> str:
        """Tool description."""
        pass

    @property
    @abstractmethod
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema (JSON schema format)."""
        pass

    @abstractmethod
    async def execute(self, **kwargs) -> str:
        """Execute the tool.

        Args:
            **kwargs: Tool input parameters

        Returns:
            Tool output as string
        """
        pass

    # ── Concurrency / safety metadata (non-abstract, safe defaults) ─────
    # These are properties (not plain class attrs) so subclasses can override
    # based on per-instance state if needed.

    @property
    def is_read_only(self) -> bool:
        """True iff this tool has no side effects on files, network state,
        browser DOM, or shell state. Default: False (conservative)."""
        return False

    @property
    def is_concurrency_safe(self) -> bool:
        """True iff N concurrent invocations of this tool (with different
        inputs) cannot race each other. Defaults to ``is_read_only``; a tool
        with its own internal locking or independent per-call state can
        override to True even when it mutates."""
        return self.is_read_only

    def is_concurrency_safe_for(self, tool_input: Dict[str, Any]) -> bool:
        """Return whether this specific invocation can run in parallel.

        Most tools can use the static ``is_concurrency_safe`` property. Tools
        whose safety depends on the input, such as shell or file operations,
        can override this method without changing the agent loop.
        """
        return bool(self.is_concurrency_safe)

    def is_read_only_for(self, tool_input: Dict[str, Any]) -> bool:
        """Return whether this specific invocation is read-only.

        The default delegates to ``is_read_only``. Tools whose mutability
        depends on arguments can override this without teaching the agent loop
        about tool-specific semantics.
        """
        return bool(self.is_read_only)

    @property
    def is_destructive(self) -> bool:
        """Advisory flag for logging / UI. Does not affect execution."""
        return False

    def is_destructive_for(self, tool_input: Dict[str, Any]) -> bool:
        """Return whether this specific invocation is destructive."""
        return bool(self.is_destructive)

    @property
    def max_result_chars(self) -> int:
        """Outputs longer than this are persisted to disk and replaced with a
        preview + path (see ``ToolResultStore``). Default 30k chars (~10k
        tokens). Override for tools whose output is large but cheap to
        regenerate (e.g. screenshots) or large and valuable (file reads)."""
        return 30_000

    # ── Context-aware execution hook ────────────────────────────────────
    # Tools that need ExecutionContext (for file_state / result_store /
    # abort) override this. The default delegates to ``execute(**kwargs)``
    # so every existing tool keeps working unchanged.

    def validate_input(self, tool_input: Dict[str, Any]) -> Optional[str]:
        """Return an error string when ``tool_input`` is invalid.

        Tools can override this for lightweight schema or semantic checks
        before execution. Returning ``None`` means the input is accepted.
        The default is intentionally permissive for backward compatibility.
        """
        return None

    async def check_permissions(
        self,
        tool_input: Dict[str, Any],
        exec_ctx: "Optional[ExecutionContext]" = None,
    ) -> Optional[str]:
        """Return an error string when this invocation is not permitted.

        The default allows execution. Tools with local permission logic can
        override this method; global write/sandbox policies can also call it
        from the tool runner without coupling the generic loop to a specific
        tool implementation.
        """
        return None

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        """Execute the tool with access to the ambient runtime context.

        Default implementation ignores ``exec_ctx`` and delegates to
        ``execute(**kwargs)``. Subclasses that need abort / file-state /
        result-store access override this.
        """
        return await self.execute(**kwargs)

    def stream_events(
        self,
        tool_input: Dict[str, Any],
        output: str,
    ) -> Iterable[Dict[str, Any]]:
        """Return additional user-visible stream events for a completed call.

        Most tools only communicate through their tool result. Tools that are
        explicit communication primitives can override this hook to publish a
        canonical event without teaching the agent loop tool-specific intent.
        """
        return ()

    def to_dict(self) -> Dict[str, Any]:
        """Convert tool to dictionary for LLM.

        Returns:
            Dictionary representation of tool
        """
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


def create_json_schema(
    properties: Dict[str, Dict[str, Any]],
    required: Optional[list] = None,
    description: str = "",
) -> Dict[str, Any]:
    """Create JSON schema for tool parameters.

    Args:
        properties: Dictionary of property definitions
        required: List of required properties
        description: Schema description

    Returns:
        JSON schema dictionary
    """
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }

    if required:
        schema["required"] = required

    if description:
        schema["description"] = description

    return schema


def create_string_property(
    description: str = "",
    enum: Optional[list] = None,
    default: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a string property for JSON schema.

    Args:
        description: Property description
        enum: List of allowed values
        default: Default value

    Returns:
        Property dictionary
    """
    prop: Dict[str, Any] = {"type": "string"}

    if description:
        prop["description"] = description

    if enum:
        prop["enum"] = enum

    if default is not None:
        prop["default"] = default

    return prop


def create_number_property(
    description: str = "",
    minimum: Optional[float] = None,
    maximum: Optional[float] = None,
    default: Optional[float] = None,
) -> Dict[str, Any]:
    """Create a number property for JSON schema.

    Args:
        description: Property description
        minimum: Minimum value
        maximum: Maximum value
        default: Default value

    Returns:
        Property dictionary
    """
    prop: Dict[str, Any] = {"type": "number"}

    if description:
        prop["description"] = description

    if minimum is not None:
        prop["minimum"] = minimum

    if maximum is not None:
        prop["maximum"] = maximum

    if default is not None:
        prop["default"] = default

    return prop


def create_integer_property(
    description: str = "",
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
    default: Optional[int] = None,
) -> Dict[str, Any]:
    """Create an integer property for JSON schema.

    Args:
        description: Property description
        minimum: Minimum value
        maximum: Maximum value
        default: Default value

    Returns:
        Property dictionary
    """
    prop: Dict[str, Any] = {"type": "integer"}

    if description:
        prop["description"] = description

    if minimum is not None:
        prop["minimum"] = minimum

    if maximum is not None:
        prop["maximum"] = maximum

    if default is not None:
        prop["default"] = default

    return prop


def create_boolean_property(
    description: str = "",
    default: Optional[bool] = None,
) -> Dict[str, Any]:
    """Create a boolean property for JSON schema.

    Args:
        description: Property description
        default: Default value

    Returns:
        Property dictionary
    """
    prop: Dict[str, Any] = {"type": "boolean"}

    if description:
        prop["description"] = description

    if default is not None:
        prop["default"] = default

    return prop


def create_array_property(
    items: Dict[str, Any],
    description: str = "",
    min_items: Optional[int] = None,
    max_items: Optional[int] = None,
) -> Dict[str, Any]:
    """Create an array property for JSON schema.

    Args:
        items: Schema for array items
        description: Property description
        min_items: Minimum number of items
        max_items: Maximum number of items

    Returns:
        Property dictionary
    """
    prop: Dict[str, Any] = {
        "type": "array",
        "items": items,
    }

    if description:
        prop["description"] = description

    if min_items is not None:
        prop["minItems"] = min_items

    if max_items is not None:
        prop["maxItems"] = max_items

    return prop
