"""Stable instruction blocks shared by activation results and recovery frames."""

ACTIVE_SKILL_HEADER = "## ACTIVE SKILL INSTRUCTIONS\n"


def instruction_block(context: str) -> str:
    return ACTIVE_SKILL_HEADER + context.strip()


def activated_instruction_block(executor, fallback: str = "") -> str:
    """Render only after successful activation/restoration, never during checks."""
    renderer = getattr(executor, "get_active_skill_context", None)
    context = renderer(include_workflow=False) if callable(renderer) else ""
    if not isinstance(context, str) or not context.strip():
        context = fallback if isinstance(fallback, str) else ""
    return instruction_block(context) if context else ""
