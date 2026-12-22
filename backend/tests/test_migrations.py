import sqlite3

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

from app.database import Base, LEGACY_COLUMNS, _backend_root, _get_alembic_config, ensure_schema
from app.models import Conversation, Message, Note  # noqa: F401  (register tables on Base)

HEAD_REVISION = "0006_personal_tasks"


def _tables(database_path):
    connection = sqlite3.connect(database_path)
    try:
        return {row[0] for row in connection.execute("select name from sqlite_master where type='table'")}
    finally:
        connection.close()


def _revision(database_path):
    connection = sqlite3.connect(database_path)
    try:
        return connection.execute("select version_num from alembic_version").fetchone()[0]
    finally:
        connection.close()


def _create_legacy_database(url, include_project_memory):
    """Build a pre-Alembic NOVA database the way an earlier release did."""
    legacy_engine = create_engine(url)
    tables = [
        table for name, table in Base.metadata.tables.items()
        if name in LEGACY_COLUMNS or (include_project_memory and name == "project_memory")
    ]
    Base.metadata.create_all(bind=legacy_engine, tables=tables)
    with legacy_engine.begin() as connection:
        connection.exec_driver_sql(
            "insert into notes (id, title, content, created_at, updated_at) "
            "values (1, 'Kept note', 'user data must survive', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        )
        connection.exec_driver_sql(
            "insert into conversations (id, title, created_at) values (1, 'Kept conversation', '2026-01-01 00:00:00')"
        )
        connection.exec_driver_sql(
            "insert into messages (id, conversation_id, role, content, created_at) "
            "values (1, 1, 'user', 'kept message', '2026-01-01 00:00:00')"
        )
        if include_project_memory:
            connection.exec_driver_sql(
                "insert into project_memory (id, project_key, project_name, architecture_brief, conventions, "
                "decisions, known_issues, index_json, file_count, created_at, updated_at) "
                "values (1, 'kept-project', 'Kept project', 'brief', 'conventions', '[]', '[]', '{}', 3, "
                "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
    legacy_engine.dispose()


def _create_early_desktop_database(url):
    """Build the earlier desktop schema that predates agent_runs and document_chunks."""
    legacy_engine = create_engine(url)
    tables = [
        table for name, table in Base.metadata.tables.items()
        if name in {"conversations", "messages", "notes", "documents"}
    ]
    Base.metadata.create_all(bind=legacy_engine, tables=tables)
    with legacy_engine.begin() as connection:
        connection.exec_driver_sql(
            "insert into notes (id, title, content, created_at, updated_at) "
            "values (1, 'Local note', 'keep local data', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        )
        connection.exec_driver_sql(
            "insert into conversations (id, title, created_at) values (1, 'Local chat', '2026-01-01 00:00:00')"
        )
        connection.exec_driver_sql(
            "insert into messages (id, conversation_id, role, content, created_at) "
            "values (1, 1, 'user', 'keep this message', '2026-01-01 00:00:00')"
        )
        connection.exec_driver_sql(
            "insert into documents (id, filename, content, created_at) "
            "values (1, 'local.txt', 'keep this document', '2026-01-01 00:00:00')"
        )
    legacy_engine.dispose()


def test_creates_the_full_schema_on_an_empty_database(tmp_path):
    database_path = tmp_path / "fresh.db"
    ensure_schema(f"sqlite:///{database_path}")

    assert {
        "conversations", "messages", "notes", "documents",
        "document_chunks", "agent_runs", "project_memory",
        "coding_tasks", "coding_task_events", "checkpoints", "user_memories", "personal_tasks", "alembic_version",
    } <= _tables(database_path)
    assert _revision(database_path) == HEAD_REVISION

    inspector = inspect(create_engine(f"sqlite:///{database_path}"))
    assert "document_id" in {column["name"] for column in inspector.get_columns("document_chunks")}
    assert inspector.get_indexes("document_chunks"), "document_id must stay indexed for retrieval"
    memory_columns = {column["name"] for column in inspector.get_columns("project_memory")}
    assert {"project_key", "architecture_brief", "conventions", "decisions", "known_issues", "index_json"} <= memory_columns
    memory_indexes = {index["name"] for index in inspector.get_indexes("project_memory")}
    assert "ix_project_memory_project_key" in memory_indexes
    coding_columns = {column["name"] for column in inspector.get_columns("coding_tasks")}
    assert {"execution_state", "cloud_context_consent"} <= coding_columns


def test_upgrades_a_legacy_create_all_database_without_losing_data(tmp_path):
    database_path = tmp_path / "legacy.db"
    legacy_url = f"sqlite:///{database_path}"
    _create_legacy_database(legacy_url, include_project_memory=False)
    assert "alembic_version" not in _tables(database_path)

    ensure_schema(legacy_url)

    assert _revision(database_path) == HEAD_REVISION
    assert "project_memory" in _tables(database_path)
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("select title, content from notes").fetchall() == [
            ("Kept note", "user data must survive")
        ]
        assert connection.execute("select content from messages").fetchone()[0] == "kept message"
    finally:
        connection.close()


def test_upgrades_a_phase1_database_that_already_has_project_memory(tmp_path):
    """A Phase 1 install created project_memory with create_all, before Alembic existed."""
    database_path = tmp_path / "phase1.db"
    legacy_url = f"sqlite:///{database_path}"
    _create_legacy_database(legacy_url, include_project_memory=True)
    assert "alembic_version" not in _tables(database_path)

    ensure_schema(legacy_url)

    assert _revision(database_path) == HEAD_REVISION
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("select project_key, file_count from project_memory").fetchall() == [
            ("kept-project", 3)
        ]
        assert connection.execute("select title from notes").fetchone()[0] == "Kept note"
    finally:
        connection.close()


def test_upgrades_early_desktop_database_and_preserves_all_user_data(tmp_path):
    database_path = tmp_path / "early-desktop.db"
    legacy_url = f"sqlite:///{database_path}"
    _create_early_desktop_database(legacy_url)

    ensure_schema(legacy_url)

    assert _revision(database_path) == HEAD_REVISION
    assert {"agent_runs", "document_chunks", "coding_tasks", "project_memory"} <= _tables(database_path)
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute("select title, content from notes").fetchone() == (
            "Local note", "keep local data",
        )
        assert connection.execute("select title from conversations").fetchone()[0] == "Local chat"
        assert connection.execute("select content from messages").fetchone()[0] == "keep this message"
        assert connection.execute("select filename, content from documents").fetchone() == (
            "local.txt", "keep this document",
        )
    finally:
        connection.close()


def test_ensure_schema_is_idempotent(tmp_path):
    database_path = tmp_path / "repeat.db"
    url = f"sqlite:///{database_path}"
    ensure_schema(url)
    ensure_schema(url)
    assert _revision(database_path) == HEAD_REVISION


def test_downgrade_drops_project_memory_and_keeps_base_tables(tmp_path):
    database_path = tmp_path / "downgrade.db"
    url = f"sqlite:///{database_path}"
    ensure_schema(url)

    command.downgrade(_get_alembic_config(url), "0001_initial")

    assert _revision(database_path) == "0001_initial"
    tables = _tables(database_path)
    assert "project_memory" not in tables
    assert "coding_tasks" not in tables
    assert "user_memories" not in tables
    assert {"conversations", "messages", "notes", "documents", "document_chunks", "agent_runs"} <= tables


def test_refuses_an_unknown_database_without_modifying_it(tmp_path):
    """A database Nova does not recognise must be left exactly as it was."""
    database_path = tmp_path / "unknown.db"
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("create table mystery (id integer primary key, value text)")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="unexpected tables"):
        ensure_schema(f"sqlite:///{database_path}")

    assert "alembic_version" not in _tables(database_path)
    assert "mystery" in _tables(database_path)


def test_frozen_backend_resolves_bundled_alembic_resources(monkeypatch, tmp_path):
    import sys

    bundled_backend = tmp_path / "backend"
    (bundled_backend / "migrations").mkdir(parents=True)
    (bundled_backend / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n", encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert _backend_root() == bundled_backend
    config = _get_alembic_config(f"sqlite:///{(tmp_path / 'frozen.db').as_posix()}")
    assert config.get_main_option('script_location') == str(bundled_backend / 'migrations')
