"""Polling watchdog tests. Every Bot API call is intercepted in process."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from app.llm import Problem
from app.store import Store
from app.telegram import Telegram


pytestmark = pytest.mark.asyncio


def profile(reply=True):
    return {"user": {"id": 10}, "id": "example", "is_enabled": True, "rights": {"can_reply": reply}}


def incoming(mid=1, text="Пример"):
    return {"update_id": mid, "business_message": {
        "message_id": mid, "date": int(time.time()), "text": text,
        "chat": {"id": 20, "type": "private"}, "from": {"id": 20},
        "business_connection_id": "example",
    }}


@pytest_asyncio.fixture
async def bot(tmp_path):
    db = Store(tmp_path / "data", tmp_path / "keys")
    model = AsyncMock()
    model.generate.return_value = "Готово"
    tg = Telegram(db, model)
    tg.call = AsyncMock(side_effect=AssertionError("Unexpected API method"))
    tg.account = {"owner": 10, "connection": "example", "reply": True, "offset": 1, "auto_reply": True}
    try:
        yield tg
    finally:
        await tg.close()
        db.db.close()


async def test_no_restart_without_binding_or_after_shutdown(bot):
    await bot.close(detach=True)
    assert bot.poll_healthy
    await bot.watch_poll()
    assert bot.poller is None
    bot.account = {"owner": 10}
    await bot.close()
    await bot.watch_poll()
    assert bot.poller is None
    bot.call.assert_not_called()


async def test_crash_restart_limited_and_probe_required(bot):
    bot.call.side_effect = RuntimeError("synthetic private value")
    bot.start()
    await bot.poller
    assert not bot.poll_healthy and not bot.online
    assert "synthetic private value" not in str(bot.events)
    await bot.watch_poll()
    failed_restart = bot.poller
    await failed_restart
    await bot.watch_poll()
    assert bot.poller is failed_restart
    bot._restart_after = 0
    first_request = asyncio.Event()
    release_probe = asyncio.Event()

    async def recovered(method, **kwargs):
        if method == "getBusinessConnection":
            return profile()
        assert method == "getUpdates"
        if kwargs["timeout"] == 0:
            first_request.set()
            await release_probe.wait()
            return []
        await asyncio.Event().wait()

    bot.call.side_effect = recovered
    await bot.watch_poll()
    await asyncio.wait_for(first_request.wait(), 2)
    assert not bot.connected and not bot.online
    release_probe.set()
    await asyncio.wait_for(bot._poll_ready.wait(), 2)
    assert bot.connected and bot.poll_healthy
    assert bot.events[0]["message"] == "Связь с Telegram установлена"


async def test_no_overlapping_pollers_preserve_offset_and_pause(bot):
    bot.account["auto_reply"] = False
    waiting = asyncio.Event()
    probes = []
    active = 0

    async def fake(method, **kwargs):
        nonlocal active
        if method == "getBusinessConnection":
            return profile()
        assert method == "getUpdates"
        if kwargs["timeout"] == 0:
            probes.append(kwargs["offset"])
            return [incoming()] if len(probes) == 1 else []
        active += 1
        try:
            waiting.set()
            await asyncio.Event().wait()
        finally:
            active -= 1

    bot.call.side_effect = fake
    bot.start()
    await asyncio.wait_for(waiting.wait(), 2)
    original = bot.poller
    await bot.watch_poll()
    assert bot.poll_healthy and bot.poller is original and active == 1
    bot._poll_progress -= 120
    assert not bot.poll_healthy
    bot.backoff = time.time() + 240
    assert bot.poll_healthy
    await bot.watch_poll()
    assert bot.poller is original
    bot.backoff = 0
    waiting.clear()
    await asyncio.gather(bot.watch_poll(), bot.watch_poll())
    await asyncio.wait_for(waiting.wait(), 2)
    assert bot.poller is not original and original.cancelled() and active == 1
    assert bot.online and not bot.enabled and bot.poll_healthy
    assert probes == [1, 2] and bot.store.get("account")["offset"] == 2
    assert bot.store.get("account")["auto_reply"] is False
    bot.model.generate.assert_not_called()


async def test_long_retry_after_is_expected_sleep(bot):
    bot.backoff = time.time() + 250
    bot.start()
    await asyncio.sleep(0)
    assert bot._poll_progress > time.monotonic() + 200
    assert bot.poll_healthy
    await bot.watch_poll()
    bot.call.assert_not_called()


async def test_never_start_second_worker_if_cancellation_is_delayed(bot, monkeypatch):
    monkeypatch.setattr("app.telegram.POLL_CANCEL_TIMEOUT", 0.01)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def slow_exit():
        try:
            started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await finish.wait()

    bot.poller = original = asyncio.create_task(slow_exit())
    await started.wait()
    bot._poll_progress = time.monotonic() - 100
    await bot.watch_poll()
    assert bot.poller is original and not bot.poll_healthy
    bot.call.assert_not_called()
    finish.set()
    await original


@pytest.mark.parametrize("outcome", ["sent", "stop", "revoked", "pause", "ambiguous"])
async def test_poll_outage_preserves_generation_until_updates_rechecked(bot, monkeypatch, outcome):
    monkeypatch.setattr("app.telegram.POLL_RETRY", 0)
    generating = asyncio.Event()
    reconnecting = asyncio.Event()
    resume = asyncio.Event()
    sent = 0
    probes = 0

    async def generate(*args, **kwargs):
        generating.set()
        await reconnecting.wait()
        return "Готово"

    async def fake(method, **kwargs):
        nonlocal sent, probes
        if method == "getBusinessConnection":
            probes += 1
            if probes == 2:
                reconnecting.set()
                await resume.wait()
            return profile(reply=not (outcome == "revoked" and probes == 2))
        if method == "sendMessage":
            sent += 1
            if outcome == "ambiguous":
                raise Problem("Тайм-аут")
            return {"message_id": 2}
        assert method == "getUpdates"
        if probes == 1:
            if kwargs["timeout"] == 0:
                return [incoming()]
            await generating.wait()
            raise Problem("Нет связи")
        if kwargs["timeout"] == 0:
            return [incoming(2, "/stop")] if outcome == "stop" else []
        await asyncio.Event().wait()

    bot.model.generate.side_effect = generate
    bot.call.side_effect = fake
    bot.start()
    await asyncio.wait_for(reconnecting.wait(), 2)
    pending = bot.pending[20]
    await asyncio.sleep(0)
    assert not pending.done() and not bot.online and not sent
    if outcome == "pause":
        bot.activate(False)
    resume.set()
    await asyncio.wait_for(bot._poll_ready.wait(), 2)
    await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 2)
    await bot.watch_poll()
    bot.model.generate.assert_awaited_once()
    assert sent == int(outcome in ("sent", "ambiguous"))
    assert not bot.pending and bot.poll_healthy


async def test_failed_send_rechecks_rights_without_replaying_message(bot):
    requests = []
    await_error = asyncio.Event()
    verified = asyncio.Event()

    async def respond(method, **kwargs):
        requests.append(method)
        if method == "getBusinessConnection":
            return profile(reply=not await_error.is_set())
        if method == "sendMessage":
            await_error.set()
            raise Problem("Нет подтверждения")
        assert method == "getUpdates"
        if kwargs["timeout"] == 0 and not await_error.is_set():
            return [incoming()]
        if kwargs["timeout"] == 0:
            verified.set()
            return []
        if verified.is_set():
            await asyncio.Event().wait()
        await await_error.wait()
        return []

    bot.call.side_effect = respond
    bot.start()
    await asyncio.wait_for(verified.wait(), 2)
    assert requests.count("getBusinessConnection") == 2
    assert requests.count("sendMessage") == 1
    assert not bot.enabled and not bot.connected


async def send_with_fault(bot, monkeypatch, error, *, permanent=False, interrupt=None):
    """Run receive -> respond -> send -> Telegram.call, intercepting even a new client."""
    attempts = []

    async def transport(request):
        if request.url.path.endswith("/getBusinessConnection"):
            return httpx.Response(200, json={"ok": True, "result": profile()})
        assert request.url.path.endswith("/sendMessage")
        attempts.append(json.loads(request.content))
        if len(attempts) == 1 and interrupt:
            # Run after the failed connection unwinds, before sleep(0) resumes.
            asyncio.get_running_loop().call_soon(interrupt)
        if len(attempts) == 1 or permanent:
            raise error("synthetic transport detail", request=request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 2}})

    original_client = httpx.AsyncClient

    def offline_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(transport)
        return original_client(*args, **kwargs)

    monkeypatch.setattr("app.telegram.SEND_RETRY", 0)
    monkeypatch.setattr(httpx, "AsyncClient", offline_client)
    await bot.http.aclose()
    bot.http = offline_client(trust_env=False)
    del bot.call  # Remove the fixture's AsyncMock to exercise the real HTTP error mapping.
    bot.account["token"] = "mock-only"
    bot.online = True
    bot.activate(True)
    bot.receive(incoming())
    task = bot.pending[20]
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
    assert task.cancelled() or task.exception() is None
    assert not bot.pending and not bot.sending and bot.poller is None
    bot.model.generate.assert_awaited_once()
    assert "synthetic transport detail" not in str(bot.events)
    assert "mock-only" not in str(bot.events)
    return attempts


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_connect_failure_retries_once_before_delivery(bot, monkeypatch, error):
    attempts = await send_with_fault(bot, monkeypatch, error)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0]["chat_id"] == 20 and attempts[0]["business_connection_id"] == "example"
    assert attempts[0]["text"] == bot.model.generate.return_value
    assert [item["role"] for item in bot.store.chats[20].history] == ["user", "assistant"]
    assert sum(e["message"] == "Автоответ отправлен" for e in bot.events) == 1


async def test_persistent_connect_failure_stops_after_second_attempt(bot, monkeypatch):
    attempts = await send_with_fault(bot, monkeypatch, httpx.ConnectError, permanent=True)
    assert len(attempts) == 2
    assert not bot.store.chats[20].sent
    assert [item["role"] for item in bot.store.chats[20].history] == ["user"]


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError])
async def test_ambiguous_network_failure_never_retries_delivery(bot, monkeypatch, error):
    attempts = await send_with_fault(bot, monkeypatch, error)
    assert len(attempts) == 1
    assert not bot.store.chats[20].sent
    assert [item["role"] for item in bot.store.chats[20].history] == ["user"]
    assert any("доставка не подтверждена" in e["message"].casefold() for e in bot.events)


@pytest.mark.parametrize("action", ["stop", "pause"])
async def test_pre_delivery_retry_respects_cancellation(bot, monkeypatch, action):
    def interrupt():
        if action == "stop":
            bot.receive(incoming(3, "/stop"))
        else:
            bot.activate(False)

    attempts = await send_with_fault(bot, monkeypatch, httpx.ConnectTimeout, interrupt=interrupt)
    assert len(attempts) == 1
    chat = bot.store.chats[20]
    assert not chat.sent
    if action == "stop":
        assert chat.rule.mode == "off" and not chat.history
    else:
        assert not bot.enabled and bot.account["auto_reply"] is False
