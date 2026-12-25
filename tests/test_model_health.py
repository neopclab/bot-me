"""Local model recovery must never retry a Telegram delivery."""
import asyncio
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio

from app.jan import JanModel
from app.llm import Problem
from app.store import Store
from app.telegram import Telegram


pytestmark = pytest.mark.asyncio
MESSAGES = [{"role": "user", "content": "Привет!"}]


@pytest_asyncio.fixture
async def model():
    client = JanModel("http://localhost:1337/v1", "local", api_key="example-only")
    client.notify = Mock()
    client.available = AsyncMock(return_value=["local"])
    client._complete = AsyncMock(return_value="OK")
    client._success()
    try:
        yield client
    finally:
        await client.http.aclose()


async def test_skip_busy_or_recent_and_probe_after_idle(model):
    await model.check()
    model._complete.assert_not_called()
    model.next_probe = 0
    await asyncio.gather(model.check(), model.check())
    model._complete.assert_awaited_once()
    assert model.ready and model.checked_at and model.next_probe > time.monotonic()
    assert not model.checking


async def test_stalled_probe_replaces_client_and_rechecks(model):
    first = model.http
    model.PROBE_TIMEOUT = 0.04
    attempts = 0

    async def probe(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.Event().wait()
        return "OK"

    model._complete.side_effect = probe
    await model.check(manual=True)
    assert attempts == 2 and model.ready and model.failures == 0
    assert first.is_closed and first is not model.http
    assert first.base_url == model.http.base_url
    assert model.http.headers["Authorization"] == "Bearer example-only"
    assert "example-only" not in str(model.notify.call_args_list)


async def test_offline_model_retries_with_backoff_then_recovers(model):
    model.available.side_effect = httpx.ConnectError("synthetic-private")
    await model.prepare()
    assert not model.ready and model.failures == 1
    assert 13 < model.next_probe - time.monotonic() <= 15
    await model.check()
    assert model.available.await_count == 1
    for n in range(6):
        model.next_probe = 0
        await model.check()
    assert 298 < model.next_probe - time.monotonic() <= 300
    assert "synthetic-private" not in str(model.notify.call_args_list)
    model.available.side_effect = None
    model.next_probe = 0
    await model.check()
    assert model.ready and model.failures == 0 and model.restored.is_set()
    model._complete.assert_awaited_once()


@pytest.mark.parametrize("failure", ["timeout", "connection", "upstream"])
async def test_generation_retries_after_successful_probe_only(model, failure):
    model.GENERATE_TIMEOUT = 0.03
    requests = []

    async def complete(payload, **kwargs):
        requests.append(payload)
        if len(requests) == 1:
            if failure == "timeout":
                await asyncio.Event().wait()
            if failure == "connection":
                raise httpx.ReadError("example")
            httpx.Response(503, request=httpx.Request("POST", "http://localhost")).raise_for_status()
        if len(requests) == 2:
            return "OK"
        return "Привет!"

    model._complete.side_effect = complete
    assert await model.generate(MESSAGES) == "Привет!"
    assert requests[0] == requests[2] == MESSAGES
    assert len(requests) == 3 and requests[1] != MESSAGES
    assert model.checked_at and model.ready


async def test_rejected_draft_schedules_check_without_sending_draft(model):
    model._complete.return_value = ""
    with pytest.raises(Problem):
        await model.generate(MESSAGES)
    assert model.next_probe <= time.monotonic()
    assert model._complete.await_count == 2
    model._complete.side_effect = ["", "OK"]
    await model.check()
    assert model.ready


async def test_recovery_never_replays_uncertain_send(tmp_path, model):
    db = Store(tmp_path / "data", tmp_path / "keys")
    tg = Telegram(db, model)
    tg.call = AsyncMock(side_effect=Problem("Нет подтверждения Telegram"))
    tg.account = {"owner": 101, "connection": "synthetic", "reply": True}
    tg.online = True
    tg.activate(True)
    model._complete.side_effect = [httpx.ConnectError("synthetic"), "OK", "Привет!"]
    try:
        tg.receive({"business_message": {
            "chat": {"type": "private", "id": 202}, "from": {"id": 202},
            "date": int(time.time()), "message_id": 1, "text": "Привет!",
            "business_connection_id": "synthetic",
        }})
        await asyncio.gather(*tg.pending.values())
        assert model._complete.await_count == 3
        tg.call.assert_awaited_once()
        assert tg.call.await_args.args == ("sendMessage",)
        assert tg.call.await_args.kwargs["text"] == "Привет!"
        assert len(db.chats[202].history) == 1
    finally:
        await tg.close()
        db.db.close()
