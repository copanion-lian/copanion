"""Tests for the per-task cost budget (Budget & Policy / Phase 4b).

Covers:
- the ``set_cost_budget`` tool (per-task + persistent intent),
- the cascade resolution (preference > config default),
- the BudgetMeter accumulator + guard thresholds + mid-task re-cap,
- BudgetResolver protocol conformance,
- ExecutionContext.child() sharing the meter with subagents.
"""

import json

import pytest

from copanion.contracts import BudgetResolver
from copanion.core.budget import (
    BudgetSlice,
    BudgetMeter,
    TaskBudget,
    cost_of_usage,
)
from copanion.core.execution_context import ExecutionContext
from copanion.tools.budget_tool import SetCostBudgetTool


# ── set_cost_budget tool ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tool_sets_this_task_budget_via_live_meter():
    meter = BudgetMeter(ceiling_usd=0.0)  # starts unlimited/disabled
    controller = _controller(default=200.0, prefs=_FakePrefs())
    tool = SetCostBudgetTool(get_meter=lambda: meter, controller=controller)

    out = json.loads(await tool.execute(amount_usd=50, scope="this_task"))
    assert out["status"] == "ok"
    assert out["amount_usd"] == 50.0
    assert out["applied_to_current_task"] is True
    assert out["persisted_for_future_tasks"] is False
    # Live meter is now capped + enabled for the current task.
    assert meter.ceiling_usd == 50.0
    assert meter.enabled


@pytest.mark.asyncio
async def test_tool_persists_all_future_tasks_and_caps_current():
    prefs = _FakePrefs()
    meter = BudgetMeter(ceiling_usd=0.0)
    controller = _controller(default=200.0, prefs=prefs)
    tool = SetCostBudgetTool(get_meter=lambda: meter, controller=controller)

    out = json.loads(await tool.execute(amount_usd=30, scope="all_future_tasks"))
    assert out["persisted_for_future_tasks"] is True
    assert out["applied_to_current_task"] is True
    # Persisted preference is now resolvable by future tasks via the cascade.
    assert prefs.get("max_task_cost_usd") == 30.0
    assert controller.resolve_ceiling() == 30.0
    # Current task's live meter is capped immediately too.
    assert meter.ceiling_usd == 30.0


@pytest.mark.asyncio
async def test_tool_zero_amount_removes_cap():
    meter = BudgetMeter(ceiling_usd=50.0)
    controller = _controller(default=200.0, prefs=_FakePrefs())
    tool = SetCostBudgetTool(get_meter=lambda: meter, controller=controller)

    out = json.loads(await tool.execute(amount_usd=0, scope="this_task"))
    assert out["unlimited"] is True
    assert meter.ceiling_usd == 0.0
    assert not meter.enabled


@pytest.mark.asyncio
async def test_tool_defaults_scope_and_rejects_bad_amount():
    meter = BudgetMeter(ceiling_usd=0.0)
    controller = _controller(default=200.0, prefs=_FakePrefs())
    tool = SetCostBudgetTool(get_meter=lambda: meter, controller=controller)

    # Missing scope defaults to this_task.
    out = json.loads(await tool.execute(amount_usd=10))
    assert out["scope"] == "this_task"
    # Non-numeric amount is rejected without mutating the meter.
    err = json.loads(await tool.execute(amount_usd="lots"))
    assert err["status"] == "error"
    assert meter.ceiling_usd == 10.0


# ── Meter ────────────────────────────────────────────────────────────────

def test_meter_accumulates_and_thresholds():
    m = BudgetMeter(ceiling_usd=10.0, hard_stop_multiplier=1.1)
    assert m.enabled
    assert not m.would_exceed()
    assert m.remaining() == 10.0

    m.add(4.0)
    assert m.remaining() == 6.0
    assert not m.would_exceed()
    assert m.would_exceed(next_call_estimate=7.0)  # 4 + 7 >= 10

    m.add(6.0)  # spent = 10.0
    assert m.would_exceed()           # spent >= ceiling
    assert not m.is_hard_exceeded()   # 10 < 11

    m.add(1.5)  # spent = 11.5
    assert m.is_hard_exceeded()       # 11.5 >= 11.0


def test_meter_update_ceiling_recaps_midtask():
    m = BudgetMeter(ceiling_usd=0.0)  # unlimited/disabled
    assert not m.enabled
    m.add(5.0)  # already spent $5 with no cap
    m.update_ceiling(10.0)
    assert m.enabled
    assert m.ceiling_usd == 10.0
    assert m.spent_usd == 5.0          # spend preserved across the re-cap
    assert m.remaining() == 5.0
    # Lowering below spend trips the guard immediately.
    m.update_ceiling(4.0)
    assert m.would_exceed()
    # Zero removes the cap again.
    m.update_ceiling(0.0)
    assert not m.enabled
    assert not m.would_exceed()


def test_meter_disabled_when_ceiling_nonpositive():
    m = BudgetMeter(ceiling_usd=0.0)
    assert not m.enabled
    m.add(1000.0)
    assert not m.would_exceed()
    assert not m.is_hard_exceeded()
    assert m.remaining() == float("inf")
    assert m.snapshot()["remaining"] == -1.0


def test_budget_slice_reserves_parent_budget_and_delegates_spend_once():
    parent = BudgetMeter(ceiling_usd=20.0)
    parent.add(2.0)
    first = BudgetSlice.from_remaining_fraction(parent, 0.25)
    second = BudgetSlice.from_remaining_fraction(parent, 0.25)

    assert first.ceiling_usd == 4.5
    assert second.ceiling_usd == 4.5
    first.add(3.0)
    second.add(1.0)

    assert first.spent_usd == 3.0
    assert second.spent_usd == 1.0
    assert parent.spent_usd == 6.0
    assert not first.would_exceed()
    first.add(1.5)
    assert first.would_exceed()
    assert not second.would_exceed()


def test_budget_slice_still_honors_global_parent_ceiling():
    parent = BudgetMeter(ceiling_usd=10.0)
    child = BudgetSlice.from_remaining_fraction(parent, 0.8)
    parent.add(9.5)

    assert child.spent_usd == 0.0
    assert child.remaining() == 0.5
    assert child.would_exceed(next_call_estimate=0.5)
    snapshot = child.snapshot()
    assert snapshot["parent_spent"] == 9.5
    assert snapshot["parent_ceiling"] == 10.0


# ── Cascade ──────────────────────────────────────────────────────────────

class _FakePrefs:
    def __init__(self, data=None):
        self._data = dict(data or {})

    def get(self, key, default=None):
        return self._data.get(key, default)

    def set(self, key, value):
        self._data[key] = value


def _controller(default=200.0, prefs=None):
    return TaskBudget(
        default_ceiling_usd=default,
        prefs_provider=(lambda: prefs),
    )


def test_cascade_config_default():
    c = _controller(default=200.0, prefs=_FakePrefs())
    assert c.resolve_ceiling() == 200.0


def test_cascade_preference_overrides_config():
    prefs = _FakePrefs({"max_task_cost_usd": 30})
    c = _controller(default=200.0, prefs=prefs)
    assert c.resolve_ceiling() == 30.0


def test_set_persistent_ceiling_persists_and_applies_to_future():
    prefs = _FakePrefs()
    c = _controller(default=200.0, prefs=prefs)
    # Persisting a ceiling makes future tasks resolve to it via the cascade.
    c.set_persistent_ceiling(30.0)
    assert prefs.get("max_task_cost_usd") == 30.0
    assert c.resolve_ceiling() == 30.0


def test_start_task_resets_meter():
    c = _controller(default=20.0, prefs=_FakePrefs())
    meter = c.start_task()
    assert meter.ceiling_usd == 20.0
    assert meter.spent_usd == 0.0


# ── Protocol conformance ─────────────────────────────────────────────────

def test_task_budget_is_budget_resolver():
    assert isinstance(_controller(), BudgetResolver)


def test_resolver_remaining_and_would_exceed_delegate_to_meter():
    c = _controller(default=10.0, prefs=_FakePrefs())
    assert c.remaining() == float("inf")  # before start_task
    c.start_task()
    assert c.remaining() == 10.0
    assert not c.would_exceed()
    c._meter.add(10.0)
    assert c.would_exceed()


# ── Subagent sharing ─────────────────────────────────────────────────────

def test_exec_context_child_shares_budget_meter():
    meter = BudgetMeter(ceiling_usd=50.0)
    parent = ExecutionContext(session_id="s1", cwd="/tmp", budget=meter)
    child = parent.child(session_id="s1-sub")
    assert child.budget is meter  # same object, not a copy
    child.budget.add(20.0)
    assert parent.budget.spent_usd == 20.0  # subagent spend hits parent ceiling


# ── Cost helper ──────────────────────────────────────────────────────────

def test_cost_of_usage_handles_missing_data():
    assert cost_of_usage(None, model="gpt-4o") == 0.0
    assert cost_of_usage({"input_tokens": 100}, model="") == 0.0


# ── Agent wiring (offline) ───────────────────────────────────────────────

def test_agent_builds_budget_controller_from_settings(monkeypatch):
    """The Agent constructs a TaskBudget from config and exposes a budget slot."""
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    assert isinstance(ag._budget_controller, TaskBudget)
    # Default ceiling comes from settings (MAX_TASK_COST_USD, default 200).
    assert ag._budget_controller.default_ceiling_usd >= 0.0
    # The ambient context has a budget slot, unset until a task starts.
    assert ag._exec_ctx.budget is None


def test_agent_budget_controller_reads_attached_preferences():
    """The controller's prefs thunk picks up _user_preferences attached post-init."""
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    ag._budget_controller.default_ceiling_usd = 200.0
    # No prefs attached yet → config default.
    ag._user_preferences = None
    assert ag._budget_controller.resolve_ceiling() == 200.0
    # Attach prefs with an override → preference wins.
    ag._user_preferences = _FakePrefs({"max_task_cost_usd": 42})
    assert ag._budget_controller.resolve_ceiling() == 42.0


# ── Top-level meter reset vs subagent inheritance (#1) ────────────────────

def test_top_level_run_resets_budget_meter_each_task():
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    ag._user_preferences = None
    ag._budget_controller.default_ceiling_usd = 100.0

    # First top-level task mints a meter (ceiling from the cascade) and
    # accrues spend. A per-task cap would normally be applied mid-task by the
    # set_cost_budget tool; here we simulate that by updating the meter.
    ag._init_task_budget("do the first task")
    first = ag._exec_ctx.budget
    assert first is not None and first.ceiling_usd == 100.0
    first.update_ceiling(40.0)
    first.add(40.0)
    assert first.would_exceed()

    # Second top-level task (same Agent) must get a FRESH meter, not the
    # exhausted one, and resolve its own ceiling from the cascade.
    ag._init_task_budget("do the second task")
    second = ag._exec_ctx.budget
    assert second is not first
    assert second.ceiling_usd == 100.0
    assert second.spent_usd == 0.0
    assert not second.would_exceed()


def test_subagent_inherits_and_does_not_reset_meter():
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    ag._user_preferences = None
    # Simulate a subagent context: depth > 0 with an inherited, partly-spent meter.
    inherited = BudgetMeter(ceiling_usd=100.0)
    inherited.add(25.0)
    ag._exec_ctx.subagent_depth = 1
    ag._exec_ctx.budget = inherited

    ag._init_task_budget("do the subtask")
    # The subagent keeps the shared parent meter and its accrued spend.
    assert ag._exec_ctx.budget is inherited
    assert ag._exec_ctx.budget.spent_usd == 25.0


def test_budget_init_preserves_current_usage_binding():
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    ag._exec_ctx.metadata.update({
        "usage_ledger_path": "/tmp/current/.copanion/usage/events.jsonl",
        "usage_logical_task_uuid": "a" * 32,
        "usage_task_id": "T001",
        "usage_workspace_id": "b" * 64,
    })

    ag._init_task_budget("current task")

    assert ag._exec_ctx.metadata["usage_task_id"] == "T001"


def test_verified_workspace_sync_establishes_and_clears_usage_binding(tmp_path):
    from copanion.core.agent import Agent

    (tmp_path / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
    }), encoding="utf-8")
    ag = Agent(llm_client=object(), tools=[])

    ag._sync_usage_ledger_binding(str(tmp_path), "T001")
    assert ag._exec_ctx.metadata["usage_task_id"] == "T001"
    assert ag._exec_ctx.metadata["usage_ledger_path"].endswith(
        ".copanion/usage/events.jsonl"
    )

    ag._sync_usage_ledger_binding(None, None)
    assert "usage_ledger_path" not in ag._exec_ctx.metadata


def test_invalid_workspace_sync_clears_prior_usage_binding(tmp_path):
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    ag._exec_ctx.metadata["usage_ledger_path"] = "/tmp/old/events.jsonl"

    ag._sync_usage_ledger_binding(str(tmp_path), "T999")

    assert "usage_ledger_path" not in ag._exec_ctx.metadata


def test_pending_root_usage_flushes_after_workspace_binding(tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.budget import BudgetMeter
    from copanion.core.usage_ledger import read_usage_events

    class _Client:
        model = "gpt-4o"

    (tmp_path / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
    }), encoding="utf-8")
    ag = Agent(llm_client=_Client(), tools=[])
    ag._exec_ctx.budget = BudgetMeter(ceiling_usd=10.0)
    ag._exec_ctx.metadata["_pending_usage_receipts"] = []

    ag._account_llm_cost({
        "id": "setup-call",
        "usage": {"input_tokens": 1000, "output_tokens": 100},
    })
    assert ag._exec_ctx.budget.spent_usd > 0
    assert not (tmp_path / ".copanion/usage/events.jsonl").exists()

    ag._sync_usage_ledger_binding(str(tmp_path), "T001")

    events = read_usage_events(tmp_path / ".copanion/usage/events.jsonl")
    assert len(events) == 1
    assert events[0]["provider_request_id"] == "setup-call"
    assert "_pending_usage_receipts" not in ag._exec_ctx.metadata


def test_failed_pending_usage_flush_remains_retryable(tmp_path, monkeypatch):
    from copanion.core.agent import Agent
    from copanion.core import usage_ledger

    (tmp_path / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
    }), encoding="utf-8")
    ag = Agent(llm_client=object(), tools=[])
    receipt = {
        "event_id": "pending-event",
        "provider": "test",
        "model": "test-model",
        "prompt_tokens": 1,
        "completion_tokens": 1,
    }
    queued = {"path": "", "event": receipt}
    ag._exec_ctx.metadata["_pending_usage_receipts"] = [queued]
    monkeypatch.setattr(
        usage_ledger,
        "append_usage_event",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    ag._sync_usage_ledger_binding(str(tmp_path), "T001")

    pending = ag._exec_ctx.metadata["_pending_usage_receipts"]
    assert len(pending) == 1
    assert pending[0]["path"].endswith(".copanion/usage/events.jsonl")
    assert pending[0]["event"]["event_id"] == "pending-event"


def test_pending_usage_flush_retries_and_deduplicates(tmp_path, monkeypatch):
    from copanion.core.agent import Agent
    from copanion.core import usage_ledger

    (tmp_path / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
    }), encoding="utf-8")
    ag = Agent(llm_client=object(), tools=[])
    event = {
        "event_id": "stable-event",
        "provider": "test",
        "model": "test-model",
        "prompt_tokens": 1,
        "completion_tokens": 1,
    }
    ag._exec_ctx.metadata["_pending_usage_receipts"] = [
        {"path": "", "event": event}
    ]
    original_append = usage_ledger.append_usage_event
    attempts = 0

    def fail_once(path, payload):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary failure")
        return original_append(path, payload)

    monkeypatch.setattr(usage_ledger, "append_usage_event", fail_once)
    ag._sync_usage_ledger_binding(str(tmp_path), "T001")
    assert "_pending_usage_receipts" in ag._exec_ctx.metadata

    assert ag._flush_pending_usage_receipts() is True
    assert "_pending_usage_receipts" not in ag._exec_ctx.metadata
    path = tmp_path / ".copanion/usage/events.jsonl"
    stored = usage_ledger.read_usage_events(path)
    assert [row["event_id"] for row in stored] == ["stable-event"]

    original_append(path, stored[0])
    assert len(usage_ledger.read_usage_events(path)) == 1


def test_pending_usage_flush_reports_current_run_failure(tmp_path, monkeypatch):
    from copanion.core.agent import Agent
    from copanion.core import usage_ledger

    ag = Agent(llm_client=object(), tools=[])
    ag._exec_ctx.metadata["_usage_run_id"] = "current-run"
    ag._exec_ctx.metadata["_pending_usage_receipts"] = [{
        "path": str(tmp_path / "events.jsonl"),
        "run_id": "current-run",
        "event": {"event_id": "undurable"},
    }]
    monkeypatch.setattr(
        usage_ledger,
        "append_usage_event",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    assert ag._flush_pending_usage_receipts() is False


def test_unbound_usage_is_archived_without_next_task_attribution(tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.usage_ledger import read_usage_events

    session_root = tmp_path / "sessions/session_a"
    session_root.mkdir(parents=True)
    ag = Agent(llm_client=object(), tools=[])
    ag._exec_ctx.session_root = str(session_root)
    ag._exec_ctx.metadata["_usage_run_id"] = "failed-run"
    ag._exec_ctx.metadata["_pending_usage_receipts"] = [{
        "path": "",
        "run_id": "failed-run",
        "event": {
            "event_id": "unbound-event",
            "recorded_at": "2026-08-10T00:00:00+00:00",
            "provider": "test",
            "model": "test-model",
            "prompt_tokens": 1,
            "completion_tokens": 1,
        },
    }]

    ag._archive_unbound_usage_receipts()

    assert "_pending_usage_receipts" not in ag._exec_ctx.metadata
    events = read_usage_events(
        session_root / ".copanion/usage/unbound.jsonl"
    )
    assert len(events) == 1
    assert events[0]["unbound_usage"] is True
    assert events[0]["usage_run_id"] == "failed-run"
    assert "task_id" not in events[0]


# ── Metering of non-loop LLM calls (#2) ──────────────────────────────────

def test_account_llm_cost_adds_to_active_meter():
    from copanion.core.agent import Agent

    class _StubClient:
        model = "gpt-4o"

    ag = Agent(llm_client=_StubClient(), tools=[])
    meter = BudgetMeter(ceiling_usd=10.0)
    ag._exec_ctx.budget = meter

    # A judge/planner/summary response with usage should move the meter.
    ag._account_llm_cost({"usage": {"input_tokens": 1000, "output_tokens": 1000}})
    assert meter.spent_usd > 0.0

    # No meter / disabled meter / empty response must be safe no-ops.
    before = meter.spent_usd
    ag._account_llm_cost(None)
    ag._account_llm_cost({})
    assert meter.spent_usd == before


@pytest.mark.asyncio
async def test_accounted_model_client_marks_only_dispatched_responses():
    from copanion.core.model_usage import (
        AccountedModelClient,
        bind_model_usage_accountant,
    )

    class _Client:
        async def call(self):
            return {"usage": {"input_tokens": 1}}

    client = AccountedModelClient(_Client())

    unbound = await client.call()
    assert "_usage_accounted" not in unbound

    receipts = []
    with bind_model_usage_accountant(receipts.append):
        bound = await client.call()

    assert bound["_usage_accounted"] is True
    assert receipts[0]["_provider_callback"] is True


# ── Regression: runtime_facts stays a valid evaluate_completion kwargs set ──

def test_runtime_facts_keys_are_valid_evaluate_completion_kwargs():
    """``runtime_facts()`` is spread as ``**kwargs`` into
    ``CompletionController.evaluate_completion`` (adapter + services), so every
    key MUST be an accepted parameter. This guards against re-introducing
    ``budget_summary`` (or any other extra key) into the facts dict, which
    crashed live runs with 'unexpected keyword argument budget_summary'.
    """
    import inspect
    from copanion.core.agent import Agent
    from copanion.core.completion.controller import CompletionController

    ag = Agent(llm_client=object(), tools=[])
    facts = ag._completion_runtime_facts()
    accepted = set(inspect.signature(CompletionController.evaluate_completion).parameters)
    extra = set(facts) - accepted
    assert not extra, f"runtime_facts keys not accepted by evaluate_completion: {extra}"
    # budget_summary must NOT leak into the kwargs spread; it has its own provider.
    assert "budget_summary" not in facts
    assert isinstance(ag._completion_budget_summary(), str)


def test_budget_meter_is_cost_only():
    meter = BudgetMeter(ceiling_usd=10.0)

    assert set(meter.snapshot()) == {"spent", "ceiling", "remaining"}
    assert not hasattr(meter, "time_enabled")
    assert not hasattr(meter, "time_remaining")




def test_runtime_facts_do_not_collide_with_explicit_call_site_kwargs():
    """Call sites pass some kwargs explicitly AND spread ``runtime_facts``.

    A key present in both is a duplicate keyword argument, which is a TypeError
    at runtime rather than a type-check failure. ``max_reflections`` is passed
    explicitly by the skill-completion adapter, so it must not appear in facts.
    """
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    facts = ag._completion_runtime_facts()

    explicitly_passed_at_call_sites = {
        "task",
        "response",
        "step",
        "reflection_count",
        "tool_call_count",
        "reflection_context",
        "max_reflections",
        "force_llm_judge",
        "completion_scope",
        "validation_already_passed",
    }
    collisions = set(facts) & explicitly_passed_at_call_sites
    assert not collisions, f"runtime_facts collides with explicit kwargs: {collisions}"


def test_reflection_allowance_widens_only_with_ample_time_budget():
    import datetime as dt
    from types import SimpleNamespace

    from copanion.core.agent import Agent
    from copanion.core.time_awareness import TimeAwarenessService

    def service(total_seconds, elapsed_seconds):
        svc = TimeAwarenessService.__new__(TimeAwarenessService)
        started = (
            dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(seconds=elapsed_seconds)
        ).isoformat()
        svc._ledger = SimpleNamespace(
            total_seconds=total_seconds,
            started_at_utc=started,
            source="set_time_budget",
            revision=1,
        )
        return svc

    ag = Agent(llm_client=object(), tools=[])
    runtime = ag._completion_runtime
    base = ag._budget_policy.max_reflections

    ag._exec_ctx.time_awareness = None
    assert runtime.reflection_allowance() is None

    ag._exec_ctx.time_awareness = service(129_600, 8_400)
    widened = runtime.reflection_allowance()
    assert widened is not None and widened > base

    ag._exec_ctx.time_awareness = service(129_600, 103_680)
    assert runtime.reflection_allowance() is None
