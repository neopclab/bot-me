from unittest.mock import AsyncMock

import httpx
import pytest

from app.llm import Model, Problem


@pytest.mark.asyncio
async def test_ollama_startup_warms_full_context():
    model = Model("http://ollama:11434", "qwen3.5:9b")
    observed = []

    def respond(request):
        import json
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": model.name}]})
        if request.url.path == "/api/chat":
            observed.append(json.loads(request.content))
            return httpx.Response(200, json={"message": {"content": "OK"}, "done_reason": "stop"})
        return httpx.Response(200, json={})

    await model.http.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://ollama") as client:
        model.http = client
        await model.prepare()
        assert model.ready and model.status == "Готова"
        assert len(observed) == 1 and observed[0]["options"]["num_ctx"] == 16384
        assert observed[0]["think"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", [True, False])
async def test_only_final_text_is_returned(thinking):
    model = Model("http://ollama:11434", "qwen3.5:9b")
    model.ready = True
    response = httpx.Response(200, request=httpx.Request("POST", "http://ollama/api/chat"),
                              json={"message": {"thinking": "hidden", "content": "Привет!"},
                                    "done_reason": "stop"})
    model.http.post = AsyncMock(return_value=response)
    try:
        assert await model.generate([], thinking=thinking) == "Привет!"
        payload = model.http.post.call_args.kwargs["json"]
        assert payload["think"] is thinking
        if thinking:
            assert payload["options"]["num_predict"] >= 1024
    finally:
        await model.http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("body,reason", [("", "stop"), ("<think>тест</think>", "stop"),
                                          ("<analysis>тест", "stop"), ("часть", "length")])
async def test_incomplete_reasoning_is_not_sent(body, reason):
    model = Model("http://ollama:11434", "qwen3.5:9b")
    model.ready = True
    response = httpx.Response(200, request=httpx.Request("POST", "http://ollama/api/chat"),
                              json={"message": {"thinking": "hidden", "content": body},
                                    "done_reason": reason})
    model.http.post = AsyncMock(return_value=response)
    try:
        with pytest.raises(Problem):
            await model.generate([])
    finally:
        await model.http.aclose()


@pytest.mark.asyncio
async def test_exhausted_thinking_retries_only_original_request():
    model = Model("http://ollama:11434", "qwen3.5:9b")
    model.ready = True
    req = httpx.Request("POST", "http://ollama/api/chat")
    messages = [{"role": "user", "content": "Как лучше организовать рабочий день?"}]
    model.http.post = AsyncMock(side_effect=[
        httpx.Response(200, request=req, json={"message": {"thinking": "hidden"}, "done_reason": "length"}),
        httpx.Response(200, request=req, json={"message": {"content": "Привет!"}, "done_reason": "stop"}),
    ])
    try:
        assert await model.generate(messages) == "Привет!"
        calls = [call.kwargs["json"] for call in model.http.post.await_args_list]
        assert [p["think"] for p in calls] == [True, False]
        assert all(p["messages"] == messages for p in calls)
    finally:
        await model.http.aclose()
