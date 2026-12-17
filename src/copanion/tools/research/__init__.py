"""Research tools for auto-research skill."""

__all__ = [
    "AcademicSearchTool",
    "ValidateExperimentCodeTool",
]


def __getattr__(name):
    """Lazy imports to avoid importing unwritten modules."""
    if name == "AcademicSearchTool":
        from copanion.tools.research.academic_search import AcademicSearchTool
        return AcademicSearchTool
    if name == "ValidateExperimentCodeTool":
        from copanion.tools.research.validate_code import ValidateExperimentCodeTool
        return ValidateExperimentCodeTool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
