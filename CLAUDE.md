# Working on Uro

Uro is a headless, game-agnostic engine for AI-narrated games: a persistent, versioned, forkable
record of a living world, with pluggable rules and an LLM pipeline that writes scenes on top. Games
and apps are its clients. Python 3.12, `uv` workspace.

- `packages/uro-core`: all engine logic, usable as a library.
- `packages/uro-server`: the FastAPI server over it (HTTP and the play socket).
- `packages/uro-cli`: the `uro` command.

**Docs.** `docs/` is the guides for using Uro. `docs/internal/` is what the code cites: `D-n` in a
comment is a row of `docs/internal/decisions.md`, `docs/03` the file of that number. Read the row
before changing the line beside it. `docs/notes/` is the owner's, on this machine only and ignored
by git: plans, the ledger of what is proven, live-run instructions, old scripts, and
`CLAUDE-history.md`, what each phase and release built. Look there for history; don't add history here.

## Commands

```
uv sync --all-packages              # install the workspace
docker compose up -d --wait         # Postgres + pgvector on host port 5433
just test                           # THE gate, about a minute: ruff, format, mypy, import-linter, pytest
just fmt                            # ruff format + --fix
uv run uro db migrate               # after pulling a new migration
```

Each test run makes and drops its own database (`uro_test_<pid>`); DB tests skip when Postgres is
down. Never point a test or a script at `uro`, `uro_loom` or another live database.

## Rules

- **The core ring imports only ports** (`uro_core.{domain,timeline,engines,pipeline,memory}`), never
  an adapter or a ruleset. import-linter enforces it.
- **Game-agnostic.** A game's own thing belongs in its ruleset or client, never in the engine.
- **Everything is an event.** State changes are typed events (`domain/events.py`, catalog in
  `docs/12`). Projections are written only by the projector, in the commit's transaction, and must
  rebuild by replay.
- **Migrations go forward only.** A bad one gets a new one, never an edit.
- **Tests assert on committed events, not prose.** CI makes no live model calls.
- **mypy is strict on the core ring.** Line length 100.
- **Docs and code agree in the same commit.** `test_docs.py` fails on a citation or link to nothing.
- **Don't overclaim.** Check the code enforces a guarantee before writing it. Say "by construction"
  or "best effort", and what has only been tested with a scripted model.
- **A decision worth keeping** goes at the bottom of `docs/internal/decisions.md` with the next
  number, after a `git fetch` (other work takes numbers too). Never edit a past one; a reversal is a
  new row naming the old.

## Shipping

- Work on a short-lived branch, open a PR, merge when green. Never commit straight to `main`, never
  force-push it.
- Build a phase's pieces first, then review once at its end: independent reviewers over what changed
  and what it touches, each finding checked against the code before it counts.
- A user-visible change adds a `CHANGELOG.md` `[Unreleased]` entry. All three packages share one
  version. Releasing is in `docs/14`; publishing to PyPI is the owner's step.
- Commit messages: no `Co-Authored-By` footer. Write the message to a file and use `git commit -F`.

## Live models

API keys in the environment aren't visible here, but the model connections stored in the database
are. When the owner asks for a live run: check with one `uro provider test`, say what it will cost,
and restore any role binding you change.
