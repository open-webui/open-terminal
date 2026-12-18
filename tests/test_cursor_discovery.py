import asyncio

import pytest

from open_terminal.agents import cursor


def run_discovery():
    methods = []
    sent = []

    async def send(message):
        sent.append(message)
        methods.append(message["method"])

    async def response(key, value, *, handle=None):
        method = sent[-1]["method"]
        if method == "initialize":
            result = {"protocolVersion": 1}
        elif method == "session/new":
            result = {
                "sessionId": "s1",
                "models": {
                    "availableModels": [{"modelId": "auto", "name": "Auto"}],
                    "currentModelId": "auto",
                },
            }
        else:
            result = {}
        return {"id": value, "result": result}

    models = asyncio.run(cursor.discover(send, response, "/tmp"))
    return methods, models


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("key", ["CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"])
def test_api_key_skips_authenticate(monkeypatch, key):
    monkeypatch.setenv(key, "secret")
    methods, models = run_discovery()
    assert "authenticate" not in methods
    assert models and models[0]["id"] == "auto"


def test_without_api_key_uses_cursor_login():
    methods, _ = run_discovery()
    assert methods.index("authenticate") < methods.index("session/new")
