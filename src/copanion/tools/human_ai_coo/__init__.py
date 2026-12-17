"""Human-AI cooperation tools — globally registered, not skill-specific."""

__all__ = ["AskHumanTool", "RespondToHumanTool"]


def __getattr__(name):
    if name == "AskHumanTool":
        from copanion.tools.human_ai_coo.ask_human import AskHumanTool
        return AskHumanTool
    if name == "RespondToHumanTool":
        from copanion.tools.human_ai_coo.respond_to_human import RespondToHumanTool
        return RespondToHumanTool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
