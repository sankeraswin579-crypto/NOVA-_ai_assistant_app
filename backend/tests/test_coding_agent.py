import asyncio
import json
from pathlib import Path
import subprocess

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
