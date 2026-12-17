# Extending Copanion

Extend Copanion at an existing ownership seam. Avoid adding another path for a
behavior the runtime already owns.

## Add a Tool

1. Subclass `BaseTool`.
2. Define `name`, `description`, `input_schema`, and async execution.
3. Use `execute_with_context()` when the tool needs `ExecutionContext`.
4. Register it at bootstrap or through the intended runtime registry.
5. Add focused input, permission, success, failure, and event tests.

Tools provide capabilities. They should not implement agent-loop, completion, or
skill-specific policy.

A minimal tool looks like this:

```python
from copanion.tools.base import BaseTool, create_json_schema, create_string_property


class MyCustomTool(BaseTool):
    @property
    def name(self) -> str:
        return "my_custom_tool"

    @property
    def description(self) -> str:
        return "Return the supplied argument in a formatted message."

    @property
    def input_schema(self) -> dict:
        return create_json_schema(
            properties={
                "my_arg": create_string_property(description="The argument to return."),
            },
            required=["my_arg"],
        )

    async def execute(self, **kwargs) -> str:
        return f"My custom tool executed with arg: {kwargs['my_arg']}"
```

In a custom harness, supply the tool when constructing an agent with an
initialized LLM client:

```python
from copanion.core import Agent

agent = Agent(llm_client=llm_client, tools=[MyCustomTool()])
```

For the standard application, register it through the bootstrap tool registry
so that the existing profile and permission policies apply. See the
[implementation guide](implementation-guide.md) for the runtime map.

## Add a Skill

Create a directory under `skills/` containing:

```text
my-skill/
  SKILL.md
  completion_criteria.md      # optional semantic rubric
  scripts/validate_completion.py  # optional deterministic validator
  scripts/
  references/
```

Keep domain requirements in the skill. Core policy providers may adapt typed
signals but must not inspect domain-specific artifacts.

Validators should check mechanically knowable facts and fail with actionable,
stable messages. Semantic adequacy belongs in `completion_criteria.md`.

## Add a Loop Strategy

Subclass `LoopStrategy`, register it through the strategy registry, and consume
`RunRequest`, `RunState`, and `LoopServices`. A strategy owns control flow only.
It must:

- emit registered event types;
- bind a `RunRuntime`;
- honor runtime guards and cleanup;
- emit terminal content with explicit `success` and `reason`, or finalize the
  runtime with a `FinalOutcome`;
- avoid bypassing shared output, telemetry, and terminal lifecycle contracts.

## Add a Runtime Service

Cross-cutting harness behavior belongs behind `LoopServices` or an existing
runtime protocol when multiple strategies need it. Prefer compatibility adapters
over reaching through the concrete `Agent` from every strategy.

## Add a Model or Memory Backend

Implement the relevant provider protocol and inject it through
`CompositionOverrides`/bootstrap. Provider modules belong in the substrate and
must not import platform surfaces or loop policy.

## Add a Surface or Channel

Consume `Agent.run_events()` or a wrapper that only consumes that stream. Do not
call a loop strategy directly. Preserve:

- event ordering;
- terminal `success` and `reason`;
- partial content on unsuccessful best-effort terminals;
- telemetry and cancellation semantics;
- channel-specific file delivery at the adapter boundary.

## Add a Policy Provider

Emit typed, stable `PolicySignal` codes. Generic providers may aggregate runtime
facts; skill-specific artifact rules stay in the skill. Stable codes are used by
the repeated-no-progress circuit breaker, so do not derive them from volatile
prose alone.

## Add Configuration

Add the setting to `Settings`, document it in `.env.example`, and update
`docs/configuration.md` when it changes a category or invariant. Do not use a
configuration value to silently activate user-scoped time awareness or its
enforced deadline.

## Documentation and Tests

Update the owning design document when changing a runtime invariant. See
[Testing](testing.md) for required suites and [Conventions](../design/conventions.md)
for layer and ownership rules.
