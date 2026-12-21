# AGENTS.md

Where to look. Rules first; when anything conflicts, steering docs win.
Read related docs if needed for the task.

## Agents and subagents

- For research it is often a good practice to delegate specific hypothesis / research to subagent and challenge it for new ideas a few times, reviewing results
- For coding tasks it is often a good practice to delegate coding task itself to subagent on lighter model, like `glm-5.3-flash` and review its results

## Docs writing rules

- Docstrings — concise, what it does, what matters for consumers; no history, no reflection
- In-code clarifying comments — no history, but could add reflection on why
- Unpublished docs (not in main) — no history still.
- Published docs (went into main) — no history either: the current state only. Where a rule's origin matters, point at the spec or the research note that records it.
- Specs — are the history, the snapshot in time. New specs could override previous ones, but previous ones shouldn't be rewritten.
- Research docs (logbooks) — should follow a schema: what we are researching and why, what is the expected outcome; after that a loop of hypothesis-its research/testing-reasoning, repeated until we exhaust search options or find a suitable solution; concise research summary. They live under `docs/research/`, one file per research, named `YYYY-MM-DD <topic>.md` with the creation date — the convention of spec folders.
- When something changes, the docs are checked against the actual state in the same change — the rule is in `.kiro/steering/agent-workflow.md` (Docs follow the change)

## Rules — `.kiro/steering/`

Product:

- `project-goals.md` — project philosophy: source fidelity, ffmpeg usage

Process:

- `agent-workflow.md` — approach approval, versioning/commits/branching, git, the backlog rules (GitHub Issues), text posted to GitHub, docs follow the change, the tests gate
- `agent-specs.md` — spec authoring: EARS notation, folder lifecycle
- `agent-testing.md` — test rules (PyTest + Hypothesis, black-box); mandatory read before touching tests

Code:

- `code-style.md` — Python style, typing, docstrings, naming (two-name doctrine; reuse `docs/glossary.md` vocabulary — new terms need approval, same gate as dependencies), constants, logging
- `type-contracts.md` — optionality/None policy, contracts vs external validation (assert discipline)
- `api-architecture.md` — public API surface, CLI-first, async policy, config/plan doctrine
- `paths-and-subprocesses.md` — LongPath rules, atomic `.tmp` writes, subprocess command building, ffmpeg runner
- `pipeline-phases.md` — phase contract: sidecar/artifact ownership, artifact states, recovery, invalidation, cleanup

Verification & tooling:

- `agent-tooling.md` — code-analysis tool division (semble: semantic lookup, treesitter-mcp: symbols and call graphs, rg: token census), rope for refactors
- `commands-and-gates.md` — run/test commands, the three green gates (ruff + ty + pytest)
- `dependencies.md` — approved packages/external programs; additions need explicit approval

Local:

- `environment.md` — this machine's specifics (paths, shell quirks, tools on PATH); template: `environment.sample.md`

## Reference — `docs/`

- `glossary.md` — THE vocabulary registry (one term, one meaning, reused verbatim)
- `architecture.md` — current architecture + design decisions (current state only; history lives in specs)
- `quality-targeting.md`, `audio-processing.md`, `cli-reference.md` — domain guides
- `research/<date> <topic>.md` — research logbooks: the measurements and reasoning behind a design decision, one per research
- `.kiro/specs/<date> <name>/` — implemented specs: the historical record of every design ruling

## Work state

- GitHub Issues — the backlog (`gh issue list`; labels `research` / `high` / `low` / `fast`)
- `tests/README.md` — test organization

## Working

- Static gates via `uvx ruff check` / `uvx ty check`; tests via `uv run python -m pytest`; run via `uv run pyqenc` (details: `commands-and-gates.md`)
- Project state - alpha. No backward compatibility plumbing, work-dirs are run-once — persisted-format changes are clean renames
