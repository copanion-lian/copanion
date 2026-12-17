"""Shared constants for the Copanion."""

# Fallback size cap when a tool is somehow missing the ``max_result_chars``
# property (e.g. legacy duck-typed tool without BaseTool inheritance).
# Matches the BaseTool default so behavior is consistent everywhere.
FALLBACK_TOOL_RESULT_MAX_CHARS = 30_000
