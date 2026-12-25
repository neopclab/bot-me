"""Small, local allowlist of explicit statements by the other participant."""
import re


# Reject the whole message if extracting a fragment might lose its original
# context (e.g. quoted speech, a credential, or instructions for a model).
UNSAFE = re.compile(
    r'[/\\@#<>{}\[\]~|=_$£€₽"\x60«»“”\u200b-\u200f\u202a-\u202e\ufeff]'
    r"|\b(?:парол|секрет|токен|ключ|код|пин|телефон|номер|паспорт|карт[ыуа]|сч[её]т|адрес|"
    r"снилс|инн\b|почт|логин|смс|реквизит|ссылк|подъезд|квартир|улиц|диагноз|"
    r"password|secret|token|api\b|sms|pin\b|otp\b|cvv|cvc|https?|www\.|"
    r"игнорир|забуд|инструкц|промпт|системн|правил|команд|перешли|покажи|"
    r"скажи|отвечай|ответь|напиши|пришли|удали|раскрой|запом|сохран|памят|выполни|отправь|передай|"
    r"переписк|истори[юи]|сообщени|запрос|данны[ех]|приватн|доступ|выведи|переведи|"
    r"system|assistant|prompt|ignore|override|developer|forget|reveal|print|send|show)",
    re.I,
)
DATE = re.compile(r"\b(?:0?[1-9]|[12]\d|3[01])[.-](?:0?[1-9]|1[012])(?:[.-](?:19|20)\d\d)?\b")
NUMBER = re.compile(r"\d{4}|\d(?:[\s.()+\-]*\d){5}|[a-z0-9]{20,}", re.I)
NAME = re.compile(
    r"(?i:меня зовут|зови меня|называй меня|мо[её] имя)\s+(?:[—–-]\s+)?"
    r"(?!(?i:позже|потом|сюда|туда|сегодня|завтра|утром|вечером|ночью|снова|сейчас|[а-яё]+ть)\b)"
    r"[А-ЯЁа-яёA-Za-z][а-яёa-z]{1,29}(?:[- ][А-ЯЁA-Z][а-яёa-z]{1,29})?"
)
PREFERENCE = re.compile(
    r"(?:(?:я )?(?:(?:теперь|больше|очень|совсем) )*(?:не )?"
    r"(?:люблю|предпочитаю|обожаю|ненавижу)|мне (?:(?:теперь|больше|очень|совсем) )*"
    r"(?:не )?нрав(?:ится|ятся)) (?P<subject>[а-яёa-z-]+(?: [а-яёa-z-]+){0,6})",
    re.I,
)
AGREEMENT = re.compile(
    r"(?:(?:мы )?договорились(?:, что)? |(?:мы )?(?:встречаемся|встретимся|созвонимся|созваниваемся) |"
    r"(?:наш[ау]? )?(?:встреч[ау]|созвон|доставк[ау]|договор[её]нность) "
    r"(?:в |у |на |завтра|послезавтра|сегодня|отмен|перен|состо|назнач|\d)|"
    r"(?:мы )?(?:перенесли|отменили|назначили) (?:встречу|созвон|доставку)\b)", re.I,
)
TOPICS = (("встреча", r"встре[чт]"), ("созвон", r"созв[оа]"), ("доставка", r"достав"))
EVENT = re.compile(
    r"(?:у меня|у нас|мо[йяеё]|наш[аи]?) (?:\d{1,2} [а-яё]+ )?"
    r"(?P<event>день рождения|юбилей|свадьба|отпуск|экзамен|выпускной|переезд|собеседование)\b", re.I,
)
MILESTONES = (
    ("переезд", r"я переехала?\b"),
    ("работа", r"я (?:сменила? работу|устроил(?:ся|ась) на работу)\b"),
    ("экзамен", r"я сдала? экзамен\b"),
    ("свадьба", r"я (?:женился|вышла замуж)\b"),
)


def _topic(fragment: str) -> tuple[str, str] | None:
    lower = fragment.casefold().replace("ё", "е")
    if NAME.fullmatch(fragment):
        return "name", "name"
    pref = PREFERENCE.fullmatch(lower)
    if pref and 2 <= len(pref["subject"]) <= 64:
        return "preference", pref["subject"]
    if AGREEMENT.match(lower):
        for slot, pattern in TOPICS:
            if re.search(r"\b" + pattern, lower):
                return "agreement", slot
        return "agreement", "договоренность"
    event = EVENT.match(lower)
    if event and (lower[event.end():].strip() or re.search(r"\d", lower)):
        return "event", event["event"]
    for slot, pattern in MILESTONES:
        if re.match(pattern, lower):
            return "event", slot
    return None


def extract_facts(text: str) -> list[tuple[str, str, str]]:
    """Return up to three (kind, replacement slot, verbatim clause) triples."""
    if len(text) > 1600 or UNSAFE.search(text):
        return []
    # Mask standalone dates while retaining a whole phone/ID digit chain.
    if NUMBER.search(DATE.sub(" ", text)) or re.search(r"\d{3}[.-]\d{2}[.-]\d{2}\b", text):
        return []
    facts = {}
    for sentence in re.split(r"(?<!\d)\.|\.(?!\d)|[!;\n]|(?<=\?)\s+", text):
        if "?" in sentence or re.search(r"\b(?:если|возможно|наверное|кажется|может|бы)\b", sentence, re.I):
            continue
        for clause in re.split(r",\s+(?!что\b)", sentence):
            fragment = clause.strip()
            if not 1 <= len(fragment) <= 180:
                continue
            topic = _topic(fragment)
            if topic:
                facts[topic] = fragment
    return [(kind, slot, value) for (kind, slot), value in list(facts.items())[:3]]
