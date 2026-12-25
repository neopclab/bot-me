"""Encrypted records. The key and the database live in separate Docker volumes."""
import hmac
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from .memory import FACT_SECONDS, HISTORY_SECONDS, MAX_FACTS, Fact, MemoryLimit, update_facts


PREVIOUS_PROMPT = "Отвечай от моего лица на русском языке. Пиши естественно, вежливо и кратко. Если мало данных, задай один уточняющий вопрос. Не выдумывай факты и договорённости."
PROMPT_V2 = (
    "Пиши по-русски от моего лица. Обращайся к собеседнику на «ты», даже если он пишет на «вы». "
    "Общайся естественно, как в личной переписке. Обычно достаточно одной-трёх фраз. "
    "Не начинай каждый ответ с приветствия, не повторяй вопрос и не заканчивай дежурным предложением помощи.\n\n"
    "Учитывай, о чём уже договорились. Если человек поправил деталь, опирайся на новую версию. "
    "На конкретный вопрос сразу дай полезный ответ. Если человек делится переживаниями, сначала откликнись на них. "
    "Если не хватает важной детали, задай один короткий вопрос. Не переспрашивай то, что уже известно.\n\n"
    "Не выдумывай мои планы, местоположение, цены и личные обстоятельства. "
    "Не подтверждай встречи, оплату или выполненные действия без явного основания в переписке."
)
PROMPT_V3 = (
    "Пиши от моего лица по-русски, как в обычной личке. Обращайся на «ты». "
    "Подхватывай настроение и темп собеседника. На короткое сообщение обычно хватает одной фразы. "
    "Если вопрос сложный, объясни простыми словами, что делать и почему.\n\n"
    "Сначала пойми, чем человек делится. На хорошую новость порадуйся вместе с ним, на плохую "
    "откликнись по-доброму, на шутку можно ответить с юмором. Не давай советов, когда человек просто выговаривается. "
    "Не вставляй сленг и смайлы через силу. Не повторяй приветствие, не пересказывай вопрос. "
    "Без канцелярита, рекламных фраз и дежурного «чем ещё могу помочь?».\n\n"
    "Отвечай по существу. Если есть история, учитывай, кто что сказал и что потом изменилось. "
    "Когда без уточнения не обойтись, спроси только самое важное. Не заканчивай каждый ответ вопросом. "
    "Не придумывай, где я, что делаю и когда освобожусь. Не обещай встреч, скидок, переводов или сроков за меня.\n\n"
    "Примеры интонации, не заученные ответы. На «ты тут?» — «Да, что такое?». "
    "На «я наконец сдал!» — «Ого, поздравляю! Как всё прошло?». "
    "На «сорри, только увидел» — «Да ничего, всё нормально»."
)
DEFAULT_PROMPT = (
    "Пиши на «ты», по-русски, как в личной переписке. Подстрой тон под собеседника. "
    "На короткий вопрос обычно хватит одной фразы. На сложный дай конкретный ответ и объясни его, если это поможет. "
    "Не пересказывай собеседнику его же сообщение и не начинай с оценки вопроса. "
    "Без официоза, рекламного тона, натянутого сленга и дежурных предложений помощи.\n\n"
    "Смотри на смысл. Если человек шутит, можно подхватить шутку. Если расстроен, покажи, что понял, "
    "из-за чего именно ему обидно. Если просит помочь, предложи полезный следующий шаг. "
    "Не превращай каждое сообщение в вопрос. Уточняй только то, без чего нельзя ответить.\n\n"
    "Учитывай последние исправления, кто что сказал, что уже сделано, а что только обсуждают. "
    "Не придумывай мои чувства, занятия, причины молчания и планы. "
    "Если я ничего не подтвердил, не обещай за меня встречу, доставку, оплату или скидку. "
    "Лучше коротко сказать «пока не знаю», чем уверенно придумать подробности."
)


class Settings(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    prompt: str = Field(default=DEFAULT_PROMPT, min_length=1, max_length=1800)
    default: Literal["off", "template", "ai"] = "ai"
    new_chat_memory: MemoryLimit = 1000
    template: str = Field(default="Привет! Сейчас занят, отвечу чуть позже.", min_length=1, max_length=1800)
    delay: int = Field(default=0, ge=0, le=60)
    thinking: bool = True
    owner_commands: bool = True
    web_search: bool = False


class Rule(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    mode: Literal["inherit", "off", "template", "ai"] = "inherit"
    prompt: str = Field(default="", max_length=900)
    memory: MemoryLimit = 0
    consent: bool = False
    long_term: bool = False
    # Owner preferences, independent of whether the peer has already opted in.
    notes_enabled: bool = True
    auto_consent: bool = True

    @model_validator(mode="after")
    def check_access(self):
        inherited_grant = self.mode == "inherit" and self.long_term
        if self.mode != "ai" and not inherited_grant and (self.memory or self.consent):
            raise ValueError("Память доступна только в режиме Qwen")
        if self.long_term and not (self.memory and self.notes_enabled):
            raise ValueError("Для заметок нужно включить память чата")
        if self.memory and not self.consent:
            raise ValueError("Для памяти нужно согласие")
        return self


class Chat(BaseModel):
    peer: int
    name: str
    username: str = ""
    last: int = 0
    seen: int = 0
    owner_seen: int = 0
    sent: int = 0
    rule: Rule = Field(default_factory=Rule)
    # Owner's retention policy at first contact. No consent is asserted for the peer.
    automatic_memory: MemoryLimit = 0
    consent_message: int | None = None
    history: list[dict] = Field(default_factory=list)
    facts: list[Fact] = Field(default_factory=list)
    _memory_revision: int = PrivateAttr(default=0)

    @property
    def memory_revision(self):
        return self._memory_revision

    @property
    def memory_limit(self):
        if self.rule.mode == "inherit":
            return self.automatic_memory
        return self.rule.memory if self.rule.consent else 0

    def trim(self):
        if self.rule.mode != "inherit":
            self.automatic_memory = 0
        limit = self.memory_limit
        now = time.time()
        self.history = [m for m in self.history if m["ts"] >= now - HISTORY_SECONDS][-limit:] if limit else []
        if limit and self.rule.long_term:
            self.facts = [f for f in self.facts if f.ts >= now - FACT_SECONDS][-MAX_FACTS:]
        else:
            self.facts.clear()
            self.consent_message = None

    def accept_consent(self, mid, limit):
        rule = self.rule
        if (not limit or limit != self.memory_limit or rule.long_term
                or not rule.notes_enabled or not rule.auto_consent):
            return
        self.rule = Rule(**{**rule.model_dump(), "memory": limit, "consent": True, "long_term": True})
        self.consent_message = mid

    def remember(self, mid, role, body):
        if not self.memory_limit or any(m["id"] == mid for m in self.history):
            return
        now = int(time.time())
        self.history.append(dict(id=mid, role=role, content=body[:1200], ts=now))
        if role == "user" and self.rule.long_term:
            self.facts = update_facts(self.facts, mid, body, now)
        self.trim()

    def forget_sources(self, ids):
        self._memory_revision += 1
        if self.consent_message is not None and self.consent_message in ids:
            self.rule = Rule(mode=self.rule.mode, prompt=self.rule.prompt, notes_enabled=False,
                             auto_consent=self.rule.auto_consent)
            self.automatic_memory = 0
            self.consent_message = None
            self.clear_memory()
            return
        self.history = [m for m in self.history if m["id"] not in ids]
        self.facts = [f for f in self.facts if f.source not in ids]

    def forget_fact(self, fact_id):
        fact = next((f for f in self.facts if f.id == fact_id), None)
        if not fact:
            return False
        self._memory_revision += 1
        self.facts.remove(fact)
        self.history = [m for m in self.history if m["id"] != fact.source]
        return True

    def clear_memory(self):
        self._memory_revision += 1
        self.history.clear()
        self.facts.clear()


class Store:
    def __init__(self, directory: Path, keys: Path):
        directory.mkdir(mode=0o700, exist_ok=True, parents=True)
        keys.mkdir(mode=0o700, exist_ok=True, parents=True)
        key = keys / "records.key"
        database = directory / "state.sqlite"
        if not key.exists():
            if database.exists():
                raise RuntimeError("Отсутствует ключ шифрования. Подключите прежний том keys.")
            with key.open("xb") as f:
                f.write(Fernet.generate_key())
            os.chmod(key, 0o600)
        self.crypto = Fernet(key.read_bytes())
        self.index = hmac.digest(key.read_bytes(), b"chat-ids", "sha256")
        self.db = sqlite3.connect(database)
        self.db.executescript("""
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS vault (k TEXT PRIMARY KEY, v BLOB NOT NULL);
        """)
        saved = self.get("settings") or {}
        version = saved.pop("prompt_version", 1)
        self.settings = Settings.model_validate(saved)
        if ((version == 1 and self.settings.prompt == PREVIOUS_PROMPT)
                or (version < 3 and self.settings.prompt == PROMPT_V2)
                or (version < 4 and self.settings.prompt == PROMPT_V3)):
            self.configure(self.settings.model_copy(update={"prompt": DEFAULT_PROMPT}))
        self.chats = {}
        for (v,) in self.db.execute("SELECT v FROM vault WHERE k LIKE 'chat.%'"):
            chat = Chat.model_validate_json(self.crypto.decrypt(v))
            self.chats[chat.peer] = chat
        self.expire()

    def get(self, k):
        row = self.db.execute("SELECT v FROM vault WHERE k=?", (k,)).fetchone()
        return json.loads(self.crypto.decrypt(row[0])) if row else None

    def put(self, k, v):
        ciphertext = self.crypto.encrypt(json.dumps(v, ensure_ascii=False).encode())
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO vault VALUES(?,?)", (k, ciphertext))

    def configure(self, settings):
        self.put("settings", dict(settings.model_dump(), prompt_version=4))
        self.settings = settings

    def new_chat(self, peer, name):
        limit = self.settings.new_chat_memory if self.settings.default == "ai" else 0
        return Chat(peer=peer, name=name, automatic_memory=limit)

    def forget_account(self):
        with self.db:
            self.db.execute("DELETE FROM vault WHERE k NOT IN ('settings', 'model_api')")
        self.chats.clear()

    def save(self, chat):
        chat.trim()
        key = hmac.digest(self.index, str(chat.peer).encode(), "sha256").hex()
        self.put("chat." + key, chat.model_dump())
        self.chats[chat.peer] = chat

    def prune(self, chat):
        before = len(chat.history), len(chat.facts)
        chat.trim()
        if before != (len(chat.history), len(chat.facts)):
            self.save(chat)

    def expire(self):
        for chat in list(self.chats.values()):
            self.prune(chat)

    def mode(self, chat):
        return self.settings.default if chat.rule.mode == "inherit" else chat.rule.mode
