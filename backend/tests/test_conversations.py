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


def test_notes_and_documents_persist_across_database_reopen(conversation_client):
    client, database_url, state, reopen_database = conversation_client

    note = client.post('/api/notes', json={'title': 'Persisted note', 'content': 'keep this'})
    assert note.status_code == 200
    note_id = note.json()['id']
    document = client.post('/api/documents', json={
        'filename': 'persisted.txt', 'content': 'Document body survives restart.',
    })
    assert document.status_code == 200
    document_id = document.json()['id']

    assert client.put(f'/api/notes/{note_id}', json={
        'title': 'Edited note', 'content': 'edited content',
    }).status_code == 200
    state['engine'].dispose()
    ensure_schema(database_url)
    reopen_database()

    notes = client.get('/api/notes').json()
    documents = client.get('/api/documents').json()
    assert any(item['id'] == note_id and item['title'] == 'Edited note' for item in notes)
    assert any(item['id'] == document_id and item['filename'] == 'persisted.txt' for item in documents)
    assert client.delete(f'/api/notes/{note_id}').status_code == 200
    assert any(item['id'] == document_id for item in client.get('/api/documents').json())


def test_provider_generation_test_does_not_create_conversation(conversation_client, monkeypatch):
    client, _, _, _ = conversation_client
    async def fake_generate(messages, **kwargs):
        return type('Result', (), {'provider': 'gemini', 'model': 'test-model', 'text': 'test response'})()
    monkeypatch.setattr('app.main.engine.generate', fake_generate)

    response = client.post('/api/ai/generation-test', json={
        'message': 'Reply briefly', 'mode': 'cloud-only', 'provider': 'gemini',
    })
    assert response.status_code == 200
    assert response.json()['reply'] == 'test response'
    assert client.get('/api/conversations').json() == []


def test_automatic_provider_generation_test_is_local_only(conversation_client):
    client, _, _, _ = conversation_client
    remote = TestClient(client.app, client=('192.0.2.10', 1234))
    response = remote.post('/api/ai/generation-test', json={
        'message': 'Reply briefly', 'mode': 'automatic', 'provider': 'gemini',
    })
    assert response.status_code == 403


def test_automatic_generation_test_uses_local_first_engine_path(conversation_client, monkeypatch):
    client, _, _, _ = conversation_client
    captured = {}
    async def fake_generate(messages, **kwargs):
        captured.update(kwargs)
        return type('Result', (), {'provider': 'gemini', 'model': 'test-model', 'text': 'fallback response'})()
    monkeypatch.setattr('app.main.engine.generate', fake_generate)

    response = client.post('/api/ai/generation-test', json={
        'message': 'Reply briefly', 'mode': 'automatic',
    })
    assert response.status_code == 200
    assert captured['mode'] == 'automatic'
    assert captured['provider'] is None
    assert captured['allow_local_fallback'] is True
    assert response.json()['provider'] == 'gemini'
    assert client.get('/api/conversations').json() == []


def test_generation_test_returns_safe_provider_error_without_history(conversation_client, monkeypatch):
    from app.ai_engine import AIEngineError
    client, _, _, _ = conversation_client
    async def fail_generation(messages, **kwargs):
        raise AIEngineError('Gemini API request timed out. Check outbound access from the Nova API host and retry.')
    monkeypatch.setattr('app.main.engine.generate', fail_generation)

    response = client.post('/api/ai/generation-test', json={
        'message': 'Reply briefly', 'mode': 'cloud-only', 'provider': 'gemini',
    })
    assert response.status_code == 503
    assert response.json()['detail'].startswith('Gemini API request timed out.')
    assert 'Traceback' not in response.text
    assert client.get('/api/conversations').json() == []
