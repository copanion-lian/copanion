"""Custom exceptions for the Copanion."""


class CopanionException(Exception):
    """Base exception for all Copanion errors."""

    pass


class AgentError(CopanionException):
    """Error during agent execution."""

    pass


class ToolExecutionError(CopanionException):
    """Error during tool execution."""

    pass


class ToolNotFoundError(CopanionException):
    """Tool not found in registry."""

    pass


class ToolRegistrationError(CopanionException):
    """Error registering a tool."""

    pass


class LLMError(CopanionException):
    """Error communicating with LLM."""

    pass


class ContextLengthExceededError(LLMError):
    """Context length exceeded the model's maximum."""

    pass


class ContentFilterError(LLMError):
    """Provider content filter rejected the prompt.

    Raised when the API returns an ``invalid_prompt`` or equivalent
    content-policy error.  The agent layer can attempt context
    compaction (which often removes the offending accumulated text)
    and retry before giving up.
    """

    pass


class VisionNotSupportedError(LLMError):
    """The active model/provider cannot accept native image input.

    Raised when a request carrying image content parts is rejected because
    the target model is text-only (e.g. OpenRouter returns ``404 No endpoints
    found that support image input``). The agent layer can degrade gracefully
    by converting the image parts to text via the ``image2text`` VLM tool and
    retrying with a text-only prompt.
    """

    pass


class EnvironmentError(CopanionException):
    """Error in environment setup or operation."""

    pass


class BrowserError(EnvironmentError):
    """Error in browser environment."""

    pass


class ShellError(EnvironmentError):
    """Error in shell environment."""

    pass


class FileOperationError(EnvironmentError):
    """Error in file operations."""

    pass


class ValidationError(CopanionException):
    """Validation error."""

    pass


class ConfigurationError(CopanionException):
    """Configuration error."""

    pass


class TimeoutError(CopanionException):
    """Operation timeout."""

    pass


class MaxStepsExceeded(AgentError):
    """Maximum agent steps exceeded."""

    pass


class MCPError(CopanionException):
    """Error in MCP (Model Context Protocol) operations."""

    pass
