"""Synthetic chats only. Never attach a real bot to these tests."""
import asyncio
import time
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.commands import parse_command
from app.llm import Problem
from app.store import Chat, Rule, Store
from app.telegram import Telegram


@pytest_asyncio.fixture
async def bot(tmp_path):
    store = Store(tmp_path / "db", tmp_path / "keys")
    model = AsyncMock()
    model.generate.return_value = "Во сколько тебе удобно?"
    tg = Telegram(store, model)
    tg.account = {"owner": 10, "username": "TestBot", "connection": "link", "reply": True}
    tg.online = True
    tg.activate(True)
    tg.started -= 3
    tg.call = AsyncMock(return_value={"message_id": 21})
    for peer in (20, 30):
        chat = Chat(peer=peer, name="Тест", last=int(time.time()) - 3600,
                    seen=1, automatic_memory=100)
        chat.remember(1, "user", f"Тема {peer}")
        store.save(chat)
    try:
        yield tg
    finally:
        await tg.close()
        store.db.close()


def event(text="/ask уточни время", *, private=False, **fields):
    data = {"chat": {"type": "private", "id": 10 if private else 20},
            "from": {"id": 10}, "message_id": 2, "date": int(time.time()), "text": text}
    if not private:
        data["business_connection_id"] = "link"
    return {"message" if private else "business_message": {**data, **fields}}


async def flush(bot):
    await asyncio.wait_for(asyncio.gather(*bot.pending.values()), timeout=1)


@pytest.mark.parametrize("body", ["/ai", "/ask    ", "/aiother x", "/ask@OtherBot x",
                                 "/ai #30 не сюда", "/ask " + "я" * 1601])
def test_parse_invalid(body):
    assert parse_command(body, "TestBot") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("verb", ["ask", "ai"])
async def test_command_once_in_correct_chat(bot, private, verb):
    bot.store.settings.delay = 60
    chat = bot.store.chats[20]
    last = chat.last
    text = f"/{verb}@testbot " + ("#20 " if private else "") + "уточни время"
    update = event(text, private=private)
    bot.receive(update)
    bot.receive(update)
    await flush(bot)
    bot.receive(update)
    await flush(bot)
    bot.call.assert_awaited_once()
    assert bot.call.call_args.args == ("sendMessage",)
    sent = bot.call.call_args.kwargs
    assert sent["chat_id"] == 20 and sent["business_connection_id"] == "link"
    assert sent["text"] == bot.model.generate.return_value
    args = bot.model.generate.call_args
    assert args.kwargs["draft"]
    assert args.args[0][-1]["content"].endswith("уточни время")
    assert ("вопросительным знаком" in args.args[0][0]["content"]) == (verb == "ask")
    assert "Тема 20" in str(args) and "Тема 30" not in str(args)
    assert chat.last == last and chat.seen == 1
    assert [m["content"] for m in chat.history] == ["Тема 20", sent["text"]]
    assert "уточни время" not in str(bot.events)
    assert bot.events[0]["message"] == "Ответ по команде отправлен"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"from": {"id": 20}}, {"from": {"id": 40}}, {"from": {"id": 10, "is_bot": True}},
    {"forward_origin": {"type": "user"}}, {"via_bot": {"id": 40}}, {"sender_business_bot": {"id": 30}},
    {"has_protected_content": True}, {"is_from_offline": True}, {"business_connection_id": "foreign"},
    {"date": 1}, {"message_id": 1}, {"chat": {"id": 20, "type": "group"}},
])
async def test_command_cannot_be_forged(bot, change):
    bot.receive(event(**change))
    await flush(bot)
    bot.model.generate.assert_not_called()
    bot.call.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"text": "/ask напиши"}, {"text": "/ai #999 текст"}, {"text": "/ai #20"},
    {"from": {"id": 20}, "chat": {"type": "private", "id": 20}},
    {"chat": {"type": "group", "id": 10}}, {"forward_origin": {"type": "user"}},
])
async def test_private_target_required(bot, change):
    bot.receive(event(private=True, **{"text": "/ai #20 тест", **change}))
    await flush(bot)
    bot.call.assert_not_called()
    bot.model.generate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["expired", "off", "template", "pause", "disabled", "revoked", "stop"])
async def test_command_respects_restrictions(bot, reason):
    chat = bot.store.chats[20]
    if reason == "expired":
        chat.last -= 86400
    elif reason in {"off", "template"}:
        chat.rule = Rule(mode=reason)
    elif reason == "pause":
        bot.activate(False)
    elif reason == "disabled":
        bot.store.settings.owner_commands = False
    elif reason == "revoked":
        bot.account["reply"] = False
    else:
        bot.receive(event("/stop", **{"from": {"id": 20}}))
    bot.receive(event(message_id=3))
    bot.receive(event("/ai #20 тест", private=True))
    await flush(bot)
    bot.model.generate.assert_not_called()
    bot.call.assert_not_called()
    expected = {"expired": "24 часа", "off": "отключены", "template": "шаблон",
                "pause": "на паузе", "disabled": "выключены",
                "revoked": "право отвечать", "stop": "отключены"}
    assert expected[reason] in bot.events[0]["message"]
    assert "#20" not in str(bot.events) and "уточни время" not in str(bot.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("age,part", [(124, "две минуты"), (-60, "часы"), (20, "до включения")])
async def test_command_age_diagnostics(bot, age, part):
    bot.receive(event("/ai Тестовая строка", date=int(time.time()) - age))
    assert not bot.pending and part in bot.events[0]["message"]
    assert "Тестовая строка" not in str(bot.events)


@pytest.mark.asyncio
async def test_expired_chat_reopens_on_incoming_and_allows_ai(bot):
    chat = bot.store.chats[20]
    chat.last -= 86400
    bot.receive(event("/ai Тест"))
    assert "24 часа" in bot.events[0]["message"] and not bot.pending
    bot.receive(event("Ты тут?", message_id=3, **{"from": {"id": 20}}))
    await flush(bot)
    bot.call.assert_awaited_once()
    assert not chat.rule.consent and not bot.command_block(chat)
    bot.receive(event("/ai Сколько минут в часе?", message_id=4))
    await flush(bot)
    assert bot.call.await_count == 2 and bot.events[0]["message"] == "Ответ по команде отправлен"


@pytest.mark.asyncio
async def test_ai_as_reply_replaces_pending_and_keeps_question_untrusted(bot):
    bot.store.settings.delay = 45
    incoming = event("Сколько минут в часе?", **{"from": {"id": 20}})
    bot.receive(incoming)
    bot.receive(event("/ai", message_id=3, reply_to_message=incoming["business_message"]))
    await flush(bot)
    bot.call.assert_awaited_once()
    args = bot.model.generate.call_args
    assert not args.kwargs.get("draft")
    assert args.args[0][-1] == {"role": "user", "content": "Сколько минут в часе?"}
    assert str(args.args[0]).count("Сколько минут в часе?") == 1
    assert "/ai" not in str(bot.store.chats[20].history)
    assert "Сколько минут" not in str(bot.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"chat": {"id": 30}}, {"from": {"id": 10}}, {"message_id": 99},
                                 {"date": 1}, {"forward_origin": {"type": "user"}},
                                 {"business_connection_id": "wrong"}, {"has_protected_content": True},
                                 {"text": "/stop"}, {"via_bot": {"id": 10}}])
async def test_ai_as_reply_rejects_unrelated_or_protected_message(bot, bad):
    chat = bot.store.chats[20]
    reply = {"chat": {"id": 20}, "from": {"id": 20}, "text": "Вопрос",
             "date": chat.last, "message_id": chat.seen, **bad}
    bot.receive(event("/ai", reply_to_message=reply))
    assert not bot.pending
    bot.model.generate.assert_not_called()
    assert "Добавь задание" in bot.events[0]["message"]


@pytest.mark.asyncio
async def test_invalid_command_does_not_cancel_ordinary_reply(bot):
    bot.receive(event("Как дела?", **{"from": {"id": 20}}))
    bot.receive(event("/ai", message_id=3))
    assert "Добавь задание" in bot.events[0]["message"]
    await flush(bot)
    bot.call.assert_awaited_once()
    bot.receive(event("/ai вопрос", private=True))
    assert "номер чата" in bot.events[0]["message"]
    bot.receive(event("/ai вопрос", chat={"id": 999, "type": "private"}))
    assert "не получил входящее" in bot.events[0]["message"]
    assert 999 not in bot.store.chats


@pytest.mark.asyncio
async def test_command_replaces_delayed_answer_and_manual_reply_cancels(bot):
    bot.store.settings.delay = 45
    bot.receive(event("Когда?", **{"from": {"id": 20}}))
    bot.receive(event(message_id=3))
    await flush(bot)
    bot.call.assert_awaited_once()
    bot.receive(event(message_id=4))
    bot.receive(event("Я сам уточню", message_id=5))
    await flush(bot)
    bot.call.assert_awaited_once()
    assert bot.store.chats[20].history[-1]["content"] == "Я сам уточню"


@pytest.mark.asyncio
async def test_rewrite_local_only(bot):
    bot.model.generate.side_effect = ["Уточняю.", "Во сколько встречаемся?"]
    bot.receive(event())
    await flush(bot)
    assert bot.model.generate.await_count == 2
    bot.call.assert_awaited_once()
    assert bot.call.call_args.kwargs["text"] == "Во сколько встречаемся?"


@pytest.mark.asyncio
async def test_invalid_question_and_ambiguous_delivery(bot):
    bot.model.generate.return_value = "Я отвечу позже."
    bot.receive(event())
    await flush(bot)
    bot.call.assert_not_called()
    bot.call.side_effect = Problem("Сбой")
    bot.receive(event("/ai привет", message_id=3))
    await flush(bot)
    bot.receive(event("/ai привет", message_id=3))
    await flush(bot)
    bot.call.assert_awaited_once()
    assert len(bot.store.chats[20].history) == 1
