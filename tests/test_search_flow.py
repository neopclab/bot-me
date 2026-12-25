import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from app.store import Chat, Store
from app.telegram import Telegram


pytestmark = pytest.mark.asyncio
QUERY = "Какая сегодня погода в Казани?"
HISTORY = "Личная реплика из истории"


@pytest_asyncio.fixture
async def tg(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_ME_SEARXNG", "1")
    store = Store(tmp_path / "db", tmp_path / "keys")
    store.settings.web_search = True
    store.settings.delay = 0
    chat = Chat(peer=200, name="Тест", seen=1, last=int(time.time()) - 5, automatic_memory=1000)
    chat.rule.prompt = "Личная инструкция"
    chat.remember(1, "user", HISTORY)
    store.save(chat)
    model = AsyncMock()
    model.generate.return_value = "Сегодня ясно."
    bot = Telegram(store, model)
    bot.account = {"owner": 100, "connection": "abc", "reply": True}
    bot.online = True
    bot.activate(True)
    bot.started -= 2
    bot.call = AsyncMock(return_value={"message_id": 80})
    bot.search.lookup = AsyncMock(return_value=None)
    try:
        yield bot
    finally:
        await bot.close()
        store.db.close()


def message(text, mid=11, *, owner=False, private=False):
    data = {
        "message_id": mid, "date": int(time.time()), "text": text,
        "chat": {"type": "private", "id": 100 if private else 200, "first_name": "Тест"},
        "from": {"id": 100 if owner or private else 200},
    }
    if private:
        return {"message": data}
    return {"business_message": {**data, "business_connection_id": "abc"}}


def hit():
    return SimpleNamespace(
        messages=[{"role": "system", "content": "Публичная сводка погоды"},
                  {"role": "user", "content": QUERY}],
        finish=Mock(return_value="Сегодня ясно. https://example.org/weather"),
    )


async def flush(tg):
    await asyncio.wait_for(asyncio.gather(*tg.pending.values()), timeout=2)


@pytest.mark.parametrize("route", ["incoming", "owner", "private"])
async def test_lookup_and_generation_are_isolated_from_chat(tg, route):
    result = hit()
    tg.search.lookup.return_value = result
    updates = {
        "incoming": message(QUERY),
        "owner": message("/ai " + QUERY, owner=True),
        "private": message("/ai #200 " + QUERY, private=True),
    }
    tg.receive(updates[route])
    await flush(tg)

    tg.search.lookup.assert_awaited_once_with(QUERY)
    tg.model.generate.assert_awaited_once()
    assert tg.model.generate.await_args.args[0] == result.messages
    assert HISTORY not in str(tg.model.generate.await_args)
    assert tg.store.chats[200].rule.prompt not in str(tg.model.generate.await_args)
    result.finish.assert_called_once_with(tg.model.generate.return_value)
    tg.call.assert_awaited_once()
    assert tg.call.await_args.args == ("sendMessage",)
    assert tg.call.await_args.kwargs["chat_id"] == 200
    assert tg.call.await_args.kwargs["text"] == result.finish.return_value


@pytest.mark.parametrize("enabled", [False, True])
async def test_disabled_or_skipped_search_preserves_local_history(tg, enabled):
    tg.store.settings.web_search = enabled
    tg.receive(message(QUERY))
    await flush(tg)
    if enabled:
        tg.search.lookup.assert_awaited_once_with(QUERY)
    else:
        tg.search.lookup.assert_not_awaited()
    tg.model.generate.assert_awaited_once()
    assert HISTORY in str(tg.model.generate.await_args.args[0])
    tg.call.assert_awaited_once()
    assert tg.call.await_args.kwargs["text"] == tg.model.generate.return_value


@pytest.mark.parametrize("case", ["ask", "template", "pause", "off", "stop", "peer_command"])
async def test_search_is_skipped_outside_eligible_replies(tg, case):
    update = message(QUERY)
    if case == "ask":
        tg.model.generate.return_value = "Какая у тебя погода?"
        update = message("/ask " + QUERY, owner=True)
    elif case in ("template", "off"):
        tg.store.settings.default = case
    elif case == "pause":
        tg.activate(False)
    elif case == "stop":
        tg.receive(message("/stop", mid=10))
    elif case == "peer_command":
        update = message("/ai " + QUERY)
    tg.receive(update)
    await flush(tg)
    tg.search.lookup.assert_not_awaited()
    assert tg.model.generate.await_count == int(case == "ask")
    assert tg.call.await_count == int(case in ("ask", "template"))


@pytest.mark.parametrize("interrupt", ["stop", "pause", "new_message"])
async def test_pending_search_is_cancelled_before_generation(tg, interrupt):
    started, cancelled = asyncio.Event(), asyncio.Event()
    result = hit()

    async def lookup(text):
        if text == QUERY:
            return result
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    tg.search.lookup.side_effect = lookup
    tg.receive(message("Какая сегодня погода в Туле?"))
    await asyncio.wait_for(started.wait(), timeout=2)
    if interrupt == "pause":
        tg.activate(False)
    else:
        tg.receive(message("/stop" if interrupt == "stop" else QUERY, mid=12))
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    await flush(tg)
    if interrupt == "new_message":
        assert tg.search.lookup.await_count == 2
        tg.search.lookup.assert_awaited_with(QUERY)
        tg.model.generate.assert_awaited_once()
        result.finish.assert_called_once_with(tg.model.generate.return_value)
        tg.call.assert_awaited_once()
        assert tg.call.await_args.kwargs["text"] == result.finish.return_value
    else:
        tg.model.generate.assert_not_awaited()
        result.finish.assert_not_called()
        tg.call.assert_not_awaited()
