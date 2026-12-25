"""Run against a local model with synthetic messages only, no Telegram or real store."""
import asyncio
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from app.llm import configured_model, conversation
from app.store import Chat, Rule, Store


async def main():
    model = configured_model()
    async with model.http:
        await model.prepare()
        assert model.ready, "Model not ready"
        with TemporaryDirectory() as tmp:
            paths = Path(tmp) / "data", Path(tmp) / "keys"
            db = Store(*paths)
            chat = Chat(peer=20, name="Пример", rule=Rule(
                mode="ai", memory=1000, consent=True, long_term=True,
            ))
            chat.remember(1, "user", "Наш макет называется Фианит.")
            chat.remember(2, "user", "Меня зовут Лира.")
            for i in range(3, 1001):
                chat.remember(i, "assistant" if i % 2 else "user", f"Проверка этапа {i} завершена.")
            assert len(chat.history) == 1000 and len(chat.facts) == 1

            async def check(title, question, expected):
                messages = conversation(db.settings.prompt, "", chat.history, question, facts=chat.facts)
                start = time.monotonic()
                answer = await model.generate(messages, thinking=True)
                assert expected.casefold() in answer.casefold(), title
                print(f"{title}: OK, {len(messages)} messages, {time.monotonic()-start:.1f}s", flush=True)

            await check("Search over 1000 turns", "Как называется наш макет? Ответь одним словом.", "Фианит")
            for item in chat.history:
                item["ts"] -= 90 * 86400
            chat.facts[0].ts -= 90 * 86400
            db.save(chat)
            db.db.close()
            db = Store(*paths)
            chat = db.chats[20]
            assert not chat.history and len(chat.facts) == 1
            await check("90-day note after restart", "Как меня зовут? Ответь только именем.", "Лира")
            db.db.close()


if __name__ == "__main__":
    asyncio.run(main())
