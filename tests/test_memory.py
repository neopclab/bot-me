import time

import pytest
from pydantic import ValidationError

from app.commands import Command
from app.llm import conversation
from app.memory import FACT_SECONDS, MAX_FACTS, recall
from app.store import Chat, Rule, Settings, Store


def enrolled(peer=1):
    return Chat(peer=peer, name="Пример",
                rule=Rule(mode="ai", memory=1000, consent=True, long_term=True))


def test_thousand_messages_and_legacy_limits(tmp_path):
    args = tmp_path / "data", tmp_path / "keys"
    store = Store(*args)
    store.configure(Settings(new_chat_memory=100))
    store.save(store.new_chat(5, "Старый"))
    store.configure(Settings(new_chat_memory=1000))
    chat = store.new_chat(6, "Новый")
    for mid in range(1001):
        chat.remember(mid, "user" if mid % 2 else "assistant", f"Тема {mid}")
    store.save(chat)
    store.db.close()
    restored = Store(*args)
    assert restored.chats[5].memory_limit == 100
    current = restored.chats[6]
    assert current.memory_limit == 1000 and not current.rule.consent
    assert [m["id"] for m in current.history] == list(range(1, 1001))
    assert not current.facts
    current.rule = Rule(mode="ai", memory=500, consent=True)
    restored.save(current)
    assert len(current.history) == 500 and current.history[0]["id"] == 501
    restored.db.close()


def test_lookup_across_thousand_turns_with_bounded_context():
    old = [dict(role="user", content="Какой цвет у заказа 741?"),
           dict(role="assistant", content="Янтарный")]
    history = old + [dict(role="user", content=f"Уточни цвет заказа {n}") for n in range(2000, 2998)]
    ctx = conversation("", "", history, "Напомни цвет заказа 741")
    assert ctx[1:3] == old and ctx[-2] == history[-1]
    assert len(ctx) <= 70


@pytest.mark.parametrize("options", [
    {"mode": "ai", "memory": 1000}, {"mode": "ai", "memory": 0, "consent": True},
    {"mode": "inherit"}, {"mode": "off"}, {"mode": "template"},
])
def test_long_term_requires_confirmation_and_history(options):
    with pytest.raises(ValidationError):
        Rule(**options, long_term=True)


def test_short_memory_is_not_reprocessed_when_opted_in():
    chat = Chat(peer=2, name="Пример", automatic_memory=1000)
    chat.remember(1, "user", "Меня зовут Лира.")
    chat.rule = enrolled().rule
    chat.remember(2, "assistant", "Я люблю шоколад.")
    assert not chat.facts
    chat.remember(3, "user", "Я люблю кофе.")
    chat.remember(4, "user", "Я больше не люблю кофе.")
    assert len(chat.facts) == 1 and chat.facts[0].source == 4
    chat.rule = Rule(mode="ai", memory=1000, consent=True)
    chat.trim()
    assert not chat.facts and len(chat.history) == 4


def test_expiry_encryption_and_recall_after_restart(tmp_path):
    args = tmp_path / "data", tmp_path / "keys"
    store = Store(*args)
    chat = enrolled()
    chat.remember(1, "user", "Меня зовут Лира. Я люблю кофе.")
    assert len(chat.facts) == 2
    for item in chat.facts:
        item.ts -= 90 * 86400
    chat.history[0]["ts"] -= 90 * 86400
    store.save(chat)
    store.db.close()
    assert "Лира".encode() not in (args[0] / "state.sqlite").read_bytes()
    store = Store(*args)
    chat = store.chats[1]
    assert not chat.history and len(chat.facts) == 2
    assert not recall(chat.facts, "Привет!")
    for messages in [
        conversation("", "", [], "Как меня зовут?", facts=chat.facts),
        Command("ai", "Как зовут собеседника?").messages("", "", [], facts=chat.facts),
    ]:
        assert "Лира" not in messages[0]["content"]
        assert messages[1]["role"] == "user" and "Лира" in messages[1]["content"]
        assert "кофе" not in messages[1]["content"]
    chat.facts[0].ts = int(time.time()) - FACT_SECONDS - 1
    store.expire()
    assert len(chat.facts) == 1
    store.db.close()
    store = Store(*args)
    assert [f.kind for f in store.chats[1].facts] == ["preference"]
    store.forget_account()
    store.db.close()
    store = Store(*args)
    assert not store.chats
    store.db.close()


def test_note_cap_and_source_removal_after_history_rolled_over():
    chat = enrolled()
    for mid in range(MAX_FACTS + 1):
        chat.remember(mid, "user", "Я люблю чай " + chr(ord("а") + mid // 20) + chr(ord("а") + mid % 20))
    assert len(chat.facts) == MAX_FACTS and chat.facts[0].source == 1
    chat.history.clear()
    chat.forget_sources({1})
    assert len(chat.facts) == MAX_FACTS - 1
