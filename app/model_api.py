"""Connection settings for the local model, independent of the Telegram account."""
import os
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .jan import JanModel, local_api_url
from .llm import Model, Problem


class ModelAPI(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: Literal["jan", "ollama"]
    url: str = Field(default="", max_length=256)
    model: str = Field(default="", max_length=256)
    key: SecretStr | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def validate_connection(self):
        if self.provider == "jan":
            try:
                self.url = local_api_url(self.url).rstrip("/")
            except RuntimeError:
                raise ValueError("Invalid local API address") from None
            if self.key:
                key = self.key.get_secret_value()
                if not key.isascii() or not key.isprintable() or " " in key:
                    raise ValueError("Invalid API key")
        elif self.url or self.key or (self.model and not Model.tag.fullmatch(self.model)):
            raise ValueError("Use a local Qwen tag for Ollama")
        return self

    @classmethod
    def load(cls, db):
        saved = db.get("model_api")
        return cls.model_validate(saved) if saved else cls.defaults()

    @classmethod
    def defaults(cls):
        url = os.getenv("JAN_URL", "").strip()
        if url:
            return cls(provider="jan", url=url, model=os.getenv("JAN_MODEL", ""))
        return cls(provider="ollama", model=os.getenv("MODEL", "qwen3.5:9b"))

    def public(self):
        return {**self.model_dump(exclude={"key"}), "has_key": bool(self.key)}

    def save(self, db):
        data = self.model_dump(exclude={"key"})
        if self.key:
            data["key"] = self.key.get_secret_value()
        db.put("model_api", data)

    def with_saved_key(self, current):
        # Omission keeps the key only for the same endpoint. An empty key clears it.
        if self.key is None and self.provider == current.provider and self.url == current.url:
            return self.model_copy(update={"key": current.key})
        return self

    def client(self):
        if self.provider == "ollama":
            return Model(os.getenv("OLLAMA_URL", "http://127.0.0.1:11434"),
                         self.model or "qwen3.5:9b")
        url = self.url
        if os.getenv("BOT_ME_DOCKER") == "1":
            for host in ("localhost", "127.0.0.1"):
                url = url.replace(f"://{host}:", "://host.docker.internal:")
        return JanModel(url, self.model, api_key=self.key.get_secret_value() if self.key else "")

    async def list_models(self):
        client = self.client()
        try:
            models = await client.available()
            if not models:
                raise Problem(f"В {client.backend} нет подходящих локальных чат-моделей.")
            return models
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise Problem("Проверь ключ API в настройках сервера.") from None
            raise Problem(f"Ошибка API · HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise Problem("Не удалось получить модели. Проверь адрес и запуск сервера.") from None
        finally:
            await client.http.aclose()
