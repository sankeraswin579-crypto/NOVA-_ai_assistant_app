from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app, client=("127.0.0.1", 8765))


def test_personal_task_crud_lifecycle():
    created = client.post(
        "/api/assistant/tasks",
        json={
            "title": "Prepare weekly sprint summary",
            "notes": "Include test metrics",
            "due_date": "2026-12-25",
            "priority": "high",
        },
    )
    assert created.status_code == 200
    task = created.json()
    task_id = task["id"]
    assert task["title"] == "Prepare weekly sprint summary"
    assert task["priority"] == "high"
    assert task["status"] == "open"

    listed = client.get("/api/assistant/tasks?status=open")
    assert listed.status_code == 200
    assert any(item["id"] == task_id for item in listed.json())

    updated = client.patch(f"/api/assistant/tasks/{task_id}", json={"status": "done"})
    assert updated.status_code == 200
    assert updated.json()["status"] == "done"

    deleted = client.delete(f"/api/assistant/tasks/{task_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True


def test_personal_task_rejects_secrets():
    res = client.post(
        "/api/assistant/tasks",
        json={"title": "Rotate sk_live_1234567890abcdefghij key"},
    )
    assert res.status_code == 422


def test_chat_captures_reminder_and_injects_open_tasks(monkeypatch):
    captured_memory_notes = []

    async def fake_generate_reply(message, history, project_name=None, project_files=None, **kwargs):
        captured_memory_notes.append(kwargs.get("memory_notes", []))
        return "Got it, I've noted that.", "test-model"

    monkeypatch.setattr("app.main.generate_reply", fake_generate_reply)

    res = client.post("/api/chat", json={"message": "Remind me to review the architecture doc"})
    assert res.status_code == 200

    tasks = client.get("/api/assistant/tasks?status=open").json()
    matching = [t for t in tasks if t["title"] == "review the architecture doc"]
    assert matching, "Expected natural-language reminder to create a PersonalTask"
    task_id = matching[0]["id"]

    # Subsequent chat should receive open personal tasks in memory_notes
    res2 = client.post("/api/chat", json={"message": "What is on my plate today?"})
    assert res2.status_code == 200
    assert any(
        title == "Open personal tasks & reminders" and "review the architecture doc" in content
        for title, content in captured_memory_notes[-1]
    )

    client.delete(f"/api/assistant/tasks/{task_id}")
