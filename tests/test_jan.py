import json

import httpx
import pytest

from app.jan import JanModel, jan_messages, local_api_url
from app.commands import Command
from app.llm import Problem, configured_model, conversation
from app.model_api import ModelAPI


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "host.docker.internal", "192.168.1.20"])
def test_local_api_paths(host):
    for suffix in ("", "/", "/v1", "/v1/"):
        assert local_api_url(f"http://{host}:1337{suffix}") == f"http://{host}:1337/v1/"


@pytest.mark.parametrize("url", [
    "https://example.org:443/v1", "http://8.8.8.8:1337/v1", "http://169.254.169.254:80",
    "http://name@localhost:1337", "http://localhost:1337/?key=x", "http://localhost:1337/other",
    "http://localhost", "file:///tmp/path",
])
def test_disallow_nonlocal_or_embedded_credentials(url):
    with pytest.raises(RuntimeError):
        local_api_url(url)


def completion(text, reason="stop"):
    return httpx.Response(200, json={"choices": [{
        "message": {"content": text, "reasoning_content": "скрытый черновик"},
        "finish_reason": reason,
    }]})


def test_jan_preserves_the_original_prompt_history_and_question():
    messages = [{"role": "system", "content": "Правила на русском."},
                {"role": "assistant", "content": "Привет!"}, {"role": "user", "content": "Как дела?"}]
    adapted = jan_messages(messages)
    assert adapted[0]["content"].startswith("Use the language")
    assert adapted[0]["content"].endswith("Правила на русском.")
    assert messages[0]["content"] == "Правила на русском."
    assert adapted[1:] == messages[1:]


@pytest.mark.asyncio
async def test_ask_retries_only_local_input_when_jan_spent_all_fast_tokens():
    calls = []
    results = iter([completion("оборванный текст", "length"), completion("Во сколько встречаемся?")])

    def reply(request):
        calls.append(json.loads(request.content))
        return next(results)

    model = JanModel("http://localhost:1337", "local")
    await model.http.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="http://localhost:1337/v1/") as client:
        model.http = client
        model.ready = True
        command = Command("ask", "Уточни время встречи")
        result = await command.generate(model, command.messages("", "", []), thinking=True)
        assert result == "Во сколько встречаемся?"
        assert [request["max_tokens"] for request in calls] == [1024, 2048]
        assert calls[0]["messages"] == calls[1]["messages"]
        assert "оборванный текст" not in str(calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("web", [False, True])
async def test_jan_model_selection_thinking_and_retry(monkeypatch, web):
    monkeypatch.setenv("JAN_URL", "http://host.docker.internal:1337/v1")
    monkeypatch.delenv("JAN_MODEL", raising=False)
    model = configured_model()
    calls = []

    def reply(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [
                {"id": "sentence-transformer-mini", "owned_by": "llama.cpp"},
                {"id": "Qwen-local", "owned_by": "llama.cpp"},
                {"id": "remote", "owned_by": "cloud"},
            ]})
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["model"] == "Qwen-local" and not payload["stream"]
        assert "options" not in payload and "think" not in payload
        if len(calls) == 2:
            return completion("Незаконченный текст", "length")
        return completion("Готовый ответ")

    await model.http.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="http://localhost:1337/v1/") as client:
        model.http = client
        await model.prepare()
        assert model.ready and model.name == "Qwen-local"
        result = await model.generate([{"role": "user", "content": "Объясни явление"}], web=web)
        assert result == "Готовый ответ"
        assert [x["chat_template_kwargs"]["enable_thinking"] for x in calls] == [False, True, False]
        assert calls[1]["messages"] == calls[2]["messages"]
        assert [x["max_tokens"] for x in calls[1:]] == ([2304, 3072] if web else [1536, 1024])


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["", "missing", "sentence-transformer-mini"])
async def test_no_unexpected_model(requested):
    model = JanModel("http://localhost:1337", requested)
    def reply(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"data": [{"id": item, "owned_by": "llama.cpp"}
                                                 for item in ("one", "two", "sentence-transformer-mini")]})

    await model.http.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="http://localhost:1337/v1/") as client:
        model.http = client
        await model.prepare()
        assert not model.ready
        with pytest.raises(Problem):
            await model.generate([])


@pytest.mark.asyncio
async def test_jan_error_does_not_expose_body_or_reasoning():
    model = JanModel("http://127.0.0.1:1337", "one")
    await model.http.aclose()

    def reply(request):
        if request.method == "GET":
            return httpx.Response(401, text="private content")
        return completion("<think>private content</think>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="http://localhost:1337/v1/") as client:
        model.http = client
        await model.prepare()
        assert not model.ready and "private" not in model.status
        model.ready = True
        with pytest.raises(Problem, match="не отделила"):
            await model.generate([])


@pytest.mark.asyncio
@pytest.mark.parametrize("partial, reason", [("", "stop"), ("обрыв", "length")])
async def test_jan_retry_only_reviews_completed_draft(partial, reason):
    calls = []
    replies = iter([completion("Осталось 50 ₽"), completion(partial, reason), completion("Осталось 40 ₽")])

    def respond(request):
        calls.append(json.loads(request.content))
        return next(replies)

    model = JanModel("http://localhost:1337", "local")
    await model.http.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://localhost:1337/v1/") as client:
        model.http = client
        model.ready = True
        messages = conversation("Кратко", "", [], "Цена 70, оплачено 30. Какой остаток?")
        assert await model.generate(messages) == "Осталось 40 ₽"
        assert len(calls) == 3
        for req in calls[1:]:
            assert req["max_tokens"] == 2048
            assert not req["chat_template_kwargs"]["enable_thinking"]
            assert "Осталось 50 ₽" in req["messages"][-1]["content"]
            assert "обрыв" not in str(req) and "скрытый черновик" not in str(req)
        assert calls[1]["messages"][0] != calls[2]["messages"][0]



@pytest.mark.asyncio
async def test_jan_connection_localhost_and_key(monkeypatch):
    monkeypatch.setenv("BOT_ME_DOCKER", "1")
    config = ModelAPI(provider="jan", url="http://127.0.0.1:1337/", key="example-only")
    client = config.client()
    async with client.http:
        assert str(client.http.base_url) == "http://host.docker.internal:1337/v1/"
        assert client.http.headers["Authorization"] == "Bearer example-only"
        assert "example-only" not in str(config.public())
        assert not client.http.follow_redirects
    assert config.url == "http://127.0.0.1:1337/v1"
    assert not ModelAPI(provider="jan", url=config.url, key="").with_saved_key(config).key
    assert ModelAPI(provider="jan", url=config.url).with_saved_key(config).key
    assert not ModelAPI(provider="jan", url="http://127.0.0.1:1338").with_saved_key(config).key
    assert not ModelAPI(provider="ollama").with_saved_key(config).key
