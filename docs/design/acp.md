# ACP (Agent Communication Protocol) Support

The copanion server exposes [ACP v0.2.0](https://agentcommunicationprotocol.dev/)
endpoints alongside its existing REST/WebSocket API.  All original endpoints
(`/run`, `/ws`, `/health`, `/tools`, `/schedules`, …) are unchanged; the ACP
layer is purely additive.

## Quick start

The standard source installation includes the required SSE dependency:

```bash
python -m pip install -e .
copanion serve --host 127.0.0.1 --port 8000
```

The ACP endpoints are now available at `http://localhost:8000`.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/ping` | Health ping (returns `{}`) |
| GET | `/agents` | Agent discovery — lists available agents |
| GET | `/agents/{name}` | Agent manifest for the named agent |
| POST | `/runs` | Create a run (sync / async / stream) |
| GET | `/runs/{run_id}` | Poll run status |
| POST | `/runs/{run_id}` | Resume an awaiting run (not yet implemented) |
| POST | `/runs/{run_id}/cancel` | Cancel a running task |
| GET | `/runs/{run_id}/events` | List events emitted by a run |
| GET | `/session/{session_id}` | Session descriptor (minimal stub) |

## Usage examples

### Discover the agent

```bash
curl http://localhost:8000/agents
```

### Synchronous run

```bash
curl -X POST http://localhost:8000/runs \
  -H "Content-Type: application/json" \
  -d '{
    "agent_name": "copanion",
    "input": [
      {
        "role": "user",
        "parts": [{"content": "What is the capital of France?", "content_type": "text/plain"}]
      }
    ]
  }'
```

The response is a `Run` object. Successful work has `status: "completed"`.
Blocked or otherwise unsuccessful best-effort work has `status: "failed"` but
may still include useful partial output in `output[0].parts[0].content`.

### Asynchronous run (fire-and-poll)

```bash
# 1. Create the run
curl -X POST http://localhost:8000/runs \
  -H "Content-Type: application/json" \
  -d '{
    "agent_name": "copanion",
    "mode": "async",
    "input": [
      {
        "role": "user",
        "parts": [{"content": "Summarise https://example.com", "content_type": "text/plain"}]
      }
    ]
  }'
# → 202 with {"run_id": "<uuid>", "status": "created", ...}

# 2. Poll until terminal
curl http://localhost:8000/runs/<run_id>

# 3. Cancel if needed
curl -X POST http://localhost:8000/runs/<run_id>/cancel
```

### Streaming run (SSE)

```bash
curl -N -X POST http://localhost:8000/runs \
  -H "Content-Type: application/json" \
  -d '{
    "agent_name": "copanion",
    "mode": "stream",
    "input": [
      {
        "role": "user",
        "parts": [{"content": "Search for recent AI news", "content_type": "text/plain"}]
      }
    ]
  }'
```

Events arrive as Server-Sent Events (SSE):

```
data: {"type": "run.created", "run": {...}}
data: {"type": "run.in-progress", "run": {...}}
data: {"type": "message.created", "message": {...}}
data: {"type": "message.part", "part": {"metadata": {"kind": "trajectory", ...}}}
data: {"type": "message.part", "part": {"content": "Here is a summary...", ...}}
data: {"type": "message.completed", "message": {...}}
data: {"type": "run.completed", "run": {...}}
```

An unsuccessful best-effort terminal emits `run.failed` instead of
`run.completed`; message content may still be present.

### Python client (using acp-sdk)

```python
import asyncio
from acp_sdk.client import Client
from acp_sdk.models import Message, MessagePart

async def main():
    async with Client(base_url="http://localhost:8000") as client:
        run = await client.run_sync(
            agent="copanion",
            input=[Message(parts=[MessagePart(content="Hello!", content_type="text/plain")])],
        )
        print(run.output)

asyncio.run(main())
```

## Data model

The ACP layer uses the standard ACP message format:

```json
{
  "role": "user",
  "parts": [
    {"content_type": "text/plain", "content": "Hello!"}
  ]
}
```

Agent responses include trajectory metadata for tool calls and reasoning steps,
following the ACP `TrajectoryMetadata` schema.

## Run lifecycle

```
created → in-progress → completed
                       → failed
                       → awaiting → (resume) → in-progress
       → cancelling   → cancelled
```

Runs are stored in memory with a configurable TTL (default 1 hour) and max count
(default 1000).  They are not persisted across server restarts.

The ACP adapter consumes the agent terminal event's explicit `success` and
`reason`. It must not infer success merely because the core event type is
`final_result`. Terminal telemetry is retained with the run event stream.

## Compatibility

- **Existing endpoints**: Completely unaffected.
- **CLI mode**: No changes.
- **Channel integrations**: (Feishu, Teams) — no changes.
- **Agent core**: The ACP routes use the same `Agent.run_events()` event stream
  as the existing `/run` and `/ws` endpoints. `agent.run()` and
  `agent.run_stream()` remain compatibility wrappers over that stream.
