# Repository Guidelines

These are the core guidelines for working in this repository.

## Project Structure & Modules
- `sentinel/main.py`: CLI entrypoint; asserts event mappings and hands off to the runtime bootstrapper.
- `sentinel/app/`: Runtime wiring (bootstrap, runtime container, context, SQLite operations).
- `sentinel/handlers/`: Telegram handlers grouped by domain (`admin/`, `start.py`, `tracking.py`, etc.).
- `sentinel/services/`: Long-running services such as the Web3 subscription layer.
- `sentinel/jobs.py`, `rpc.py`, `models.py`: Scheduled jobs, RPC subscriptions, and ABI bindings.
- `sentinel/modules/<module>/events.py`, `sentinel/modules/<module>/texts.py`: Module-specific event definitions and message templates.
- `tests/`: Pytest suite (unit/async tests, mocks).
- `abi/`: Contract ABIs loaded by the app.
- `.storage/`: SQLite state for one bot (mounted as a volume in Docker).
- `Dockerfile`, `docker-compose*.yml`: Containerization and local orchestration.
- `.env.sample.*`: Example environment files. Copy to `.env` for local runs.

## Build, Test, and Dev Commands
- Test: `uv run pytest -q` (or `./.venv/bin/pytest -q` if `uv` cannot access its cache)
- Linters: install with `uv add --dev ruff ty` (updates `uv.lock`)
- Lint: `uv run ruff check .`
- Format: `uv run ruff format .`
- Typecheck: `uv run ty check`
- Run locally: `uv run python sentinel/main.py` (requires `.env`).
- Docker: `docker compose up -d` (or `docker compose -f docker-compose-ethd.yml up -d` when co-running with eth-docker).

## Coding Style & Naming
- Python ≥ 3.11; follow PEP 8; 4-space indentation.
- Names: modules/functions `snake_case`, classes `CapWords`, constants `UPPER_SNAKE_CASE`.
- Prefer type hints and small, focused functions. Keep side effects in orchestrators (`main.py`, `app/bootstrap.py`, `rpc.py`, `jobs.py`).

## Testing Guidelines
- Frameworks: `pytest`, `pytest-asyncio`.
- Tests live in `tests/` and are named `test_*.py` with clear, behavior-driven names.
- Mock external I/O (Web3, `aiohttp`, env) using `unittest.mock` and `@patch.dict`.
- Run fast: avoid real network calls; rely on the prebuilt `.venv` via `uv run`.
- Before handing off, mirror CI by running `uv run ruff check .`, `uv run ruff format --check .`, and `uv run ty check`.

## Commit & Pull Requests
- Commits: imperative mood, concise title, context in body (what/why), reference issues (e.g., `Closes #123`).
- PRs: include a summary, screenshots/logs of bot output if UI/UX changes, test plan (`uv run pytest -q`), and any env vars introduced/changed.
- Keep diffs minimal and focused; add/update `.env.sample.*` when touching configuration.

## Security & Configuration
- Never commit secrets. Use `.env` locally; base it on `.env.sample.*`.
- Key envs: `TOKEN`, `WEB3_SOCKET_PROVIDERS`, `MODULE_ADDRESS`, and URLs (`ETHERSCAN_URL`, `BEACONCHAIN_URL`, `MODULE_UI_URL`).
- The SQLite path is `FILESTORAGE_PATH/sentinel.sqlite3`. Only [Alembic revision 0004](docs/storage-plan.md) may read a trusted legacy pickle during startup.
- Admins: `ADMIN_IDS` (comma- or space-separated Telegram user IDs) to restrict admin-only commands.

# Agents Guide

This document captures practical conventions for working with this repo using agent tooling.

## Config & Env Access
- Prefer `get_config()` from `sentinel.config` over ad-hoc `os.getenv(...)`.
- Import once and reuse a module-level `CFG = get_config()`.
- For tests that tweak env vars, call `get_config.cache_clear()` before re-reading.
- When new envs are introduced, add them to `Config`, update `.env.sample.*`, and use `CFG` everywhere.

## Runtime & Handlers
- Use `app.bootstrap.create_runtime()` to wire the bot: attach new dependencies to `BotRuntime` instead of global singletons.
- Access runtime utilities from handlers through `BotContext`. Use `context.runtime.subscriptions` for chat routing, migrations and source settings. Keep SQLAlchemy sessions out of Telegram handlers and delivery adapters.
- Register new handlers in `handlers/__init__.py` so they are picked up during `register_handlers(runtime)`.
- Keep durable state in SQLite. Use `app.chats` and `app.chain_state` for storage operations. Finish transactions before network calls. PTB `user_data` is for ephemeral interactions.

## Data Models
- Use Pydantic for external data contracts that need structured parsing and validation. Make coercion and unknown-field handling explicit; do not expose raw validation inputs in HTTP errors or logs.
- Use dataclasses for internal values, domain behavior, plans, and snapshots. Prefer frozen dataclasses for values; remember that freezing does not make nested containers immutable.
- A validated Pydantic model may be used directly by a service. Convert to a dataclass only when meaning, shape, or lifecycle changes, as with an Alertmanager webhook becoming operator alerts; do not maintain identical models solely to cross a layer.
- Keep SQLAlchemy models in the persistence boundary when introducing ORM storage. Return explicit values or snapshots when callers outlive a transaction; avoid leaking lazy-loaded ORM state into delivery code.
- Keep format validation with the input schema, domain invariants with the domain object, runtime-dependent checks with the operation, and uniqueness/atomicity with the database transaction.
- Do not add Pydantic or ORM twins for existing dataclasses by default. Configuration and persisted-format migrations must preserve their existing parsing, recovery, and secret-handling contracts.

## Chain Reads & Versioning
- Always read contract state at the event’s block: pass `block_identifier=event.block`.
- Where pre-state is needed, use `event.block - 1` intentionally and document it in code.

## Logging
- No `print`; use module-level `logger` with structured context.
- Warn rather than fail for recoverable issues (e.g., version probe failures, optional filters).

## Typing
- Use built-in types for unions and generics: `str | None`, `set[int]` (Python ≥ 3.11).
- Prefer precise types on public helpers; keep handlers small and focused.
- Do not make constructor/runtime dependencies optional when they are guaranteed by construction. Pass required dependencies explicitly and let missing wiring fail early; reserve `| None` for real absence states and documented fallback behavior.
- Skip `from __future__ import annotations`; the runtime is already Python 3.11, so use stringified forward refs when needed.

## Adding Events/ABIs
- Place new ABIs under `abi/` and import them in `models.py`.
- In `sentinel/modules/<module>/events.py`, use `@register_event(...)` for notifications. Pass `update_state=Adapter.method` to also apply the raw log before buffering, or use `register_event.state_only(...)` for state updates alone.
- Add matching messages and descriptions in `texts.py` for all notifications, including temporarily disabled ones. State-only registrations need neither.
- Keep contract addresses, topic filters, auxiliary logs for aggregators, and ABIs in the module adapter. Subscription setup verifies that registered events have ABIs.
- Use `predicate=Adapter.method` on a registration for state-dependent filtering. It runs in log order before aggregation, so it sees updates from earlier events in the same batch.
