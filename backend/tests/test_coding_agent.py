import asyncio
import json
from pathlib import Path
import subprocess
import sys

from app.agents.tool_registry import ToolRegistry
from app.agents.tool_schemas import RunCommandInput, TOOL_DEFINITIONS, ToolResult
from app.agents.execution_loop import ExecutionLoop
from app.agents.task_context import TaskContext
from app.workspace.file_operations import WorkspaceSecurityError, list_workspace_directory
from app.workspace.checkpoint_manager import (
    apply_proposals_atomically,
    prepare_checkpoint_manifest,
    rollback_checkpoint_manifest,
)
from pydantic import ValidationError
import pytest


def test_planner_preserves_provider_failure_instead_of_reporting_a_fallback_plan(monkeypatch):
    from app.ai_engine import AIEngineError
    from app.agents.planner import generate_initial_plan

    async def failed_generation(*args, **kwargs):
        raise AIEngineError("Gemini rate limit or quota reached (HTTP 429).")

    monkeypatch.setattr("app.agents.planner.engine.generate", failed_generation)
    with pytest.raises(AIEngineError, match="Gemini rate limit or quota reached"):
        asyncio.run(generate_initial_plan("Add a feature", "temporary", mode="cloud-only"))


def test_planner_receives_workspace_file_inventory_and_avoids_auth_path_bias(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from app.agents.orchestrator import CodingAgentOrchestrator

    (tmp_path / "greeter.py").write_text("def greet(name): return name\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Greeter\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_greeter.py").write_text("def test_greet(): pass\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=value\n", encoding="utf-8")
    task = SimpleNamespace(project_name="", workspace_path=str(tmp_path))

    summary = CodingAgentOrchestrator(db=None)._resolve_workspace_summary(task)

    assert "greeter.py" in summary
    assert "tests/test_greeter.py" in summary
    assert "README.md" in summary
    assert ".env" not in summary


def test_directory_listing_accepts_nested_folder_names_and_rejects_ignored_paths(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    ignored = tmp_path / "node_modules"
    ignored.mkdir()
    (ignored / "package.json").write_text("{}", encoding="utf-8")

    result = list_workspace_directory(str(tmp_path), "tests", depth=1)
    assert [item["path"] for item in result["entries"]] == ["tests/test_app.py"]
    with pytest.raises(WorkspaceSecurityError, match="forbidden"):
        list_workspace_directory(str(tmp_path), "node_modules", depth=1)


def test_repeated_directory_calls_reuse_cache_and_distinct_directories_are_inspected(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    (tmp_path / "tests").mkdir()
    (tmp_path / "src").mkdir()
    responses = [
        {"tool": "list_directory", "parameters": {"path": "tests"}},
        {"tool": "list_directory", "parameters": {"path": "tests", "depth": 2}},
        {"tool": "list_directory", "parameters": {"path": "src", "depth": 1}},
    ]

    async def next_action(*args, **kwargs):
        action = responses.pop(0)
        return AIResult(json.dumps({"thought": "Inspect the requested directory.", "action": action, "is_complete": False}), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", next_action)
    context = TaskContext(411, "Inspect project files", "temporary", str(tmp_path), max_iterations=4)
    registry = ToolRegistry(str(tmp_path))
    real_execute = registry.execute
    actual_calls = []

    def count_real_calls(tool, params):
        actual_calls.append((tool, params))
        return real_execute(tool, params)

    registry.execute = count_real_calls
    loop = ExecutionLoop(context, registry)

    assert asyncio.run(loop.step()) is True
    assert asyncio.run(loop.step()) is True
    assert context.tool_history[-1]["output"]["_cached_reuse"] is True
    assert asyncio.run(loop.step()) is True
    assert len(actual_calls) == 2
    assert [call[1]["path"] for call in actual_calls] == ["tests", "src"]
    assert "CACHED DIRECTORY RESULTS" in loop._build_turn_prompt()


def test_repeated_failed_tool_gets_bounded_recovery_hints_before_task_stops(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    responses = [
        {"thought": "Inspect the requested file.", "action": {"tool": "read_file", "parameters": {"path": "missing.py"}}, "is_complete": False}
        for _ in range(8)
    ]

    async def repeat_action(*args, **kwargs):
        return AIResult(json.dumps(responses.pop(0)), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", repeat_action)
    context = TaskContext(412, "Inspect a missing file", "temporary", str(tmp_path), max_iterations=10)
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))

    for _ in range(6):
        assert asyncio.run(loop.step()) is True
        assert context.status != "failed"
    assert asyncio.run(loop.step()) is False
    assert context.status == "failed"
    assert context.failed_call_counts[next(iter(context.failed_call_counts))] == 2
    assert "failed 2 times" in context.tool_history[-1]["error"]
    assert "no progress" in context.error_message


def test_plan_advances_from_relevant_successful_file_evidence_only(tmp_path):
    context = TaskContext(413, "Inspect then implement", "temporary", str(tmp_path))
    context.plan = [
        {"id": 1, "description": "Inspect backend/test_main.py", "status": "in_progress"},
        {"id": 2, "description": "Implement the backend endpoint", "status": "pending"},
    ]
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))

    loop._advance_plan_from_observation(
        "read_file", {"path": "backend/test_main.py"},
        ToolResult(tool="read_file", status="success", output={"content": "test content"}),
    )
    assert context.plan[0]["status"] == "completed"
    assert context.plan[1]["status"] == "in_progress"


def test_inspection_plan_waits_for_all_named_source_files(tmp_path):
    context = TaskContext(414, "Inspect project", "temporary", str(tmp_path))
    context.plan = [
        {"id": 1, "description": "Inspect backend/main.py and backend/test_main.py", "status": "in_progress"},
        {"id": 2, "description": "Implement the feature", "status": "pending"},
    ]
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))
    first = ToolResult(tool="read_file", status="success", output={"content": "source"})
    context.record_tool_execution("read_file", {"path": "backend/main.py"}, first)
    loop._advance_plan_from_observation("read_file", {"path": "backend/main.py"}, first)
    assert context.plan[0]["status"] == "in_progress"

    second = ToolResult(tool="read_file", status="success", output={"content": "tests"})
    context.record_tool_execution("read_file", {"path": "backend/test_main.py"}, second)
    loop._advance_plan_from_observation("read_file", {"path": "backend/test_main.py"}, second)
    assert context.plan[0]["status"] == "completed"
    assert context.plan[1]["status"] == "in_progress"

    loop._advance_plan_from_observation(
        "edit_file", {"path": "backend/main.py"},
        ToolResult(tool="edit_file", status="error", output=None, error="write rejected"),
    )
    assert context.plan[1]["status"] == "in_progress"


def test_execution_loop_requires_successful_read_before_existing_file_edits(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    target = tmp_path / "greeter.py"
    target.write_text("def greet(name): return name\n", encoding="utf-8")
    original = target.read_text(encoding="utf-8")

    async def edit_without_read(*args, **kwargs):
        return AIResult(json.dumps({
            "thought": "I will edit the likely file.",
            "action": {"tool": "edit_file", "parameters": {"path": "greeter.py", "proposed_content": "def greet(name): return name\n"}},
            "completed_step_id": None,
            "is_complete": False,
        }), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", edit_without_read)
    context = TaskContext(91, "Update the greeting", "greeter", str(tmp_path))
    context.plan = [{"id": 1, "description": "Inspect and edit greeter.py", "status": "in_progress"}]
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))

    assert asyncio.run(loop.step()) is True
    assert context.tool_history[-1]["status"] == "error"
    assert "Read 'greeter.py' successfully before editing" in context.tool_history[-1]["error"]
    assert target.read_text(encoding="utf-8") == original


def test_coding_agent_automatic_mode_enables_local_first_fallback(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    calls = []

    async def complete_generation(messages, **kwargs):
        calls.append(kwargs)
        return AIResult(
            json.dumps({
                "thought": "The project was inspected.",
                "action": None,
                "completed_step_id": None,
                "is_complete": True,
                "summary": "No changes were needed.",
            }),
            "ollama",
            "llama3.2:3b",
        )

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", complete_generation)
    context = TaskContext(3, "Inspect this project", "temporary", str(tmp_path))
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)), mode="automatic", provider="ollama", model="llama3.2:3b")

    assert asyncio.run(loop.step()) is False
    assert calls[0]["allow_local_fallback"] is True


def test_tool_registry_overlay_and_patch_file(tmp_path):
    target = tmp_path / "calc.py"
    target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    overlay = {}
    registry = ToolRegistry(str(tmp_path), proposals_overlay=overlay)

    # 1. Patch file stages a fix
    res = registry.execute("patch_file", {
        "path": "calc.py",
        "search": "    return a - b",
        "replace": "    return a + b",
    })
    assert res.status == "success"
    overlay["calc.py"] = res.output
    assert "+    return a + b" in res.output["unified_diff"]

    # 2. Reading through registry sees the staged edit
    read_res = registry.execute("read_file", {"path": "calc.py"})
    assert read_res.status == "success"
    assert read_res.output["staged"] is True
    assert "return a + b" in read_res.output["content"]

    # 3. Subsequent patch builds on the staged edit while keeping original disk diff
    res2 = registry.execute("patch_file", {
        "path": "calc.py",
        "search": "def add(a, b):",
        "replace": "def add(a: int, b: int) -> int:",
    })
    assert res2.status == "success"
    assert "return a + b" in res2.output["proposed_content"]
    assert res2.output["original_content"] == "def add(a, b):\n    return a - b\n"


def test_model_tool_definitions_share_runtime_validation_constraints():
    read_schema = next(item["parameters"] for item in TOOL_DEFINITIONS if item["name"] == "read_file")

    assert read_schema["additionalProperties"] is False
    assert {"minimum": 1, "type": "integer"} in read_schema["properties"]["line_start"]["anyOf"]
    assert {"exclusiveMinimum": 0, "type": "integer"} in read_schema["properties"]["line_count"]["anyOf"]


def test_tool_registry_patch_errors_and_delete_file(tmp_path):
    target = tmp_path / "dup.py"
    target.write_text("x = 1\nx = 1\n", encoding="utf-8")

    registry = ToolRegistry(str(tmp_path))

    # Ambiguous search block fails unless replace_all=True
    amb = registry.execute("patch_file", {"path": "dup.py", "search": "x = 1", "replace": "x = 2"})
    assert amb.status == "error"
    assert "matched 2 locations" in amb.error

    # Missing search block fails cleanly
    miss = registry.execute("patch_file", {"path": "dup.py", "search": "not_there", "replace": "y"})
    assert miss.status == "error"
    assert "not found" in miss.error

    # Delete file produces delete proposal
    d_res = registry.execute("delete_file", {"path": "dup.py"})
    assert d_res.status == "success"
    assert d_res.output["action"] == "delete"
    assert d_res.output["deletions"] == 2

    # Security: path traversal and secret rejection
    trav = registry.execute("read_file", {"path": "../outside.py"})
    assert trav.status == "error"
    sec = registry.execute("create_file", {"path": "cfg.py", "content": 'API_KEY = "sk_live_12345678901234567890"'})
    assert sec.status == "error"


def test_run_command_rejects_injection_and_requires_desktop_approval(tmp_path):
    with pytest.raises(ValidationError):
        RunCommandInput(command="pytest && whoami")
    with pytest.raises(ValidationError):
        RunCommandInput(command="pytest & whoami")

    registry = ToolRegistry(str(tmp_path))
    blocked = registry.execute("run_command", {"command": "curl https://example.com"})
    assert blocked.status == "error"
    assert "allow-list" in blocked.error

    push = registry.execute("run_command", {"command": "git push"})
    assert push.status == "error"
    assert "allow-list" in push.error

    res = registry.execute("run_command", {"command": "python -m py_compile ok.py"})
    assert res.status == "approval_required"
    assert res.output == {"command": "python -m py_compile ok.py", "timeout": 60}

    install = registry.execute("run_command", {"command": "npm install"})
    assert install.status == "approval_required"
    dev_server = registry.execute("run_command", {"command": "npm run dev"})
    assert dev_server.status == "approval_required"


def test_execution_loop_cancels_an_in_flight_provider_request(monkeypatch, tmp_path):
    async def blocked_generation(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", blocked_generation)
    cancellation_checks = 0

    def should_cancel():
        nonlocal cancellation_checks
        cancellation_checks += 1
        return cancellation_checks > 1

    context = TaskContext(1, "Inspect this project", "temporary", str(tmp_path))
    loop = ExecutionLoop(
        context,
        ToolRegistry(str(tmp_path)),
        should_cancel=should_cancel,
    )

    should_continue = asyncio.run(loop.step())

    assert should_continue is False
    assert context.status == "cancelled"
    assert context.summary == "Task cancelled by user."


def test_execution_loop_reports_provider_failures_without_generic_success(monkeypatch, tmp_path):
    from app.ai_engine import AIEngineError

    async def failed_generation(*args, **kwargs):
        raise AIEngineError("Ollama returned a temporary HTTP 503 error: runner is loading.")

    events = []
    monkeypatch.setattr("app.agents.execution_loop.engine.generate", failed_generation)
    context = TaskContext(2, "Create a file", "temporary", str(tmp_path))
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)), event_callback=events.append)

    assert asyncio.run(loop.step()) is False
    assert context.status == "failed"
    assert "HTTP 503" in context.error_message
    assert any(event["type"] == "error" and "runner is loading" in event["message"] for event in events)


def test_execution_loop_does_not_report_success_after_iteration_budget_without_verification(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    async def inspect(*args, **kwargs):
        return AIResult(json.dumps({
            "thought": "I inspected the workspace inventory.",
            "action": {"tool": "list_directory", "parameters": {"path": "."}},
            "is_complete": False,
        }), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", inspect)
    context = TaskContext(22, "Implement and verify a feature", "temporary", str(tmp_path), max_iterations=1)
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))

    assert asyncio.run(loop.step()) is True
    assert asyncio.run(loop.step()) is False
    assert context.status == "failed"
    assert "budget exhausted" in context.error_message


def test_execution_loop_recovers_bad_arguments_and_stops_repeated_tool_calls(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    responses = [
        {"tool": "create_file", "parameters": {"path": "new.py"}},
        {"tool": "create_file", "parameters": {"path": "new.py", "content": "VALUE = 1\n"}},
        {"tool": "create_file", "parameters": {"path": "new.py", "content": "VALUE = 1\n"}},
        {"thought": "The proposal is ready.", "action": None, "is_complete": True, "summary": "Ready for approval."},
    ]

    async def fake_generate(*args, **kwargs):
        response = responses.pop(0)
        if "tool" in response:
            response = {"thought": "Act on the current step.", "action": response, "is_complete": False}
        return AIResult(json.dumps(response), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", fake_generate)
    context = TaskContext(5, "Create a file", "temporary", str(tmp_path), max_iterations=8)
    registry = ToolRegistry(str(tmp_path), proposals_overlay=context.proposals)
    loop = ExecutionLoop(context, registry)

    assert asyncio.run(loop.step()) is True  # malformed arguments return a repairable tool error
    assert context.tool_history[-1]["status"] == "error"
    assert "content" in context.tool_history[-1]["error"]
    assert asyncio.run(loop.step()) is True  # corrected arguments stage a proposal
    assert asyncio.run(loop.step()) is True  # repeated call is rejected without executing again
    assert "exact action already succeeded" in context.tool_history[-1]["error"]
    assert asyncio.run(loop.step()) is False

    assert context.status == "awaiting_approval"
    assert not (tmp_path / "new.py").exists()
    assert context.proposals["new.py"]["proposed_content"] == "VALUE = 1\n"


def test_execution_loop_allows_repeated_successful_observations(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    responses = [
        {"thought": "Read the project file.", "action": {"tool": "read_file", "parameters": {"path": "readme.md"}}, "is_complete": False},
        {"thought": "Read it again to verify the contents.", "action": {"tool": "read_file", "parameters": {"path": "readme.md"}}, "is_complete": False},
    ]
    (tmp_path / "readme.md").write_text("hello\n", encoding="utf-8")

    async def fake_generate(*args, **kwargs):
        return AIResult(json.dumps(responses.pop(0)), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", fake_generate)
    context = TaskContext(9, "Inspect a file", "temporary", str(tmp_path), max_iterations=3)
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))

    assert asyncio.run(loop.step()) is True
    assert context.tool_history[-1]["status"] == "success"
    assert asyncio.run(loop.step()) is True
    assert context.tool_history[-1]["status"] == "success"


def test_execution_loop_rejects_empty_and_incomplete_model_json(tmp_path):
    context = TaskContext(3, "Make a change", "temporary", str(tmp_path))
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))
    with pytest.raises(ValueError, match="empty response"):
        loop._parse_model_response("")
    with pytest.raises(ValueError, match="truncated JSON"):
        loop._parse_model_response('{"thought":"unfinished"')
    with pytest.raises(ValueError, match="missing required"):
        loop._parse_model_response('{"thought":"x"}')
    with pytest.raises(ValueError, match="omitted its action"):
        loop._parse_model_response('{"thought":"x","action":null,"is_complete":false}')


def test_execution_loop_accepts_prose_and_fenced_json_but_rejects_multiple_objects(tmp_path):
    loop = ExecutionLoop(TaskContext(3, "Inspect", "temporary", str(tmp_path)), ToolRegistry(str(tmp_path)))
    valid = '{"thought":"ready","action":null,"is_complete":true}'
    assert loop._parse_model_response(f"Result follows:\n{valid}\nDone.")["thought"] == "ready"
    assert loop._parse_model_response(f"```json\n{valid}\n```")["is_complete"] is True
    with pytest.raises(ValueError, match="multiple JSON objects"):
        loop._parse_model_response(valid + "\n" + valid)


def test_tool_registry_strict_arguments_ranges_paths_and_python_syntax(tmp_path):
    registry = ToolRegistry(str(tmp_path))
    extra = registry.execute("read_file", {"path": "missing.py", "surprise": True})
    assert extra.status == "error"
    assert "surprise" in extra.error
    (tmp_path / "greeter.py").write_text("def greet(): pass\n", encoding="utf-8")
    near_match = registry.execute("edit_file", {"path": "greet.py", "proposed_content": "def greet(): return 1\n"})
    assert near_match.status == "error"
    assert "Similar path: 'greeter.py'" in near_match.error
    zero_range = registry.execute("read_file", {"path": "missing.py", "line_count": 0})
    assert zero_range.status == "error"

    (tmp_path / "folder").mkdir()
    read_dir = registry.execute("read_file", {"path": "folder"})
    assert read_dir.status == "error"
    invalid_python = registry.execute("create_file", {"path": "bad.py", "content": "def index route():\n    pass\n"})
    assert invalid_python.status == "error"
    assert "invalid at line 1" in invalid_python.error
    assert not (tmp_path / "bad.py").exists()


def test_create_file_can_refine_a_staged_new_file_without_writing_workspace(tmp_path):
    overlay = {}
    registry = ToolRegistry(str(tmp_path), proposals_overlay=overlay)
    first = registry.execute("create_file", {"path": "hello.py", "content": ""})
    assert first.status == "success"
    overlay["hello.py"] = first.output

    refined = registry.execute(
        "create_file",
        {"path": "hello.py", "content": "def greet(name: str) -> str:\n    return f'Hello, {name}!'\n"},
    )
    assert refined.status == "success"
    assert refined.output["proposed_content"].startswith("def greet")
    assert not (tmp_path / "hello.py").exists()


def test_plan_progress_requires_successful_explicit_step_evidence(tmp_path):
    context = TaskContext(3, "Inspect", "temporary", str(tmp_path))
    context.plan = [
        {"id": 1, "description": "Inspect", "status": "in_progress"},
        {"id": 2, "description": "Verify", "status": "pending"},
    ]
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))
    loop._advance_plan(tool_succeeded=True)
    assert context.plan[0]["status"] == "in_progress"
    loop._advance_plan(completed_step_id=1, tool_succeeded=False)
    assert context.plan[0]["status"] == "in_progress"
    loop._advance_plan(completed_step_id=1, tool_succeeded=True)
    assert context.plan[0]["status"] == "completed"
    assert context.plan[1]["status"] == "in_progress"


def test_execution_loop_applies_completion_evidence_from_previous_tool_result(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    responses = [
        {"thought": "Stage the requested file.", "action": {"tool": "create_file", "parameters": {"path": "hello.py", "content": "VALUE = 1\n"}}, "completed_step_id": None, "is_complete": False},
        {"thought": "The proposal is staged and the step is complete.", "action": None, "completed_step_id": 1, "is_complete": True, "summary": "Proposal ready."},
    ]

    async def fake_generate(*args, **kwargs):
        return AIResult(json.dumps(responses.pop(0)), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", fake_generate)
    context = TaskContext(8, "Stage hello.py", "temporary", str(tmp_path))
    context.plan = [{"id": 1, "description": "Stage hello.py", "status": "in_progress"}]
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path), proposals_overlay=context.proposals))

    assert asyncio.run(loop.step()) is True
    assert context.plan[0]["status"] == "in_progress"
    assert asyncio.run(loop.step()) is False
    assert context.plan[0]["status"] == "completed"
    assert context.status == "awaiting_approval"
    assert not (tmp_path / "hello.py").exists()


def test_checkpoint_apply_and_rollback_round_trip(tmp_path):
    app_file = tmp_path / "app.py"
    app_file.write_text("VERSION = 1\n", encoding="utf-8")

    registry = ToolRegistry(str(tmp_path))
    edit_res = registry.execute("patch_file", {
        "path": "app.py",
        "search": "VERSION = 1",
        "replace": "VERSION = 2",
    })
    create_res = registry.execute("create_file", {
        "path": "extra.py",
        "content": "EXTRA = True\n",
    })
    proposals = [edit_res.output, create_res.output]

    manifest = prepare_checkpoint_manifest(str(tmp_path), 1, "proj", "set-1", proposals)
    apply_res = apply_proposals_atomically(str(tmp_path), proposals, manifest)
    assert apply_res["applied"] is True
    assert app_file.read_text(encoding="utf-8") == "VERSION = 2\n"
    assert (tmp_path / "extra.py").read_text(encoding="utf-8") == "EXTRA = True\n"

    rollback_res = rollback_checkpoint_manifest(str(tmp_path), manifest)
    assert rollback_res["rolled_back"] is True
    assert app_file.read_text(encoding="utf-8") == "VERSION = 1\n"
    assert not (tmp_path / "extra.py").exists()


def test_flask_sqlite_coder_review_approval_test_repair_workflow(monkeypatch, tmp_path):
    """Exercise staged diffs, explicit approval, test feedback, repair, and Git verification."""
    from app.ai_engine import AIResult

    (tmp_path / "obsolete.py").write_text("LEGACY = True\n", encoding="utf-8")
    app_source = '''from flask import Flask, jsonify, request
import sqlite3

app = Flask(__name__)
DB_PATH = "crud.sqlite3"

def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
    return conn

@app.post("/items")
def create_item():
    name = request.json.get("name", "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    with connect_db() as conn:
        cursor = conn.execute("INSERT INTO items(name) VALUES (?)", (name,))
        return jsonify({"id": cursor.lastrowid, "name": name}), 201

if __name__ == "__main__":
    app.run()
'''
    tests_source = '''from app import app

def test_create_and_list_items():
    client = app.test_client()
    created = client.post("/items", json={"name": "alpha"})
    assert created.status_code == 201
    assert created.json["name"] == "alpha"
    listed = client.get("/items")
    assert listed.status_code == 200
    assert listed.json == [{"id": 1, "name": "alpha"}]
'''
    outputs = [
        {"tool": "create_file", "parameters": {"path": "app.py", "content": app_source}},
        {"tool": "create_file", "parameters": {"path": "test_app.py", "content": tests_source}},
        {"tool": "read_file", "parameters": {"path": "obsolete.py"}},
        {"tool": "delete_file", "parameters": {"path": "obsolete.py"}, "completed_step_id": 1},
        {"thought": "Initial implementation is ready for review.", "action": None, "completed_step_id": 1, "is_complete": True, "summary": "CRUD files are ready for review."},
        {"tool": "read_file", "parameters": {"path": "app.py"}},
        {"tool": "patch_file", "parameters": {
            "path": "app.py",
            "search": '@app.post("/items")',
            "replace": '''@app.get("/items")
def list_items():
    with connect_db() as conn:
        rows = conn.execute("SELECT id, name FROM items ORDER BY id").fetchall()
        return jsonify([dict(row) for row in rows])

@app.post("/items")''',
        }},
        {"thought": "CRUD tests pass after repair.", "action": None, "is_complete": True, "summary": "CRUD app verified."},
    ]

    async def fake_generate(*args, **kwargs):
        payload = outputs.pop(0)
        if "tool" in payload:
            result = {
                "thought": "Implementing one reviewed change.",
                "action": {"tool": payload["tool"], "parameters": payload["parameters"]},
                "completed_step_id": payload.get("completed_step_id"),
                "is_complete": False,
            }
        else:
            result = payload
        return AIResult(json.dumps(result), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", fake_generate)
    context = TaskContext(44, "Create and test a Flask SQLite CRUD API.", "crud", str(tmp_path), max_iterations=12)
    context.plan = [
        {"id": 1, "description": "Stage the initial reviewable proposal set", "status": "in_progress"},
    ]
    registry = ToolRegistry(str(tmp_path), proposals_overlay=context.proposals)
    loop = ExecutionLoop(context, registry)

    async def run_until_pause():
        keep_running = True
        while keep_running:
            keep_running = await loop.step()

    asyncio.run(run_until_pause())
    assert context.status == "awaiting_approval"
    assert set(context.proposals) == {"app.py", "test_app.py", "obsolete.py"}
    assert not (tmp_path / "app.py").exists()  # Review-first means no workspace writes yet.
    assert all(proposal["unified_diff"] for proposal in context.proposals.values())
    assert "-LEGACY = True" in context.proposals["obsolete.py"]["unified_diff"]
    assert (tmp_path / "obsolete.py").exists()

    # User explicitly approves the initial proposal set.
    first_proposals = list(context.proposals.values())
    first_manifest = prepare_checkpoint_manifest(str(tmp_path), 44, "crud", context.proposal_set_id, first_proposals)
    apply_proposals_atomically(str(tmp_path), first_proposals, first_manifest)
    assert not (tmp_path / "obsolete.py").exists()
    assert first_manifest["checkpoint_id"]
    for proposal in context.proposals.values():
        proposal["_applied_in_loop"] = True
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@nova.local"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Nova Test"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "app.py", "test_app.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "approved initial proposal"], cwd=tmp_path, check=True, capture_output=True)

    failing = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_app.py"], cwd=tmp_path,
        text=True, capture_output=True,
    )
    assert failing.returncode != 0
    assert "405" in failing.stdout + failing.stderr
    context.tool_history.append({"iteration": context.iteration, "tool": "run_command", "status": "error", "output": failing.stdout[-1200:], "error": "pytest exited with code 1"})
    context.status = "executing"

    # The agent uses the failed test result to stage a focused patch, pending another approval.
    assert asyncio.run(loop.step()) is True  # repair workflow re-reads the file before editing
    assert context.tool_history[-1]["tool"] == "read_file"
    assert context.tool_history[-1]["status"] == "success"
    assert asyncio.run(loop.step()) is True
    assert "list_items" in context.proposals["app.py"]["proposed_content"]
    assert app_source in context.proposals["app.py"]["original_content"]
    assert "list_items" not in (tmp_path / "app.py").read_text(encoding="utf-8")
    assert asyncio.run(loop.step()) is False
    assert context.status == "awaiting_approval"

    repair_proposal = context.proposals["app.py"]
    repair_manifest = prepare_checkpoint_manifest(str(tmp_path), 44, "crud", context.proposal_set_id, [repair_proposal])
    apply_proposals_atomically(str(tmp_path), [repair_proposal], repair_manifest)
    (tmp_path / "crud.sqlite3").unlink(missing_ok=True)
    passed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_app.py"], cwd=tmp_path,
        text=True, capture_output=True,
    )
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "1 passed" in passed.stdout
    git_diff = subprocess.run(["git", "diff", "--", "app.py"], cwd=tmp_path, text=True, capture_output=True, check=True)
    assert '+@app.get("/items")' in git_diff.stdout
    diff_check = subprocess.run(["git", "diff", "--check"], cwd=tmp_path, text=True, capture_output=True, check=True)
    assert not diff_check.stdout
    rolled_back = rollback_checkpoint_manifest(str(tmp_path), repair_manifest)
    assert rolled_back["rolled_back"] is True
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == app_source


def test_git_tools_in_workspace(tmp_path):
    # Initialize a tiny local git repo to test git_status, git_diff, git_log
    try:
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@nova.local"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Nova Test"], cwd=tmp_path, check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git CLI not available")

    readme = tmp_path / "README.md"
    readme.write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=tmp_path, check=True, capture_output=True)

    readme.write_text("# Demo\nUpdated line\n", encoding="utf-8")
    registry = ToolRegistry(str(tmp_path))

    st = registry.execute("git_status", {})
    assert st.status == "success"
    assert "README.md" in st.output["status"]

    df = registry.execute("git_diff", {"path": "README.md"})
    assert df.status == "success"
    assert "+Updated line" in df.output["diff"]

    lg = registry.execute("git_log", {"limit": 5})
    assert lg.status == "success"
    assert any("initial" in line for line in lg.output["commits"])


def test_find_files_and_get_symbols_tools(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "auth_service.py").write_text(
        "class AuthService:\n    def verify_token(self, token: str) -> bool:\n        return bool(token)\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_auth.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    registry = ToolRegistry(str(tmp_path))
    found = registry.execute("find_files", {"pattern": "*auth*"})
    assert found.status == "success"
    assert sorted(item["path"] for item in found.output["files"]) == ["src/auth_service.py", "tests/test_auth.py"]

    syms = registry.execute("get_symbols", {"path": "src/auth_service.py"})
    assert syms.status == "success"
    names = [s["name"] for s in syms.output["symbols"]]
    assert "AuthService" in names
    assert "verify_token" in names


def test_patch_file_tolerates_trailing_whitespace_and_returns_line_hint(tmp_path):
    target = tmp_path / "app.py"
    target.write_text("def hello():   \n    return 'world'\n", encoding="utf-8")
    registry = ToolRegistry(str(tmp_path))

    res = registry.execute("patch_file", {
        "path": "app.py",
        "search": "def hello():\n    return 'world'",
        "replace": "def hello():\n    return 'nova'",
    })
    assert res.status == "success"
    assert "return 'nova'" in res.output["proposed_content"]

    miss = registry.execute("patch_file", {
        "path": "app.py",
        "search": "def hello():\n    return 'missing'",
        "replace": "x",
    })
    assert miss.status == "error"
    assert "Closest lines around L1" in miss.error


def test_execution_loop_normalizes_local_ollama_json_quirks_and_pins_context(tmp_path):
    (tmp_path / "mod.py").write_text("ALPHA = 1\nBETA = 2\n", encoding="utf-8")
    context = TaskContext(77, "Inspect mod.py", "demo", str(tmp_path))
    registry = ToolRegistry(str(tmp_path))
    loop = ExecutionLoop(context, registry)

    raw = (
        "<think>Thinking about reading the file.</think>\n"
        '{"reasoning":"Read mod.py","action":{"tool":"patch_file","file_path":"mod.py","old_text":"ALPHA = 1","new_text":"ALPHA = 2"},"is_complete":false,"extra_note":"ignored"}'
    )
    parsed = loop._parse_model_response(raw)
    assert parsed["thought"] == "Read mod.py"
    assert parsed["action"] == {
        "tool": "patch_file",
        "parameters": {"path": "mod.py", "search": "ALPHA = 1", "replace": "ALPHA = 2"},
    }

    read_res = registry.execute("read_file", {"path": "mod.py"})
    context.record_tool_execution("read_file", {"path": "mod.py"}, read_res)
    for idx in range(6):
        context.record_tool_execution("list_directory", {"path": "."}, ToolResult(tool="list_directory", status="success", output={"entries": []}))
    prompt = loop._build_turn_prompt()
    assert "PINNED CONTEXT" in prompt
    assert "L1: ALPHA = 1" in prompt



def test_native_ollama_conversation_compaction_keeps_complete_recent_turns(tmp_path):
    from app.agents.execution_loop import ExecutionLoop, MAX_NATIVE_CONVERSATION_MESSAGES

    context = TaskContext(9900, "Inspect a repository", "temporary", str(tmp_path), max_iterations=30)
    context.agent_messages = [{"role": "system", "content": "native tool system"}]
    for index in range(12):
        context.agent_messages.extend([
            {"role": "user", "content": f"Inspect turn {index}"},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {
                "name": "list_directory", "arguments": {"path": f"src/{index}"},
            }}]},
            {"role": "tool", "tool_name": "list_directory", "content": json.dumps({
                "status": "success", "output": {"entries": [f"file-{index}.py"]},
            })},
        ])

    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))
    loop._compact_native_conversation()

    messages = context.agent_messages
    assert messages[0] == {"role": "system", "content": "native tool system"}
    assert messages[1]["role"] == "user"
    assert len(messages[1:]) <= MAX_NATIVE_CONVERSATION_MESSAGES
    for index, message in enumerate(messages):
        if message.get("role") == "tool":
            assert index > 1
            assert messages[index - 1].get("role") == "assistant"
            assert messages[index - 1].get("tool_calls")
    assert any(message.get("content") == "Inspect turn 11" for message in messages)


def test_execution_loop_executes_ollama_native_tool_call_and_saves_tool_conversation(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    target = tmp_path / "demo.py"
    target.write_text("VALUE = 42\n", encoding="utf-8")
    assistant_message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": "call-read-1",
            "function": {"name": "read_file", "arguments": {"path": "demo.py"}},
        }],
    }

    async def native_tool_generation(*args, **kwargs):
        assert kwargs["tools"]
        return AIResult(
            "", "ollama", "llama3.2:3b",
            tool_calls=assistant_message["tool_calls"],
            assistant_message=assistant_message,
        )

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", native_tool_generation)
    context = TaskContext(9901, "Inspect demo.py", "temporary", str(tmp_path), max_iterations=3)
    context.plan = [{"id": 1, "description": "Read demo.py", "status": "in_progress"}]
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))

    assert asyncio.run(loop.step()) is True
    assert context.tool_history[-1]["tool"] == "read_file"
    assert context.tool_history[-1]["status"] == "success"
    assert context.agent_messages[-2] == assistant_message
    assert context.agent_messages[-1]["role"] == "tool"
    assert context.agent_messages[-1]["tool_name"] == "read_file"
    assert '"status": "success"' in context.agent_messages[-1]["content"]
    serialized = context.serialize_state()
    assert serialized["agent_messages"] == context.agent_messages


def test_read_only_permission_blocks_native_write_tool_before_workspace_changes(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    created = tmp_path / "must-not-exist.py"
    assistant_message = {
        "role": "assistant",
        "content": "I will create a helper.",
        "tool_calls": [{
            "id": "call-create-denied",
            "function": {
                "name": "create_file",
                "arguments": {"path": "must-not-exist.py", "content": "print('no')\n"},
            },
        }],
    }

    async def request_write_tool(*args, **kwargs):
        available = {item["function"]["name"] for item in kwargs["tools"]}
        assert "create_file" not in available
        assert "read_file" in available
        return AIResult(
            assistant_message["content"],
            "ollama",
            "qwen2.5-coder:3b",
            tool_calls=assistant_message["tool_calls"],
            assistant_message=assistant_message,
        )

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", request_write_tool)
    context = TaskContext(
        9902, "Inspect only; do not modify any files.", "temporary", str(tmp_path),
        permission_mode="read_only",
    )
    registry = ToolRegistry(str(tmp_path), permission_mode="read_only")
    loop = ExecutionLoop(context, registry, provider="ollama", model="qwen2.5-coder:3b")

    assert asyncio.run(loop.step()) is False
    assert context.status == "failed"
    assert "Permission violation" in context.error_message
    assert not created.exists()
    assert context.tool_history[-1]["tool"] == "create_file"
    assert context.tool_history[-1]["status"] == "error"
    assert context.agent_messages[-1]["role"] == "tool"
    assert "read-only" in context.agent_messages[-1]["content"]


def test_read_only_tool_registry_independently_rejects_write_and_command_tools(tmp_path):
    registry = ToolRegistry(str(tmp_path), permission_mode="read_only")

    create_result = registry.execute("create_file", {
        "path": "blocked.py",
        "content": "VALUE = 1\n",
    })
    command_result = registry.execute("run_command", {
        "command": "pytest -q",
        "timeout": 30,
    })

    assert create_result.status == "error"
    assert command_result.status == "error"
    assert "read-only" in create_result.error
    assert "read-only" in command_result.error
    assert not (tmp_path / "blocked.py").exists()


def test_task_context_serializes_read_only_permission_for_resume(tmp_path):
    context = TaskContext(
        9903, "Read-only inspection", "temporary", str(tmp_path), permission_mode="read_only",
    )

    restored = context.serialize_state()

    assert restored["permission_mode"] == "read_only"


def test_read_only_mode_filters_write_tools_and_allows_file_inspection(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    target = tmp_path / "package.json"
    target.write_text('{"name":"demo"}', encoding="utf-8")
    observed_tool_names = []

    async def read_with_filtered_tools(*args, **kwargs):
        observed_tool_names.extend(item["function"]["name"] for item in kwargs["tools"])
        assistant_message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-read-only",
                "function": {"name": "read_file", "arguments": {"path": "package.json"}},
            }],
        }
        return AIResult(
            "", "ollama", "qwen2.5-coder:3b",
            tool_calls=assistant_message["tool_calls"],
            assistant_message=assistant_message,
        )

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", read_with_filtered_tools)
    context = TaskContext(
        9904, "Read-only inspection of package.json", "temporary", str(tmp_path),
        permission_mode="read_only",
    )
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path), permission_mode="read_only"),
                         provider="ollama", model="qwen2.5-coder:3b")

    assert asyncio.run(loop.step()) is True
    assert "read_file" in observed_tool_names
    assert "create_file" not in observed_tool_names
    assert "edit_file" not in observed_tool_names
    assert "patch_file" not in observed_tool_names
    assert "delete_file" not in observed_tool_names
    assert "run_command" not in observed_tool_names
    assert context.tool_history[-1]["status"] == "success"


def test_permission_mode_detects_read_only_language_without_overblocking_no_command_requests():
    from app.agents.task_permissions import resolve_task_permission_mode

    assert resolve_task_permission_mode(
        "Read frontend/package.json. Do not modify, create, or delete any files. Do not execute terminal commands."
    ) == "read_only"
    assert resolve_task_permission_mode("Inspect only and explain what the source does.") == "read_only"
    assert resolve_task_permission_mode("Implement the fix, but do not run terminal commands.") == "workspace_write"
    assert resolve_task_permission_mode("Review and do not modify README; update the source file.") == "workspace_write"
    assert resolve_task_permission_mode("Review the workspace", "read_only") == "read_only"


def test_read_only_planner_prompt_and_fallback_do_not_request_edits(monkeypatch):
    from app.ai_engine import AIResult
    from app.agents.planner import generate_initial_plan

    captured = []

    async def malformed_plan(messages, **kwargs):
        captured.extend(messages)
        return AIResult("plain text, not a plan", "ollama", "qwen2.5-coder:3b")

    monkeypatch.setattr("app.agents.planner.engine.generate", malformed_plan)
    plan = asyncio.run(generate_initial_plan(
        "Inspect frontend/package.json. Do not modify any files.",
        "temporary",
        permission_mode="read_only",
    ))

    assert "TASK PERMISSION: READ-ONLY" in captured[-1]["content"]
    assert len(plan) == 2
    assert all("edit" not in step["description"].lower() for step in plan)
    assert all("stage" not in step["description"].lower() for step in plan)


def test_execution_loop_recovers_text_embedded_ollama_tool_calls(tmp_path):
    loop = ExecutionLoop(TaskContext(101, "Inspect", "demo", str(tmp_path)), ToolRegistry(str(tmp_path)))

    p1 = loop._parse_model_response('```json\n{"name": "list_directory", "arguments": {"path": ".", "depth": 2}}\n```')
    assert p1["is_complete"] is False
    assert p1["action"] == {"tool": "list_directory", "parameters": {"path": ".", "depth": 2}}

    p2 = loop._parse_model_response('<tool_call>{"name": "read_file", "arguments": {"file_path": "app.py"}}</tool_call>')
    assert p2["action"] == {"tool": "read_file", "parameters": {"path": "app.py"}}

    p3 = loop._parse_model_response('{"function": {"name": "search_files", "arguments": "{\\"query\\": \\"add\\"}"}}')
    assert p3["action"] == {"tool": "search_files", "parameters": {"query": "add"}}


def test_read_only_task_completes_after_inspection_without_run_command(monkeypatch, tmp_path):
    from app.ai_engine import AIResult

    (tmp_path / "app.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")
    context = TaskContext(102, "Inspect app.py and explain it.", "demo", str(tmp_path), permission_mode="read_only")
    context.plan = [{"id": 1, "description": "Read app.py", "status": "pending"}]
    registry = ToolRegistry(str(tmp_path), permission_mode="read_only")
    loop = ExecutionLoop(context, registry, mode="local-only", provider="ollama", model="qwen2.5-coder:3b")

    responses = iter([
        AIResult(
            "",
            "ollama",
            "qwen2.5-coder:3b",
            tool_calls=[{"function": {"name": "read_file", "arguments": {"path": "app.py"}}}],
        ),
        AIResult(
            '{"thought":"I read app.py.","action":null,"completed_step_id":1,"is_complete":true,"summary":"app.py defines hello() returning world."}',
            "ollama",
            "qwen2.5-coder:3b",
        ),
    ])

    async def fake_generate(*args, **kwargs):
        return next(responses)

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", fake_generate)
    assert asyncio.run(loop.step()) is True
    assert asyncio.run(loop.step()) is False
    assert context.status == "completed"
    assert "hello()" in context.summary
