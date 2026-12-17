# Scheduled Tasks / Cron — Design Specification

## 1. Overview

This document specifies how the Copanion will support **scheduled (cron) tasks** — recurring or one-shot agent executions that run automatically at specified times without user interaction.

### Goals

1. Let users create, list, edit, and delete scheduled tasks via the API, CLI, or agent tools.
2. Support **cron expressions** (e.g., `0 9 * * 1` = every Monday at 9am) and **one-shot scheduling** (run once at a specific datetime).
3. Persist schedules to disk so they survive server restarts.
4. Execute scheduled tasks through the same agent runtime as interactive tasks. The scheduler may use `agent.run()` when it only needs terminal text, but that wrapper consumes the canonical `Agent.run_events()` stream.
5. Provide execution history and status tracking for each scheduled task.
6. Handle LLM message ordering correctly (see Section 7).
7. **Deliver results proactively** via WebSocket push and/or webhook callback (see Section 8).
8. Support **two timing modes**: `execute_at` (start at the scheduled time) and `deliver_at` (ensure the result is ready by the scheduled time, with adaptive pre-execution) — see Section 9.

### Non-Goals (v1)

- Distributed scheduler (single-process only; no Redis/Celery).
- Sub-second precision (minute-level granularity is sufficient).
- Workflow DAGs or task dependencies.

---

## 2. Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                         User                                    │
│    CLI / API / WebSocket / Agent Tool                           │
└──────────────┬──────────────────────────────────────────────────┘
               │  CRUD operations
               ▼
┌─────────────────────────────────────────────────────────────────┐
│                    SchedulerManager                             │
│                                                                 │
│  ┌────────────┐  ┌────────────────┐  ┌───────────────────────┐  │
│  │ TaskStore   │  │ CronEvaluator  │  │ ExecutionEngine      │  │
│  │ (JSON file) │  │ (croniter)     │  │ (asyncio background) │  │
│  └────────────┘  └────────────────┘  └───────────────────────┘  │
│                                                                 │
│  ┌──────────────────────────┐  ┌────────────────────────────┐   │
│  │   Execution History      │  │   DeliveryManager          │   │
│  │   (task_id, run_time,    │  │   (WebSocket push,         │   │
│  │    status, result,       │  │    webhook POST,           │   │
│  │    duration)             │  │    pending_delivery/ queue) │   │
│  └──────────────────────────┘  └────────────────────────────┘   │
└──────────────┬──────────────────────────────────────────────────┘
               │  agent.run(task_prompt)
               │  (wrapper over Agent.run_events())
               ▼
┌─────────────────────────────────────────────────────────────────┐
│              Agent runtime  (profiles, loops, tools)            │
│  ┌──────┐ ┌───────┐ ┌────────┐ ┌────────┐ ┌───────────────┐    │
│  │Tools │ │Memory │ │Skills  │ │  MCP   │ │ Self-Reflect  │    │
│  └──────┘ └───────┘ └────────┘ └────────┘ └───────────────┘    │
└─────────────────────────────────────────────────────────────────┘
```

### Key Design Decisions

1. **Shared agent runtime** — the scheduler calls `agent.run()` with a plain-text prompt when it needs a string result. `agent.run()` is a wrapper over `Agent.run_events()`, so scheduled tasks still use the same profile, loop-strategy, tool, memory, and MCP machinery as interactive tasks.
2. **JSON file persistence** — schedules are stored in a JSON file (default: `./scheduler_store/schedules.json`). Simple, portable, no extra dependencies.
3. **asyncio background task** — the scheduler runs as an `asyncio.Task` inside the existing event loop (API server or standalone). No separate process.
4. **croniter for cron parsing** — the well-maintained `croniter` library handles cron expression evaluation.

---

## 3. Data Model

### 3.1 ScheduledTask

```python
@dataclass
class ScheduledTask:
    """A scheduled task definition."""
    
    id: str                          # UUID
    name: str                        # Human-readable name
    prompt: str                      # The task prompt sent to agent.run()
    schedule: str                    # Cron expression or ISO datetime for one-shot
    schedule_type: str               # "cron" or "once"
    timezone: str = ""               # IANA timezone (e.g., "America/New_York"); empty = auto-detect local
    enabled: bool = True             # Whether the task is active
    
    # Metadata
    created_at: str                  # ISO datetime
    updated_at: str                  # ISO datetime
    description: Optional[str]       # Optional longer description
    tags: List[str]                  # Optional tags for filtering
    
    # Execution tracking
    last_run_at: Optional[str]       # ISO datetime of last execution
    next_run_at: Optional[str]       # ISO datetime of next scheduled run
    run_count: int = 0               # Total number of executions
    last_status: Optional[str]       # "success", "error", "timeout"
    last_result_summary: Optional[str]  # Truncated result (first 500 chars)
    
    # Timing & delivery
    timing_mode: str = "execute_at"  # "execute_at" or "deliver_at" (see Section 9)
    delivery_webhook: Optional[str] = None  # URL to POST results to (optional)
    
    # Configuration
    timeout: int = 600               # Per-execution timeout in seconds
    max_retries: int = 0             # Retry on failure (0 = no retry)
    context_mode: str = "fresh"      # "fresh" (new context) or "continue" (append to existing)
    
    # Pre-execution tracking (for deliver_at mode)
    avg_duration_seconds: float = 0.0    # Exponential moving average of execution time
    last_duration_seconds: float = 0.0   # Most recent execution duration

    def get_timezone(self) -> str:
        """Return the task's timezone, falling back to the system local timezone."""
        if self.timezone:
            return self.timezone
        # Auto-detect from the host OS
        try:
            import tzlocal
            return str(tzlocal.get_localzone())
        except Exception:
            return "UTC"
```

### 3.2 ExecutionRecord

```python
@dataclass
class ExecutionRecord:
    """Record of a single scheduled task execution."""
    
    id: str                   # UUID
    task_id: str              # Reference to ScheduledTask.id
    started_at: str           # ISO datetime
    finished_at: Optional[str]
    status: str               # "running", "success", "error", "timeout", "skipped"
    result_summary: Optional[str]  # First 500 chars of agent output
    error_message: Optional[str]
    duration_seconds: Optional[float]
    delivered: bool = False   # Whether the result has been pushed to the user
    delivered_at: Optional[str] = None  # ISO datetime of delivery
```

### 3.3 PendingDelivery

```python
@dataclass
class PendingDelivery:
    """A result waiting to be delivered to the user."""
    
    id: str                   # UUID
    execution_record_id: str # Reference to ExecutionRecord.id
    task_id: str              # Reference to ScheduledTask.id
    task_name: str            # Human-readable name (for display)
    executed_at: str          # ISO datetime of when agent.run() finished
    deliver_at: Optional[str] # ISO datetime — for deliver_at tasks, hold until this time;
                              # None = deliver immediately
    result: str               # Full agent output
    delivered: bool = False   # Flipped to True once pushed
```

---

## 4. Module Structure

```
src/copanion/scheduler/
├── __init__.py              # Public exports
├── models.py                # ScheduledTask, ExecutionRecord, PendingDelivery
├── store.py                 # TaskStore: JSON file persistence
├── evaluator.py             # CronEvaluator: next-run calculation
├── engine.py                # ExecutionEngine: runs tasks via agent.run()
├── delivery.py              # DeliveryManager: WebSocket push + webhook + mailbox
├── manager.py               # SchedulerManager: top-level orchestrator
└── tools.py                 # LLM-facing scheduler tools
```

---

## 5. Key Components

### 5.1 SchedulerManager (`manager.py`)

The central orchestrator. Started as a background task during API server startup.

```python
class SchedulerManager:
    """Manages scheduled tasks lifecycle."""
    
    def __init__(self, agent, store_path: str = "./scheduler_store",
                 ws_connections: Optional[Set] = None):
        self.agent = agent
        self.store = TaskStore(store_path)
        self.evaluator = CronEvaluator()
        self.engine = ExecutionEngine(agent)
        self.delivery = DeliveryManager(store_path, ws_connections)
        self._running = False
        self._task: Optional[asyncio.Task] = None
    
    async def start(self) -> None:
        """Start the scheduler background loop."""
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
    
    async def stop(self) -> None:
        """Stop the scheduler gracefully."""
        self._running = False
        if self._task:
            self._task.cancel()
    
    async def _run_loop(self) -> None:
        """Main scheduler loop — checks every 30 seconds for due tasks.
        
        Comparisons use UTC internally; each task's next_run_at
        is stored as a timezone-aware ISO datetime so the check
        is a simple `now >= next_run_at` in UTC.
        """
        while self._running:
            now = datetime.now(timezone.utc)
            
            # 1. Check for tasks that need to START now
            #    For execute_at: start when cron time arrives
            #    For deliver_at: start early (cron_time - lead_time)
            due_tasks = self.store.get_due_tasks(now)
            for task in due_tasks:
                record = await self.engine.execute(task)
                self.store.update_after_execution(task, record)
                
                # Queue result for delivery
                if record.status == "success":
                    deliver_at = None
                    if task.timing_mode == "deliver_at":
                        # Hold result until the scheduled cron time
                        deliver_at = task.next_run_at
                    await self.delivery.queue(task, record, deliver_at)
            
            # 2. Flush any pending deliveries whose deliver_at has passed
            await self.delivery.flush_pending(now)
            
            await asyncio.sleep(30)  # Check interval
    
    # CRUD operations
    def create_task(self, ...) -> ScheduledTask: ...
    def list_tasks(self, ...) -> List[ScheduledTask]: ...
    def get_task(self, task_id: str) -> ScheduledTask: ...
    def update_task(self, task_id: str, ...) -> ScheduledTask: ...
    def delete_task(self, task_id: str) -> bool: ...
    def get_history(self, task_id: str) -> List[ExecutionRecord]: ...
```

### 5.2 TaskStore (`store.py`)

Persists schedules to a JSON file. Thread/async-safe via `asyncio.Lock`.

```python
class TaskStore:
    """JSON file-based persistence for scheduled tasks."""
    
    def __init__(self, store_dir: str):
        self.schedules_path = os.path.join(store_dir, "schedules.json")
        self.history_path = os.path.join(store_dir, "history.json")
        self._lock = asyncio.Lock()
    
    def load_tasks(self) -> Dict[str, ScheduledTask]: ...
    def save_tasks(self, tasks: Dict[str, ScheduledTask]) -> None: ...
    def get_due_tasks(self, now: datetime) -> List[ScheduledTask]: ...
    def add_execution_record(self, record: ExecutionRecord) -> None: ...
    def get_execution_history(self, task_id: str, limit: int = 20) -> List[ExecutionRecord]: ...
```

**File format** (`schedules.json`):
```json
{
  "version": 1,
  "tasks": {
    "abc-123": {
      "id": "abc-123",
      "name": "Morning briefing",
      "prompt": "Give me a summary of today's top tech news headlines.",
      "schedule": "0 9 * * 1-5",
      "schedule_type": "cron",
      "timezone": "America/Los_Angeles",
      "enabled": true,
      "created_at": "2026-02-25T10:00:00-08:00",
      "next_run_at": "2026-02-26T09:00:00-08:00",
      "run_count": 5,
      "last_status": "success"
    }
  }
}
```

### 5.3 CronEvaluator (`evaluator.py`)

Wraps `croniter` to calculate next run times.

```python
class CronEvaluator:
    """Evaluates cron expressions and one-shot schedules.
    
    All methods are timezone-aware. croniter accepts a `tzinfo` object,
    so we convert the IANA timezone string to a `ZoneInfo` and pass it
    through.  This ensures '0 9 * * 1-5' in 'America/New_York' fires
    at 09:00 ET regardless of the server's own timezone.
    """
    
    @staticmethod
    def _get_tz(tz_name: str) -> "ZoneInfo":
        """Resolve an IANA timezone string to a ZoneInfo object."""
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    
    @staticmethod
    def is_valid_cron(expression: str) -> bool: ...
    
    @staticmethod
    def next_run(expression: str, tz_name: str, after: datetime = None) -> datetime:
        """Calculate the next run time in the given timezone.
        
        Uses croniter with tzinfo so DST transitions are handled
        correctly (e.g., a 2 AM job is skipped on spring-forward
        and not doubled on fall-back).
        """
        from croniter import croniter
        tz = CronEvaluator._get_tz(tz_name)
        base = after or datetime.now(tz)
        cron = croniter(expression, base)
        return cron.get_next(datetime).astimezone(tz)
    
    @staticmethod
    def is_due(task: ScheduledTask, now: datetime) -> bool:
        """Check if a task is due, comparing in the task's own timezone."""
        ...
    
    @staticmethod
    def human_readable(expression: str, tz_name: str = "") -> str:
        """Convert cron expression to human-readable string.
        E.g., '0 9 * * 1' + 'America/New_York' -> 'Every Monday at 9:00 AM ET'
        """
        ...
```

### 5.4 ExecutionEngine (`engine.py`)

Runs a scheduled task through the agent.

```python
class ExecutionEngine:
    """Executes scheduled tasks via agent.run()."""
    
    def __init__(self, agent: Agent):
        self.agent = agent
    
    async def execute(self, task: ScheduledTask) -> ExecutionRecord:
        """Execute a scheduled task.
        
        1. Optionally clear agent context (if context_mode == "fresh")
        2. Call agent.run(task.prompt)
        3. Record the result
        4. Return execution record
        """
        ...
```

### 5.5 Scheduler Tools (`tools.py`)

LLM-facing tools so the agent itself can manage schedules during conversation.

| Tool | Description |
|------|-------------|
| `create_schedule` | Create a new scheduled task (with `timing_mode` and optional `delivery_webhook`) |
| `list_schedules` | List all scheduled tasks |
| `delete_schedule` | Delete a scheduled task by ID |
| `get_schedule_history` | Get execution history for a task |
| `toggle_schedule` | Enable or disable a scheduled task |

---

## 6. Integration Points

### 6.1 Bootstrap (`core/bootstrap.py`)

Add scheduler initialization after agent creation:

```python
# In bootstrap_agent():
# ... after agent creation ...
# 6. Initialize scheduler (if enabled)
if settings.scheduler_enabled:
    scheduler = SchedulerManager(agent=components.agent, store_path=settings.scheduler_store_path)
    components.scheduler = scheduler
    # Register scheduler tools with agent
    from copanion.scheduler.tools import create_scheduler_tools
    for tool in create_scheduler_tools(scheduler):
        components.agent.register_tool(tool)
```

### 6.2 API Server (`api/server.py`)

Start/stop the scheduler in the server lifespan:

```python
# In lifespan():
# Startup
if components.scheduler:
    await components.scheduler.start()
    logger.info("Scheduler started")

# Shutdown
if components.scheduler:
    await components.scheduler.stop()
    logger.info("Scheduler stopped")
```

Add REST endpoints:

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/schedules` | List all scheduled tasks |
| `POST` | `/schedules` | Create a new scheduled task |
| `GET` | `/schedules/{id}` | Get a specific task |
| `PUT` | `/schedules/{id}` | Update a task |
| `DELETE` | `/schedules/{id}` | Delete a task |
| `POST` | `/schedules/{id}/toggle` | Enable/disable a task |
| `GET` | `/schedules/{id}/history` | Get execution history |
| `POST` | `/schedules/{id}/run` | Manually trigger a task now |
| `GET` | `/notifications` | Get undelivered results (mailbox) |
| `POST` | `/notifications/{id}/ack` | Acknowledge (mark delivered) a notification |

### 6.3 CLI (`main.py`)

Add `--scheduler` flag to start the scheduler in standalone mode (without the API server):

```bash
# Start scheduler only (no API server, no interactive prompt)
python -m copanion.main --scheduler

# Start API server with scheduler (default when scheduler_enabled=true)
python -m copanion.main --api
```

### 6.4 Settings (`utils/config.py`)

```python
# Scheduler Configuration
scheduler_enabled: bool = False          # Enable the scheduler
scheduler_store_path: str = "./scheduler_store"  # Where to persist schedules
scheduler_check_interval: int = 30       # Seconds between due-task checks
scheduler_max_concurrent: int = 1        # Max concurrent scheduled executions
scheduler_default_timeout: int = 600     # Default per-task timeout (seconds)
scheduler_timezone: str = ""             # Default IANA timezone for new tasks;
                                         # empty string = auto-detect from OS
                                         # via tzlocal.get_localzone()
scheduler_default_timing_mode: str = "execute_at"  # "execute_at" or "deliver_at"
scheduler_deliver_at_default_lead: int = 300       # Default lead time (seconds) for
                                                   # deliver_at tasks on their first run
                                                   # before avg_duration is known
```

---

## 7. LLM Message Compatibility

This section addresses how scheduled task execution integrates with the OpenAI chat completion message format and its ordering constraints.

### 7.1 OpenAI Message Ordering Rules

The OpenAI (and compatible) chat API enforces these message ordering constraints:

```
[system]  →  [user | assistant | tool]*
```

Specific rules:
1. **system** message must come first (if present).
2. **user** messages can appear anywhere after system.
3. **assistant** messages can appear anywhere after system.
4. **tool** messages must immediately follow an **assistant** message that contains a `tool_calls` field. The `tool_call_id` in the tool message must match one of the IDs from the preceding assistant message's `tool_calls`.
5. You cannot have a **tool** message without a preceding **assistant** message with matching `tool_calls`.

Valid sequence example:
```
system → user → assistant(tool_calls=[{id:"tc1", fn:"web_search"}])
       → tool(tool_call_id:"tc1", content:"search results...")
       → assistant("Based on the search...")
       → user("Thanks, now do X")
       → assistant("Sure, here is X...")
```

### 7.2 How Scheduled Tasks Fit In

**Key insight: scheduled tasks use the normal agent runtime, usually through `agent.run(prompt)` for terminal text, which starts a completely fresh conversation each time.** This means:

1. **Fresh context mode (default)**: Each scheduled execution starts with an empty conversation history. The scheduler calls:
   ```python
   agent.context = Context()  # Reset
   result = await agent.run(task.prompt)
   ```
   
   The resulting message sequence is exactly like a normal user interaction:
   ```
   system → user("Give me today's news summary")
          → assistant(tool_calls=[...])   # Agent decides to search
          → tool(...)                     # Search results
          → assistant("Here's today's news: ...")  # Final answer
   ```
   
   **No special handling needed** — the messages follow the standard pattern because `task.prompt` becomes a `user` message.

2. **Continue context mode** (optional, for recurring tasks that build on previous runs): The scheduler reuses the existing context, adding the scheduled prompt as a new `user` message:
   ```
   [... previous conversation ...]
   → user("Daily check: Give me today's news summary")  # Appended by scheduler
   → assistant(...)  # Agent responds
   ```
   
   This also follows the rules because a `user` message can appear at any point after the system message.

### 7.3 The Scheduled Task Prompt

The prompt sent to `agent.run()` is constructed as follows:

```python
def build_execution_prompt(task: ScheduledTask) -> str:
    """Build the prompt for a scheduled task execution.
    
    This is injected as a USER message — the same way any interactive
    user message enters the conversation.
    """
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(task.get_timezone())
    now = datetime.now(tz)
    
    prompt = f"[Scheduled Task: {task.name}]\n"
    prompt += f"Execution time: {now.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
    prompt += f"Timezone: {task.get_timezone()}\n"
    if task.description:
        prompt += f"Context: {task.description}\n"
    prompt += f"\n{task.prompt}"
    
    return prompt
```

The `[Scheduled Task: ...]` prefix is informational — it tells the LLM this is an automated execution. The prompt itself is a plain-text `user` message, which is always valid in the message sequence.

### 7.4 Why No Tool Messages Are Needed

A common concern is whether the scheduler needs to inject `tool` messages. It does **not**, because:

- The scheduler does not call tools directly — it delegates to `agent.run()`.
- The agent's agentic loop internally handles the `assistant(tool_calls) → tool(result) → assistant(response)` sequence.
- From the scheduler's perspective, `agent.run()` is a terminal-text convenience wrapper over `run_events()` that takes a string prompt and returns a string result.

### 7.5 Memory Integration

When a scheduled task runs:
1. Memory retrieval works normally — the agent retrieves relevant past episodes for context.
2. After completion, the episode is stored in memory (including the `[Scheduled Task: ...]` prefix).
3. This means future scheduled runs can reference past runs via memory, enabling patterns like:
   - "Compare today's news with yesterday's briefing."
   - "Continue monitoring the stock price from the previous check."

---

## 8. Result Delivery

Scheduled task results are **proactively pushed** to the user rather than silently stored.

### 8.1 DeliveryManager (`delivery.py`)

```python
class DeliveryManager:
    """Manages result delivery via WebSocket, webhook, and file-based mailbox."""
    
    def __init__(self, store_dir: str, ws_connections: Optional[Set] = None):
        self.pending_dir = os.path.join(store_dir, "pending_delivery")
        self.ws_connections = ws_connections or set()  # Active WebSocket clients
        os.makedirs(self.pending_dir, exist_ok=True)
    
    async def queue(self, task: ScheduledTask, record: ExecutionRecord,
                    deliver_at: Optional[str] = None) -> None:
        """Queue a result for delivery.
        
        If deliver_at is None, attempt immediate delivery.
        If deliver_at is set (deliver_at mode), write to pending_delivery/
        and wait until that time.
        """
        pending = PendingDelivery(
            id=str(uuid.uuid4()),
            execution_record_id=record.id,
            task_id=task.id,
            task_name=task.name,
            executed_at=record.finished_at,
            deliver_at=deliver_at,
            result=record.result_summary,
        )

        # Persist before the first external send.
        self._write_pending(pending)
        if deliver_at is None:
            path = Path(self.pending_dir) / f"{pending.id}.json"
            claim = self._claim_pending(path)
            if claim and await self._deliver(pending):
                self._persist_delivered_state(pending, claim)
        else:
            # The mailbox record waits until deliver_at time.
            pass
    
    async def flush_pending(self, now: datetime) -> None:
        """Check pending_delivery/ and deliver anything whose time has come."""
        for path in Path(self.pending_dir).glob("*.json"):
            claim = self._claim_pending(path)  # atomic .json -> .sending rename
            if claim is None:
                continue
            pending = self._read_pending(claim)
            if pending.delivered:
                # Retry history reconciliation only; never send twice locally.
                self._reconcile_delivered(pending, claim)
                continue
            if pending.deliver_at and datetime.fromisoformat(pending.deliver_at) > now:
                self._restore_claim(claim)
                continue  # Not yet time
            if await self._deliver(pending):
                self._persist_delivered_state(pending, claim)
    
    async def _deliver(self, pending: PendingDelivery) -> None:
        """Push result to all available channels."""
        delivered = False
        
        # 1. WebSocket push (if any clients connected)
        if self.ws_connections:
            message = {
                "type": "scheduled_result",
                "task_id": pending.task_id,
                "task_name": pending.task_name,
                "executed_at": pending.executed_at,
                "content": pending.result,
            }
            for ws in list(self.ws_connections):
                try:
                    await ws.send_json(message)
                    delivered = True
                except Exception:
                    pass  # Client disconnected
        
        # 2. Webhook POST (if configured on the task)
        task = self._get_task(pending.task_id)
        if task and task.delivery_webhook:
            try:
                async with aiohttp.ClientSession() as session:
                    await session.post(task.delivery_webhook, json={
                        "task_id": pending.task_id,
                        "task_name": pending.task_name,
                        "result": pending.result,
                        "executed_at": pending.executed_at,
                    })
                delivered = True
            except Exception as e:
                logger.warning(f"Webhook delivery failed: {e}")
        
        # 3. If no channel delivered, keep in mailbox for later retrieval
        if not delivered:
            self._write_pending(pending)  # Stays on disk until client connects
    
    def get_undelivered(self) -> List[PendingDelivery]:
        """Return all pending (undelivered) results — used by GET /notifications."""
        ...
    
    async def on_client_connect(self) -> None:
        """Called when a WebSocket client connects. Flushes any mailbox items."""
        now = datetime.now(timezone.utc)
        await self.flush_pending(now)
```

### 8.2 Mailbox (File-Based Queue)

The mailbox is a directory of JSON files representing undelivered results and
short-lived delivered tombstones awaiting execution-history reconciliation:

```
scheduler_store/
├── schedules.json
├── history.json
└── pending_delivery/            ← The mailbox
    ├── 2026-02-25T10:00:00_abc-123.json
    └── 2026-02-25T18:00:00_def-456.json
```

Each file:
```json
{
  "id": "uuid-here",
    "execution_record_id": "execution-uuid-here",
  "task_id": "abc-123",
  "task_name": "Daily AI News",
  "executed_at": "2026-02-25T09:57:32+08:00",
  "deliver_at": "2026-02-25T10:00:00+08:00",
  "result": "Here are today's top 10 trending AI news...",
  "delivered": false
}
```

**Lifecycle:**
1. Task finishes → result written to `pending_delivery/`.
2. If `deliver_at` is set (`deliver_at` mode), the file waits until that time.
3. On each `flush_pending()` (every 30s), ready files are pushed via WebSocket/webhook.
    Flushes are serialized in-process, and each file is atomically renamed to
    `.sending` before the first external await so overlapping loop, worker, or
    WebSocket-connect flushes cannot send the same item concurrently. Claim time
    is refreshed before the rename so an old queued file is not mistaken for a
    stale in-flight claim.
4. On WebSocket client connect, all pending files are flushed immediately.
5. If no client is connected and no webhook is configured, files remain on disk until the user reconnects or calls `GET /notifications`.
6. After a successful push, the file is rewritten with `delivered: true` before
    execution history is updated. This tombstone is excluded from notification
    results and prevents duplicate delivery.
7. Once the matching `ExecutionRecord` has `delivered` and `delivered_at`
    persisted, the tombstone is deleted. If history storage temporarily fails,
    later flushes retry only reconciliation, not user delivery.

Delivery is **at-least-once across process crashes**. A stale `.sending` claim
is recovered after five minutes; if a process dies after the receiver accepted
the result but before the delivered tombstone was written, recovery may resend
it. WebSocket and webhook payloads include a stable `delivery_id` so receivers
that require exactly-once presentation can deduplicate.

### 8.3 WebSocket Push (WebUI Integration)

When the user interacts via the WebUI, the browser maintains a persistent WebSocket connection. Scheduled task results appear as proactive assistant messages in the chat:

```
[10:00 AM — Assistant]
📬 [Scheduled Task: Daily AI News]

Here are today's top 10 trending AI news:
1. ...
```

**Conflict avoidance**: If the user is in the middle of an active conversation (an `agent.run()` is in progress), the delivery is **queued until idle** — the `_execution_lock` in `ExecutionEngine` ensures delivery messages are only pushed when the agent is not processing.

### 8.4 Webhook Callback

Optional per-task webhook URL. When set, the result is POSTed as JSON:

```bash
# Create a task with webhook delivery
curl -X POST http://localhost:8000/schedules \
  -d '{
    "name": "Daily AI News",
    "prompt": "Top 10 AI news today",
    "schedule": "0 10 * * *",
    "timing_mode": "deliver_at",
    "delivery_webhook": "https://hooks.slack.com/services/T.../B.../xxx"
  }'
```

The webhook receives:
```json
{
  "task_id": "abc-123",
  "task_name": "Daily AI News",
  "result": "Here are today's top 10...",
  "executed_at": "2026-02-25T09:57:32+08:00"
}
```

---

## 9. Timing Modes & Pre-Execution

### 9.1 Two Timing Modes

The `timing_mode` field controls how the cron schedule is interpreted:

| Mode | Cron time means | Behavior |
|------|----------------|----------|
| `execute_at` (default) | **Start** the task at this time | Scheduler fires `agent.run()` exactly at the cron time. Result delivered when finished. |
| `deliver_at` | **Deliver** the result at this time | Scheduler starts `agent.run()` *early* (subtracting estimated duration) so the result is ready by the cron time. Result is held and pushed at the scheduled time. |

### 9.2 How the LLM Chooses the Mode

The `create_schedule` tool includes `timing_mode` with a clear description so the LLM can infer intent:

```python
{
    "name": "timing_mode",
    "type": "string",
    "enum": ["execute_at", "deliver_at"],
    "description": (
        "How to interpret the schedule time. "
        "'execute_at': start the task AT the scheduled time "
        "(e.g., 'search at 10am', 'run this at 9pm'). "
        "'deliver_at': ensure the result is READY BY the scheduled time "
        "(e.g., 'send me news at 10am', 'have a report ready by 9am')."
    ),
    "default": "execute_at"
}
```

**Examples:**

```
User: "search for top AI news at 10am and give me a summary"
→ timing_mode = "execute_at"   (user wants the action to happen at 10am)

User: "send me a list of top AI news at 10am every morning"
→ timing_mode = "deliver_at"   (user wants to RECEIVE the result at 10am)
```

### 9.3 Pre-Execution Logic (deliver_at mode)

For `deliver_at` tasks, the scheduler calculates when to start execution:

```python
def calculate_start_time(task: ScheduledTask, scheduled_time: datetime,
                         default_lead: int = 300) -> datetime:
    """Calculate when to start execution for a deliver_at task.
    
    Args:
        task: The scheduled task
        scheduled_time: The cron-derived time (= desired delivery time)
        default_lead: Default lead time in seconds for first run (5 min)
    """
    if task.timing_mode == "execute_at":
        return scheduled_time  # No pre-execution
    
    # deliver_at mode: start early
    if task.avg_duration_seconds > 0:
        # Use historical average with 1.5x safety margin, capped at 15 min
        lead_time = min(task.avg_duration_seconds * 1.5, 15 * 60)
    else:
        # First run: no history yet — execute at scheduled time,
        # measure duration, and apply pre-execution from run #2 onward
        lead_time = 0
    
    return scheduled_time - timedelta(seconds=lead_time)
```

**Adaptive duration tracking** — updated after each execution:

```python
def update_duration_stats(task: ScheduledTask, actual_duration: float) -> None:
    """Update per-task duration statistics after execution."""
    task.last_duration_seconds = actual_duration
    
    if task.avg_duration_seconds == 0:
        # First run — use actual duration as the baseline
        task.avg_duration_seconds = actual_duration
    else:
        # Exponential moving average: 70% history, 30% recent
        task.avg_duration_seconds = (
            0.7 * task.avg_duration_seconds + 0.3 * actual_duration
        )
```

### 9.4 First-Run Behavior (deliver_at mode)

On the **first execution** of a `deliver_at` task, there's no duration history. The design uses a simple self-correcting approach:

1. **Run #1**: Execute at the scheduled cron time (no pre-execution). Deliver the result as soon as it finishes (a few minutes late). Measure `actual_duration`.
2. **Run #2+**: Use `avg_duration_seconds * 1.5` as lead time. The scheduler starts early, result is held until the cron time, then delivered on time.

This avoids guessing and self-calibrates within one run cycle. For a daily task, the user gets a slightly late delivery on day 1, and on-time delivery from day 2 onward.

### 9.5 End-to-End Example

```
User: "send me a summary of top 10 AI news at 10am every morning"

Agent: [Uses create_schedule tool]
→ Created "Daily AI News" (deliver_at mode)
  Schedule: 0 10 * * * (Asia/Shanghai)
  Timing: Results will be delivered at 10:00 AM CST

─── Day 1 (no history) ───
10:00:00  Scheduler fires agent.run()
10:02:15  Agent finishes (duration: 135s)
10:02:15  Result pushed to WebSocket immediately (2 min late)
          avg_duration = 135s

─── Day 2 (has history) ───
09:56:37  Scheduler fires agent.run()        ← 135s × 1.5 = 203s before 10:00
09:58:52  Agent finishes (duration: 135s)
09:58:52  Result held in pending_delivery/
10:00:00  flush_pending() pushes result      ← On time! ✓
          avg_duration = 0.7×135 + 0.3×135 = 135s

─── Day 3 (task got slower) ───
09:56:37  Scheduler fires agent.run()
09:59:47  Agent finishes (duration: 190s)
09:59:47  Result held
10:00:00  Pushed on time                    ← Still on time ✓
          avg_duration = 0.7×135 + 0.3×190 = 151.5s
          Next lead = 151.5 × 1.5 = 227s    ← Adapts!
```

---

## 10. Execution Flow

```
                    SchedulerManager._run_loop()
                              │
                              ▼
                     Every 30 seconds:
                              │
                    ┌─────────┼─────────────────────┐
                    │                               │
                    ▼                               ▼
          1. Check due tasks                2. Flush pending
                    │                        deliveries
          ┌─────────┴─────────┐                     │
          │                   │               deliver_at
          ▼                   ▼               time passed?
    No due tasks         Due task found         │
    (continue)                │             ┌───┴───┐
                              ▼             No     Yes
              Calculate start_time()        │       │
              (for deliver_at:              │    Push via
               cron_time - lead)            │    WS/webhook
                              │             │       │
                              ▼             └───────┘
                    ExecutionEngine.execute()
                              │
                ┌─────────────┼─────────────┐
                │             │             │
                ▼             ▼             ▼
          Reset context  Build prompt   Start timer
          (if "fresh")   (add metadata)
                │             │             │
                └─────────────┼─────────────┘
                              │
                              ▼
                    agent.run(prompt)
                              │
                    ┌─────────┴─────────┐
                    │                   │
                    ▼                   ▼
                Success              Error/Timeout
                    │                   │
                    ▼                   ▼
             Update duration       Store error
             stats (EMA)                │
                    │                   │
                    ▼                   │
            Queue for delivery          │
            (immediate or               │
             hold until                 │
             deliver_at time)           │
                    │                   │
                    └─────────┬─────────┘
                              │
                              ▼
                     Update task metadata:
                     - last_run_at
                     - next_run_at (using lead_time)
                     - run_count
                     - last_status
                     - avg_duration_seconds
                              │
                              ▼
                     Save to schedules.json
```

---

## 11. Concurrency and Safety

### 11.1 Single Execution Guarantee

By default, `scheduler_max_concurrent = 1`, meaning only one scheduled task runs at a time. If a task is still running when the next check occurs, it is skipped (status: `"skipped"`).

### 11.2 No Interference with Interactive Tasks

The scheduler uses the shared agent instance, usually through `agent.run()` for terminal text. To avoid conflicts:

- **Fresh context mode**: The scheduler saves and restores the agent's context before/after execution, so interactive conversations are not disrupted.
- **Lock mechanism**: An `asyncio.Lock` prevents simultaneous scheduled and interactive `agent.run()` calls from interleaving their message histories.

```python
class ExecutionEngine:
    def __init__(self, agent):
        self.agent = agent
        self._execution_lock = asyncio.Lock()
    
    async def execute(self, task):
        async with self._execution_lock:
            # Save current context
            saved_context = self.agent.context
            
            if task.context_mode == "fresh":
                self.agent.context = Context()
            
            try:
                result = await asyncio.wait_for(
                    self.agent.run(prompt),
                    timeout=task.timeout,
                )
            finally:
                # Restore context for interactive use
                self.agent.context = saved_context
```

### 11.3 Persistence Safety

File writes use atomic operations (write to temp file, then rename) to prevent corruption if the process crashes mid-write.

---

## 12. Dependencies

Add to `requirements.txt`:
```
croniter>=1.3.0
tzlocal>=5.0
aiohttp>=3.9.0
```

- `croniter` — lightweight cron expression parser; no transitive dependencies.
- `tzlocal` — detects the host OS timezone (reads `/etc/localtime`, `timedatectl`, or Windows registry). Falls back to `UTC` on failure. Python 3.9+ ships `zoneinfo` in the stdlib, so no `pytz` needed.
- `aiohttp` — async HTTP client for webhook POST delivery. Already a common transitive dependency; zero extra weight if already installed.

---

## 13. Example Usage

### 13.1 Via API

```bash
# Create a recurring task
curl -X POST http://localhost:8000/schedules \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Morning Briefing",
    "prompt": "Search for today'\''s top 5 tech news headlines and summarize them.",
    "schedule": "0 9 * * 1-5",
    "timezone": "America/New_York",
    "timing_mode": "deliver_at",
    "description": "Weekday morning tech news"
  }'

# List all schedules
curl http://localhost:8000/schedules

# Check execution history
curl http://localhost:8000/schedules/abc-123/history

# Manually trigger a run
curl -X POST http://localhost:8000/schedules/abc-123/run

# Disable a schedule
curl -X POST http://localhost:8000/schedules/abc-123/toggle
```

### 13.2 Via Agent (Conversational)

A user can ask the agent to create schedules during a conversation:

```
User: "Schedule a task to check the Bitcoin price every hour and save it to a file."

Agent: I'll create that schedule for you.
[Uses create_schedule tool]
→ Created schedule "Bitcoin Price Check" with cron "0 * * * *" (Asia/Shanghai)
  Next run: 2026-02-25T12:00:00 CST

User: "Show me my scheduled tasks."

Agent: [Uses list_schedules tool]
→ You have 1 scheduled task:
  1. Bitcoin Price Check — every hour — enabled — last run: never
```

### 13.3 Via CLI

```bash
# Start the scheduler standalone
python -m copanion.main --scheduler

# Or with the API server (scheduler auto-starts if enabled)
python -m copanion.main --api
```

---

## 14. Error Handling

| Scenario | Behavior |
|----------|----------|
| Agent.run() raises exception | Record error in history, continue to next iteration |
| Task exceeds timeout | Cancel via `asyncio.wait_for`, record as "timeout" |
| Invalid cron expression | Reject at creation time with validation error |
| JSON file corrupted | Log error, attempt to recover from backup file |
| Server restart | Scheduler reloads schedules from disk, recalculates next_run_at |
| Overlapping runs | Skip execution, record as "skipped" |
| WebSocket push fails | Keep in mailbox, retry on next flush or client reconnect |
| Webhook POST fails | Log warning, keep in mailbox for retry on next flush |
| deliver_at result finished late | Deliver immediately (best-effort; no point holding) |

---

## 15. Future Enhancements

- **Email delivery**: Send results via SMTP (requires `scheduler_smtp_*` settings).
- **Result storage**: Save full agent output to files (not just 500-char summary).
- **Task chains**: Run Task B after Task A completes successfully.
- **UI integration**: Schedule management + notification panel in the web UI.
- **Distributed scheduling**: Redis-backed scheduler for multi-instance deployments.
- **DST stagger window**: Add a configurable stagger window for top-of-hour cron expressions to spread load.
- **Configurable first-run lead time**: Allow users to set an explicit lead time for the first `deliver_at` run instead of waiting for calibration.
- **Delivery receipts**: Track whether the user actually saw/read a pushed result.
