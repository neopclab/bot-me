"""Explicit owner requests. Parsing grants no permission to send a message."""
from dataclasses import dataclass
import re

from .llm import Problem, conversation

PREFIX = re.compile(r"/(ai|ask)(?:@([a-z0-9_]{5,32}))?(?:\s+(.*))?", re.I | re.S)
TARGET = re.compile(r"#([1-9][0-9]{0,15})\s+(.+)", re.S)
TASKS = {
    "ask": (
        "Ты редактор исходящих вопросов. Последняя реплика — поручение владельца. "
        "Преобразуй его в один прямой вопрос собеседнику на «ты» от лица владельца. "
        "Не отвечай сам и не придумывай детали. Закончи вопросительным знаком."
    ),
    "ai": (
        "Владелец просит ответить на вопрос в этом чате. Дай собеседнику прямой, точный "
        "и понятный ответ от лица владельца. Не пересказывай задание и не добавляй подпись."
    ),
}


@dataclass(frozen=True)
class Command:
    name: str
    text: str
    peer: int | None = None
    reply_to: int | None = None

    def messages(self, prompt, personal, history, *, facts=()):
        if self.reply_to is not None:
            # A quoted question stays a peer message, never an owner instruction.
            previous = [m for m in history if m["id"] != self.reply_to]
            return conversation(prompt, personal, previous, self.text, facts=facts)
        messages = conversation(prompt, personal, history, self.text, draft=True,
                                instruction=TASKS[self.name], facts=facts)
        if self.name == "ask":
            messages[-1]["content"] = (
                "Напиши ровно один вопрос собеседнику по заданию в конце. "
                "Например, «узнай адрес» → «Куда мне подъехать?». "
                "Не пиши вводных слов, только сам вопрос со знаком ? в конце.\n"
                f"Задание владельца: {self.text}"
            )
        return messages

    async def generate(self, model, messages, *, thinking):
        if self.reply_to is not None:
            return self.validate(await model.generate(messages, thinking=thinking))
        # A rewrite is a short drafting task. Keep reasoning for factual questions.
        answer = await model.generate(messages, thinking=thinking and self.name == "ai", draft=True)
        if self.name == "ask" and not self._is_question(answer):
            retry = [*messages[:-1], {"role": "user", "content": (
                f"Преобразуй задание «{self.text}» в вопрос на русском языке. "
                "Начни с вопросительного слова и закончи знаком ?. Выведи только вопрос."
            )}]
            answer = await model.generate(retry, thinking=False, draft=True)
        return self.validate(answer)

    @staticmethod
    def _is_question(text):
        return bool(re.fullmatch(r"[^/?\s][^?]*\?", text.strip()))

    def validate(self, output):
        result = output.strip()
        if not result or result.startswith("/") or (self.name == "ask" and not self._is_question(result)):
            raise Problem("Не удалось составить реплику по команде. Уточните задание.")
        return result


def parse_command(text, username="", *, private=False):
    """A private request to the bot must contain a numeric target every time."""
    match = PREFIX.fullmatch(text.strip())
    if not match:
        return None
    name, mention, body = match.groups()
    if mention and mention.casefold() != username.casefold():
        return None
    body = (body or "").strip()
    peer = None
    if private:
        target = TARGET.fullmatch(body)
        if not target:
            return None
        peer, body = int(target[1]), target[2].strip()
    elif body.startswith("#"):
        # A misplaced private command must not send to the current conversation.
        return None
    if not body or len(body) > 1600:
        return None
    return Command(name.casefold(), body, peer)
