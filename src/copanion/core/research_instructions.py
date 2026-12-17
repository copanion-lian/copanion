"""Host-owned recording of research instructions, independent of report actions."""

from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4


_LOCK = Lock()


def persist_instructions(workspace: str, initial: str, followups: list[dict]) -> None:
    """Preserve the first instruction and append previously unrecorded messages."""
    root = Path(workspace).resolve()
    user = root / "user"
    with _LOCK:
        user.resolve().relative_to(root)
        user.mkdir(parents=True, exist_ok=True)
        original = user / "initial_instruction.md"
        subsequent = user / "followup_instructions.md"
        for path in (original, subsequent):
            if path.is_symlink():
                raise ValueError(f"Instruction file must not be a symlink: {path.name}")
        try:
            with original.open("x", encoding="utf-8") as stream:
                stream.write(initial)
        except FileExistsError:
            pass
        existing = subsequent.read_text(encoding="utf-8") if subsequent.exists() else ""
        for item in followups:
            marker = f"<!-- instruction:{item['id']} -->"
            if marker in existing:
                continue
            timestamp = datetime.fromtimestamp(item["received_at"], timezone.utc).isoformat()
            entry = f"\n\n{marker}\n## {timestamp} · {item['source']}\n\n{item['message']}\n"
            with subsequent.open("a", encoding="utf-8") as stream:
                stream.write(entry)
            existing += entry


def instruction_record(message: str, source: str, received_at: float) -> dict:
    return {"id": uuid4().hex, "message": message, "source": source,
            "received_at": received_at}
