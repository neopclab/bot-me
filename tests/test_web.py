import re
import time
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from app.web import create_app
from app.store import Chat
from app.llm import Model

ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN, "X-Bot-Me": "1"}


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setenv("KEY_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))

    async def mock_prepare(self):
        self.ready = True

    monkeypatch.setattr(Model, "prepare", mock_prepare)
    app = create_app()
    with TestClient(app, base_url=ORIGIN, headers=HEADERS) as client:
        yield client, app


def test_login_and_protection(panel):
    client, app = panel
    assert client.get("/api/state").status_code == 401
    assert client.get("/", headers={"Host": "other.test"}).status_code == 403
    assert client.post("/api/login", json={"value": "a"*35}).status_code == 400
    secret = app.state.key
    assert client.post("/api/login", json={"value": secret}).status_code == 200
    response = client.get("/api/state")
    assert response.status_code == 200
    assert secret not in response.text
    assert not response.json()["enabled"]
    assert client.post("/api/active", json={"on": True}).status_code == 400
    assert client.post("/api/active", headers={"Origin": "https://bad.example"}, json={"on": True}).status_code == 403
    assert client.post("/api/attach", json={"value": "secret"}).status_code == 422
    assert "secret" not in client.post("/api/attach", json={"value": "secret"}).text
    client.post("/api/lock")
    assert client.get("/api/state").status_code == 401


def test_settings_do_not_reset_switch(panel):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    tg = app.state.tg
    tg.online = True
    tg.account = {"owner": 100, "connection": "abc", "reply": True}
    for on, default in [(True, "ai"), (False, "off")]:
        assert client.post("/api/active", json={"on": on}).is_success
        assert client.post("/api/config", json={"default": default}).is_success
        assert client.get("/api/state").json()["enabled"] is on
        assert client.portal.call(app.state.db.get, "account")["auto_reply"] is on


def test_owner_command_preview_never_sends(panel):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    tg = app.state.tg
    tg.call = AsyncMock()
    tg.model.generate = AsyncMock(return_value="Когда тебе удобно?")
    assert client.post("/api/config", json={"owner_commands": False}).is_success
    assert not client.get("/api/state").json()["settings"]["owner_commands"]
    result = client.post("/api/generate", json={"text": "/ask уточни время", "prompt": "Коротко"})
    assert result.json() == {"text": "Когда тебе удобно?"}
    assert tg.model.generate.call_args.kwargs["draft"]
    assert tg.model.generate.call_args.args[0][-1]["content"].endswith("уточни время")
    tg.call.assert_not_called()
    assert not app.state.db.chats


def test_page_identifiers(panel):
    client, _ = panel
    html = client.get("/").text
    ids = re.findall(r' id="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    assert 'id="send"' in html
    assert 'value="100">100 реплик' in html


def test_chat_config_and_clear(panel):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    assert client.post("/api/config", json={"prompt": "Тест", "delay": 8}).is_success
    assert client.get("/api/state").json()["settings"]["prompt"] == "Тест"
    assert client.post("/api/config", json={"prompt": "  "}).status_code == 422
    assert client.post("/api/chats/999/rule", json={}).status_code == 400
    c = Chat(peer=1, name="Имя", last=int(time.time()))
    app.state.db.chats[1] = c
    app.state.tg.account["token"] = "fake-token"
    assert client.post("/api/chats/1/rule", json={"mode": "ai", "memory": 100}).status_code == 422
    resp = client.post("/api/chats/1/rule", json={"mode": "ai", "consent": True, "memory": 100})
    assert resp.is_success
    c.remember(10, "user", "Личный текст")
    state = client.get("/api/state")
    assert state.json()["chats"][0]["count"] == 1
    assert "Личный текст" not in state.text and "fake-token" not in state.text
    assert client.post("/api/chats/1/clear").is_success
    assert not c.history
    assert client.post("/api/chats/1/send", json={"latest": 1, "text": "тест"}).status_code == 400
