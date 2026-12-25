"""Real local Qwen and SearXNG, with a temporary store and mock Telegram."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

import httpx

from app.llm import configured_model
from app.store import Store
from app.telegram import Telegram


async def main():
    sent = []

    def fake_telegram(request):
        assert request.url.path.endswith("/sendMessage")
        payload = json.loads(request.content)
        assert payload["chat_id"] == 201 and payload["business_connection_id"] == "mock"
        assert payload["link_preview_options"]["is_disabled"]
        sent.append(payload["text"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 2 * len(sent)}})

    with tempfile.TemporaryDirectory() as tmp:
        db = Store(Path(tmp) / "data", Path(tmp) / "keys")
        db.settings.web_search = True
        model = configured_model()
        bot = Telegram(db, model)
        await bot.http.aclose()
        bot.http = httpx.AsyncClient(transport=httpx.MockTransport(fake_telegram))
        bot.account = dict(owner=101, connection="mock", reply=True, token="mock-only")
        bot.online = True
        bot.activate(True)
        try:
            await model.prepare()
            assert model.ready and bot.search.configured
            for idx, query in enumerate(("Найди в интернете планета Юпитер спутник Европа NASA",
                                         "/ai Какая последняя стабильная версия Python?")):
                start = time.monotonic()
                bot.receive({"business_message": {
                    "date": int(time.time()), "message_id": 1 + idx * 2, "text": query,
                    "chat": {"id": 201, "type": "private"}, "from": {"id": 101 if idx else 201},
                    "business_connection_id": "mock",
                }})
                await asyncio.gather(*bot.pending.values())
                print("Search", idx + 1, bot.search.public(), "count", len(sent), flush=True)
                assert len(sent) == idx + 1 and "\nhttps://" in sent[-1]
                text, url = sent[-1].rsplit("\n", 1)
                assert "https://" not in text and "<think" not in text and "Не получилось составить" not in text
                assert any(word in text.lower() for word in (("европ", "юпитер") if idx == 0 else ("python", "верси", "3.")))
                print("Mock delivery", idx + 1, "source", urlsplit(url).hostname,
                      "elapsed", round(time.monotonic() - start, 1), flush=True)
            assert len(bot.search.recent) == 2
            assert await bot.search.lookup("Привет! Ты тут?") is None
            assert len(bot.search.recent) == 2
            print("Local greeting and public searches OK")
        finally:
            await bot.close()
            db.db.close()
            await model.http.aclose()


if __name__ == "__main__":
    asyncio.run(main())
