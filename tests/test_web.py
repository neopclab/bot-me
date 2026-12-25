import asyncio
import re
import time
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import httpx
import pytest

from app.jan import JanModel
from app.model_api import ModelAPI
from app.search import make_brief

from app.web import create_app
from app.store import Chat
from app.llm import Model

ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN, "X-Bot-Me": "1"}


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.delenv("JAN_URL", raising=False)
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


def test_next_incoming_is_automatic_even_when_command_window_closed(panel):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    tg = app.state.tg
    tg.online = True
    tg.account = {"owner": 100, "connection": "abc", "reply": True}
    chat = app.state.db.new_chat(200, "Тест")
    chat.last = int(time.time()) - 90000
    client.portal.call(app.state.db.save, chat)
    assert client.post("/api/active", json={"on": True}).is_success
    item = client.get("/api/state").json()["chats"][0]
    assert item["auto_reply"] and not item["can_send"] and not item["rule"]["consent"]
    assert "24 часа" in item["command_block"]
    chat.last = int(time.time())
    item = client.get("/api/state").json()["chats"][0]
    assert item["auto_reply"] and item["can_send"] and not item["command_block"]
    assert client.post("/api/active", json={"on": False}).is_success
    item = client.get("/api/state").json()["chats"][0]
    assert not item["auto_reply"] and "на паузе" in item["command_block"]


def test_manual_draft_never_sends(panel):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    tg = app.state.tg
    tg.call = AsyncMock()
    tg.model.generate = AsyncMock(return_value="Когда тебе удобно?")
    assert client.post("/api/config", json={"owner_commands": False}).is_success
    assert not client.get("/api/state").json()["settings"]["owner_commands"]
    result = client.post("/api/generate", json={"text": "уточни время"})
    assert result.json() == {"text": "Когда тебе удобно?"}
    assert tg.model.generate.call_args.kwargs["draft"]
    assert tg.model.generate.call_args.args[0][-1]["content"].endswith("уточни время")
    tg.call.assert_not_called()
    assert not app.state.db.chats


def test_web_search_switch_and_private_draft(panel):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    tg = app.state.tg
    tg.call = AsyncMock()
    tg.model.generate = AsyncMock(return_value="Данные подтверждены [1]")
    query = "Найди в интернете дату релиза Python"
    tg.search.lookup = AsyncMock(return_value=make_brief("релиз python", [
        ("https://python.org/", {"site": "python.org", "text": "Релиз Python"})]))
    state = client.get("/api/state").json()
    assert not state["settings"]["web_search"] and "status" in state["search"]
    assert client.post("/api/config", json={"web_search": True, "prompt": "Приватная инструкция"}).is_success
    assert client.portal.call(app.state.db.get, "settings")["web_search"] is True
    result = client.post("/api/generate", json={"text": query})
    assert result.json() == {"text": "Данные подтверждены\nhttps://python.org/"}
    tg.search.lookup.assert_awaited_once_with(query)
    assert "Приватная инструкция" not in str(tg.model.generate.call_args)
    assert client.post("/api/config", json={"web_search": False}).is_success
    assert client.post("/api/generate", json={"text": query}).is_success
    assert tg.search.lookup.await_count == 1
    tg.call.assert_not_called()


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


def test_change_api_and_restore_settings(panel, monkeypatch):
    client, app = panel
    config = {"provider": "jan", "url": "http://127.0.0.1:1337/v1"}
    assert client.post("/api/model/list", json=config).status_code == 401
    client.post("/api/login", json={"value": app.state.key})
    assert "Тестовый диалог" not in client.get("/").text
    assert client.post("/api/model", json=config).status_code == 400
    assert client.post("/api/model/list", json=dict(config, url="https://example.org:443")).status_code == 422
    key = "synthetic-local-test"
    authorized = []

    async def available(self):
        authorized.append("Authorization" in self.http.headers)
        return ["local"]

    async def complete(self, *args, **kwargs):
        return "OK"

    monkeypatch.setattr(JanModel, "available", available)
    monkeypatch.setattr(JanModel, "_complete", complete)
    old = app.state.model
    assert client.post("/api/model/list", json=dict(config, key=key)).json() == {"models": ["local"]}
    assert app.state.model is old
    config["model"] = "local"
    response = client.post("/api/model", json=dict(config, key=key))
    assert response.is_success and key not in response.text
    assert old.http.is_closed
    active = app.state.model
    assert active.ready and app.state.tg.model is active
    state = client.get("/api/state")
    assert key not in state.text
    assert state.json()["model_api"] == dict(config, has_key=True)
    assert client.post("/api/model/list", json=config).is_success
    assert client.post("/api/model/list", json=dict(config, url="http://192.168.1.2:1337")).is_success
    assert authorized == [True, True, True, False]
    assert client.post("/api/model", json=dict(config, model="missing")).status_code == 400
    assert app.state.model is active and not active.http.is_closed
    assert app.state.tg.model is active
    assert client.post("/api/detach", json={}).is_success
    saved = client.portal.call(ModelAPI.load, app.state.db)
    assert saved.public() == dict(config, has_key=True)
    assert saved.key.get_secret_value() == key
    assert client.post("/api/model", json=dict(config, key="")).is_success
    assert not client.get("/api/state").json()["model_api"]["has_key"]
    assert "key" not in client.portal.call(app.state.db.get, "model_api")


def test_api_errors_do_not_leak_keys(panel, monkeypatch):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    config = {"provider": "jan", "url": "http://127.0.0.1:1337/v1", "key": "synthetic-private"}
    response = httpx.Response(401, request=httpx.Request("GET", config["url"]), text=config["key"])

    async def reject(self):
        response.raise_for_status()

    monkeypatch.setattr(JanModel, "available", reject)
    for path in ("/api/model/list", "/api/model"):
        result = client.post(path, json=dict(config, model="local"))
        assert result.status_code == 400 and config["key"] not in result.text
    assert client.portal.call(app.state.db.get, "model_api") is None
    invalid = client.post("/api/model", json=dict(config, key="invalid\nkey"))
    assert invalid.status_code == 422 and "invalid" not in invalid.text


def test_panel_manages_facts_without_exposing_them_in_state(panel):
    client, app = panel
    assert client.get("/api/chats/1/facts").status_code == 401
    client.post("/api/login", json={"value": app.state.key})
    assert client.post("/api/config", json={"new_chat_memory": 1000}).is_success
    assert client.get("/api/state").json()["settings"]["new_chat_memory"] == 1000
    chats = app.state.db.chats
    chats[1] = Chat(peer=1, name="Пример")
    chats[2] = Chat(peer=2, name="Другой")
    rule = {"mode": "ai", "memory": 1000, "long_term": True}
    assert client.post("/api/chats/1/rule", json=rule).status_code == 422
    assert client.post("/api/chats/1/rule", json=dict(rule, consent=True)).is_success
    chats[1].remember(22, "user", "Меня зовут Лира.")
    chats[1].remember(23, "user", "Я люблю кофе.")
    client.portal.call(app.state.db.save, chats[1])
    state = client.get("/api/state")
    assert "Лира" not in state.text and "кофе" not in state.text
    assert next(c for c in state.json()["chats"] if c["peer"] == 1)["fact_count"] == 2
    data = client.get("/api/chats/1/facts").json()["facts"]
    assert len(data) == 2 and set(data[0]) == {"id", "ts", "kind", "text"}
    assert client.get("/api/chats/2/facts").json()["facts"] == []
    delete = f"/facts/{data[0]['id']}/delete"
    assert client.post("/api/chats/2" + delete).status_code == 400
    assert client.post("/api/chats/1" + delete).is_success
    assert len(chats[1].facts) == 1 and [m["id"] for m in chats[1].history] == [22]
    assert client.post("/api/chats/1/clear").is_success
    assert not chats[1].facts and not chats[1].history
    assert client.get("/api/chats/1/facts").json() == {"facts": []}


def test_inherited_memory_accepts_only_the_matching_limit(panel):
    client, app = panel
    client.post("/api/login", json={"value": app.state.key})
    chat = app.state.db.new_chat(77, "Собеседник")
    client.portal.call(app.state.db.save, chat)
    saved = client.get("/api/state").json()["chats"][0]
    assert saved["rule"]["auto_consent"] and saved["rule"]["notes_enabled"]
    assert not saved["rule"]["consent"] and not saved["rule"]["long_term"]
    assert "1000" in saved["consent_request"]
    path = "/api/chats/77/rule"
    data = dict(mode="inherit", consent=True, long_term=True, memory=500)
    assert client.post(path, json=data).status_code == 400
    assert client.post(path, json=dict(data, memory=1000)).is_success
    assert chat.rule.long_term and chat.rule.mode == "inherit"
    assert client.post(path, json=dict(mode="inherit", notes_enabled=False)).is_success
    assert not chat.rule.long_term and not chat.rule.consent and chat.memory_limit == 1000


def test_health_distinguishes_external_outage_and_dead_watchdog(panel):
    client, app = panel
    app.state.model.ready = False
    app.state.tg.online = False
    assert client.get("/health").json() == {"ok": True}
    app.state.last_watch = time.monotonic() - 120
    assert client.get("/health").status_code == 503
    assert client.get("/health").json() == {"ok": False}


def test_manual_check_runs_once_and_never_activates_telegram(panel):
    client, app = panel
    assert client.post("/api/check", json={}).status_code == 401
    client.post("/api/login", json={"value": app.state.key})
    tg = app.state.tg
    tg.call = AsyncMock()
    model = app.state.model
    gate = asyncio.Event()
    started = asyncio.Event()

    async def verify(*args, **kwargs):
        started.set()
        await gate.wait()
        return "OK"

    model.available = AsyncMock(return_value=[model.name])
    model._complete = AsyncMock(side_effect=verify)
    assert client.post("/api/check", json={}).json() == {"started": True}
    client.portal.call(started.wait)
    assert client.get("/api/state").json()["health"]["model_checking"]
    assert client.post("/api/check", json={}).json() == {"started": False}
    client.portal.call(gate.set)
    client.portal.call(model.restored.wait)
    h = client.get("/api/state").json()["health"]
    assert h["model_checked"] and not h["model_checking"] and h["next_check"] is None
    assert not tg.enabled
    model._complete.assert_awaited_once()
    tg.call.assert_not_called()


def test_watch_probes_when_due_without_real_telegram(tmp_path, monkeypatch):
    monkeypatch.setenv("KEY_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("JAN_URL", raising=False)
    monkeypatch.setattr("app.web.WATCH_INTERVAL", 0.02)
    monkeypatch.setattr(Model, "prepare", AsyncMock())
    app = create_app()
    with TestClient(app, base_url=ORIGIN, headers=HEADERS) as client:
        model, tg = app.state.model, app.state.tg
        tg.call = AsyncMock()
        model.available = AsyncMock(return_value=[model.name])
        model._complete = AsyncMock(return_value="OK")
        model.next_probe = 0
        client.portal.call(asyncio.sleep, 0.06)
        model._complete.assert_not_called()
        tg.enabled = True
        client.portal.call(asyncio.wait_for, model.restored.wait(), 2)
        assert model.ready and model.next_probe > time.monotonic()
        model._complete.assert_awaited_once()
        tg.call.assert_not_called()
