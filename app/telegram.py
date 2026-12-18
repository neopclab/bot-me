"""Telegram Bot API with an owner-bound profile connection. No personal login."""
import asyncio
from collections import deque
import secrets
import time

import httpx

from .commands import parse_command
from .llm import Problem, conversation
from .store import Rule


BUSINESS_UPDATES = ("business_message", "edited_business_message", "deleted_business_messages")
UPDATES = ["message", "business_connection", *BUSINESS_UPDATES]
BLOCKED_FIELDS = ("forward_origin", "is_automatic_forward", "has_protected_content",
                  "is_from_offline", "self_destruct_time", "message_auto_delete_timer_changed")


def human_sender(message):
    return not (message.get("from", {}).get("is_bot") or message.get("sender_business_bot")
                or message.get("via_bot") or message.get("sender_chat"))


def plain_text(message):
    return bool(message.get("text", "").strip()) and not any(message.get(k) for k in BLOCKED_FIELDS)


class Telegram:
    def __init__(self, store, model):
        self.store, self.model = store, model
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(40, connect=10), trust_env=False)
        self.account = store.get("account") or {}
        self.enabled = False
        self.online = False
        self.poller = None
        self.pending = {}
        self.sending = set()
        self.recent = deque()
        self.backoff = 0
        self.started = 0
        self.events = deque(maxlen=40)
        self.auth_lock = asyncio.Lock()

    def log(self, message, *, elapsed=None):
        entry = {"ts": int(time.time()), "message": message}
        if elapsed is not None:
            entry["seconds"] = round(elapsed, 2)
        self.events.appendleft(entry)

    def persist(self):
        self.store.put("account", self.account)

    @property
    def connected(self):
        return bool(self.online and self.account.get("connection") and self.account.get("reply"))

    async def call(self, method, token=None, **data):
        token = token or self.account["token"]
        try:
            r = await self.http.post(f"https://api.telegram.org/bot{token}/{method}", json=data)
            obj = r.json()
            if obj.get("ok"):
                return obj["result"]
            if r.status_code == 429:
                wait = int(obj.get("parameters", {}).get("retry_after", 60))
                self.backoff = time.time() + wait
                raise Problem(f"Лимит Telegram. Пауза {wait} сек.")
            if r.status_code == 409:
                raise Problem("Этот токен уже используется. Остановите другой процесс бота.")
            if r.status_code == 401:
                raise Problem("Telegram отклонил токен. Проверьте его в BotFather.")
            raise Problem("Telegram отклонил запрос. Проверьте права и доступ к чату.")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise Problem("Нет ответа Telegram. Проверьте сеть. Отправка не повторяется.") from exc

    async def attach(self, token):
        async with self.auth_lock:
            if self.account:
                raise Problem("Сначала отключите текущего бота.")
            info = await self.call("getMe", token=token)
            hook = await self.call("getWebhookInfo", token=token)
            if hook.get("url"):
                raise Problem("У бота уже есть webhook. Подключите отдельного бота.")
            if not info.get("can_connect_to_business"):
                raise Problem("Включите Secretary Mode (Business Mode) в настройках бота у BotFather.")
            self.account = dict(token=token, username=info["username"], nonce=secrets.token_urlsafe(20))
            self.persist()
            self.start()

    def start(self):
        if self.account and (not self.poller or self.poller.done()):
            self.poller = asyncio.create_task(self.poll())

    def cancel(self, peer=None):
        for key in list(self.pending) if peer is None else [peer]:
            task = self.pending.pop(key, None)
            if task and key not in self.sending:
                task.cancel()

    def activate(self, on):
        if on and not self.connected:
            raise Problem("Сначала подключите профиль и разрешите ответы в Telegram.")
        # Only the owner's switch changes the saved preference.
        if self.account:
            self.account["auto_reply"] = on
            self.persist()
        self._set_running(on)

    def _set_running(self, on):
        if self.enabled == on:
            return
        self.cancel()
        self.enabled = on
        self.started = time.time()
        self.log("Автоответы включены" if on else "Автоответы на паузе")

    async def close(self, detach=False):
        async with self.auth_lock:
            self._set_running(False)
            if self.poller:
                self.poller.cancel()
                await asyncio.gather(self.poller, return_exceptions=True)
                self.poller = None
            self.online = False
            if detach:
                self.store.forget_account()
                self.account = {}
                self.events.clear()
                self.recent.clear()
            else:
                await self.http.aclose()

    async def poll(self):
        while True:
            try:
                if self.backoff > time.time():
                    await asyncio.sleep(self.backoff - time.time())
                if not self.online:
                    if self.account.get("connection"):
                        info = await self.call("getBusinessConnection",
                                               business_connection_id=self.account["connection"])
                        self.connection(info)
                    else:
                        await self.call("getMe")
                    self.online = True
                    self.log("Связь с Telegram установлена")
                updates = await self.call("getUpdates", timeout=22, allowed_updates=UPDATES,
                                          offset=self.account.get("offset", 0))
                for update in updates:
                    try:
                        self.receive(update)
                    except (KeyError, TypeError, ValueError, AttributeError):
                        self.log("Пропущено некорректное событие")
                    self.account["offset"] = update["update_id"] + 1
                    self.persist()
            except Problem as exc:
                if self.online or not self.events or self.events[0]["message"] != str(exc):
                    self.log(str(exc))
                self.online = False
                self.cancel()
                await asyncio.sleep(8)

    def connection(self, info):
        if not self.account.get("owner") or info["user"]["id"] != self.account["owner"]:
            return
        cid = info["id"] if info.get("is_enabled") else None
        reply = bool(cid and (info.get("rights") or {}).get("can_reply"))
        if cid != self.account.get("connection") or not reply:
            self._set_running(False)
        if not cid:
            self.store.forget_account()
        self.account.update(connection=cid, reply=reply)
        self.account.setdefault("auto_reply", True)
        self.persist()
        self.log("Профиль подключён" if reply else "Нет доступа к ответам в профиле")
        self._set_running(reply and self.account["auto_reply"])

    def receive(self, update):
        if "message" in update:
            self._private_message(update["message"])
        elif "business_connection" in update:
            self.connection(update["business_connection"])
        else:
            for kind in BUSINESS_UPDATES:
                if kind in update:
                    self._business_message(kind, update[kind])
                    return

    def _private_message(self, m):
        """Only the owner's one-to-one conversation with the bot."""
        sender = m.get("from", {})
        if (m["chat"]["type"] != "private" or sender.get("id") != m["chat"]["id"]
                or not human_sender(m) or not plain_text(m)):
            return
        text = m["text"].strip()
        nonce = self.account.get("nonce")
        if nonce and secrets.compare_digest(text.encode(), ("/start " + nonce).encode()):
            self.account.pop("nonce")
            self.account["owner"] = sender["id"]
            self.persist()
            self.log("Владелец подтверждён. Подключите бота в автоматизации чатов.")
            return
        if not self.account.get("owner") or sender["id"] != self.account["owner"]:
            return
        command = parse_command(text, self.account.get("username", ""), private=True)
        if not command or m["message_id"] <= self.account.get("private_seen", 0):
            return
        self.account["private_seen"] = m["message_id"]
        self.persist()
        self._request(self.store.chats.get(command.peer), m, command)

    def _business_message(self, kind, m):
        profile = self.account.get("connection")
        if not profile or m.get("business_connection_id") != profile or m["chat"]["type"] != "private":
            return
        peer = m["chat"]["id"]
        if peer <= 0 or peer in (self.account["owner"], 777000):
            return
        chat = self.store.chats.get(peer)
        if kind != "business_message":
            if chat:
                self.cancel(peer)
                ids = m.get("message_ids") or [m.get("message_id")]
                chat.history = [entry for entry in chat.history if entry["id"] not in ids]
                self.store.save(chat)
            return
        if not human_sender(m):
            return
        sender = m.get("from", {}).get("id")
        if sender == self.account["owner"]:
            self._outgoing(chat, m)
        elif sender == peer and self.account.get("reply"):
            self._incoming(chat, m)

    def _fresh(self, timestamp):
        return (self.enabled and self.connected and self.started <= timestamp + 1
                and -30 <= time.time() - timestamp < 120)

    def _outgoing(self, chat, m):
        if not chat or m["message_id"] <= max(chat.owner_seen, chat.seen):
            return
        self.cancel(chat.peer)
        chat.owner_seen = m["message_id"]
        if plain_text(m):
            text = m["text"].strip()
            if text.startswith("/"):
                command = parse_command(text, self.account.get("username", ""))
                if command:
                    self._request(chat, m, command)
            elif self.enabled and self.connected and self.store.mode(chat) == "ai":
                chat.remember(chat.owner_seen, "assistant", text)
        self.store.save(chat)

    def _request(self, chat, m, command):
        if (not self.store.settings.owner_commands or not self._fresh(m["date"]) or not chat
                or self.store.mode(chat) != "ai" or not self.can_send(chat)):
            self.log("Команда пропущена. Проверьте режим Qwen, паузу и доступ к чату.")
            return
        self.cancel(chat.peer)
        chat.trim()
        payload = command.messages(self.store.settings.prompt, chat.rule.prompt, chat.history)
        self._schedule(chat, payload, immediate=True, command=command)

    def _incoming(self, chat, m):
        user = m["chat"]
        peer = user["id"]
        name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or str(peer)
        first_contact = chat is None
        if first_contact:
            chat = self.store.new_chat(peer, name)
        mid = m["message_id"]
        if mid <= max(chat.seen, chat.owner_seen):
            return
        self.cancel(peer)
        chat.name, chat.username = name, user.get("username", "")
        chat.seen, chat.last = mid, m["date"]
        text = m.get("text", "").strip()
        mode = self.store.mode(chat)
        payload = None
        if plain_text(m):
            if text.casefold() == "/stop":
                chat.rule = Rule(mode="off", prompt=chat.rule.prompt)
                self.log("Автоответы отключены по запросу собеседника")
            elif self._fresh(chat.last) and not text.startswith("/"):
                if mode == "template":
                    payload = self.store.settings.template
                elif mode == "ai" and len(text) <= 1600:
                    chat.trim()
                    payload = conversation(self.store.settings.prompt, chat.rule.prompt, chat.history, text)
                    chat.remember(mid, "user", text)
        self.store.save(chat)
        if payload:
            self._schedule(chat, payload, immediate=first_contact and mode == "ai")

    def _schedule(self, chat, payload, *, immediate, command=None):
        if len(self.pending) >= 30:
            self.log("Очередь ответов заполнена")
            return
        self.pending[chat.peer] = asyncio.create_task(
            self.respond(chat, chat.seen, payload, immediate=immediate, command=command)
        )

    def can_send(self, chat):
        return (self.connected and self.store.chats.get(chat.peer) is chat
                and time.time() < chat.last + 86400)

    async def respond(self, chat, mid, payload, *, immediate=False, command=None):
        peer = chat.peer
        started = time.monotonic()
        try:
            if not immediate and self.store.settings.delay:
                await asyncio.sleep(self.store.settings.delay)
            if not self.enabled or chat.seen != mid or not self.can_send(chat) or self.backoff > time.time():
                return
            output = payload
            if command:
                output = await command.generate(self.model, payload, thinking=self.store.settings.thinking)
            elif isinstance(payload, list):
                output = await self.model.generate(payload, thinking=self.store.settings.thinking)
            if (not self.enabled or self.pending.get(peer) is not asyncio.current_task()
                    or chat.seen != mid or self.store.mode(chat) == "off"):
                return
            if command:
                if not self.store.settings.owner_commands or self.store.mode(chat) != "ai":
                    return
            elif time.time() - chat.last >= 300:
                return
            await self.send(chat, output, started=started, by_command=command is not None)
        except Problem as exc:
            self.log(str(exc))
        finally:
            if self.pending.get(peer) is asyncio.current_task():
                self.pending.pop(peer)

    async def send(self, chat, text, *, started=None, by_command=False):
        now = time.time()
        if not self.can_send(chat) or not text.strip() or len(text.encode("utf-16-le")) > 8192:
            raise Problem("Отправка недоступна. Проверьте подключение, длину и окно 24 часа.")
        while self.recent and self.recent[0] < now - 60:
            self.recent.popleft()
        if self.backoff > now or chat.peer in self.sending or len(self.recent) >= 12:
            raise Problem("Пауза отправки. Повторите позже.")
        if started is None:
            self.cancel(chat.peer)
        self.sending.add(chat.peer)
        self.recent.append(now)
        original = chat.rule
        try:
            result = await self.call("sendMessage", chat_id=chat.peer, business_connection_id=self.account["connection"],
                                     text=text, link_preview_options={"is_disabled": True})
            if self.store.chats.get(chat.peer) is chat:
                chat.sent = int(time.time())
                if chat.rule is original and self.enabled and self.store.mode(chat) == "ai":
                    chat.remember(result["message_id"], "assistant", text)
                self.store.save(chat)
                if started is None:
                    self.log("Сообщение отправлено")
                else:
                    event = "Ответ по команде отправлен" if by_command else "Автоответ отправлен"
                    self.log(event, elapsed=time.monotonic() - started)
        finally:
            self.sending.discard(chat.peer)
