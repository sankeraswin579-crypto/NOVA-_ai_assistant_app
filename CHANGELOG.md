# Changelog

## Nova AI Desktop 1.5.1

- Allow safe nested directory inspection without weakening file-extension or ignored-directory rules.
- Normalize tool arguments before duplicate detection, cache successful directory/search results, and persist that context across task recovery.
- Give repeated failures bounded retries with actionable alternate steps; stop only after repeated no-progress hints or the overall no-progress budget.
- Guide the model to read inventory-selected source/test files after inspection and cap directory-only exploration.
- Add regression coverage for nested directory reads, normalized/cache reuse, distinct paths and repeated-failure recovery.

## Nova AI Desktop 1.5.0

- Prevent an exhausted agent loop from reporting success without verification.
- Reject duplicate execution requests for the same active task.
- Capture packaged backend stdout and stderr in startup diagnostics and request a graceful shutdown before forced cleanup.
- Preserve the supervised approval flow; destructive and command execution safeguards remain in place.

Known limitations: real model-backed end-to-end acceptance requires a reachable Ollama model or configured cloud credentials. Windows installer creation requires a valid signing certificate; an unsigned installer is not produced by the release script.

## Nova AI Desktop 1.3.0

- Recover local coding-agent JSON generations when Ollama truncates a stream, without exposing partial responses.
- Stop repeated identical tool calls and halt after repeated tool failures so invalid arguments do not consume the full run budget.
- Keep generated file changes staged for review and apply them only after approval.

## Unreleased — unified integration

Baseline: `integration/nova-evolution` @ `688a681` merged with
`phase1/repository-intelligence` @ `411ab86`.

### Added

- **Repository intelligence.** A deterministic, model-free index of a local project: languages,
  symbols (`ast` for Python, patterns for TS/JS/Go/Rust/Java/C#/Ruby/PHP), imports resolved to
  real project files, fan-in hotspots, entry points, framework detection and a bounded
  architecture brief. Served by `POST /api/projects/intelligence`, which is local-only.
  (`backend/app/repo_intel.py`)
- **Project memory.** A per-project record of the architecture brief plus conventions,
  decisions and known issues, stored in `project_memory` and exposed through
  `GET/PUT/DELETE /api/projects/memory[/{project_key}]`. Only derived index data and user
  notes are persisted, never file bodies. (`backend/app/project_memory.py`)
- **Repository-aware agents.** `/api/agents/execute` accepts `project_key` and passes stored
  memory plus a fresh index to Architect, QA and Security as untrusted context.
- **Desktop indexing IPC.** `nova:index-project` collects up to 400 files (8,000 characters
  each) through the existing redaction path. (`desktop/project-access.cjs`)
- **Project Explorer panel.** Analyse a repository, inspect the module map, and save project
  memory. (`frontend/src/ProjectWorkspace.tsx`)
- **Migration `0002_project_memory`**, plus legacy validation that accepts a Phase 1 database
  which already contains the table.

### Fixed

- **API tests had no schema.** Removing `Base.metadata.create_all` left the module-level
  `TestClient` without tables, because the lifespan hook does not run for a client that is not
  used as a context manager; three tests on `integration/nova-evolution` failed for this
  reason. A session fixture now calls `ensure_schema()`, so the suite exercises the real
  migration path. (`backend/tests/conftest.py`)

## Unreleased — evolution increment 1

Baseline: upstream `sankeraswin579-crypto/NOVA-_ai_assistant_app` @ `8b32ba6`.

### Fixed

- **Document Q&A no longer fails on a large library.** `retrieve_context` raised
  `Select up to 50 documents for one question.` at 51 documents and
  `This knowledge base has too many indexed chunks for a single search.` above 2,000
  chunks, both reachable from the Writer picker's default "leave empty for all". It now
  selects the 50 most recent documents and scores chunks in id-paged batches, keeping the
  best matches. (`backend/app/rag.py`)
- **API-URL IPC handlers require a trusted renderer.** `nova:get-api-url` and
  `nova:set-api-url` were the only handlers without `assertTrustedRenderer`, so a
  compromised renderer could repoint the app at an attacker-controlled API.
  (`desktop/main.cjs`)
- **A finished agent run's log is frozen.** Only `approval` events may be appended after a
  run closes, so the audit trail of what the agents did cannot be rewritten.
  (`backend/app/main.py`)

### Added

- **Alembic migrations.** `ensure_schema()` replaces `Base.metadata.create_all()` and
  stamps a legacy database at head instead of rebuilding it. Initial revision
  `0001_initial` matches the existing models exactly. (`backend/migrations/`,
  `backend/alembic.ini`, `backend/app/database.py`)
- **Anthropic provider.** `AnthropicAdapter` for the Messages API, with a payload builder
  that normalises turns so a truncated history cannot produce a 400.
  (`backend/app/ai_engine.py`, `backend/app/config.py`)
- **Token usage accounting.** Adapters take an optional usage sink; `AIResult.usage` and
  the stream `done` event report `prompt_tokens` / `completion_tokens` when the provider
  supplies them. OpenAI and Groq need `stream_options.include_usage`, which is now sent.
- **Tests:** retrieval caps (2), IPC guard policy (2), agent-run integrity (extended),
  migrations (3), Anthropic payload/adapter/routing (4), usage plumbing (1).

### Changed

- `ProviderName`, both request schemas and the frontend provider union include `anthropic`.
- `backend/requirements.txt` adds `alembic>=1.13,<2.0`.
- `backend/nova-api.spec` ships `alembic.ini` and `migrations/` with the frozen sidecar.
- `backend/.env.example` documents the four `ANTHROPIC_*` variables.

### Removed

- Nothing. No files were deleted, renamed or moved.

### Upgrade notes

- Run `pip install -r requirements.txt` — Alembic is a new dependency.
- Existing `nova.db` files are migrated in place on first start; take a copy first anyway.
- Cloud routing order now includes Anthropic after OpenAI in `cloud-first` mode. Providers
  without a key and model are skipped, so behaviour is unchanged for existing setups.
