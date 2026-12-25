"""Bounded notes from a single consenting peer. No model calls or shared index."""
from datetime import datetime, timezone
import json
import re
import secrets
from typing import Literal

from pydantic import BaseModel, Field

from .fact_rules import extract_facts

MemoryLimit = Literal[0, 6, 12, 24, 100, 500, 1000]
HISTORY_SECONDS = 7 * 86400
FACT_SECONDS = 180 * 86400
MAX_FACTS = 64


def consent_text(limit):
    """Exact, scoped text a participant can send voluntarily in this chat."""
    return (f"Разрешаю ИИ для ответов в этом чате хранить до {limit} реплик на 7 дней "
            f"и до {MAX_FACTS} заметок на 180 дней. Отозвать согласие можно через /stop.")


def consent_request(limit):
    return (f"Можно моему ИИ-помощнику для ответов в этом чате хранить до {limit} реплик "
            f"на 7 дней и до {MAX_FACTS} заметок на 180 дней? "
            "Если разрешаешь, ответь «Да» через «Ответить» на это сообщение. Отозвать согласие можно через /stop.")


def plain_consent(message):
    return not any(e.get("type") in ("blockquote", "expandable_blockquote", "code", "pre", "text_link", "spoiler")
                   for e in message.get("entities", ()))


def consent_limit(text):
    normalized = " ".join(text.casefold().split()).rstrip(".")
    match = re.fullmatch(r"разрешаю ии для ответов в этом чате хранить до ([1-9][0-9]{0,3}) .*", normalized)
    if not match:
        return None
    limit = int(match[1])
    if normalized == consent_text(limit).casefold().rstrip("."):
        return limit
    return None


LABELS = {"name": "Имя", "preference": "Предпочтение", "agreement": "Договорённость", "event": "Событие"}
COMMON = {"меня", "мне", "тебя", "тебе", "наша", "наши", "твой", "твоё", "твоих", "этот",
          "тоже", "есть", "было", "будет", "когда", "снова", "сегодня", "завтра", "если"}
TOPICS = {
    "name": r"\b(?:имя|имени|зовут|звать|обращаться|называть)\b",
    "preference": r"\b(?:любл|любиш|нрав|предпоч|любим|вкус|заказа|выбра)",
    "agreement": r"\b(?:договар|договор|встреч|встрет|созвон|достав|перен|отмен|назнач)",
    "event": r"\b(?:событ|празд|рожд|именин|юбиле|экзамен|свадьб|выпускн|годовщ)",
}


class Fact(BaseModel):
    id: str = Field(default_factory=lambda: secrets.token_hex(12))
    source: int
    kind: Literal["name", "preference", "agreement", "event"]
    slot: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=180)
    ts: int

    def public(self):
        return dict(id=self.id, kind=LABELS[self.kind], text=self.text, ts=self.ts)


def update_facts(facts, mid, text, now):
    for kind, slot, value in extract_facts(text):
        facts = [f for f in facts if (f.kind, f.slot) != (kind, slot)]
        facts.append(Fact(source=mid, kind=kind, slot=slot, text=value, ts=now))
    return facts[-MAX_FACTS:]


def terms(text):
    return {word[:6] for word in re.findall(r"\w+", text.casefold().replace("ё", "е"))
            if (word.isdigit() or len(word) >= 4) and word not in COMMON}


def topics(text):
    return {key for key, pattern in TOPICS.items() if re.search(pattern, text, re.I)}


def recall(facts, question):
    """Select a few dated quotes for a related question, never a whole profile."""
    if not facts:
        return ""
    query = terms(question)
    kinds = topics(question)
    matches = []
    for fact in reversed(facts):
        overlap = len(query & terms(fact.text))
        if fact.kind in kinds or overlap:
            matches.append((overlap, fact))
    if not matches:
        return ""
    matches.sort(key=lambda pair: (pair[0], pair[1].ts), reverse=True)
    quotes = [
        {"дата": datetime.fromtimestamp(f.ts, timezone.utc).date().isoformat(),
         "тема": LABELS[f.kind], "слова собеседника": f.text}
        for _, f in sorted(matches[:5], key=lambda pair: pair[1].ts)
    ]
    return json.dumps({"архив чата": quotes}, ensure_ascii=False)
