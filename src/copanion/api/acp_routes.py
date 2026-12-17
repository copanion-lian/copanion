"""ACP (Agent Communication Protocol) v0.2.0 REST endpoints.

Provides a FastAPI router that implements the ACP specification on top of
the existing copanion core.  All existing endpoints remain untouched;
these are purely additive.

Endpoints:
    GET  /ping                   — health ping
    GET  /agents                 — agent discovery
    GET  /agents/{name}          — agent manifest
    POST /runs                   — create a run (sync / async / stream)
    GET  /runs/{run_id}          — poll run status
    POST /runs/{run_id}          — resume an awaiting run (stub)
    POST /runs/{run_id}/cancel   — cancel a run
    GET  /runs/{run_id}/events   — list run events
    GET  /session/{session_id}   — get session descriptor (stub)
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from loguru import logger
from sse_starlette.sse import EventSourceResponse

from copanion.api.acp_models import (
    ACPError,
    ACPErrorCode,
    AgentManifest,
    AgentMetadata,
    AgentsListResponse,
    Capability,
    ErrorEvent,
    GenericEvent,
    Message,
    MessageCompletedEvent,
    MessageCreatedEvent,
    MessagePart,
    MessagePartEvent,
    Run,
    RunCompletedEvent,
    RunCreateRequest,
    RunCreatedEvent,
    RunEventsListResponse,
    RunFailedEvent,
    RunCancelledEvent,
    RunInProgressEvent,
    RunMode,
    RunResumeRequest,
    RunStatus,
    Session,
    TrajectoryMetadata,
)
from copanion.api.acp_run_store import RunStore

# ─── Module-level singleton ─────────────────────────────────────────────

_run_store = RunStore()

AGENT_NAME = "copanion"

AGENT_MANIFEST = AgentManifest(
    name=AGENT_NAME,
    description=(
        "Generalist AI agent with web browsing, code execution, "
        "file management, and search tools"
    ),
    input_content_types=["text/plain"],
    output_content_types=["text/plain", "image/png"],
    metadata=AgentMetadata(
        programming_language="Python",
        framework="copanion",
        capabilities=[
            Capability(name="Web Browsing", description="Browse and interact with websites"),
            Capability(name="Code Execution", description="Run Python and shell commands"),
            Capability(name="File Management", description="Read, write, and process files"),
            Capability(name="Web Search", description="Search the internet"),
        ],
        tags=["Chat", "Researcher", "Code"],
    ),
)


# ─── Helpers ────────────────────────────────────────────────────────────

def _get_agent(request: Request):
    """Retrieve the bootstrapped agent from shared state, or raise 503."""
    shared = request.app.state.shared
    components = shared.get("components")
    agent = components.agent if components else None
    if agent is None:
        raise HTTPException(status_code=503, detail="Agent not initialized")
    return agent


def _extract_text(messages: List[Message]) -> str:
    """Flatten ACP messages into a single text task string."""
    parts: List[str] = []
    for msg in messages:
        for part in msg.parts:
            if part.content_url is not None:
                raise HTTPException(
                    status_code=400,
                    detail="content_url is not supported; provide text inline via 'content'",
                )
            if part.content and part.content_type.startswith("text/"):
                parts.append(part.content)
    return "\n".join(parts)


def _wrap_output(text: str) -> List[Message]:
    """Wrap a plain-text result into a single ACP Message."""
    now = datetime.now(timezone.utc)
    return [
        Message(
            role=f"agent/{AGENT_NAME}",
            parts=[MessagePart(content_type="text/plain", content=text)],
            created_at=now,
            completed_at=now,
        )
    ]


def _agent_event_to_trajectory(event: Dict[str, Any]) -> Optional[MessagePart]:
    """Convert an internal agent stream event into an ACP trajectory MessagePart."""
    etype = event.get("type")
    if etype == "thinking":
        return MessagePart(
            content_type="text/plain",
            content="",
            metadata=TrajectoryMetadata(message=event.get("content", "")),
        )
    if etype == "human_response":
        return MessagePart(
            content_type="text/plain",
            content=str(event.get("content") or ""),
        )
    if etype == "tool_start":
        # `deep_think` runs a separate deliberation pass; suppress the start row
        # (the memo is surfaced on tool_result as a reasoning/thought part).
        if event.get("tool_name") == "deep_think":
            return None
        return MessagePart(
            content_type="text/plain",
            content="",
            metadata=TrajectoryMetadata(
                tool_name=event.get("tool_name"),
                tool_input=event.get("tool_input"),
            ),
        )
    if etype in {"tool_result", "tool_error"}:
        # The `deep_think` result is a planning memo (model reasoning), not a
        # normal tool output: surface it as a thought part so the frontend
        # renders a muted/collapsible reasoning block.
        if etype == "tool_result" and event.get("tool_name") == "deep_think":
            memo = str(event.get("output", "") or "")
            return MessagePart(
                content_type="text/plain",
                content="",
                metadata=TrajectoryMetadata(message=memo, thought=True),
            )
        tool_output = {
            "output": event.get("output", ""),
            "success": event.get("success", etype == "tool_result"),
        }
        if event.get("failure_class"):
            tool_output["failure_class"] = event["failure_class"]
        if event.get("guidance"):
            tool_output["guidance"] = event["guidance"]
        return MessagePart(
            content_type="text/plain",
            content="",
            metadata=TrajectoryMetadata(
                tool_name=event.get("tool_name"),
                tool_output=tool_output,
            ),
        )
    return None


def _record_progress_delivery(
    agent: Any,
    event: Dict[str, Any],
    *,
    status: str,
    run_id: UUID,
) -> None:
    if not event.get("report_id"):
        return
    reporter = getattr(agent, "_progress_reporter", None)
    if reporter is not None:
        reporter.record_delivery(
            event,
            status=status,
            details={"run_id": str(run_id)},
        )


# ─── Execute helpers ────────────────────────────────────────────────────

async def _execute_sync(agent, run: Run, task: str) -> Run:
    """Blocking (from the HTTP perspective) execution → completed Run."""
    await _run_store.update_status(run.run_id, RunStatus.IN_PROGRESS)
    await _run_store.add_event(
        run.run_id,
        RunInProgressEvent(run=run).model_dump(mode="json"),
    )
    try:
        result = ""
        terminal_seen = False
        terminal_success = False
        terminal_reason = ""
        cancelled = False
        async for event in agent.run_stream(task):
            event_type = event.get("type")
            if event_type == "human_response":
                part = _agent_event_to_trajectory(event)
                if part is not None:
                    stored = MessagePartEvent(part=part)
                    await _run_store.add_event(
                        run.run_id,
                        stored.model_dump(mode="json"),
                    )
                    _record_progress_delivery(
                        agent,
                        event,
                        status="acp_event_stored",
                        run_id=run.run_id,
                    )
            elif event_type == "final_result":
                terminal_seen = True
                result = str(event.get("content") or "")
                terminal_success = bool(event.get("success", False))
                terminal_reason = str(event.get("reason") or "")
            elif event_type == "aborted":
                terminal_seen = True
                cancelled = True
            elif event_type == "error":
                raise RuntimeError(str(event.get("message") or "Agent execution failed"))
        if cancelled:
            await _run_store.update_status(run.run_id, RunStatus.CANCELLED)
            await _run_store.add_event(
                run.run_id,
                RunCancelledEvent(
                    run=await _run_store.get_run(run.run_id)
                ).model_dump(mode="json"),
            )
            return await _run_store.get_run(run.run_id)
        if not terminal_seen:
            raise RuntimeError("Agent execution ended without a terminal event")
        if not terminal_success:
            error = ACPError(
                code=ACPErrorCode.SERVER_ERROR,
                message=(
                    terminal_reason
                    or "Agent execution returned an unsuccessful result"
                ),
                data={"best_effort_result": result},
            )
            await _run_store.update_status(
                run.run_id,
                RunStatus.FAILED,
                output=_wrap_output(result),
                error=error,
            )
            await _run_store.add_event(
                run.run_id,
                RunFailedEvent(
                    run=await _run_store.get_run(run.run_id)
                ).model_dump(mode="json"),
            )
            return await _run_store.get_run(run.run_id)
        output = _wrap_output(result)
        await _run_store.update_status(run.run_id, RunStatus.COMPLETED, output=output)
        await _run_store.add_event(
            run.run_id,
            RunCompletedEvent(run=await _run_store.get_run(run.run_id)).model_dump(mode="json"),
        )
    except Exception as exc:
        err = ACPError(code=ACPErrorCode.SERVER_ERROR, message=str(exc))
        await _run_store.update_status(run.run_id, RunStatus.FAILED, error=err)
        await _run_store.add_event(
            run.run_id,
            RunFailedEvent(run=await _run_store.get_run(run.run_id)).model_dump(mode="json"),
        )
    return await _run_store.get_run(run.run_id)


async def _execute_async_bg(agent, run: Run, task: str) -> None:
    """Background coroutine for ``mode=async``."""
    await _run_store.update_status(run.run_id, RunStatus.IN_PROGRESS)
    await _run_store.add_event(
        run.run_id,
        RunInProgressEvent(run=run).model_dump(mode="json"),
    )
    try:
        result = ""
        terminal_seen = False
        terminal_success = False
        terminal_reason = ""
        async for event in agent.run_stream(task):
            if _run_store.is_cancelled(run.run_id):
                agent.abort()
                break
            event_type = event.get("type")
            if event_type == "human_response":
                part = _agent_event_to_trajectory(event)
                if part is not None:
                    stored = MessagePartEvent(part=part)
                    await _run_store.add_event(
                        run.run_id,
                        stored.model_dump(mode="json"),
                    )
                    _record_progress_delivery(
                        agent,
                        event,
                        status="acp_event_stored",
                        run_id=run.run_id,
                    )
            elif event_type == "final_result":
                terminal_seen = True
                result = str(event.get("content") or "")
                terminal_success = bool(event.get("success", False))
                terminal_reason = str(event.get("reason") or "")
            elif event_type == "aborted":
                terminal_seen = True
                terminal_reason = "aborted"
                await _run_store.request_cancel(run.run_id)
                break
            elif event_type == "error":
                raise RuntimeError(str(event.get("message") or "Agent execution failed"))
        if _run_store.is_cancelled(run.run_id):
            await _run_store.update_status(run.run_id, RunStatus.CANCELLED)
            await _run_store.add_event(
                run.run_id,
                RunCancelledEvent(run=await _run_store.get_run(run.run_id)).model_dump(mode="json"),
            )
            return
        if not terminal_seen:
            raise RuntimeError("Agent execution ended without a terminal event")
        if not terminal_success:
            error = ACPError(
                code=ACPErrorCode.SERVER_ERROR,
                message=(
                    terminal_reason
                    or "Agent execution returned an unsuccessful result"
                ),
                data={"best_effort_result": result},
            )
            await _run_store.update_status(
                run.run_id,
                RunStatus.FAILED,
                output=_wrap_output(result),
                error=error,
            )
            await _run_store.add_event(
                run.run_id,
                RunFailedEvent(
                    run=await _run_store.get_run(run.run_id)
                ).model_dump(mode="json"),
            )
            return
        output = _wrap_output(result)
        await _run_store.update_status(run.run_id, RunStatus.COMPLETED, output=output)
        await _run_store.add_event(
            run.run_id,
            RunCompletedEvent(run=await _run_store.get_run(run.run_id)).model_dump(mode="json"),
        )
    except asyncio.CancelledError:
        await _run_store.update_status(run.run_id, RunStatus.CANCELLED)
        await _run_store.add_event(
            run.run_id,
            RunCancelledEvent(run=await _run_store.get_run(run.run_id)).model_dump(mode="json"),
        )
    except Exception as exc:
        err = ACPError(code=ACPErrorCode.SERVER_ERROR, message=str(exc))
        await _run_store.update_status(run.run_id, RunStatus.FAILED, error=err)
        await _run_store.add_event(
            run.run_id,
            RunFailedEvent(run=await _run_store.get_run(run.run_id)).model_dump(mode="json"),
        )


async def _stream_generator(agent, run: Run, task: str):
    """Async generator that yields SSE ``data:`` payloads."""
    # run.created
    await _run_store.add_event(
        run.run_id,
        RunCreatedEvent(run=run).model_dump(mode="json"),
    )
    yield json.dumps(RunCreatedEvent(run=run).model_dump(mode="json"))

    # run.in-progress
    await _run_store.update_status(run.run_id, RunStatus.IN_PROGRESS)
    updated = await _run_store.get_run(run.run_id)
    await _run_store.add_event(
        run.run_id,
        RunInProgressEvent(run=updated).model_dump(mode="json"),
    )
    yield json.dumps(RunInProgressEvent(run=updated).model_dump(mode="json"))

    # message.created (start of the response message)
    response_msg = Message(
        role=f"agent/{AGENT_NAME}",
        parts=[MessagePart(content_type="text/plain", content="")],
        created_at=datetime.now(timezone.utc),
    )
    msg_created_evt = MessageCreatedEvent(message=response_msg)
    await _run_store.add_event(run.run_id, msg_created_evt.model_dump(mode="json"))
    yield json.dumps(msg_created_evt.model_dump(mode="json"))

    final_content = ""
    terminal_success = None
    terminal_reason = None
    try:
        async for event in agent.run_stream(task):
            if _run_store.is_cancelled(run.run_id):
                agent.abort()
                break

            etype = event.get("type")

            # Trajectory events
            traj_part = _agent_event_to_trajectory(event)
            if traj_part:
                evt = MessagePartEvent(part=traj_part)
                await _run_store.add_event(run.run_id, evt.model_dump(mode="json"))
                if etype == "human_response":
                    _record_progress_delivery(
                        agent,
                        event,
                        status="acp_stream_yielded",
                        run_id=run.run_id,
                    )
                yield json.dumps(evt.model_dump(mode="json"))

            # Final result
            if etype == "final_result":
                final_content = event.get("content", "")
                terminal_success = bool(event.get("success", False))
                terminal_reason = str(event.get("reason") or "")
                text_part = MessagePart(content_type="text/plain", content=final_content)
                evt = MessagePartEvent(part=text_part)
                await _run_store.add_event(run.run_id, evt.model_dump(mode="json"))
                yield json.dumps(evt.model_dump(mode="json"))

            # Error
            if etype == "error":
                terminal_success = False
                terminal_reason = str(event.get("reason") or "error")
                err = ACPError(code=ACPErrorCode.SERVER_ERROR, message=event.get("message", ""))
                evt = ErrorEvent(error=err)
                await _run_store.add_event(run.run_id, evt.model_dump(mode="json"))
                yield json.dumps(evt.model_dump(mode="json"))

    except asyncio.CancelledError:
        pass
    except Exception as exc:
        err = ACPError(code=ACPErrorCode.SERVER_ERROR, message=str(exc))
        evt = ErrorEvent(error=err)
        await _run_store.add_event(run.run_id, evt.model_dump(mode="json"))
        yield json.dumps(evt.model_dump(mode="json"))

    # message.completed
    response_msg.parts = [MessagePart(content_type="text/plain", content=final_content)]
    response_msg.completed_at = datetime.now(timezone.utc)
    msg_completed_evt = MessageCompletedEvent(message=response_msg)
    await _run_store.add_event(run.run_id, msg_completed_evt.model_dump(mode="json"))
    yield json.dumps(msg_completed_evt.model_dump(mode="json"))

    # Terminal run event
    if _run_store.is_cancelled(run.run_id):
        await _run_store.update_status(run.run_id, RunStatus.CANCELLED)
        terminal_run = await _run_store.get_run(run.run_id)
        evt = RunCancelledEvent(run=terminal_run)
    elif terminal_success is False:
        error = ACPError(
            code=ACPErrorCode.SERVER_ERROR,
            message=terminal_reason or "agent reported unsuccessful completion",
            data={"best_effort_result": final_content},
        )
        await _run_store.update_status(
            run.run_id,
            RunStatus.FAILED,
            output=_wrap_output(final_content),
            error=error,
        )
        terminal_run = await _run_store.get_run(run.run_id)
        evt = RunFailedEvent(run=terminal_run)
    else:
        output = _wrap_output(final_content)
        await _run_store.update_status(run.run_id, RunStatus.COMPLETED, output=output)
        terminal_run = await _run_store.get_run(run.run_id)
        evt = RunCompletedEvent(run=terminal_run)

    await _run_store.add_event(run.run_id, evt.model_dump(mode="json"))
    yield json.dumps(evt.model_dump(mode="json"))


# ─── Router factory ─────────────────────────────────────────────────────

def create_acp_router() -> APIRouter:
    """Return a FastAPI router implementing ACP v0.2.0 endpoints."""

    router = APIRouter(tags=["ACP"])

    # ── Ping ────────────────────────────────────────────────────────

    @router.get("/ping")
    async def ping():
        return {}

    # ── Agent discovery ─────────────────────────────────────────────

    @router.get("/agents", response_model=AgentsListResponse)
    async def list_agents(limit: int = 10, offset: int = 0):
        agents = [AGENT_MANIFEST]
        sliced = agents[offset : offset + limit]
        return AgentsListResponse(agents=sliced)

    @router.get("/agents/{name}", response_model=AgentManifest)
    async def get_agent(name: str):
        if name != AGENT_NAME:
            raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
        return AGENT_MANIFEST

    # ── Create run ──────────────────────────────────────────────────

    @router.post("/runs")
    async def create_run(body: RunCreateRequest, request: Request):
        if body.agent_name != AGENT_NAME:
            raise HTTPException(
                status_code=404,
                detail=f"Agent '{body.agent_name}' not found",
            )

        agent = _get_agent(request)
        task = _extract_text(body.input)
        if not task.strip():
            raise HTTPException(status_code=400, detail="No text content in input messages")

        mode = body.mode or RunMode.SYNC
        run = await _run_store.create_run(
            agent_name=body.agent_name,
            session_id=body.session_id,
        )

        logger.info(f"ACP run created: {run.run_id} mode={mode.value} task={task[:80]}")

        # ── Sync ────────────────────────────────────────────────────
        if mode == RunMode.SYNC:
            completed_run = await _execute_sync(agent, run, task)
            return JSONResponse(
                content=completed_run.model_dump(mode="json"),
                status_code=200,
            )

        # ── Async ───────────────────────────────────────────────────
        if mode == RunMode.ASYNC:
            bg_task = asyncio.create_task(_execute_async_bg(agent, run, task))
            await _run_store.set_task(run.run_id, bg_task)
            return JSONResponse(
                content=run.model_dump(mode="json"),
                status_code=202,
            )

        # ── Stream ──────────────────────────────────────────────────
        if mode == RunMode.STREAM:
            return EventSourceResponse(
                _stream_generator(agent, run, task),
                media_type="text/event-stream",
            )

    # ── Get run status ──────────────────────────────────────────────

    @router.get("/runs/{run_id}", response_model=Run)
    async def get_run(run_id: UUID):
        run = await _run_store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return run

    # ── Resume run (stub — await not implemented yet) ───────────────

    @router.post("/runs/{run_id}")
    async def resume_run(run_id: UUID, body: RunResumeRequest):
        if body.run_id != run_id:
            raise HTTPException(
                status_code=400,
                detail=f"Path run_id ({run_id}) does not match body run_id ({body.run_id})",
            )
        run = await _run_store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.status != RunStatus.AWAITING:
            raise HTTPException(
                status_code=400,
                detail=f"Run is not awaiting (status={run.status.value})",
            )
        raise HTTPException(status_code=501, detail="Await/resume not implemented yet")

    # ── Cancel run ──────────────────────────────────────────────────

    @router.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: UUID, request: Request):
        run = await _run_store.request_cancel(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        # Always signal abort on the agent so stream-mode runs (which may not
        # have a background task) are also interrupted promptly.
        agent = _get_agent(request)
        agent.abort()
        # If there's a background task for an async run, cancel the coroutine so
        # it can exit and the run status can transition to cancelled reliably.
        bg = _run_store.get_task(run_id)
        if bg and not bg.done():
            bg.cancel()
        return JSONResponse(content=run.model_dump(mode="json"), status_code=202)

    # ── List run events ─────────────────────────────────────────────

    @router.get("/runs/{run_id}/events", response_model=RunEventsListResponse)
    async def list_run_events(run_id: UUID):
        run = await _run_store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        events = await _run_store.get_events(run_id)
        return RunEventsListResponse(events=events)

    # ── Session (minimal stub) ──────────────────────────────────────

    @router.get("/session/{session_id}", response_model=Session)
    async def get_session(session_id: UUID):
        return Session(id=session_id, history=[], state=None)

    return router
