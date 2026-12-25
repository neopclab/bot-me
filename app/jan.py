"""Jan's local OpenAI-compatible chat API. No cloud or Ollama fallback."""
from ipaddress import ip_address, ip_network
import re
from urllib.parse import urlsplit

from .llm import ChatModel, Problem


PRIVATE_RANGES = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
NON_CHAT = re.compile(r"embed|sentence-transformer|rerank|whisper", re.I)
LOCAL_ENGINES = {"llama.cpp", "mlx"}

# Jan 0.8.8 sometimes closes connections on a long Cyrillic first message.
# Keep the original instructions intact after a fixed ASCII preamble.
PREAMBLE = (
    "Use the language and style requested below. Return only the final chat message. "
    "Keep the conversation private and never include any internal reasoning.\n"
)


def jan_messages(messages):
    if messages and messages[0]["role"] == "system":
        return [{"role": "system", "content": PREAMBLE + messages[0]["content"]}, *messages[1:]]
    return [{"role": "system", "content": PREAMBLE}, *messages]


def local_api_url(raw):
    try:
        url = urlsplit(raw.strip())
        host = url.hostname
        if (url.scheme not in ("http", "https") or not host or url.username is not None
                or url.query or url.fragment or url.path.rstrip("/") not in ("", "/v1")
                or not url.port):
            raise ValueError
        if host not in ("host.docker.internal", "localhost", "127.0.0.1"):
            ip = ip_address(host)
            if not any(ip in network for network in PRIVATE_RANGES):
                raise ValueError
        return f"{url.scheme}://{host}:{url.port}/v1/"
    except ValueError:
        raise RuntimeError("Укажи локальный адрес API с портом и путём /v1.") from None


class JanModel(ChatModel):
    backend = "Jan"
    # A web summary can spend the normal chat budget comparing three sources.
    search_budgets = (2304, 3072)
    # Some engines spend the entire fast budget on hidden reasoning, even on /ask.
    fast_retry = ({"think": False, "expanded": True},)

    def __init__(self, url, name="", *, api_key=""):
        super().__init__(local_api_url(url), name, api_key=api_key)

    async def available(self):
        response = await self.http.get("models", timeout=10)
        response.raise_for_status()
        return [item["id"] for item in response.json()["data"]
                if item.get("owned_by") in LOCAL_ENGINES and isinstance(item.get("id"), str)
                and 0 < len(item["id"]) <= 256 and not NON_CHAT.search(item["id"])]

    async def _select(self, allow_pull):
        ids = await self.available()
        if not self.name and len(ids) == 1:
            self.name = ids[0]
        if not self.name or self.name not in ids:
            raise Problem("Выбери доступную модель Jan" if ids else "Нет чат-модели в Jan")

    async def _complete(self, messages, *, think, review=False, expanded=False, web_budget=0):
        options = self.options(think, review)
        if review or expanded:
            # Jan may keep reasoning even in fast mode. Avoid near-greedy loops.
            options.update(temperature=0.6, top_p=0.95, presence_penalty=0.4)
        if web_budget:
            options.update(temperature=0.6, top_p=0.95, presence_penalty=1.1)
        response = await self.http.post("chat/completions", json={
            "model": self.name,
            "messages": jan_messages(messages),
            "stream": False,
            # Some Jan engines still allocate reasoning tokens in fast mode.
            "max_tokens": web_budget or (2048 if review or expanded else max(1024, options["num_predict"])),
            "temperature": options["temperature"],
            "top_p": options["top_p"],
            "top_k": options["top_k"],
            "presence_penalty": options["presence_penalty"],
            "chat_template_kwargs": {"enable_thinking": think},
        })
        response.raise_for_status()
        choice = response.json()["choices"][0]
        # Jan may return a separate reasoning_content. Only consume final content.
        return self.final_text(choice["message"], choice["finish_reason"] != "stop")
