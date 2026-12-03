import json
import asyncio

import pytest

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import CodingTask
from app.workspace.diff_engine import compute_unified_diff, content_hash

client = TestClient(app, client=("127.0.0.1", 8765))


def test_fastapi_lifespan_migrates_only_the_guarded_temporary_database(monkeypatch):
    async def start_and_stop():
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(start_and_stop())

    monkeypatch.setattr("app.main.settings.database_url", "sqlite:///outside-test-directory.db")
    with pytest.raises(AssertionError, match="outside temporary test directory"):
        asyncio.run(start_and_stop())


def _create_task(tmp_path, *, cloud_context_consent=False, monkeypatch):
    monkeypatch.setattr("app.main.settings.local_project_tools", True)
    response = client.post("/api/coding-tasks", json={
        "task": "Inspect the temporary project.",
        "project_name": "temporary-project",
        "workspace_path": str(tmp_path),
        "cloud_context_consent": cloud_context_consent,
    })
    assert response.status_code == 200
    return response.json()


def test_coding_task_requires_cloud_context_consent_for_cloud_capable_modes(tmp_path, monkeypatch):
    task = _create_task(tmp_path, monkeypatch=monkeypatch)

    cloud_only = client.post(f"/api/coding-tasks/{task['id']}/plan", json={"mode": "cloud-only"})
    automatic = client.post(f"/api/coding-tasks/{task['id']}/run", json={"mode": "automatic"})

    assert cloud_only.status_code == 403
    assert "consent" in cloud_only.json()["detail"].lower()
    assert automatic.status_code == 403
    assert "consent" in automatic.json()["detail"].lower()


def test_local_only_task_can_be_planned_without_cloud_consent(tmp_path, monkeypatch):
    task = _create_task(tmp_path, monkeypatch=monkeypatch)

    async def fake_plan(*args, **kwargs):
        return [{"id": 1, "description": "Inspect the workspace", "status": "pending"}]

    monkeypatch.setattr("app.agents.orchestrator.generate_initial_plan", fake_plan)
    response = client.post(
        f"/api/coding-tasks/{task['id']}/plan",
        json={"mode": "local-only"},
    )

    assert response.status_code == 200
    assert response.json()["plan"][0]["description"] == "Inspect the workspace"
    assert response.json()["status"] == "planned"
    assert response.json()["cloud_context_consent"] is False


def test_command_result_requires_current_approval_and_persists_execution_state(tmp_path, monkeypatch):
    task_data = _create_task(tmp_path, monkeypatch=monkeypatch)
    approval_id = "approval-token-123456"
    with SessionLocal() as db:
        task = db.query(CodingTask).filter(CodingTask.id == task_data["id"]).one()
        task.status = "awaiting_approval"
        task.execution_state = json.dumps({
            "iteration": 2,
            "tool_history": [],
            "pending_approval": {
                "approval_id": approval_id,
                "tool": "run_command",
                "parameters": {"command": "pytest -q", "timeout": 30},
            },
        })
        db.commit()

    wrong_approval = client.post(
        f"/api/coding-tasks/{task_data['id']}/tool-result",
        json={"approval_id": "different-token-12345", "approved": True, "exit_code": 0, "output": "passed"},
    )
    assert wrong_approval.status_code == 409

    result = client.post(
        f"/api/coding-tasks/{task_data['id']}/tool-result",
        json={"approval_id": approval_id, "approved": True, "exit_code": 0, "output": "2 tests passed"},
    )
    assert result.status_code == 200
    assert result.json()["status"] == "executing"
    state = result.json()["execution_state"]
    assert state["pending_approval"] is None
    assert state["tool_history"][-1]["status"] == "success"
    assert state["tool_history"][-1]["output"]["output"] == "2 tests passed"


def test_proposal_approval_applies_checkpoint_and_rollback_restores_file(tmp_path, monkeypatch):
    task_data = _create_task(tmp_path, monkeypatch=monkeypatch)
    target = tmp_path / "calc.py"
    original = "def add(a, b):\n    return a - b\n"
    proposed = "def add(a, b):\n    return a + b\n"
    target.write_text(original, encoding="utf-8")
    diff = compute_unified_diff(original, proposed, "calc.py")
    proposal = {
        "path": "calc.py",
        "action": "edit",
        "original_content": original,
        "proposed_content": proposed,
        "original_hash": content_hash(original),
        "proposed_hash": diff["proposed_hash"],
        "unified_diff": diff["unified_diff"],
        "additions": diff["additions"],
        "deletions": diff["deletions"],
        "summary": "Fix addition",
    }
    with SessionLocal() as db:
        task = db.query(CodingTask).filter(CodingTask.id == task_data["id"]).one()
        task.status = "awaiting_approval"
        task.proposals = json.dumps({"calc.py": proposal})
        task.proposal_set_id = "temporary-approval-test"
        db.commit()

    proposal_response = client.get(f"/api/coding-tasks/{task_data['id']}")
    assert proposal_response.status_code == 200
    approved_paths = [item["path"] for item in proposal_response.json()["proposals"]]
    approval = client.post(
        f"/api/coding-tasks/{task_data['id']}/approve",
        json={"approved_paths": approved_paths},
    )
    assert approval.status_code == 200, approval.text
    checkpoint_id = approval.json()["checkpoint_id"]
    assert approval.json()["applied_files"] == ["calc.py"]
    assert target.read_text(encoding="utf-8") == proposed

    rollback = client.post(
        f"/api/coding-tasks/{task_data['id']}/rollback",
        json={"checkpoint_id": checkpoint_id},
    )
    assert rollback.status_code == 200, rollback.text
    assert rollback.json()["rolled_back"] is True
    assert target.read_text(encoding="utf-8") == original


def test_coding_task_sse_preserves_progress_and_provider_error(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.settings.local_project_tools", True)
    created = client.post("/api/coding-tasks", json={
        "task": "Inspect the temporary project.",
        "project_name": "sse-project",
        "workspace_path": str(tmp_path),
        "cloud_context_consent": False,
    })
    assert created.status_code == 200
    task_id = created.json()["id"]

    async def emit_provider_error(self, task_id, **kwargs):
        kwargs["on_event"]({"type": "provider", "provider": "ollama", "model": "llama3.2:3b", "message": "Using local Ollama."})
        kwargs["on_event"]({"type": "error", "message": "Ollama stream ended before its completion marker; the response may be truncated."})
        task = self.db.query(CodingTask).filter(CodingTask.id == task_id).one()
        task.status = "failed"
        task.error_message = "Ollama stream ended before its completion marker; the response may be truncated."
        self.db.commit()
        self.db.refresh(task)
        return task

    monkeypatch.setattr("app.main.CodingAgentOrchestrator.run_autonomous_loop", emit_provider_error)
    response = client.post(f"/api/coding-tasks/{task_id}/run", json={"mode": "local-only"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert '"type": "provider"' in response.text
    assert '"type": "error"' in response.text
    assert "response may be truncated" in response.text
    assert '"type": "task_update"' in response.text
