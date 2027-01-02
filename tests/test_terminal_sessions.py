"""Terminal session lifecycle: sessions nothing can reach are reaped, used ones are kept."""

import time

import pytest
from fastapi.testclient import TestClient

from open_terminal import main

HEADERS = {"Authorization": f"Bearer {main.API_KEY}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "MAX_TERMINAL_SESSIONS", 1)
    monkeypatch.setattr(main, "SESSION_ATTACH_TIMEOUT", 0.2)
    main._terminal_sessions.clear()
    with TestClient(main.app) as test_client:
        yield test_client
        for session_id in list(main._terminal_sessions):
            test_client.delete(f"/api/terminals/{session_id}", headers=HEADERS)
    main._terminal_sessions.clear()


def test_unattached_session_is_reaped_after_the_attach_timeout(client):
    """A create whose client never attaches must not hold the session limit forever."""
    orphan = client.post("/api/terminals", headers=HEADERS)
    assert orphan.status_code == 200

    # Inside the grace period the limit still applies: the session may be about to attach.
    assert client.post("/api/terminals", headers=HEADERS).status_code == 429

    time.sleep(0.3)
    retry = client.post("/api/terminals", headers=HEADERS)
    assert retry.status_code == 200
    assert orphan.json()["id"] not in main._terminal_sessions


def test_attached_session_is_kept(client):
    """A session with a viewer is live, so the limit keeps applying to it."""
    created = client.post("/api/terminals", headers=HEADERS).json()

    with client.websocket_connect(f"/api/terminals/{created['id']}") as ws:
        ws.send_json({"type": "auth", "token": main.API_KEY})
        time.sleep(0.3)
        assert client.post("/api/terminals", headers=HEADERS).status_code == 429
        assert created["id"] in main._terminal_sessions


def test_manage_created_session_is_kept(client):
    """A session opened through /api/terminals/manage is used without a WebSocket viewer."""
    created = client.post("/api/terminals/manage", headers=HEADERS, json={"method": "create"})
    assert created.status_code == 200
    session_id = created.json()["session_id"]

    time.sleep(0.3)
    assert client.post("/api/terminals", headers=HEADERS).status_code == 429
    assert session_id in main._terminal_sessions
