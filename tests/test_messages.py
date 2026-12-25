import asyncio
import time
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from pydantic import ValidationError

from app.llm import Problem, conversation
from app.memory import consent_request, consent_text
from app.store import Store, Rule, Settings, Chat, DEFAULT_PROMPT, PREVIOUS_PROMPT, PROMPT_V2, PROMPT_V3
from app.telegram import Telegram


@pytest_asyncio.fixture
async def tg(tmp_path):
    store = Store(tmp_path / "db", tmp_path / "keys")
    model = AsyncMock()
    model.generate.return_value = "Хорошо!"
    bot = Telegram(store, model)
    bot.account = {"owner": 100, "connection": "abc", "reply": True}
    bot.online = True
    bot.activate(True)
    bot.started -= 2
    bot.call = AsyncMock(return_value={"message_id": 12})
    store.settings.delay = 0
    yield bot
    await bot.close()
    store.db.close()


def message(mid=11, peer=200, text="Привет", **kwargs):
    data = {"message_id": mid, "text": text, "date": int(time.time()),
            "chat": {"type": "private", "id": peer, "first_name": "Собеседник"},
            "from": {"id": peer}, "business_connection_id": "abc"}
    return {"business_message": {**data, **kwargs}}


def enable(tg, peer=200, memory=6):
    chat = Chat(peer=peer, name="Тест", rule=Rule(mode="ai", consent=True, memory=memory))
    tg.store.save(chat)
    return chat


async def flush(tg):
    if tg.pending:
        await asyncio.gather(*tg.pending.values())


@pytest.mark.asyncio
async def test_connection_requires_owner(tg):
    tg.account = {"nonce": "secret"}
    data = {"user": {"id": 17}, "id": "conn", "is_enabled": True, "rights": {"can_reply": True}}
    tg.receive({"business_connection": data})
    assert not tg.connected
    tg.receive({"message": {"text": "/start bad", "chat": {"id": 17, "type": "private"}, "from": {"id": 17}}})
    assert not tg.account.get("owner")
    tg.receive({"message": {"text": "/start secret", "chat": {"id": 17, "type": "private"}, "from": {"id": 17}}})
    assert "nonce" not in tg.account
    tg.receive({"business_connection": {**data, "user": {"id": 19}}})
    assert not tg.connected
    tg.receive({"business_connection": data})
    assert tg.connected and tg.enabled
    tg.receive({"business_connection": {**data, "rights": {}}})
    assert not tg.enabled and not tg.connected
    tg.receive({"business_connection": data})
    assert tg.connected and tg.enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [True, False, None])
async def test_restart_restores_owner_choice(tg, choice):
    info = dict(user={"id": 100}, id="abc", is_enabled=True, rights={"can_reply": True})
    if choice is None:
        tg.account.pop("auto_reply")
        tg.persist()  # Existing installation without a saved switch.
    else:
        tg.activate(choice)
    await tg.close()
    restarted = Telegram(tg.store, tg.model)
    restarted.call = AsyncMock(return_value={"message_id": 12})
    try:
        assert not restarted.connected and not restarted.enabled
        restarted.connection(info)
        restarted.online = True
        assert restarted.enabled is (choice is not False)
        enable(restarted)
        restarted.receive(message(date=int(time.time()) - 10))
        assert not restarted.pending
        restarted.receive(message(13))
        await flush(restarted)
        assert restarted.call.await_count == int(choice is not False)
        restarted.connection({**info, "rights": {}})
        assert not restarted.enabled
        restarted.connection(info)
        assert restarted.enabled is (choice is not False)
    finally:
        await restarted.close()


@pytest.mark.parametrize("version,before,after", [
    (1, PREVIOUS_PROMPT, DEFAULT_PROMPT), (2, PROMPT_V2, DEFAULT_PROMPT),
    (3, PROMPT_V3, DEFAULT_PROMPT), (3, "Мой текст", "Мой текст"),
    (1, "Свой стиль", "Свой стиль"), (2, "Свой стиль", "Свой стиль"),
])
def test_prompt_upgrade_preserves_owner_settings(tmp_path, version, before, after):
    paths = tmp_path / "db", tmp_path / "keys"
    db = Store(*paths)
    db.put("settings", {"prompt_version": version, "prompt": before, "delay": 3, "default": "template", "template": "Мой текст"})
    db.db.close()
    db = Store(*paths)
    assert db.settings == Settings(prompt=after, delay=3, default="template", template="Мой текст")
    db.configure(Settings(prompt=PREVIOUS_PROMPT))
    db.db.close()
    db = Store(*paths)
    assert db.settings.prompt == PREVIOUS_PROMPT
    db.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"from": {"id": 200, "is_bot": True}}, {"from": {"id": 100}},
    {"from": {"id": 500}}, {"chat": {"type": "group", "id": 200}},
    {"business_connection_id": "other"}, {"forward_origin": {"type": "user"}},
    {"has_protected_content": True}, {"sender_business_bot": {"id": 10}},
    {"text": ""}, {"date": 1}, {"via_bot": {"id": 1}},
])
async def test_skip(tg, change):
    enable(tg)
    tg.receive(message(**change))
    await flush(tg)
    tg.model.generate.assert_not_called()
    tg.call.assert_not_called()


@pytest.mark.asyncio
async def test_default_and_exclusion(tg):
    tg.store.settings.default = "off"
    tg.receive(message())
    assert not tg.pending
    tg.store.settings.default = "template"
    tg.store.chats[200].rule = Rule(mode="off")
    tg.receive(message(12))
    tg.receive(message(peer=300))
    await flush(tg)
    tg.call.assert_awaited_once()
    assert tg.call.call_args.kwargs["chat_id"] == 300
    assert tg.call.call_args.kwargs["business_connection_id"] == "abc"
    assert tg.call.call_args.kwargs["text"] == tg.store.settings.template
    tg.model.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["inherit", "ai"])
async def test_single_turn_response_without_memory(tg, mode):
    tg.store.settings.default = "ai"
    chat = Chat(peer=200, name="Тест", rule=Rule(mode=mode))
    tg.store.save(chat)
    tg.receive(message(text="Первое"))
    await flush(tg)
    tg.call.assert_awaited_once()
    assert tg.call.call_args.kwargs["text"] == tg.model.generate.return_value
    chat.sent = 0
    tg.receive(message(13, text="Второе"))
    await flush(tg)
    assert tg.model.generate.await_count == 2
    assert tg.model.generate.call_args.args[0][1:] == [{"role": "user", "content": "Второе"}]
    assert not chat.history and not chat.rule.consent


@pytest.mark.asyncio
async def test_new_dialog_immediately_uses_qwen_and_respects_stop(tg):
    tg.store.settings.delay = 60
    tg.receive(message())
    await asyncio.wait_for(flush(tg), timeout=1)
    chat = tg.store.chats[200]
    assert tg.store.mode(chat) == "ai"
    assert not chat.rule.consent and chat.memory_limit == 1000
    assert tg.model.generate.await_count == 1
    tg.call.assert_awaited_once()
    assert tg.call.call_args.kwargs["text"] == tg.model.generate.return_value
    assert [m["role"] for m in chat.history] == ["user", "assistant"]
    tg.receive(message(16, text="/stop"))
    assert chat.rule.mode == "off" and chat.memory_limit == 0 and not chat.history
    tg.receive(message(17, text="/ai_on"))
    tg.receive(message(18))
    assert not tg.pending
    assert tg.store.mode(chat) == "off"


@pytest.mark.asyncio
async def test_new_dialog_follows_owner_changes(tg):
    tg.receive(message())
    await flush(tg)
    tg.store.configure(Settings(default="off"))
    tg.receive(message(13))
    assert not tg.pending
    assert tg.call.await_count == 1
    tg.store.configure(Settings(default="ai"))
    tg.activate(False)
    tg.receive(message(14, peer=300))
    assert not tg.pending and tg.call.await_count == 1


@pytest.mark.asyncio
async def test_stop_as_first_message_blocks_auto_mode(tg):
    tg.receive(message(text="/stop"))
    tg.receive(message(12))
    assert not tg.pending
    tg.model.generate.assert_not_awaited()
    tg.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_immediate_followup_with_automatic_memory(tg):
    tg.receive(message(text="Привет"))
    await flush(tg)
    tg.receive(message(13, text="Как дела?"))
    await asyncio.wait_for(flush(tg), timeout=1)
    assert tg.call.await_count == 2
    assert tg.events[0]["message"] == "Автоответ отправлен" and 0 <= tg.events[0]["seconds"] < 1
    assert [m["role"] for m in tg.model.generate.call_args.args[0]] == ["system", "user", "assistant", "user"]
    tg.store.settings.new_chat_memory = 0
    tg.receive(message(15, peer=600))
    await flush(tg)
    assert not tg.store.chats[600].history
    assert tg.store.chats[200].memory_limit == 1000
    assert not tg.store.chats[200].rule.consent


def test_new_chat_memory_does_not_reenable_old_rules(tmp_path):
    paths = tmp_path / "db", tmp_path / "keys"
    db = Store(*paths)
    db.save(Chat(peer=1, name="Старый"))
    new = db.new_chat(2, "Новый")
    new.remember(1, "user", "привет")
    db.save(new)
    db.db.close()
    db = Store(*paths)
    assert db.chats[1].memory_limit == 0
    assert db.chats[2].memory_limit == 1000 and len(db.chats[2].history) == 1
    db.chats[2].rule = Rule(mode="ai", memory=0)
    db.save(db.chats[2])
    assert not db.chats[2].history and db.chats[2].automatic_memory == 0
    db.db.close()


@pytest.mark.asyncio
async def test_first_message_with_consent_gets_only_answer(tg):
    enable(tg)
    tg.receive(message())
    await flush(tg)
    tg.call.assert_awaited_once()
    assert tg.call.call_args.kwargs["text"] == tg.model.generate.return_value


@pytest.mark.asyncio
async def test_restart_accepts_fresh_unseen_message_only_from_active_binding(tg):
    info = dict(user={"id": 100}, id="abc", is_enabled=True, rights={"can_reply": True})
    tg.account["active_since"] = time.time() - 300
    tg.persist()
    await tg.close()
    restarted = Telegram(tg.store, tg.model)
    restarted.call = AsyncMock(return_value={"message_id": 12})
    try:
        restarted.connection(info)
        restarted.online = True
        recent = message(date=int(time.time()) - 25)
        restarted.receive(recent)
        await flush(restarted)
        restarted.call.assert_awaited_once()
        restarted.receive(recent)
        restarted.receive(message(peer=300, date=int(time.time()) - 121))
        assert not restarted.pending
        restarted.activate(False)
        restarted.activate(True)
        restarted.receive(message(peer=400, date=int(time.time()) - 10))
        assert not restarted.pending
        restarted.account["active_since"] -= 300
        restarted.connection({**info, "rights": {}})
        restarted.connection(info)
        restarted.receive(message(peer=500, date=int(time.time()) - 15))
        assert not restarted.pending
        restarted.call.assert_awaited_once()
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("memory", [0, 1000])
async def test_corrected_first_question_gets_one_reply_without_consent_prompt(tg, memory):
    tg.store.settings.new_chat_memory = memory
    original = message(text="Первая версия")
    tg.receive(original)
    first = tg.pending[200]
    tg.receive({"deleted_business_messages": {**original["business_message"], "message_ids": [5]}})
    assert tg.pending[200] is first
    updated = {**original["business_message"], "text": "Исправленная версия"}
    tg.receive({"edited_business_message": updated})
    await flush(tg)
    assert first.cancelled()
    tg.model.generate.assert_awaited_once()
    assert "Первая версия" not in str(tg.model.generate.call_args)
    assert tg.model.generate.call_args.args[0][-1]["content"] == "Исправленная версия"
    tg.call.assert_awaited_once()
    assert tg.call.call_args.kwargs["text"] == tg.model.generate.return_value
    assert not tg.store.chats[200].rule.consent
    tg.receive({"edited_business_message": {**updated, "text": "Вторая правка"}})
    assert not tg.pending
    tg.call.assert_awaited_once()


@pytest.mark.asyncio
async def test_edit_to_stop_cancels_and_clears(tg):
    original = message()
    tg.receive(original)
    tg.receive({"edited_business_message": {**original["business_message"], "text": "/stop"}})
    tg.receive(message(12))
    assert tg.store.mode(tg.store.chats[200]) == "off"
    assert not tg.pending and not tg.store.chats[200].history
    tg.call.assert_not_called()


@pytest.mark.asyncio
async def test_dedup_and_history(tg):
    chat = enable(tg)
    other = enable(tg, peer=400)
    other.remember(1, "user", "чужая история")
    tg.receive(message(text="Первое"))
    tg.receive(message(12, text="Второе"))
    tg.receive(message(12, text="Второе"))
    await flush(tg)
    assert tg.call.await_count == 1
    ctx = tg.model.generate.call_args.args[0]
    assert [m["content"] for m in ctx[1:]] == ["Первое", "Второе"]
    assert chat.history[0]["role"] == "user"
    tg.receive({"deleted_business_messages": {"business_connection_id": "abc", "chat": {"id": 200, "type": "private"}, "message_ids": [11]}})
    assert all(m["id"] != 11 for m in chat.history)
    tg.activate(False)
    tg.receive(message(13, text="/stop"))
    assert not chat.history and not chat.rule.consent


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["owner", "pause", "delete", "stop", "disconnect"])
async def test_cancel_during_inference(tg, action):
    enable(tg)
    started = asyncio.Event()

    async def slow(*_, **kwargs):
        started.set()
        await asyncio.sleep(10)

    tg.model.generate.side_effect = slow
    tg.receive(message())
    await asyncio.wait_for(started.wait(), 1)
    if action == "owner":
        tg.receive(message(12, **{"from": {"id": 100}}))
    elif action == "pause":
        tg.activate(False)
    elif action == "delete":
        tg.receive({"deleted_business_messages": {**message()["business_message"], "message_ids": [11]}})
    elif action == "disconnect":
        tg.connection(dict(user={"id": 100}, id="abc", is_enabled=False))
        assert not tg.store.chats
    else:
        tg.receive(message(12, text="/stop"))
    await asyncio.sleep(0)
    assert not tg.pending
    tg.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_limits(tg):
    chat = enable(tg)
    chat.last = int(time.time()) - 86401
    with pytest.raises(Problem):
        await tg.send(chat, "привет")
    tg.call.assert_not_awaited()
    chat.last = int(time.time())
    tg.call.side_effect = Problem("Не удалось отправить")
    with pytest.raises(Problem):
        await tg.send(chat, "тест")
    tg.call.assert_awaited_once()


def test_storage(tmp_path):
    args = (tmp_path / "data", tmp_path / "keys")
    store = Store(*args)
    store.put("account", {"token": "example-secret-token"})
    store.configure(Settings(prompt="уникальный промпт"))
    c = Chat(peer=1, name="secret_name", rule=Rule(mode="ai", consent=True, memory=6))
    for i in range(15):
        c.remember(i, "user", f"secret text {i}")
    store.save(c)
    store.db.close()
    raw = (args[0] / "state.sqlite").read_bytes()
    for item in (b"example-secret-token", b"secret_name", b"secret text", "уникальный".encode()):
        assert item not in raw
    store = Store(*args)
    assert store.settings.prompt == "уникальный промпт"
    assert [m["id"] for m in store.chats[1].history] == list(range(9, 15))
    store.chats[1].history[0]["ts"] = 1
    store.expire()
    assert len(store.chats[1].history) == 5
    store.forget_account()
    assert not store.chats and not store.get("account")
    store.db.close()


def test_prompt_bounds_and_rules():
    with pytest.raises(ValidationError):
        Rule(mode="ai", memory=12)
    with pytest.raises(ValidationError):
        Rule(mode="off", consent=True)
    context = conversation("Правило", "На вы", [dict(role="user", content="я"*900)]*100, "Привет")
    assert "На вы" in context[0]["content"]
    assert 15 < len(context) < 100 and context[-1]["content"] == "Привет"


def test_memory_100_persists_and_trims(tmp_path):
    paths = tmp_path / "data", tmp_path / "keys"
    store = Store(*paths)
    c = Chat(peer=123, name="Тест", rule=Rule(mode="ai", memory=100, consent=True))
    for i in range(1, 102):
        c.remember(i, "user" if i % 2 else "assistant", f"Реплика {i}")
    store.save(c)
    store.db.close()
    store = Store(*paths)
    c = store.chats[123]
    assert [m["id"] for m in c.history] == list(range(2, 102))
    ctx = conversation(DEFAULT_PROMPT, "", c.history, "Продолжай")
    assert len(ctx) == 102 and ctx[1]["content"] == "Реплика 2" and ctx[-2]["content"] == "Реплика 101"
    assert all(set(m) == {"role", "content"} for m in ctx)
    c.rule = Rule(mode="ai", memory=6, consent=True)
    store.save(c)
    assert [m["id"] for m in c.history] == list(range(96, 102))
    store.db.close()


def test_long_memory_uses_matching_older_exchange_and_latest():
    history = [dict(role="user", content="Когда забрать посылку 731?"),
               dict(role="assistant", content="В среду после обеда.")]
    history.extend(dict(role="user", content="другая тема " * 70) for _ in range(97))
    history.append(dict(role="user", content="Я сейчас рядом."))
    ctx = conversation(DEFAULT_PROMPT, "", history, "Напомни, когда забирать посылку 731?")
    assert ctx[1:3] == history[:2]
    assert ctx[-2] == history[-1] and len(ctx) < len(history)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "delete", "edit"])
async def test_cleanup_after_short_term_history_expires(tg, action):
    chat = enable(tg, memory=1000)
    chat.rule = Rule(mode="ai", memory=1000, consent=True, long_term=True)
    tg.receive(message(11, text="Меня зовут Лира."))
    await flush(tg)
    assert len(chat.facts) == 1
    for m in chat.history:
        m["ts"] -= 8 * 86400
    tg.store.expire()
    assert not chat.history
    tg.receive(message(13, text="Как меня зовут?"))
    await flush(tg)
    assert "Лира" in str(tg.model.generate.call_args.args[0])
    tg.receive(message(15, peer=777, text="Как меня зовут?"))
    await flush(tg)
    assert "Лира" not in str(tg.model.generate.call_args.args[0])
    tg.activate(False)
    if action == "stop":
        tg.receive(message(16, text="/stop"))
        assert chat.rule.mode == "off" and not chat.history
    elif action == "delete":
        tg.receive({"deleted_business_messages": {**message()["business_message"], "message_ids": [11]}})
    else:
        tg.receive({"edited_business_message": message(11, text="Обновлено")["business_message"]})
    assert not chat.facts
    assert tg.call.await_count == 3


@pytest.mark.asyncio
async def test_clear_while_telegram_send_pending(tg):
    chat = enable(tg)
    chat.last = int(time.time())
    started, finish = asyncio.Event(), asyncio.Event()

    async def pending(*args, **kwargs):
        started.set()
        await finish.wait()
        return {"message_id": 222}

    tg.call = pending
    task = asyncio.create_task(tg.send(chat, "Пример"))
    await started.wait()
    chat.clear_memory()
    finish.set()
    await task
    assert not chat.history


@pytest.mark.asyncio
async def test_consent_text_persists_per_chat_without_changing_inheritance(tg, tmp_path):
    tg.receive(message(11, text=consent_text(1000)))
    chat = tg.store.chats[200]
    assert chat.rule.mode == "inherit" and chat.memory_limit == chat.rule.memory == 1000
    assert chat.rule.consent and chat.rule.long_term and chat.consent_message == 11
    assert not chat.history and not chat.facts and not tg.pending
    tg.model.generate.assert_not_awaited()
    tg.call.assert_not_awaited()
    tg.receive(message(13, text="Меня зовут Лира."))
    await flush(tg)
    tg.receive(message(13, peer=201, text="Меня зовут Лира."))
    await flush(tg)
    tg.store.configure(Settings(default="off"))
    restored = Store(tmp_path / "db", tmp_path / "keys")
    try:
        first, other = restored.chats[200], restored.chats[201]
        assert restored.mode(first) == "off" and first.rule.mode == "inherit"
        assert first.rule.long_term and first.consent_message == 11 and len(first.facts) == 1
        assert not other.rule.consent and not other.rule.long_term and not other.facts
    finally:
        restored.db.close()


@pytest.mark.asyncio
async def test_direct_yes_to_owner_consent_request(tg):
    chat = tg.store.new_chat(200, "Пример")
    tg.store.save(chat)
    request = message(11, text=consent_request(1000), **{"from": {"id": 100}})
    tg.receive(request)
    tg.receive(message(12, text="Да", reply_to_message=request["business_message"]))
    assert chat.rule.long_term and chat.rule.consent and chat.consent_message == 12
    assert not chat.history and not tg.pending
    tg.model.generate.assert_not_awaited()
    tg.call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    None, {"chat": {"id": 201}}, {"from": {"id": 201}}, {"text": consent_request(500)},
    {"text": "Зайти позже?"}, {"forward_origin": {"type": "user"}},
    {"entities": [{"type": "blockquote"}]},
])
async def test_yes_requires_scoped_owner_request_in_same_chat(tg, override):
    request = message(10, text=consent_request(1000), **{"from": {"id": 100}})["business_message"]
    extra = {} if override is None else {"reply_to_message": {**request, **override}}
    tg.receive(message(11, text="Да", **extra))
    await flush(tg)
    chat = tg.store.chats[200]
    assert not chat.rule.long_term and not chat.rule.consent and chat.consent_message is None
    if override is None:
        tg.call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "paused", "old", "mismatch", "quoted", "forwarded", "owner", "no_memory", "off",
    "template", "notes_disabled", "automatic_disabled",
])
async def test_consent_does_not_override_owner_preferences_or_message_guards(tg, case):
    chat = tg.store.new_chat(200, "Пример")
    extra = {}
    if case == "paused":
        tg.activate(False)
    elif case == "old":
        extra["date"] = int(time.time()) - 300
    elif case == "quoted":
        extra["entities"] = [{"type": "blockquote"}]
    elif case == "forwarded":
        extra["forward_origin"] = {"type": "user"}
    elif case == "owner":
        extra["from"] = {"id": 100}
    elif case == "no_memory":
        chat.rule = Rule(mode="ai")
    elif case in ("off", "template"):
        chat.rule = Rule(mode=case)
    elif case == "notes_disabled":
        chat.rule = Rule(notes_enabled=False)
    elif case == "automatic_disabled":
        chat.rule = Rule(auto_consent=False)
    tg.store.save(chat)
    original = chat.rule.model_dump()
    tg.receive(message(11, text=consent_text(500 if case == "mismatch" else 1000), **extra))
    assert chat.rule.model_dump() == original and chat.consent_message is None
    assert not chat.history and not chat.facts and not tg.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "edit", "delete"])
async def test_consent_source_revocation_clears_memory_even_on_pause(tg, action):
    tg.receive(message(11, text=consent_text(1000)))
    tg.receive(message(13, text="Я люблю кофе."))
    await flush(tg)
    chat = tg.store.chats[200]
    assert chat.rule.long_term and chat.history and chat.facts
    tg.activate(False)
    if action == "stop":
        tg.receive(message(14, text="/stop"))
        assert chat.rule.mode == "off"
    elif action == "edit":
        tg.receive({"edited_business_message": message(11, text="Нет")["business_message"]})
    else:
        tg.receive({"deleted_business_messages": {
            "business_connection_id": "abc", "chat": {"type": "private", "id": 200}, "message_ids": [11],
        }})
    assert not chat.rule.long_term and not chat.rule.consent and chat.consent_message is None
    assert chat.memory_limit == 0 and not chat.history and not chat.facts
    tg.call.assert_awaited_once()
