"""Real local model, isolated mock Telegram transport. No real credentials or messages."""
import asyncio
import json
from pathlib import Path
import tempfile
import time

import httpx

from app.llm import configured_model
from app.store import Store
from app.telegram import Telegram


async def main():
    sent = []
    def mock_api(request):
        assert request.url.path.endswith("/sendMessage")
        payload = json.loads(request.content)
        assert payload["business_connection_id"] == "synthetic"
        assert payload["chat_id"] == 901
        assert payload["text"] and "<think" not in payload["text"]
        sent.append(payload["text"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 2 * len(sent)}})

    with tempfile.TemporaryDirectory() as tmp:
        db = Store(Path(tmp) / "data", Path(tmp) / "keys")
        model = configured_model()
        tg = Telegram(db, model)
        await tg.http.aclose()
        tg.http = httpx.AsyncClient(transport=httpx.MockTransport(mock_api))
        tg.account = {"owner": 902, "token": "test-only"}
        tg.online = True
        tg.receive({"business_connection": {"id": "synthetic", "user": {"id": 902},
                                            "is_enabled": True, "rights": {"can_reply": True}}})
        assert tg.connected and tg.enabled
        try:
            await model.prepare()
            assert model.ready, model.status
            print(f"{model.backend} ready", flush=True)
            # Fail one local call, then require a new client, a real probe, and
            # one successful generation before the first simulated delivery.
            first_client = model.http
            async def disconnect(*args, **kwargs):
                raise httpx.ConnectError("Synthetic first request failure")
            first_client.post = disconnect
            model.notify = tg.log
            assert db.settings.delay == 0 and db.settings.thinking
            for i, question in enumerate(("Привет, ты тут?", "Как дела?", "Спасибо!")):
                event = {"business_message": {
                    "date": int(time.time()), "message_id": 2 * i + 1, "text": question,
                    "chat": {"id": 901, "type": "private"}, "from": {"id": 901},
                    "business_connection_id": "synthetic",
                }}
                start = time.perf_counter()
                tg.receive(event)
                await asyncio.gather(*tg.pending.values())
                seconds = time.perf_counter() - start
                assert len(sent) == i + 1, "Expected exactly one sendMessage"
                if not i:
                    assert first_client.is_closed and model.http is not first_client
                    assert model.ready and model.checked_at
                    assert any("восстановлена" in e["message"] for e in tg.events)
                    print("Reconnect and local probe OK", flush=True)
                print(f"Turn {i+1}: {seconds:.2f}s to mock sendMessage", flush=True)
                tg.receive(event)
                assert not tg.pending
            assert db.chats[901].memory_limit == 1000 and len(db.chats[901].history) == 6
            print("Memory and duplicate suppression OK")
            tg.receive({"business_message": {
                "date": int(time.time()), "message_id": 7, "text": "/ask Уточни время встречи",
                "chat": {"id": 901, "type": "private"}, "from": {"id": 902},
                "business_connection_id": "synthetic",
            }})
            await asyncio.gather(*tg.pending.values())
            assert len(sent) == 4 and "?" in sent[-1] and "/ask" not in sent[-1]
            tg.receive({"message": {
                "date": int(time.time()), "message_id": 1, "text": "/ai #901 Сколько минут в двух часах? Ответь числом.",
                "chat": {"id": 902, "type": "private"}, "from": {"id": 902},
            }})
            await asyncio.gather(*tg.pending.values())
            assert len(sent) == 5 and "120" in sent[-1] and "/ai" not in sent[-1]
            assert len(db.chats[901].history) == 8
            print("Owner commands and history isolation OK")
            chat = db.chats[901]
            assert not chat.rule.consent and not chat.rule.long_term
            chat.last -= 86400
            owner = {"date": int(time.time()), "message_id": 11, "text": "/ai вопрос",
                     "chat": {"id": 901, "type": "private"}, "from": {"id": 902},
                     "business_connection_id": "synthetic"}
            tg.receive({"business_message": owner})
            assert not tg.pending and "24 часа" in tg.events[0]["message"]
            fresh = {**owner, "message_id": 13, "from": {"id": 901}, "text": "Привет!"}
            tg.receive({"business_message": fresh})
            await asyncio.gather(*tg.pending.values())
            assert not tg.command_block(chat) and len(sent) == 6 and not chat.rule.consent
            question = {**fresh, "message_id": 15, "date": int(time.time()),
                        "text": "Сколько минут в одном часе? Ответь цифрами."}
            tg.receive({"business_message": question})
            tg.receive({"business_message": {**owner, "message_id": 16, "date": question["date"],
                                             "text": "/ai", "reply_to_message": question}})
            await asyncio.gather(*tg.pending.values())
            assert len(sent) == 7 and "60" in sent[-1] and "/ai" not in sent[-1]
            assert tg.events[0]["message"] == "Ответ по команде отправлен"
            tg.receive({"business_message": {**fresh, "message_id": 18, "text": "/stop"}})
            tg.receive({"business_message": {**fresh, "message_id": 19}})
            assert not tg.pending and not chat.history and len(sent) == 7
            print("24h window, automatic reply, reply-to /ai and stop OK")
        finally:
            await tg.close()
            db.db.close()
            await model.http.aclose()


if __name__ == "__main__":
    asyncio.run(main())
