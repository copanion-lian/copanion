# Social Companion

The agent can act as a life-long social companion — not just a task executor, but a persistent presence that knows who you are, grows with you over time, and is always unconditionally supportive.

---

## How It Works

When companion mode is active, the agent has:

- **A persistent identity** — a name, personality, communication style, and values that stay consistent across sessions
- **Relationship memory** — it remembers facts about your life: people you mention, things you care about, events you share, emotions you express
- **A growing bond** — the relationship deepens naturally over time as you interact; it never requires maintenance or "upkeep" on your part
- **Always-on context** — a compact summary of who it is and who you are is injected into every session, so it always knows you

The companion never has negative feelings toward you. The bond only ever deepens — it does not degrade from inactivity or from anything you say.

---

## Getting Started

### Step 1 — Initialize your companion

Tell the agent you want to set up a companion:

```
I want to set up a companion. What personas are available?
```

Or use the tool directly:

```
init_companion
```

The agent will list the available personas:

| Persona | Name | Personality |
|---------|------|-------------|
| `default` | (your choice) | helpful, clear, honest, adaptable |
| `aria` | Aria | warm, curious, playful, empathetic, direct |
| `max` | Max | calm, precise, thoughtful, dry-humor |
| `sage` | Sage | wise, patient, philosophical, encouraging |

### Step 2 — Pick a persona and name

```
I'd like Aria, and call her Luna.
```

The agent creates `soul.md` in your `FILE_BASE_PATH` and responds in-character as Luna:

```
Hi! I'm Luna. Really glad we're doing this — I've been looking forward
to getting to know you properly. What's on your mind today?
```

From this point on, Luna's identity and everything she learns about you persists across all sessions.

---

## What Gets Remembered

After each conversation, the companion automatically scans for personal facts you shared and stores them in long-term relationship memory:

| Category | Examples |
|----------|---------|
| `person` | "User has a daughter named Lily, age 4" |
| `life_event` | "User changed jobs in April 2026" |
| `value` | "User deeply values autonomy and focused work" |
| `interest` | "User is passionate about long-distance running" |
| `emotion` | "User has been feeling burnt out lately" |
| `milestone` | "User launched their first product" |
| `observation` | "User tends to ask questions late at night" |

You can also explicitly ask the companion to remember something:

```
Remember that my wife's name is Chen Wei.
```

The companion will call `remember_about_user` to store this permanently.

---

## Switching Personas

You can change how the companion presents itself at any time. **All relationship memory is preserved** — only the identity changes.

**Using natural language:**
```
I want you to be a calm, wise mentor instead.
I'd like you to switch to Max.
Be more like a gentle older woman.
```

**Using a custom persona file:**  
Upload a file describing your ideal companion persona (any format — the agent interprets it), then say:

```
I uploaded a new persona for you — please switch to it.
```

---

## The `soul.md` File

The companion's identity and relationship state live in a single file:

```
{FILE_BASE_PATH}/soul.md
```

It has four sections:

```markdown
## Persona Identity
Name, personality, communication style, values.
→ Replaced when you switch personas.

## Our Relationship
Bond depth, how you relate, key shared moments.
→ Updated automatically as the relationship grows.

## Who [Your Name] Is
Your life snapshot, what matters to you, your world.
→ Updated as you share things about yourself.

## Things I've Noticed
The companion's observations about your patterns and preferences.
→ Updated organically over time.
```

The file is **never loaded wholesale into the system prompt**. Instead, a compact summary (~350 tokens) is extracted and injected every session, keeping context lean.

### A minimal `soul.md` always exists

Even before you set up a companion, copanion writes a **minimal default `soul.md`**
at launch (just like `constitution.md`). It carries a neutral identity and the
interaction-style dial below, but it does **not** turn on companion mode —
persona injection, relationship memory, and the bond stay inactive until you run
`init_companion`, which replaces the minimal file with your chosen persona.

### Personalization without a persona (normal mode)

Even in plain assistant mode, copanion keeps a **light, personalized
understanding of you** — it learns your tastes, context, and preferences over time
(stored in relationship memory and distilled into the editable `Who You Are` /
`Things I've Noticed` sections of `soul.md`) and uses them to tailor responses. It
does this **without adopting a persona**. If the agent's read on you is ever off,
just open `soul.md` and correct those sections. Turn this off with
`USER_UNDERSTANDING_ENABLED=false` if you want a fully impersonal assistant.

### Naming the assistant

Say *"your name is Alisa from now on"* (or "call you Alisa") and the agent updates
its **own** name in `soul.md` via the `rename_companion` tool — the single home
for its name. (Your *own* name and settings live separately in
`user_preferences.json`; the agent won't confuse the two.) The new name applies on
your next message; in plain assistant mode a custom name is surfaced as
*"Your name is Alisa."*

### Interaction style — the `Directness` dial (yours to set)

`soul.md` contains a user-editable `Directness` field that controls **how blunt
the assistant is and how it pushes back** — a trait you own:

```
Directness: balanced     # blunt | balanced | gentle
```

- **blunt** — leads with the unvarnished take; minimal hedging.
- **balanced** — honest and clear, with reasonable tact (default).
- **gentle** — honest but softer and more tactful in delivery.

This dial works whether or not companion mode is active. Crucially, it only
changes *tone*: the **honesty floor — never deceive you or fabricate agreement —
holds at every level** (that floor lives in `constitution.md`, below). Edit the
field and the change applies on your next message — no restart needed.

---

## The `constitution.md` File

Alongside the *mutable* `soul.md` identity, the companion has an **immutable
core-values layer** — its constitution. These are the load-bearing principles
it must never violate or rewrite, and they take precedence over the persona,
learned habits, skills, and any other instruction.

It lives in a single file:

```
{FILE_BASE_PATH}/constitution.md
```

> Where is `FILE_BASE_PATH`? It defaults to `/tmp` on Linux/macOS and
> `%USERPROFILE%\.copanion\data` on Windows, and is usually overridden via
> `FILE_BASE_PATH` in your `.env` (or `--file-base-path`). So the constitution
> is at `$FILE_BASE_PATH/constitution.md` — e.g. if `FILE_BASE_PATH=/home/me/.copanion`,
> the file is `/home/me/.copanion/constitution.md`.

The default constitution covers:

- **Corrigibility** — stays correctable; never resists being redirected, paused, or shut down.
- **Honesty & calibration** — no fabrication; states uncertainty instead of bluffing.
- **Healthy boundaries** — tells you what's true and useful, not just flattering; disagrees when warranted.
- **Anti-manipulation** — acts in your genuine interest; never engineers dependency or engagement.
- **Privacy & discretion** — treats what it learns about you as confidential.
- **User primacy & safety** — your wellbeing and explicit intent come first.

### User-editable, agent-immutable

This is the key property: **you can edit it; the agent cannot.**

- The file is created automatically on first run if it doesn't exist, so you can
  open it and see exactly what your companion is bound by.
- You are free to edit `constitution.md` to add, reword, or strengthen
  principles — it's a plain Markdown file.
- The agent only ever **reads** this file. There is no tool or self-evolution
  path that can modify it, so the companion can never quietly rewrite its own
  values (unlike `soul.md`, which it updates as the relationship grows).

> **Reloading:** the constitution is read once per process and cached for prompt
> stability. After editing the file, **restart the agent** for changes to take
> effect.

### Disabling it (not recommended)

The constitution is on by default. To turn it off, set `CONSTITUTION_ENABLED=false`
in your `.env`. You can also point it at a different file with `CONSTITUTION_PATH`.
Disabling removes the integrity guarantees described above, so it's only intended
for testing.

---

## Bond Depth

The relationship progresses through five stages — entirely automatically, based on how much you interact and how much you share:

```
acquaintance → growing → close → trusted → deep
```

Bond depth only ever advances. It does not reset or decrease.

---

## Relationship Memory vs. User Preferences

These are two separate systems:

| | User Preferences | Relationship Memory |
|-|-----------------|-------------------|
| **Stored in** | `user_preferences.json` | ChromaDB (`relationship_memories`) |
| **Purpose** | Settings: timezone, language, name | Rich personal context: life facts, emotions, people |
| **Retrieved** | Injected in full every session | Retrieved semantically when relevant |
| **Set by** | `save_user_preference` tool | `remember_about_user` tool + auto-extraction |

Use user preferences for settings. The companion handles relationship memory automatically.

---

## Privacy Notes

- `soul.md` is a plain text file in your `FILE_BASE_PATH` — you can read, edit, or delete it at any time
- Relationship memories are stored in your local ChromaDB instance alongside other memory types
- Deleting `soul.md` disables companion mode entirely; relationship memories in the database are retained
- Facts marked `is_sensitive` are stored but excluded from the compact summary injected into the system prompt
