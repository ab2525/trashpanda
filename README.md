# 🦝 TrashPanda

**File-based long-term memory for AI agents. Grep-first. No RAG. No vector DB.**

> *TrashPanda (n.): a raccoon. Also: a memory system for agents — because
> raccoons are caching animals with excellent retrieval instincts and no
> shame about where the good garbage is buried.*

**The transcript is cache. The vault is disk.**

## Why

Your agent is a very clever goldfish. Every session it wakes up, does brilliant
work, and forgets. Standard fixes (RAG, vector stores) bolt a retrieval layer
onto the forgetting — and the research keeps landing against them: Claude Code
[dropped RAG for agentic grep](https://www.latent.space/p/claude-code) because
"agentic search generally works better"; Amazon found keyword search via
agentic tool use hits ~90% of RAG performance with no database at all; and in
production, Pulsed Media's autonomous sysadmin ("Väinämöinen") runs ~400
servers at 91% autonomy on exactly this shape of system — 7 memory layers,
0 RAG, every mistake becoming a file.

TrashPanda is the distilled, portable version of that architecture: a growing
markdown corpus your agent greps on demand, plus two cron jobs — a **nightly
distiller** that files the day's lessons (failures first) and a **weekly
immune pass** that audits the corpus for poisoning and drift.

## The architecture

```
                     ┌────────────────────────────────────┐
 ALWAYS IN CONTEXT   │ SOUL.md · injected memory (tiny)   │  ← fixed cost, ~KB
 (fixed, every turn) │ skill descriptions (one-liners)    │
                     └───────────────┬────────────────────┘
                                     │ pointer: "grep the vault first"
                                     ▼
 ON DEMAND (pull)    ┌────────────────────────────────────┐
 (only when asked)   │  memory-vault/                     │
                     │  ├── doctrine/   OPERATOR-LOCKED   │  ← 8 laws, human-only
                     │  ├── sop/        proven procedures │
                     │  ├── memory/     lessons & scars   │  ← failures first
                     │  ├── state/      active threads    │  ← hot cache, rewritten
                     │  ├── reference/  external digests  │
                     │  ├── commands/   shell recipes     │  ← optional skill
                     │  └── INDEX.md    link graph        │
                     └───────┬────────────────────────────┘
                             │ ripgrep → read_file (tier 1)
                             │ INDEX.md map        (tier 2)
                             │ LLM over candidates (tier 3, rare)
                             ▼
  cron 03:30 nightly ──► distiller: transcripts → durable lessons
  cron 04:00 Sunday ──► immune pass: orphans, contradictions, canary checks
```

**Pull, not push.** Nothing enters the agent's context until a request's
keywords grep it in. The standing overhead is a SOUL file and a one-line
pointer — the vault can grow 100× without touching the context budget.

## Install (10 minutes)

See **[README-SETUP.md](README-SETUP.md)** for the full walkthrough, the
acceptance test (a recall probe), and the operating rules. Short version:

1. Copy the trees into `<HERMES_HOME>/memory-vault/`
2. Seed `state/` from the template — one page of active threads
3. Point the agent at the vault with a single injected-memory line
4. Create the two cron jobs from `templates/cron-prompts.md`
5. Lock `doctrine/000-doctrine.md` (fill in `granted_by:` — then the agent
   refuses to edit it without explicit operator instruction)
6. Run the recall probe and wait one dream cycle

Works with any Hermes Agent instance; the pattern (markdown vault + grep +
distillation cron + immune cron) ports to any agent framework with file tools
and a scheduler.

## The laws (why it's shaped this way)

- **Investigate, then act** — every "it works" is an exercised artifact.
- **DRY applies to code, not safety** — safety text repeats on purpose; a
  dedup pass once dropped a fleet throttle and mass-updated 126 servers.
- **Doctrine is operator-locked** — a self-editable guardrail layer is the
  poisoning vector the whole design guards against.
- **Failures first** — the largest, most valuable memory category at the
  source system was the agent documenting its own mistakes.
- **Contradiction triggers a sweep** — conflicts get flagged for a human,
  never silently rewritten.
- **Forget by sinkage, not deletion** — nothing is ever destroyed to clean up.

Full version: [doctrine/000-doctrine.md](doctrine/000-doctrine.md)

## v1.1 — from the field

Upgrades from community deployment feedback (details in
[FIELD-NOTES.md](FIELD-NOTES.md)):

- **Grep-first, enforced** — `hooks/vault-gate.py` (shipped): blocks the
  first real tool call of a session that hasn't searched the vault, once —
  the convention becomes structure without ever deadlocking the agent.
- **Read telemetry** — `hooks/vault-read-log.py` + `scripts/read_telemetry.py`
  (shipped): every vault read is logged as data; the weekly pass judges it
  used / wasted / missed; anything missed three times gets promoted (fix
  the file's discoverability or add a gate nudge). This catches the two
  failures a recall probe can't: the memory that existed and was never
  opened, and the one quietly wrong.
- **External ground-truth review** — the weekly immune pass verifies live
  threads against their authoritative external sources; drift is a
  contradiction, flagged for a human.

## Optional: command distillation

*"What's the command to upgrade the traefik chart in OUR environment
again?"* The `command-distill` skill
([skills/command-distill](skills/command-distill/SKILL.md)) answers that
from your own shell history. Off until you install it.

- `scripts/history_harvest.py` reads zsh, bash, fish or atuin history,
  **redacts credentials before the model sees a line**, and keeps counts in
  a ledger, so a command you run once a month still adds up and a lost or
  truncated history file loses nothing already harvested.
- The agent turns the commands worth a lookup (many flags, your namespaces,
  your values files) into `commands/<tool>-<verb>-<object>.md`: the command,
  why each flag is what it is here, what varies, and a `danger:` rating.
- Recall is the vault's ordinary grep. A recipe is never permission to run.

Setup: [README-SETUP.md](README-SETUP.md) step 5c.

## Honest limits

- Command distillation's redaction is pattern-based. It over-redacts on
  purpose and will still miss a secret that looks like an ordinary word;
  review `commands/` before syncing a vault anywhere, and keep
  `.commands/` (the ledger) out of version control
- The harvester cannot tell your commands from an agent's. Keep agents out
  of your history (launch them with `HISTFILE=/dev/null`) or pass `--ignore`

- No mid-turn auto-injection ("hunches") — approximated by the tiny injected
  pointer plus relevance-loaded skills, and (v1.1) an enforced search gate
  at tool-call time where hooks are available
- The immune pass is grep-based cross-referencing: it catches lexical
  contradictions, not semantic ones
- Vault quality is bounded by distiller discipline — garbage in, greppable
  garbage out. Keep the "durable, shelf-life > 1 week, **no secrets, no
  customer PII**" filter strict

## Lineage & attribution

Design adapted from Pulsed Media's production write-ups on
[Väinämöinen](https://pulsedmedia.com/blog/2026/03/ai-agent-who-never-forgets-3109-files-7-layers-0-rag-9-80-10-csat/)
(7 layers, 0 RAG, 9.80/10 CSAT — read their numbers with a skeptic's eye, but
the architecture core is corroborated). Packaged as the "Kit Edition" for
Hermes Agent, then generalized here so any agent can bury its own garbage.

## License

[MIT](LICENSE) — go bury something good. 🦝
