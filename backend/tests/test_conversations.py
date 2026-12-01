import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import ensure_schema, get_db
from app.main import app


@pytest.fixture
def conversation_client(tmp_path, monkeypatch):
    database_url = f"sqlite:///{(tmp_path / 'conversations.sqlite').as_posix()}"
    ensure_schema(database_url)

    state = {}

    def reopen_database():
        state["engine"] = create_engine(
            database_url,
            connect_args={"check_same_thread": False},
        )
        state["sessions"] = sessionmaker(
            autocommit=False,
            autoflush=False,
            bind=state["engine"],
        )

    reopen_database()

    def get_test_db():
        with state["sessions"]() as db:
            yield db

    previous_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = get_test_db
    monkeypatch.setattr("app.main.SessionLocal", lambda: state["sessions"]())
    client = TestClient(app, client=("127.0.0.1", 8765))

    yield client, database_url, state, reopen_database

    if previous_override is None:
        app.dependency_overrides.pop(get_db, None)
    else:
        app.dependency_overrides[get_db] = previous_override
    state["engine"].dispose()


def _conversation_id_from_stream(response):
    events = [
        json.loads(line.removeprefix("data: ").strip())
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]
    return next(event["conversation_id"] for event in events if event["type"] == "conversation")


def test_streamed_conversation_round_trip_and_restart(
    conversation_client,
    monkeypatch,
):
    client, database_url, state, reopen_database = conversation_client
    generated_messages = []

    async def fake_stream(messages, **kwargs):
        generated_messages.append(messages)
        yield {"type": "meta", "provider": "gemini", "model": "test-model"}
        yield {"type": "token", "text": f"reply-{len(generated_messages)}"}
        yield {"type": "done"}

    monkeypatch.setattr("app.main.engine.stream", fake_stream)

    first_response = client.post("/api/chat/stream", json={"message": "first question"})
    assert first_response.status_code == 200
    conversation_id = _conversation_id_from_stream(first_response)

    first_history = client.get(f"/api/conversations/{conversation_id}")
    assert first_history.status_code == 200
    assert [message["content"] for message in first_history.json()["messages"]] == [
        "first question",
        "reply-1",
    ]

    followup_response = client.post("/api/chat/stream", json={
        "message": "follow-up question",
        "conversation_id": conversation_id,
    })
    assert followup_response.status_code == 200
    assert _conversation_id_from_stream(followup_response) == conversation_id
    assert [message["content"] for message in generated_messages[1][-3:]] == [
        "first question",
        "reply-1",
        "follow-up question",
    ]

    full_history = client.get(f"/api/conversations/{conversation_id}").json()
    assert [message["content"] for message in full_history["messages"]] == [
        "first question",
        "reply-1",
        "follow-up question",
        "reply-2",
    ]

    state["engine"].dispose()
    ensure_schema(database_url)
    reopen_database()

    after_restart = client.get(f"/api/conversations/{conversation_id}")
    assert after_restart.status_code == 200
    assert [message["content"] for message in after_restart.json()["messages"]] == [
        "first question",
        "reply-1",
        "follow-up question",
        "reply-2",
    ]


def test_conversation_ids_are_scoped_to_the_selected_backend(
    conversation_client,
    tmp_path,
    monkeypatch,
):
    client, _, state, _ = conversation_client

    async def fake_stream(messages, **kwargs):
        yield {"type": "meta", "provider": "ollama", "model": "test-model"}
        yield {"type": "token", "text": "local reply"}
        yield {"type": "done"}

    monkeypatch.setattr("app.main.engine.stream", fake_stream)
    created = client.post("/api/chat/stream", json={"message": "local conversation"})
    assert created.status_code == 200
    conversation_id = _conversation_id_from_stream(created)
    local_sessions = state["sessions"]

    cloud_url = f"sqlite:///{(tmp_path / 'cloud-backend.sqlite').as_posix()}"
    ensure_schema(cloud_url)
    cloud_engine = create_engine(cloud_url, connect_args={"check_same_thread": False})
    state["sessions"] = sessionmaker(autocommit=False, autoflush=False, bind=cloud_engine)
    try:
        assert client.get(f"/api/conversations/{conversation_id}").status_code == 404
    finally:
        state["sessions"] = local_sessions
        cloud_engine.dispose()

    assert client.get(f"/api/conversations/{conversation_id}").status_code == 200


def test_missing_and_invalid_conversation_ids_are_reported(
    conversation_client,
):
    client, _, _, _ = conversation_client

    missing = client.get("/api/conversations/999999")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Conversation not found"

    missing_chat = client.post("/api/chat/stream", json={
        "message": "do not create a replacement conversation",
        "conversation_id": 999999,
    })
    assert missing_chat.status_code == 404

    invalid_path_id = client.get("/api/conversations/0")
    assert invalid_path_id.status_code == 422

    invalid_chat_id = client.post("/api/chat", json={
        "message": "invalid id",
        "conversation_id": 0,
    })
    assert invalid_chat_id.status_code == 422
