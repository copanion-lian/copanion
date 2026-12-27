"""Context and memory management for the Copanion."""

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Union
from enum import Enum

from loguru import logger


# Why a conversation cannot go back to a message the user picked.
REWIND_UNAVAILABLE = (
    "This message is no longer in Copanion's context, so the conversation cannot go back to it."
)


class MessageRole(str, Enum):
    """Message role in conversation."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


@dataclass
class Message:
    """A message in the conversation history.

    ``content`` is normally a plain string. For a native multimodal user turn
    it may instead be an OpenAI-style content-part list, e.g.
    ``[{"type": "text", ...}, {"type": "image_url", ...}]`` — adapters pass
    such lists straight through to the provider. Use
    :func:`copanion.core.multimodal.content_text` to extract plain text from
    either form.
    """

    role: MessageRole
    content: Union[str, List[Dict[str, Any]]]
    timestamp: datetime = field(default_factory=datetime.now)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Convert message to dictionary."""
        return {
            "role": self.role.value,
            "content": self.content,
            "timestamp": self.timestamp.isoformat(),
            "metadata": self.metadata,
        }


@dataclass
class ToolCall:
    """A tool call made by the agent."""

    tool_name: str
    tool_input: Dict[str, Any]
    tool_output: Optional[str] = None
    error: Optional[str] = None
    timestamp: datetime = field(default_factory=datetime.now)
    execution_time: float = 0.0
    success: bool = True
    failure_class: Optional[str] = None
    artifacts: List[str] = field(default_factory=list)
    job_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert tool call to dictionary."""
        return {
            "tool_name": self.tool_name,
            "tool_input": self.tool_input,
            "tool_output": self.tool_output,
            "error": self.error,
            "timestamp": self.timestamp.isoformat(),
            "execution_time": self.execution_time,
            "success": self.success,
            "failure_class": self.failure_class,
            "artifacts": self.artifacts,
            "job_id": self.job_id,
        }


@dataclass
class AgentState:
    """Current state of the agent."""

    current_task: Optional[str] = None
    current_step: int = 0
    total_steps: Optional[int] = None
    is_running: bool = False
    is_completed: bool = False
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Convert state to dictionary."""
        return {
            "current_task": self.current_task,
            "current_step": self.current_step,
            "total_steps": self.total_steps,
            "is_running": self.is_running,
            "is_completed": self.is_completed,
            "error": self.error,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class ServerTokenObservation:
    """Provider-reported input usage paired with the local prompt estimate."""

    input_tokens: int
    local_tokens: int

    def active_tokens(self, current_local_tokens: int) -> int:
        """Apply local prompt growth or shrinkage to the server baseline."""
        current_local = max(0, current_local_tokens)
        delta_adjusted = max(0, self.input_tokens + current_local - self.local_tokens)
        return max(current_local, delta_adjusted)


class Context:
    """Context manager for agent execution."""

    def __init__(self) -> None:
        """Initialize context.

        Conversation history grows unbounded here; the LLM-level 2-tier
        compaction in ``copanion.core.compaction.runner`` is the single
        owner of in-context history reduction. (Earlier versions trimmed
        by message count as well — that legacy path is gone.)
        """
        self.conversation_history: List[Message] = []
        self.action_history: List[ToolCall] = []
        self.state = AgentState()
        self.environment_state: Dict[str, Any] = {}
        self.long_term_memory: Dict[str, Any] = {}
        self.channel_info: Dict[str, str] = {}  # originating channel/chat_id for scheduler
        
        # Store ALL messages for complete logging (not affected by truncation)
        self._full_history: List[Message] = []

        # Clean human <-> agent dialogue log: only genuine user turns and
        # final assistant replies. Excludes tool messages, assistant
        # tool-call (action) turns, and injected ``[[AGENT_HINT:]]`` framework
        # messages. Never compacted. Consumed by the self-reflection judge so
        # it sees the true conversation rather than the compacted, tool-laden
        # working copy of ``conversation_history``.
        self.interaction_history: List[Message] = []
        
        # Track where the current task started in _full_history
        # This allows logging only the current task's messages
        self._task_start_index: int = 0
        self._task_action_start_index: int = 0

        # Track pending tool calls to prevent message insertion between
        # an assistant tool_calls message and its tool responses (OpenAI API
        # requires tool responses to immediately follow their tool_calls).
        self._pending_tool_call_ids: set = set()
        self._deferred_messages: List[Message] = []
        self.server_token_observation: Optional[ServerTokenObservation] = None
        # What filled the window at the last model call (core/context_usage.py).
        self.usage: Optional[Dict[str, Any]] = None
        self._checkpoint_callback: Optional[Callable[[], None]] = None
        self.snapshot_restored = False

    def checkpoint(self) -> None:
        """Persist effective context when a session store is attached."""
        if self._checkpoint_callback is not None:
            try:
                self._checkpoint_callback()
            except Exception:
                logger.warning("Context checkpoint failed", exc_info=True)

    def to_snapshot(self) -> Dict[str, Any]:
        """Serialize resumable conversation state, excluding unbounded audit logs.

        System prompts/tool schemas are rebuilt by the current runtime. The
        working history includes compaction summaries and provider tool/reasoning
        metadata; original uncompressed history remains in task logs.
        """
        observation = self.server_token_observation
        return {
            "conversation_history": self.get_conversation_history(),
            "interaction_history": [m.to_dict() for m in self.interaction_history],
            "deferred_messages": [m.to_dict() for m in self._deferred_messages],
            "state": self.state.to_dict(),
            "environment_state": self.environment_state,
            "long_term_memory": self.long_term_memory,
            "server_token_observation": (
                {"input_tokens": observation.input_tokens, "local_tokens": observation.local_tokens}
                if observation else None
            ),
            "usage": self.usage,
        }

    @classmethod
    def from_snapshot(cls, data: Dict[str, Any]) -> "Context":
        """Restore conversation only; never restart an interrupted tool/run."""
        def messages(key: str) -> List[Message]:
            rows = data[key]
            if not isinstance(rows, list):
                raise ValueError(f"Invalid context {key}")
            result = []
            for row in rows:
                content, metadata = row["content"], row["metadata"]
                if not isinstance(content, (str, list)) or not isinstance(metadata, dict):
                    raise ValueError("Invalid snapshot message")
                result.append(Message(
                    role=MessageRole(row["role"]), content=content,
                    timestamp=datetime.fromisoformat(row["timestamp"]), metadata=metadata,
                ))
            return result

        context = cls()
        context.conversation_history = messages("conversation_history")
        context.interaction_history = messages("interaction_history")
        deferred = messages("deferred_messages")
        for key in ("state", "environment_state", "long_term_memory"):
            if not isinstance(data[key], dict):
                raise ValueError(f"Invalid context {key}")
        context.state = AgentState(**data["state"])
        # Snapshotting context does not restore the previous task's execution.
        context.state.is_running = False
        context.environment_state = data["environment_state"]
        context.long_term_memory = data["long_term_memory"]
        observation = data.get("server_token_observation")
        if observation is not None:
            context.server_token_observation = ServerTokenObservation(**observation)
        usage = data.get("usage")
        context.usage = usage if isinstance(usage, dict) else None

        # Complete interrupted assistant/tool exchanges without replaying any
        # side effect. Keep results already received and fill only missing IDs.
        pending = {}
        history = []
        def close_pending() -> None:
            for call_id, name in pending.items():
                history.append(Message(
                    role=MessageRole.TOOL,
                    content=("Session interrupted before this tool result was saved. "
                             "Execution outcome is unknown; inspect existing evidence "
                             "before deciding whether another call is needed."),
                    metadata={"tool_call_id": call_id, "tool_name": name,
                              "source": "context_resume"},
                ))
            pending.clear()

        for message in context.conversation_history:
            if message.role != MessageRole.TOOL:
                close_pending()
            history.append(message)
            if message.role == MessageRole.ASSISTANT:
                for call in message.metadata.get("tool_calls", []):
                    pending[call["id"]] = call.get("name", "")
            elif message.role == MessageRole.TOOL:
                pending.pop(message.metadata.get("tool_call_id"), None)
        close_pending()
        history.extend(deferred)
        context.conversation_history = history
        context._full_history = list(history)
        context.snapshot_restored = True
        return context

    def record_server_token_usage(
        self,
        *,
        input_tokens: int,
        local_tokens: int,
    ) -> bool:
        """Record authoritative provider input usage for the backbone prompt."""
        if input_tokens <= 0:
            return False
        self.server_token_observation = ServerTokenObservation(
            input_tokens=input_tokens,
            local_tokens=max(0, local_tokens),
        )
        return True

    def active_context_tokens(self, current_local_tokens: int) -> int:
        """Return server-observed usage adjusted by local prompt mutations."""
        if self.server_token_observation is None:
            return max(0, current_local_tokens)
        return self.server_token_observation.active_tokens(current_local_tokens)

    @staticmethod
    def _is_interaction_message(
        role: MessageRole,
        content: Any,
        meta: Dict[str, Any],
    ) -> bool:
        """Return ``True`` for genuine human <-> agent dialogue turns.

        An interaction message is a real user turn or a final assistant
        reply. Excluded: tool-result messages, assistant turns that carry
        ``tool_calls`` (intermediate actions rather than a reply), and any
        message the fragment registry classifies as framework context
        (e.g. scheduled deliveries, plan/reflection nudges).
        """
        from copanion.core.fragments import is_framework_context

        probe = {"content": content, "metadata": meta}
        if role == MessageRole.USER:
            if is_framework_context(probe):
                return False
            return True
        if role == MessageRole.ASSISTANT:
            if "tool_calls" in meta:
                return False
            if is_framework_context(probe):
                return False
            return True
        # SYSTEM / TOOL messages are never part of the dialogue log.
        return False

    def add_message(
        self,
        role: MessageRole,
        content: Union[str, List[Dict[str, Any]]],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Add a message to conversation history.

        Messages arriving while tool calls are pending are deferred and
        flushed once all tool responses have been received.  This prevents
        scheduled-task deliveries (or any other async message) from
        splitting an assistant+tool_calls / tool-response sequence, which
        would cause an OpenAI API 400 error.

        Args:
            role: Role of the message sender
            content: Message content. A plain string, or an OpenAI-style
                content-part list for a native multimodal user turn.
            metadata: Optional metadata
        """
        meta = metadata or {}
        message = Message(role=role, content=content, metadata=meta)

        # Maintain the clean human <-> agent interaction log. Captured here,
        # before the defer/normal branching below, so the dialogue stays in
        # chronological order regardless of tool-call sequencing. Tool
        # messages, assistant action (tool_calls) turns, and injected
        # ``[[AGENT_HINT:]]`` framework messages are excluded.
        if self._is_interaction_message(role, content, meta):
            self.interaction_history.append(message)

        # --- Track pending tool calls ---
        if role == MessageRole.ASSISTANT and "tool_calls" in meta:
            # Register all tool_call IDs we expect responses for
            for tc in meta["tool_calls"]:
                tc_id = tc.get("id")
                if tc_id:
                    self._pending_tool_call_ids.add(tc_id)

        if role == MessageRole.TOOL and "tool_call_id" in meta:
            # A tool response arrived — mark it resolved
            self._pending_tool_call_ids.discard(meta["tool_call_id"])

        # --- Decide whether to append now or defer ---
        if self._pending_tool_call_ids and role not in (MessageRole.TOOL, MessageRole.ASSISTANT):
            # Non-tool, non-assistant message while tool calls are pending — defer
            self._deferred_messages.append(message)
            self._full_history.append(message)
            logger.debug(
                f"Deferred {role.value} message while {len(self._pending_tool_call_ids)} "
                f"tool call(s) pending"
            )
            self.checkpoint()
            return

        if (
            self._pending_tool_call_ids
            and role == MessageRole.ASSISTANT
            and "tool_calls" not in meta
        ):
            # Plain assistant message (e.g. scheduled delivery) while tool
            # calls are pending — defer to avoid breaking the sequence
            self._deferred_messages.append(message)
            self._full_history.append(message)
            logger.debug(
                f"Deferred assistant message (source={meta.get('source', 'unknown')}) "
                f"while {len(self._pending_tool_call_ids)} tool call(s) pending"
            )
            self.checkpoint()
            return

        # Normal append
        self.conversation_history.append(message)
        self._full_history.append(message)

        # If all tool calls are now resolved, flush deferred messages
        if not self._pending_tool_call_ids and self._deferred_messages:
            for deferred in self._deferred_messages:
                self.conversation_history.append(deferred)
            logger.debug(
                f"Flushed {len(self._deferred_messages)} deferred message(s) "
                f"after all tool calls resolved"
            )
            self._deferred_messages.clear()

        # Note: no per-append message-count trim. The 2-tier compaction
        # pipeline (microcompact → autocompact) owns history reduction
        # and runs at the top of every agent loop iteration.
        self.checkpoint()

    def add_tool_call(self, tool_call: ToolCall) -> None:
        """Add a tool call to action history.

        Args:
            tool_call: Tool call to add
        """
        self.action_history.append(tool_call)

    def get_conversation_history(self) -> List[Dict[str, Any]]:
        """Get conversation history as list of dicts.

        Returns:
            List of message dictionaries
        """
        return [msg.to_dict() for msg in self.conversation_history]

    def get_action_history(self) -> List[Dict[str, Any]]:
        """Get action history as list of dicts.

        Returns:
            List of tool call dictionaries
        """
        return [call.to_dict() for call in self.action_history]

    def get_recent_messages(self, n: int = 10) -> List[Message]:
        """Get recent messages.

        Args:
            n: Number of recent messages to get

        Returns:
            List of recent messages
        """
        return self.conversation_history[-n:]

    def get_recent_tool_calls(self, n: int = 10) -> List[ToolCall]:
        """Get recent tool calls.

        Args:
            n: Number of recent tool calls to get

        Returns:
            List of recent tool calls
        """
        return self.action_history[-n:]

    def turns(self) -> List[Dict[str, Any]]:
        """The messages that each started a task, oldest first.

        Those already folded into a compaction summary are not among them, nor
        those older than one: it was written with them at hand and would still
        tell of them. ``id`` names the message for :meth:`rewind`.
        """
        from copanion.core.fragments import is_framework_context
        from copanion.core.multimodal import content_text

        compacted_at = max(
            (m.timestamp for m in self.conversation_history if m.metadata.get("compact_marker")),
            default=None,
        )
        return [
            {
                "id": self._turn_id(message),
                "text": content_text(message.content),
                "sent_at": message.timestamp.timestamp(),
            }
            for message in self.conversation_history
            if message.role == MessageRole.USER
            # Guidance typed while a task ran belongs to that task.
            and message.metadata.get("source") != "live_steer"
            and not is_framework_context(message)
            and (compacted_at is None or message.timestamp > compacted_at)
        ]

    @staticmethod
    def _turn_id(message: Message) -> str:
        """The id its sender gave the message, else the time it was added."""
        return message.metadata.get("turn_id") or message.timestamp.isoformat()

    def rewind(self, turn_id: str) -> bool:
        """Drop the message ``turn_id`` names and everything after it."""
        if turn_id not in {turn["id"] for turn in self.turns()}:
            return False
        history = self.conversation_history
        start = next(i for i, m in enumerate(history) if self._turn_id(m) == turn_id)
        since = history[start].timestamp
        self.conversation_history = history[:start]
        self.interaction_history = [m for m in self.interaction_history if m.timestamp < since]
        self._full_history = [m for m in self._full_history if m.timestamp < since]
        self.action_history = [call for call in self.action_history if call.timestamp < since]
        self._pending_tool_call_ids.clear()
        self._deferred_messages.clear()
        self._task_start_index = len(self._full_history)
        self._task_action_start_index = len(self.action_history)
        # Both describe a prompt that no longer exists.
        self.server_token_observation = None
        self.usage = None
        self.checkpoint()
        return True

    def clear_history(self) -> None:
        """Clear all history."""
        self.conversation_history = []
        self._full_history = []
        self.action_history = []
        self.interaction_history = []
        self.server_token_observation = None
        self.usage = None
        self._pending_tool_call_ids.clear()
        self._deferred_messages.clear()
        self.checkpoint()
        self.state = AgentState()
        self._task_start_index = 0
        self._task_action_start_index = 0

    def reset(self) -> None:
        """Reset the context to a clean state (in-place).

        Unlike creating a new ``Context()``, this preserves the object
        identity so that external references (e.g. session.context)
        remain valid.
        """
        self.clear_history()
        self.environment_state = {}
        self.long_term_memory = {}
        self.checkpoint()
    
    def mark_task_start(self) -> None:
        """Mark the start of a new task for logging purposes.
        
        This records the current position in the history so that
        save_full_history_to_log() only saves messages from this task,
        not from previous tasks in the same conversation.
        """
        self._task_start_index = len(self._full_history)
        self._task_action_start_index = len(self.action_history)
        self.server_token_observation = None

    def build_task_log_entry(
        self,
        task: str,
        outcome: str,
        success: bool,
        steps: int,
        tool_calls: int,
        duration_seconds: float,
        log_dir: Optional[str] = None,
    ) -> tuple[str, Dict[str, Any]]:
        """Snapshot the current task log and return its target path.

        The snapshot is intentionally independent of later context mutation so
        callers may write it in the background after returning a final result.
        """
        base_log_dir = log_dir or os.environ.get("COPANION_LOG_DIR", "/tmp")

        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d")
        target_dir = os.path.join(base_log_dir, "agent-logs", date_str)

        timestamp = now.strftime("%H%M%S")
        safe_task = "".join(c if c.isalnum() or c in "_ " else "_" for c in task[:50]).strip()
        safe_task = safe_task.replace(" ", "_")[:30]
        log_file = os.path.join(target_dir, f"task_{timestamp}_{safe_task}.json")

        task_messages = list(self._full_history[self._task_start_index:])
        task_actions = list(self.action_history[self._task_action_start_index:])
        log_entry = {
            "task": task,
            "outcome": outcome,
            "success": success,
            "steps": steps,
            "tool_calls": tool_calls,
            "duration_seconds": round(duration_seconds, 2),
            "timestamp_start": task_messages[0].timestamp.isoformat() if task_messages else None,
            "timestamp_end": now.isoformat(),
            "total_messages": len(task_messages),
            "messages": [msg.to_dict() for msg in task_messages],
            "action_history": [tc.to_dict() for tc in task_actions],
        }
        return log_file, log_entry

    @staticmethod
    def write_task_log_entry(log_file: str, log_entry: Dict[str, Any]) -> Optional[str]:
        """Write a previously captured task log snapshot to disk."""
        try:
            from copanion.utils.atomic import atomic_write_text

            atomic_write_text(
                log_file,
                json.dumps(log_entry, ensure_ascii=False, indent=2),
            )
            logger.info(f"Full agent history saved to: {log_file}")
            return log_file
        except Exception as e:
            logger.warning(f"Failed to save full agent history: {e}")
            return None
    
    def save_full_history_to_log(
        self, 
        task: str,
        outcome: str,
        success: bool,
        steps: int,
        tool_calls: int,
        duration_seconds: float,
        log_dir: Optional[str] = None,
    ) -> Optional[str]:
        """Save complete agent execution history to a log file.
        
        Args:
            task: The task that was executed
            outcome: Final outcome/result
            success: Whether task succeeded
            steps: Number of steps
            tool_calls: Number of tool calls made
            duration_seconds: Total execution time
            log_dir: Directory to save log (default: /tmp or COPANION_LOG_DIR)
            
        Returns:
            Path to the saved log file, or None if failed
        """
        try:
            log_file, log_entry = self.build_task_log_entry(
                task=task,
                outcome=outcome,
                success=success,
                steps=steps,
                tool_calls=tool_calls,
                duration_seconds=duration_seconds,
                log_dir=log_dir,
            )
            return self.write_task_log_entry(log_file, log_entry)
        except Exception as e:
            logger.warning(f"Failed to save full agent history: {e}")
            return None

    def update_state(self, **kwargs) -> None:
        """Update agent state.

        Args:
            **kwargs: State fields to update
        """
        for key, value in kwargs.items():
            if hasattr(self.state, key):
                setattr(self.state, key, value)

    def set_environment_state(self, key: str, value: Any) -> None:
        """Set environment state.

        Args:
            key: State key
            value: State value
        """
        self.environment_state[key] = value

    def get_environment_state(self, key: str, default: Any = None) -> Any:
        """Get environment state.

        Args:
            key: State key
            default: Default value if key not found

        Returns:
            State value
        """
        return self.environment_state.get(key, default)

    def set_memory(self, key: str, value: Any) -> None:
        """Set long-term memory.

        Args:
            key: Memory key
            value: Memory value
        """
        self.long_term_memory[key] = value

    def get_memory(self, key: str, default: Any = None) -> Any:
        """Get long-term memory.

        Args:
            key: Memory key
            default: Default value if key not found

        Returns:
            Memory value
        """
        return self.long_term_memory.get(key, default)

    def to_dict(self) -> Dict[str, Any]:
        """Convert context to dictionary.

        Returns:
            Dictionary representation of context
        """
        return {
            "conversation_history": self.get_conversation_history(),
            "action_history": self.get_action_history(),
            "state": self.state.to_dict(),
            "environment_state": self.environment_state,
            "long_term_memory": self.long_term_memory,
        }
