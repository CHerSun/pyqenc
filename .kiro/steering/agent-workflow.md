# Agent Workflow

Process rules: approval, versioning, commits, the backlog, and the tests gate.

## Approach approval

- **Before making any code changes — discuss the proposed approach with the user and get explicit approval first.**

## Versioning & Commits

- **Versioning**: [Semantic Versioning](https://semver.org/) — `MAJOR.MINOR.PATCH` in `pyqenc/__init__.py` (`__version__`); `pyproject.toml` reads it dynamically via `tool.setuptools.dynamic`, so bump it there only. Pre-alpha: breaking changes may still land as MINOR bumps.
- **Commits**: [Conventional Commits](https://www.conventionalcommits.org/) — `type(scope): summary`, lowercase imperative subject, body bullets list only the actual changes (no test results, findings, or verification history). Version bumps are included as a body bullet.
- The version numbers the product: only a change to the product's code bumps it, once, when the change converges with `main` (its pull request or its direct commit). What leaves the product as it is ships without a bump by any route — docs, notes, issues, tests, and agent-facing files such as the steering, the specs and the plans.
- A direct commit to `main` that changes the code bumps the PATCH level by default; the MINOR level belongs to the spec flow (separate branch, single pull request). When the level is in doubt — ask the user.
- Separate branch for spec implementation with single pull request.
- Minor changes (non-spec) or hot-fixes could go to main directly.

## Work location

- All code remains in the project folder.

## Watching a running command

- A long-running command (a live pipeline run, a suite, an encode) writes its output to a log file outside the repo, and its progress is read from that file. Never pipe a live command's output straight into `tail` or another filter: a pipe shows nothing until the command ends, so a slow run and a hung one look the same. Watching the log with `tail -f` is fine.
- Before reading slowness as a hang, check what the process is doing — its CPU time, and the child processes it has started.

## Project backlog (GitHub Issues)

- Known issues and findings awaiting a design decision live in the repository's GitHub issues — one issue per finding, its evidence in the body.
- Four labels in two independent pairs; each applies only where it is true, and an issue that fits none carries no label:
  - `high` / `low` — priority, at most one per issue: `high` do next (a confirmed defect with real consequences, or something blocking daily work); `low` parked (small or cosmetic payoff, or explicitly unlikely). No label is the normal priority.
  - `research` / `fast` — the kind of work: `research` investigation before design, the deliverable a finding; `fast` a quick win — small, bounded, the fix evident.
- Issues are "needs thinking" — they are observations with evidence, not work orders: discuss the approach with the user before implementing any of them.
- The backlog holds open items only. Once a plan covering an item is finalized (or the item is fixed), close the issue — the commit or pull request names it (`#N`, `closes #N`); no rewording into a historical record. Git history and specs are the record.
- Keep the backlog current. A new finding is never filed on the agent's own: it is proposed to the user — what was found, the evidence, a title and a label — and becomes an issue on their approval.
- New data for an existing issue is added to that issue directly, as a short comment carrying the evidence.

## Text posted to GitHub

- Issue text, pull-request text, comments and commit messages are rendered by GitHub, which turns every single line break into a visible break: write each paragraph, list item and numbered item as ONE line, however long, and never re-wrap it to a column width.
- Text arriving hard-wrapped from elsewhere (repository docs, older notes) is re-flowed on the way in: a paragraph's cut lines are joined with a space, while list items, table rows, headings, fenced code and breaks typed on purpose (a sentence per line, two trailing spaces, a backslash) stay.

## Docs follow the change

- When a change alters behaviour, a rule, a default or a name, check in the same change that the docs still state the actual state: `docs/glossary.md`, `docs/architecture.md`, the domain guides and the CLI reference, the bundled config's comments, and the docstrings of the code touched.
- A sentence that describes the former state is updated with the change — never left for a later cleanup, and never put to the user as a question: it is part of the change.
- Specs are not rewritten for this (`AGENTS.md`, docs writing rules).

## Tests

- Tests should never check internal state, only observable behavior.
- For each test there must be a bug we are trying to eliminate (write the bug conditions inside the test).
- **Mandatory read before writing, modifying, or assessing any test:** [`agent-testing.md`](agent-testing.md) — the QA & testing rules (PyTest + Hypothesis; property-based first; black-box public-surface testing, pinning/characterization tests and internal mocking forbidden; mandatory happy-path/properties/error-handling structure; the red-green-refactor verification loop; pyqenc-specific translation).
