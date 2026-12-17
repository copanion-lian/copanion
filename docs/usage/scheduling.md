# Scheduled tasks

Copanion can run recurring or one-time tasks while its scheduler process is
running. Schedules are persisted on disk and can be managed through conversation
or the HTTP API.

## Enable and run

Set the scheduler options in `.env`:

```env
SCHEDULER_ENABLED=true
SCHEDULER_TIMEZONE=America/New_York
```

Use an IANA timezone such as `Asia/Shanghai`, `Europe/London`, or
`America/New_York`. The scheduler is disabled by default. When enabled, it starts
with the API server:

```bash
copanion serve --host 127.0.0.1 --port 8000
```

For a standalone scheduler process:

```bash
copanion scheduler
```

Keep the process running for schedules to execute. A completed `copanion run`
command does not leave a persistent scheduler behind. Use one scheduler process
per schedule store.

## Create and manage tasks

In a conversation, state the task, timing, and timezone:

> Every weekday at 9:00 AM America/New_York, summarize the new papers matching
> my saved research topic and save the summary in my workspace.

You can also ask to list schedules, change a task, or disable it. Results are
saved in execution history; configured delivery channels can notify you.

There are two timing modes:

| Mode | Behavior |
| --- | --- |
| `execute_at` | Start the task at its scheduled time. |
| `deliver_at` | Estimate how early to start from previous execution durations, then hold early results until the requested delivery time. |

`deliver_at` is best effort. A first run has no duration history, and a slower
run can finish after the requested time. Choose `execute_at` when the action
itself should begin at the specified time.

## HTTP API

With the API server running, manage schedules through these endpoints:

| Endpoint | Action |
| --- | --- |
| `GET /schedules` | List tasks. |
| `POST /schedules` | Create a task. |
| `GET /schedules/{task_id}` | Inspect a task. |
| `PUT /schedules/{task_id}` | Update a task. |
| `DELETE /schedules/{task_id}` | Delete a task. |
| `POST /schedules/{task_id}/toggle` | Enable or disable a task. |
| `GET /schedules/{task_id}/history` | Read execution history. |
| `POST /schedules/{task_id}/run` | Trigger a run now. |

Use `http://127.0.0.1:8000/docs` for current request fields. Configuration keys,
including storage and concurrency limits, are listed in
[.env.example](../../.env.example). See [Scheduler design](../design/scheduler.md)
for timing, persistence, and delivery behavior.
