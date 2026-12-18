from unittest.mock import AsyncMock

import pytest

from app.dialogue import identity_question, quick_exchange, needs_review
from app.llm import Model, Problem, conversation


@pytest.mark.parametrize("text", ["Привет!", "Привет, ты тут?", "Как дела?", "Здравствуй", "Спасибо!"])
def test_fast_social_turn(text):
    assert quick_exchange(text)


@pytest.mark.parametrize("text", ["Привет, а сколько стоит?", "Ты тут? Нужен совет про выбор диска.", "Как дела с заказом?"])
def test_dont_drop_question_after_greeting(text):
    assert not quick_exchange(text)


def test_direct_identity_and_ordinary_topic():
    assert identity_question("Это ты отвечаешь или нейросеть?")
    assert not identity_question("Какой бот умеет переводить голосовые?")
    assert needs_review([{"role": "user", "content": "Ты успеешь сегодня?"}], "Конечно")
    assert not needs_review([{"role": "user", "content": "Привет!"}], "Привет!")


@pytest.mark.asyncio
async def test_review_before_delivery():
    model = Model("http://ollama:11434", "qwen3.5:9b")
    model.ready = True
    model._complete = AsyncMock(side_effect=["Точно приеду.", "Пока не знаю.", "Привет!", "Да", ""])
    try:
        question = conversation("Коротко", "", [], "Приедешь сегодня?")
        assert await model.generate(question) == "Пока не знаю."
        calls = model._complete.await_args_list
        assert len(calls) == 2 and calls[0].kwargs["think"] and calls[1].kwargs["review"]
        assert "Точно приеду" in calls[1].args[0][-1]["content"]
        assert await model.generate(conversation("", "", [], "Привет")) == "Привет!"
        assert not model._complete.await_args.kwargs["think"]
        with pytest.raises(Problem):
            await model.generate(question)
    finally:
        await model.http.aclose()
