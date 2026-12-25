"""Telegram Bot API with an owner-bound profile connection. No personal login."""
import asyncio
from collections import deque
import secrets
import time

import httpx

from .commands import PREFIX, Command, parse_command
from .llm import Problem, conversation
from .memory import consent_limit, consent_request, plain_consent
from .search import WebSearch, answer_from_search
from .store import Rule


BUSINESS_UPDATES = ("business_message", "edited_business_message", "deleted_business_messages")
UPDATES = ["message", "business_connection", *BUSINESS_UPDATES]
BLOCKED_FIELDS = ("forward_origin", "is_automatic_forward", "has_protected_content",
                  "is_from_offline", "self_destruct_time", "message_auto_delete_timer_changed")
POLL_STALL = 90
POLL_RESTART_INTERVAL = 30
POLL_CANCEL_TIMEOUT = 3
POLL_RETRY = 8
SEND_RETRY = 2
REPLY_WINDOW = 24 * 3600


class NotConnected(Problem):
    """The transport failed before a request could be written."""


def human_sender(message):
    return not (message.get("from", {}).get("is_bot") or message.get("sender_business_bot")
                or message.get("via_bot") or message.get("sender_chat"))


def plain_text(message):
    return bool(message.get("text", "").strip()) and not any(message.get(k) for k in BLOCKED_FIELDS)


class Telegram:
    def __init__(self, store, model):
        self.store, self.model = store, model
        self.search = WebSearch()
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(40, connect=10), trust_env=False)
        self.account = store.get("account") or {}
        self.enabled = False
        self.online = False
        self.poller = None
        self._poll_progress = 0
        self._restart_after = 0
        self._poll_ready = asyncio.Event()
        self._verify_profile = False
        self.pending = {}
        self.auto_pending = set()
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
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            if method == "sendMessage":
                raise NotConnected("Не удалось подключиться к Telegram. Сообщение не отправлено.") from exc
            raise Problem(f"Нет соединения с Telegram при вызове {method}.") from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if method == "sendMessage":
                raise Problem("Telegram не ответил при отправке. Доставка не подтверждена. Повтора не будет.") from exc
            raise Problem(f"Нет ответа Telegram при вызове {method}. Проверяю связь.") from exc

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
        if self.account and not self.http.is_closed and (not self.poller or self.poller.done()):
            self._offline()
            self._poll_progress = time.monotonic()
            self.poller = asyncio.create_task(self.poll())

    def _offline(self):
        self.online = False
        self._poll_ready.clear()

    @property
    def poll_healthy(self):
        """Poller liveness is independent of chat activity and external connectivity."""
        if not self.account:
            return True
        return (self.poller is not None and not self.poller.done()
                and (self.backoff > time.time() or time.monotonic() - self._poll_progress <= POLL_STALL))

    async def watch_poll(self):
        if self.poll_healthy:
            return
        async with self.auth_lock:
            if self.poll_healthy or self.http.is_closed:
                return
            self._offline()
            if time.monotonic() < self._restart_after:
                return
            self._restart_after = time.monotonic() + POLL_RESTART_INTERVAL
            if self.poller:
                self.poller.cancel()
                done, _ = await asyncio.wait({self.poller}, timeout=POLL_CANCEL_TIMEOUT)
                if not done:
                    # Never run two getUpdates loops for one token.
                    self.log("Опрос Telegram не остановился. Ожидаю завершения.")
                    return
                if not self.poller.cancelled():
                    self.poller.exception()  # Consume without printing exception data.
            self.log("Перезапускаю опрос Telegram")
            self.start()

    def cancel(self, peer=None):
        for key in list(self.pending) if peer is None else [peer]:
            task = self.pending.pop(key, None)
            self.auto_pending.discard(key)
            if task and key not in self.sending:
                task.cancel()

    def activate(self, on):
        if on and not self.connected:
            raise Problem("Сначала подключите профиль и разрешите ответы в Telegram.")
        # Only the owner's switch changes the saved preference.
        if self.account:
            if on and not self.enabled:
                self.account["active_since"] = time.time()
            elif not on:
                self.account.pop("active_since", None)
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
            self._offline()
            if detach:
                self.store.forget_account()
                self.account = {}
                self.events.clear()
                self.recent.clear()
                self._restart_after = self.backoff = 0
                self._verify_profile = False
            else:
                await self.http.aclose()

    async def poll(self):
        while True:
            try:
                while self.backoff > time.time():
                    delay = self.backoff - time.time()
                    self._poll_progress = time.monotonic() + delay
                    await asyncio.sleep(delay)
                self._poll_progress = time.monotonic()
                reconnect = not self.online or self._verify_profile
                if reconnect:
                    self._verify_profile = False
                    self._offline()
                    if self.account.get("connection"):
                        info = await self.call("getBusinessConnection",
                                               business_connection_id=self.account["connection"])
                        if (info.get("id") != self.account["connection"] or not self.account.get("owner")
                                or info["user"]["id"] != self.account["owner"]):
                            raise Problem("Не удалось подтвердить профиль Telegram")
                        self.connection(info)
                    else:
                        await self.call("getMe")
                    self._poll_progress = time.monotonic()
                updates = await self.call("getUpdates", timeout=0 if reconnect else 22, allowed_updates=UPDATES,
                                          offset=self.account.get("offset", 0))
                if not isinstance(updates, list):
                    raise Problem("Не удалось проверить обновления Telegram")
                self._poll_progress = time.monotonic()
                if reconnect:
                    self.online = True
                for update in updates:
                    try:
                        self.receive(update)
                    except (KeyError, TypeError, ValueError, AttributeError):
                        self.log("Пропущено некорректное событие")
                    self.account["offset"] = update["update_id"] + 1
                    self.persist()
                if reconnect:
                    # Process queued /stop and newer messages before releasing waiting replies.
                    self._poll_ready.set()
                    self.log("Связь с Telegram установлена")
            except Problem as exc:
                if self.online or not self.events or self.events[0]["message"] != str(exc):
                    self.log(str(exc))
                self._offline()
                self._poll_progress = time.monotonic()
                await asyncio.sleep(POLL_RETRY)
            except Exception:
                self._offline()
                self.log("Опрос Telegram прерван. Ожидаю перезапуска.")
                return

    def connection(self, info):
        if not self.account.get("owner") or info["user"]["id"] != self.account["owner"]:
            return
        cid = info["id"] if info.get("is_enabled") else None
        reply = bool(cid and (info.get("rights") or {}).get("can_reply"))
        if cid != self.account.get("connection") or not reply or not self.account.get("reply"):
            self._set_running(False)
            self.account.pop("active_since", None)
        if not cid:
            self.store.forget_account()
        self.account.update(connection=cid, reply=reply)
        self.account.setdefault("auto_reply", True)
        if reply and self.account["auto_reply"]:
            # Keep the actual switch-on boundary across a process restart. Only
            # unseen updates from this binding and the last two minutes qualify.
            self.account.setdefault("active_since", time.time())
        self.persist()
        self.log("Профиль подключён" if reply else "Нет доступа к ответам в профиле")
        self._set_running(reply and self.account["auto_reply"])
        if self.enabled:
            self.started = self.account["active_since"]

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
        if m["message_id"] <= self.account.get("private_seen", 0):
            return
        command = parse_command(text, self.account.get("username", ""), private=True)
        if not command:
            if PREFIX.fullmatch(text):
                self.log("Команда пропущена. В личке бота нужны номер чата и задание. Скопируй команду в «Личных чатах».")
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
                self._changed(chat, kind, m)
            return
        if not human_sender(m):
            return
        sender = m.get("from", {}).get("id")
        if sender == self.account["owner"]:
            self._outgoing(chat, m)
        elif sender == peer and self.account.get("reply"):
            self._incoming(chat, m)

    def _changed(self, chat, kind, m):
        ids = set(m.get("message_ids") or [m.get("message_id")])
        latest = chat.seen in ids
        relevant = (latest or chat.owner_seen in ids or chat.consent_message in ids
                    or any(row["id"] in ids for row in chat.history)
                    or any(f.source in ids for f in chat.facts))
        if not relevant:
            return
        # A correction may replace an unsent automatic answer. Never replay a
        # completed send, an owner command or a removed consent message.
        edited = (kind == "edited_business_message" and latest and human_sender(m)
                  and m.get("from", {}).get("id") == chat.peer and m.get("date") == chat.last
                  and plain_text(m) and chat.consent_message not in ids)
        replace = edited and chat.peer in self.auto_pending and chat.peer not in self.sending
        stopped = edited and m["text"].strip().casefold() == "/stop"
        self.cancel(chat.peer)
        chat.forget_sources(ids)
        if replace or stopped:
            self._process_incoming(chat, m)
        else:
            self.store.save(chat)

    def _reply_block(self, timestamp=None):
        if not self.connected:
            return "Проверь подключение Telegram и право отвечать от имени профиля."
        if not self.enabled:
            return "Автоответы на паузе."
        if timestamp is not None:
            age = time.time() - timestamp
            if age < -30:
                return "Время сообщения в будущем. Проверь часы компьютера."
            if age >= 120:
                return "Сообщению уже две минуты или больше."
            if self.started > timestamp + 1:
                return "Сообщение пришло до включения автоответов."
        return ""

    def command_block(self, chat, timestamp=None):
        if not self.store.settings.owner_commands:
            return "Команды владельца выключены в настройках."
        if reason := self._reply_block(timestamp):
            return reason
        if not chat or self.store.chats.get(chat.peer) is not chat or not chat.last:
            return "Бот ещё не получил входящее от собеседника в этом чате."
        if self.store.mode(chat) == "off":
            return "В этом чате автоответы отключены."
        if self.store.mode(chat) != "ai":
            return "В этом чате выбран шаблон. Для команд нужен режим Qwen."
        if not self.can_send(chat):
            return "С последнего входящего прошло 24 часа. Новое сообщение собеседника автоматически откроет окно ещё на сутки."
        return ""

    def _reply_command(self, chat, m):
        if not chat or m["text"].strip().casefold() != "/ai":
            return None
        reply = m.get("reply_to_message") or {}
        if (not chat.seen or reply.get("message_id") != chat.seen or reply.get("date") != chat.last
                or reply.get("chat", {}).get("id") != chat.peer
                or reply.get("from", {}).get("id") != chat.peer or not human_sender(reply)
                or reply.get("business_connection_id", self.account["connection"]) != self.account["connection"]
                or not plain_text(reply)):
            return None
        text = reply["text"].strip()
        if text.startswith("/") or len(text) > 1600 or consent_limit(text) or chat.consent_message == chat.seen:
            return None
        return Command("ai", text, reply_to=chat.seen)

    def _outgoing(self, chat, m):
        if not chat:
            if plain_text(m) and PREFIX.fullmatch(m["text"].strip()):
                self.log("Команда пропущена. " + self.command_block(None, m["date"]))
            return
        if m["message_id"] <= max(chat.owner_seen, chat.seen):
            return
        chat.owner_seen = m["message_id"]
        if plain_text(m):
            text = m["text"].strip()
            if text.startswith("/"):
                command = parse_command(text, self.account.get("username", "")) or self._reply_command(chat, m)
                if command:
                    self._request(chat, m, command)
                elif PREFIX.fullmatch(text):
                    self.log("Команда пропущена. Добавь задание до 1 600 символов или отправь /ai в ответ на последнее входящее.")
                self.store.save(chat)
                return
            if (self.enabled and self.connected and self.store.mode(chat) == "ai"
                    and not consent_limit(text) and text != consent_request(chat.memory_limit)):
                chat.remember(chat.owner_seen, "assistant", text)
        self.cancel(chat.peer)
        self.store.save(chat)

    def _request(self, chat, m, command):
        if reason := self.command_block(chat, m["date"]):
            self.log("Команда пропущена. " + reason)
            return
        self.cancel(chat.peer)
        self.store.prune(chat)
        payload = command.messages(self.store.settings.prompt, chat.rule.prompt, chat.history, facts=chat.facts)
        self._schedule(chat, payload, immediate=True, command=command)

    def _answers_consent_request(self, chat, message, text):
        reply = message.get("reply_to_message") or {}
        return (chat.memory_limit and text.casefold().rstrip(".!") in
                {"да", "разрешаю", "согласен", "согласна", "да, согласен", "да, согласна"}
                and reply.get("from", {}).get("id") == self.account.get("owner")
                and reply.get("chat", {}).get("id") == chat.peer
                and reply.get("message_id", 0) > 0 and human_sender(reply)
                and plain_text(reply) and plain_consent(reply)
                and reply["text"].strip() == consent_request(chat.memory_limit))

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
        self._process_incoming(chat, m, first_contact=first_contact)

    def _process_incoming(self, chat, m, *, first_contact=False):
        mid = chat.seen
        text = m.get("text", "").strip()
        mode = self.store.mode(chat)
        payload = None
        if plain_text(m):
            if text.casefold() == "/stop":
                chat.rule = Rule(mode="off", prompt=chat.rule.prompt)
                self.log("Автоответы отключены по запросу собеседника")
            elif PREFIX.fullmatch(text):
                self.log("Команда пропущена. Вызвать Qwen командой может только владелец. Для автоответа нужен обычный текст.")
            elif text.startswith("/") or mode == "off":
                pass
            elif reason := self._reply_block(chat.last):
                self.log("Автоответ пропущен. " + reason)
            else:
                grant = consent_limit(text)
                if not grant and self._answers_consent_request(chat, m, text):
                    grant = chat.memory_limit
                if grant:
                    if mode == "ai" and plain_consent(m):
                        chat.accept_consent(mid, grant)
                elif mode == "template":
                    payload = self.store.settings.template
                elif mode == "ai" and len(text) <= 1600:
                    chat.trim()
                    payload = conversation(self.store.settings.prompt, chat.rule.prompt, chat.history,
                                           text, facts=chat.facts)
                    chat.remember(mid, "user", text)
                elif mode == "ai":
                    self.log("Автоответ пропущен. Сообщение длиннее 1 600 символов.")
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
        if command is None:
            self.auto_pending.add(chat.peer)

    def can_send(self, chat):
        return (self.connected and self.store.chats.get(chat.peer) is chat
                and time.time() < chat.last + REPLY_WINDOW)

    async def _await_connection(self, deadline):
        """Only wait before an initial send. Never retry a Telegram delivery."""
        try:
            while self.enabled:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if not self.online:
                    await asyncio.wait_for(self._poll_ready.wait(), remaining)
                elif self.backoff > time.time():
                    await asyncio.sleep(min(remaining, self.backoff - time.time()))
                else:
                    return self.connected
        except asyncio.TimeoutError:
            pass
        return False

    async def _still_current(self, chat, mid, deadline, command):
        connected = await self._await_connection(deadline)
        if self.pending.get(chat.peer) is not asyncio.current_task() or chat.seen != mid:
            return False
        if not connected:
            raise Problem("Ответ пропущен. Истекло время ожидания ответа или подключения к Telegram.")
        if command:
            if reason := self.command_block(chat):
                raise Problem("Команда пропущена. " + reason)
        elif self.store.mode(chat) == "off" or not self.can_send(chat):
            return False
        return True

    async def respond(self, chat, mid, payload, *, immediate=False, command=None):
        peer = chat.peer
        started = time.monotonic()
        deadline = started + 300
        if not command:
            deadline -= max(0, time.time() - chat.last)
        try:
            if not immediate and self.store.settings.delay:
                await asyncio.sleep(self.store.settings.delay)
            if not await self._still_current(chat, mid, deadline, command):
                return
            output, brief = payload, None
            if (self.store.settings.web_search and isinstance(payload, list)
                    and (command is None or command.name == "ai")):
                # Only this turn is eligible. Never pass the assembled prompt to search.
                brief = await self.search.lookup(command.text if command else payload[-1]["content"])
                if not await self._still_current(chat, mid, deadline, command):
                    return
            if brief:
                output = await answer_from_search(self.model, brief, self.store.settings.thinking)
            elif command:
                output = await command.generate(self.model, payload, thinking=self.store.settings.thinking)
            elif isinstance(payload, list):
                output = await self.model.generate(payload, thinking=self.store.settings.thinking)
            for attempt in range(2):
                if not await self._still_current(chat, mid, deadline, command):
                    return
                try:
                    await self.send(chat, output, started=started, by_command=command is not None)
                    return
                except NotConnected:
                    if attempt:
                        raise
                    self.log("Соединение с Telegram не установлено. Повторяю подключение перед отправкой.")
                    await asyncio.sleep(SEND_RETRY)
        except Problem as exc:
            self.log(str(exc))
        except Exception:
            self.log("Обработка ответа прервана. Отправка не повторяется.")
        finally:
            if self.pending.get(peer) is asyncio.current_task():
                self.pending.pop(peer)
                self.auto_pending.discard(peer)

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
        revision = chat.memory_revision
        try:
            result = await self.call("sendMessage", chat_id=chat.peer, business_connection_id=self.account["connection"],
                                     text=text, link_preview_options={"is_disabled": True})
            if not isinstance(result, dict) or not result.get("message_id"):
                raise Problem("Telegram вернул неполный ответ. Доставка не подтверждена. Повтора не будет.")
            if self.store.chats.get(chat.peer) is chat:
                chat.sent = int(time.time())
                if (chat.rule is original and self.enabled and self.store.mode(chat) == "ai"
                        and revision == chat.memory_revision):
                    chat.remember(result["message_id"], "assistant", text)
                self.store.save(chat)
                if started is None:
                    self.log("Сообщение отправлено")
                else:
                    event = "Ответ по команде отправлен" if by_command else "Автоответ отправлен"
                    self.log(event, elapsed=time.monotonic() - started)
        except NotConnected:
            # No request was transmitted, so this didn't consume a delivery.
            if now in self.recent:
                self.recent.remove(now)
            self._verify_profile = True
            raise
        except Problem:
            # A timed-out sendMessage may have succeeded. Recheck access, never resend.
            self._verify_profile = True
            raise
        finally:
            self.sending.discard(chat.peer)
