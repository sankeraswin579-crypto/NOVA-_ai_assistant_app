import asyncio
import json
from pathlib import Path
import subprocess
import sys

from app.agents.tool_registry import ToolRegistry
from app.agents.tool_schemas import RunCommandInput
from app.agents.execution_loop import ExecutionLoop
from app.agents.task_context import TaskContext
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
    assert "Repeated the identical tool call" in context.tool_history[-1]["error"]
    assert asyncio.run(loop.step()) is False

    assert context.status == "awaiting_approval"
    assert not (tmp_path / "new.py").exists()
    assert context.proposals["new.py"]["proposed_content"] == "VALUE = 1\n"


def test_execution_loop_rejects_empty_and_incomplete_model_json(tmp_path):
    context = TaskContext(3, "Make a change", "temporary", str(tmp_path))
    loop = ExecutionLoop(context, ToolRegistry(str(tmp_path)))
    with pytest.raises(ValueError, match="empty response"):
        loop._parse_model_response("")
    with pytest.raises(ValueError, match="invalid JSON"):
        loop._parse_model_response('{"thought":"unfinished"')
    with pytest.raises(ValueError, match="missing required"):
        loop._parse_model_response('{"thought":"x"}')
    with pytest.raises(ValueError, match="omitted its action"):
        loop._parse_model_response('{"thought":"x","action":null,"is_complete":false}')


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
        {"tool": "delete_file", "parameters": {"path": "obsolete.py"}},
        {"thought": "Initial implementation is ready for review.", "action": None, "is_complete": True, "summary": "CRUD files are ready for review."},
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
            result = {"thought": "Implementing one reviewed change.", "action": payload, "is_complete": False}
        else:
            result = payload
        return AIResult(json.dumps(result), "ollama", "llama3.2:3b")

    monkeypatch.setattr("app.agents.execution_loop.engine.generate", fake_generate)
    context = TaskContext(44, "Create and test a Flask SQLite CRUD API.", "crud", str(tmp_path), max_iterations=12)
    context.plan = [
        {"id": 1, "description": "Create Flask CRUD app", "status": "in_progress"},
        {"id": 2, "description": "Add tests and verify", "status": "pending"},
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
