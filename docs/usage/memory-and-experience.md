# Memory and experience

Copanion keeps several kinds of state for different purposes. Conversation
restoration, long-term retrieval, reusable procedures, and research findings
serve distinct roles.

| State | What it preserves | How it helps |
| --- | --- | --- |
| **Session context** | Messages, tool results, and compacted conversation history. | Continue a saved conversation with its working context. |
| **Long-term memory** | Episodic history and semantic facts. | Retrieve relevant information beyond the current conversation. |
| **Experience** | Procedural lessons extracted from completed work. | Reuse approaches, avoid known mistakes, and draft candidate skills. |
| **Research Memory** | Findings, mechanisms, unresolved questions, and experiment outcomes within a study. | Inform the next method design using the study's recorded evidence. |

## Context management for long tasks

As messages and tool results accumulate, Copanion first reduces older tool
outputs, then summarizes older conversation segments when further compaction
is needed. Large tool outputs can be stored as files with a preview and a path
in the conversation, so the agent can inspect the complete output when relevant.
The full-history log remains separate from the compacted working context.

```env
LLM_MAX_CONTEXT_TOKENS=0
LLM_MAX_OUTPUT_TOKENS=0
AGENT_COMPACTION_ENABLED=true
AGENT_CONTEXT_PERSISTENCE_ENABLED=true
```

A token limit of `0` uses the model registry's limit, with a fallback for unknown
models; positive values override it. Session persistence saves the effective
context for later restoration. See [Context resume](context-resume.md) for what
is restored and [Configuration](../configuration.md) for related controls.

## Configure memory and experience

These features are enabled by default and can be configured independently:

```env
MEMORY_ENABLED=true
EXPERIENCE_ENABLED=true
EXPERIENCE_AUTO_EXTRACT=true
AGENT_CONTEXT_PERSISTENCE_ENABLED=true
```

Vector memory needs a compatible embedding service. When the main chat service
does not provide embeddings, set `MEMORY_EMBEDDING_BASE_URL` and
`MEMORY_EMBEDDING_MODEL`. Embedding authentication currently inherits `API_TYPE`
and `OPENAI_API_KEY`; use a service compatible with those credentials. See
[Model connections](model-connections.md).

The CLI flag `--no-memory` disables the memory manager for that process. It does
not disable the separate Experience system or session persistence. Use
`EXPERIENCE_ENABLED=false` to disable Experience, and
`AGENT_CONTEXT_PERSISTENCE_ENABLED=false` to disable context snapshot loading
and saving. Existing saved files remain on disk.

## From lessons to candidate skills

With automatic extraction enabled, post-run processing can distill experience
from the task trace. Relevant lessons can be retrieved in later work. Repeated,
sufficiently supported lessons can be promoted into candidate skills:

```env
EXPERIENCE_SKILL_PROMOTION_ENABLED=true
EXPERIENCE_PROMOTION_AUTO_ACTIVATE=false
```

These are the current defaults. Candidate generation is enabled; activation
requires review by default. This process updates stored experience and skill
artifacts, not the underlying language model's weights. See the
[Skills guide](skills.md) for skill structure and activation.

## Research Memory

The embedded method-optimization engine builds Research Memory from the study
ledger and experimental evidence. Findings link back to the methods and runs
that support them. The next design can reuse a successful mechanism, account
for a failed hypothesis, or investigate an unresolved question.

An evaluated negative result, an engineering failure, insufficient evidence,
and an unexecuted idea carry different meanings. Keeping those distinctions
helps the agent use past work without treating every failed run as evidence
against the method. See [Auto Research](auto-research.md).

## Preferences and storage

You can ask the agent to remember preferences in natural language, such as a
preferred report format or working hours. Session context, memory, and
experience are stored under the configured data directories, normally rooted
at `FILE_BASE_PATH`. Separate data roots give independent instances separate
history and stores.

Preferences use a separate key-value store, normally
`FILE_BASE_PATH/user_preferences.json`. The agent can save, retrieve, or delete
them through its preference tools; saved preferences inform later conversations.

To restore a session, use `copanion resume`. Restoring conversation context does
not restart previous jobs; send an instruction to continue. See
[Context resume](context-resume.md) for snapshot behavior and
[Configuration](../configuration.md) for persistence settings.

For implementation details, see [Memory architecture](../design/memory.md) and
the [Experience implementation](../../src/copanion/memory/experience/).
