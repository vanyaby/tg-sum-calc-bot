#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram-бот: «сумма ÷ курс».

Вызов:   @имя_бота 100+200 50
Ответ:   (6) (100,200) (50)
         ^^^^^^^^^^^^^^ первое значение (сумма/курс) копируется нажатием

Работает без сторонних библиотек: только стандартный Python (3.8+).
Запуск:  python bot.py          (нужен файл token.txt или переменная BOT_TOKEN)
Webhook: python bot.py --webhook   (для хостингов: слушает PORT, см. DEPLOY.md)
Проверка формата без Telegram:  python bot.py --demo
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from pathlib import Path

# ---------------------------------------------------------------------------
#  НАСТРОЙКИ — правятся без знания кода
# ---------------------------------------------------------------------------

BOT_TOKEN_ENV = "BOT_TOKEN"                           # имя переменной окружения с токеном
TOKEN_FILE = Path(__file__).with_name("token.txt")  # куда ещё можно положить токен
API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")

DECIMALS = 2          # сколько знаков после запятой в результате (5 -> 33.33333)
OUT_DECIMAL_SEP = "." # разделитель дробной части в ответе: "." или ","
TERMS_SEP = ","       # чем разделять слагаемые в скобках: "(100,200)"
TAP_TO_COPY = True    # обернуть результат в <code> — копируется тапом по тексту
COPY_BUTTON = True    # показывать кнопку «Скопировать» под ответом
POLL_TIMEOUT = 25     # секунд long polling (меньше — больше запросов к API)

# --- режим webhook (для хостингов вроде Render, где фоновый процесс не живёт) ---
WEBHOOK_PATH = os.environ.get("WEBHOOK_PATH", "/telegram").strip() or "/telegram"
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()  # секрет из setWebhook

MAX_TERMS = 100       # максимум слагаемых в одной сумме
MAX_QUERY = 400       # максимум символов в запросе

# ---------------------------------------------------------------------------

log = logging.getLogger("sum-bot")

NUMBER = r"(?:\d+(?:[.,]\d+)?|[.,]\d+)"
_NUMBER_RE = re.compile(rf"^{NUMBER}$")
_SUM_TOKEN_RE = re.compile(rf"^-?{NUMBER}(?:[+-]{NUMBER})+$")
_TERM_RE = re.compile(rf"[+-]?{NUMBER}")
# курс, за которым без пробела идут вычитания: «50», «50-359.0», «50-300+200-10,5»
_RATE_TOKEN_RE = re.compile(rf"^({NUMBER})((?:-{NUMBER}(?:\+{NUMBER})*)*)$")
_MINUS_ITEM_RE = re.compile(rf"-({NUMBER}(?:\+{NUMBER})*)")

# Обычный пробел между тысячами НЕ склеиваем: «500+500 50 300+300 20» — это две пары,
# и «50 300» здесь не пятьдесят тысяч. Неразрывный пробел (из копипаста) склеиваем.
THOUSANDS_HINT = "Тысячи пишите слитно, без пробела: 1000, а не 1 000."
_NBSP_GROUP_RE = re.compile(r"(?<=\d)[   ](?=\d{3}(?!\d))")
_MINUS_RE = re.compile(r"(?<=\d)\s*[-−–—]\s*(?=[.,]?\d)")
_EDGE_PUNCT_LEFT = "([«\"'"
_EDGE_PUNCT_RIGHT = ".,;:!?)]»\"'+-"  # «+» в конце — пользователь ещё набирает
_TAG_RE = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------------------
#  Ошибки и разбор запроса
# ---------------------------------------------------------------------------


class QueryError(Exception):
    """Запрос не удалось разобрать: текст исключения показывается пользователю."""


class TelegramError(Exception):
    """Telegram вернул ok: false."""

    def __init__(self, description: str, code: int | None = None, retry_after: int | None = None):
        super().__init__(description)
        self.description = description
        self.code = code
        self.retry_after = retry_after


@dataclasses.dataclass(frozen=True)
class Group:
    """
    Одна часть запроса: пара «сумма курс» (sign=+1), вычитаемые заявки
    «-заявки курс» (sign=-1) или вычитаемая сумма в USDT (usdt=True, rate=1).
    """

    terms: tuple[Decimal, ...]
    rate: Decimal
    sign: int = 1
    usdt: bool = False

    @property
    def value(self) -> Decimal:
        return self.sign * sum(self.terms, Decimal(0)) / self.rate


@dataclasses.dataclass(frozen=True)
class ParsedQuery:
    groups: tuple[Group, ...]

    @property
    def terms(self) -> tuple[Decimal, ...]:  # слагаемые первой пары
        return self.groups[0].terms

    @property
    def rate(self) -> Decimal:  # курс первой пары
        return self.groups[0].rate


@dataclasses.dataclass(frozen=True)
class Answer:
    text: str        # готовый HTML для sendMessage
    copy_text: str   # то, что попадёт в буфер обмена
    total: Decimal   # сумма первой пары
    rate: Decimal    # курс первой пары
    formula: str = ""  # «1000 ÷ 50 + 300 ÷ 30» — для подписи в инлайн-режиме


def _to_decimal(token: str) -> Decimal:
    """'100' -> Decimal('100'), '100,5' -> Decimal('100.5')."""
    try:
        return Decimal(token.replace(",", "."))
    except InvalidOperation as exc:  # pragma: no cover - защита от неверных данных
        raise QueryError(f"Не понял число «{token}».") from exc


def parse_query(raw: str) -> ParsedQuery:
    """
    Разбирает строку после упоминания бота.

    Правила: первое число-выражение — сумма слагаемых через «+»/«-»,
    следующее за ним число — курс. Дальше можно добавить ещё пары
    «сумма курс» — их результаты сложатся. Лишние слова вокруг игнорируются.

    Сразу за курсом (без пробела) «-X» вычитает из итога:
      «50-359.0», «50-359,25» — число с дробной частью: сумма в USDT, как есть;
      «50-300+200»            — заявки по тому же курсу (50);
      «50-300+200 40»         — заявки по своему курсу (40), если он идёт следом.
    """
    text = (raw or "").strip()
    if not text:
        raise QueryError("Пустой запрос.")
    if len(text) > MAX_QUERY:
        raise QueryError("Слишком длинный запрос.")

    # «100 + 200 50» -> «100+200 50», «300 − 100» -> «300-100»
    text = re.sub(r"\s*\+\s*", "+", text)
    text = _MINUS_RE.sub("-", text)
    text = _NBSP_GROUP_RE.sub("", text)  # «1 000» с неразрывным пробелом -> «1000»
    tokens = [t.lstrip(_EDGE_PUNCT_LEFT).rstrip(_EDGE_PUNCT_RIGHT) for t in text.split()]

    def is_numeric(token: str) -> bool:
        return bool(_SUM_TOKEN_RE.match(token) or _NUMBER_RE.match(token))

    def next_numeric(start: int) -> int | None:
        return next((i for i in range(start, len(tokens)) if is_numeric(tokens[i])), None)

    # пары идут строго по очереди: сумма, курс, сумма, курс…
    index = next_numeric(0)
    if index is None:
        raise QueryError("Не нашёл чисел.")

    groups: list[Group] = []
    term_count = 0

    def take_terms(expr: str) -> tuple[Decimal, ...]:
        nonlocal term_count
        parts = _TERM_RE.findall(expr)
        term_count += len(parts)
        if term_count > MAX_TERMS:
            raise QueryError(f"Слишком много слагаемых (максимум {MAX_TERMS}).")
        return tuple(_to_decimal(p) for p in parts)

    def read_rate(token: str) -> tuple[Decimal, list[str]]:
        """«50-300+200-359.0» -> (50, ["300+200", "359.0"])."""
        match = _RATE_TOKEN_RE.match(token)
        # «1 000+200 50» -> сумма «1», а «курс» «000+200»: это тысячи через пробел
        if not match or re.match(r"^0\d{2}(?!\d)", token):
            raise QueryError(THOUSANDS_HINT)
        rate = _to_decimal(match.group(1))
        if rate <= 0:
            raise QueryError("Курс должен быть больше нуля.")
        return rate, _MINUS_ITEM_RE.findall(match.group(2))

    while index is not None:
        terms = take_terms(tokens[index])

        rate_index = next_numeric(index + 1)
        if rate_index is None:
            if not groups:
                raise QueryError("Не указан курс.")
            raise QueryError(f"Не указан курс для {tokens[index]}.")
        rate, minus_items = read_rate(tokens[rate_index])
        groups.append(Group(terms=terms, rate=rate))

        # вычитания после курса; последние заявки могут взять свой курс из следующего числа
        last = rate_index
        while minus_items:
            pending: tuple[Decimal, ...] | None = None
            for i, item in enumerate(minus_items):
                item_terms = take_terms(item)
                if len(item_terms) == 1 and re.search(r"[.,]", item):
                    groups.append(Group(terms=item_terms, rate=Decimal(1), sign=-1, usdt=True))
                elif i == len(minus_items) - 1:
                    pending = item_terms
                else:
                    groups.append(Group(terms=item_terms, rate=rate, sign=-1))
            minus_items = []
            if pending is None:
                break
            nxt = last + 1
            if nxt < len(tokens) and _RATE_TOKEN_RE.match(tokens[nxt]):
                rate, minus_items = read_rate(tokens[nxt])  # свой курс для этих заявок
                last = nxt
            groups.append(Group(terms=pending, rate=rate, sign=-1))

        # следующая пара начинается сразу за курсом; слова между ними — конец запроса
        nxt = last + 1
        index = nxt if nxt < len(tokens) and is_numeric(tokens[nxt]) else None
    return ParsedQuery(groups=tuple(groups))


# ---------------------------------------------------------------------------
#  Подсчёт и оформление
# ---------------------------------------------------------------------------


def format_number(value: Decimal) -> str:
    """6.00 -> '6', 100.50 -> '100.5', без лишних нулей в конце."""
    with localcontext() as ctx:
        ctx.prec = 80
        text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", OUT_DECIMAL_SEP)


def _usdt_text(value: Decimal) -> str:
    """359 -> '359.0': дробная часть показывает, что это USDT."""
    text = format_number(value)
    return text if OUT_DECIMAL_SEP in text else f"{text}{OUT_DECIMAL_SEP}0"


def _group_text(g: Group) -> str:
    """Скобки одной части ответа: «(500,500) (50)», «(-300,200) (40)», «(-359.0)»."""
    if g.usdt:
        return f"(-{_usdt_text(g.terms[0])})"
    terms = TERMS_SEP.join(format_number(t) for t in g.terms)
    sign = "-" if g.sign < 0 else ""
    return f"({sign}{terms}) ({format_number(g.rate)})"


def make_answer(query: ParsedQuery) -> Answer:
    if any(g.rate <= 0 for g in query.groups):
        raise QueryError("Курс должен быть больше нуля.")

    with localcontext() as ctx:
        ctx.prec = 50
        # складываем точные значения и округляем только итог
        exact = sum((g.value for g in query.groups), Decimal(0))
        try:
            result = exact.quantize(Decimal(1).scaleb(-DECIMALS), rounding=ROUND_HALF_UP)
            if result == 0 and exact != 0:
                # 0.000001 не превращаем в 0: оставляем 2 значащие цифры
                step = Decimal(1).scaleb(exact.adjusted() - 1)
                result = exact.quantize(step, rounding=ROUND_HALF_UP)
        except InvalidOperation:  # слишком большое число для округления
            result = exact

    result_text = format_number(result)
    head = f"<code>{result_text}</code>" if TAP_TO_COPY else result_text
    text = " ".join([f"({head})"] + [_group_text(g) for g in query.groups])

    formula = ""
    for g in query.groups:
        amount = format_number(sum(g.terms, Decimal(0)))
        part = amount if g.usdt else f"{amount} ÷ {format_number(g.rate)}"
        formula = part if not formula else f"{formula} {'−' if g.sign < 0 else '+'} {part}"

    return Answer(
        text=text,
        copy_text=result_text,
        total=sum(query.terms, Decimal(0)),
        rate=query.rate,
        formula=formula,
    )


# ---------------------------------------------------------------------------
#  Telegram Bot API (stdlib)
# ---------------------------------------------------------------------------


class TelegramAPI:
    def __init__(self, token: str, base: str | None = None):
        self.base = (base or API_BASE).rstrip("/")
        self.url = f"{self.base}/bot{token}"

    def call(self, method: str, params: dict | None = None, http_timeout: float = 30):
        body = json.dumps(params or {}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url}/{method}",
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        try:
            with urllib.request.urlopen(request, timeout=http_timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TelegramError(f"Некорректный ответ Telegram: {raw[:200]!r}") from exc

        if not payload.get("ok"):
            details = payload.get("parameters") or {}
            raise TelegramError(
                payload.get("description") or "Telegram вернул ошибку",
                payload.get("error_code"),
                details.get("retry_after"),
            )
        return payload.get("result")

    def get_updates(self, offset: int, timeout: int) -> list[dict]:
        try:
            return self.call(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": timeout,
                    "allowed_updates": ["message", "inline_query"],
                },
                http_timeout=timeout + 20,
            ) or []
        except TelegramError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            return []  # связь пропала — просто пробуем снова


# ---------------------------------------------------------------------------
#  Логика ответов
# ---------------------------------------------------------------------------


def help_text(username: str) -> str:
    return (
        "Считаю <b>сумма ÷ курс</b>.\n\n"
        f"<b>Как:</b> <code>@{username} 100+200 50</code>\n"
        "<b>Ответ:</b> (6) (100,200) (50)\n\n"
        "• слагаемые — через <b>+</b> или <b>-</b>: <code>100+200-50</code>,\n"
        "• тысячи — слитно: <code>1000</code>, не <code>1 000</code>,\n"
        "• несколько пар «сумма курс» складываются: <code>500+500 50 300 30</code> → 30,\n"
        "• вычесть — минус сразу после курса:\n"
        "   <code>50-359.0</code> или <code>50-359,25</code> — сумму в USDT (с точкой/запятой),\n"
        "   <code>50-300+200</code> — заявки по тому же курсу,\n"
        "   <code>50-300+200 40</code> — заявки по курсу 40,\n"
        "• курс — одно число через пробел после суммы,\n"
        "• в личке можно без @,\n"
        f"• в любом чате наберите <code>@{username}</code> в строке ввода — "
        "и выберите ответ."
    )


def error_text(message: str, username: str) -> str:
    return f"⚠️ {message}\nПример: <code>@{username} 100+200 50</code>"


def _mention_re(username: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w@])@" + re.escape(username) + r"\b", re.IGNORECASE)


def _copy_keyboard(copy_text: str) -> dict:
    return {
        "inline_keyboard": [
            [{"text": f"📋 Скопировать {copy_text}", "copy_text": {"text": copy_text}}]
        ]
    }


def _send_message(api: TelegramAPI, params: dict):
    """
    Отправляет сообщение, постепенно убирая поля, которые не понял сервер
    (старые версии Bot API, запрет copy_text в чате и т.п.).
    """
    candidates = [dict(params)]
    drop_sets = (
        ("reply_markup",),
        ("reply_markup", "reply_parameters"),
        ("reply_markup", "reply_parameters", "message_thread_id"),
        ("reply_markup", "reply_parameters", "message_thread_id", "parse_mode"),
    )
    for keys in drop_sets:
        candidates.append({k: v for k, v in params.items() if k not in keys})

    last_error: TelegramError | None = None
    for candidate in candidates:
        if not candidate.get("text"):
            continue
        try:
            return api.call("sendMessage", candidate)
        except TelegramError as exc:
            last_error = exc
            if exc.code != 400:
                raise
    if last_error:
        raise last_error
    return None


def send_text(api: TelegramAPI, message: dict, text: str, copy_text: str | None = None):
    chat = message.get("chat") or {}
    params: dict = {
        "chat_id": chat.get("id"),
        "text": text,
        "parse_mode": "HTML",
    }
    if message.get("message_thread_id"):
        params["message_thread_id"] = message["message_thread_id"]
    if chat.get("type") in ("group", "supergroup"):
        params["reply_parameters"] = {
            "message_id": message.get("message_id"),
            "allow_sending_without_reply": True,
        }
    if copy_text and COPY_BUTTON:
        params["reply_markup"] = _copy_keyboard(copy_text)
    return _send_message(api, params)


def _is_command(text: str, command: str) -> bool:
    if not text.startswith("/"):
        return False
    head = text.split(maxsplit=1)[0]
    return head.split("@")[0].lower() == f"/{command}"


def handle_message(api: TelegramAPI, username: str, message: dict) -> bool:
    """Возвращает True, если сообщение было нашим запросом/командой."""
    sender = message.get("from") or {}
    if sender.get("is_bot"):
        return False

    text = message.get("text") or message.get("caption") or ""
    if not text.strip():
        return False

    chat_type = (message.get("chat") or {}).get("type")
    mention_re = _mention_re(username)
    mentioned = bool(mention_re.search(text))

    if _is_command(text, "start") or _is_command(text, "help"):
        if chat_type == "private" or mentioned:
            send_text(api, message, help_text(username))
            return True
        return False

    replied_author = ((message.get("reply_to_message") or {}).get("from") or {}).get("username") or ""
    reply_to_bot = replied_author.lower() == username.lower()

    if mentioned:
        query = mention_re.sub(" ", text).strip()
    elif chat_type == "private":
        query = text.strip()
    elif reply_to_bot:
        # ответ на сообщение бота — считаем запросом без @
        query = text.strip()
    else:
        return False

    if not query:
        send_text(api, message, help_text(username))
        return True

    try:
        answer = make_answer(parse_query(query))
    except QueryError as exc:
        # на «@бот привет» в общем чате не ругаемся — отвечаем, только если похоже на запрос
        if any(ch.isdigit() for ch in query):
            send_text(api, message, error_text(str(exc), username))
        return True

    log.info(
        "chat=%s from=%s %s -> %s",
        message.get("chat", {}).get("id"),
        sender.get("id"),
        query.replace("\n", " ")[:80],
        answer.copy_text,
    )
    send_text(api, message, answer.text, copy_text=answer.copy_text)
    return True


INLINE_EXAMPLE = "500+500 50"


def _inline_hint(query_id: str, problem: str = "") -> dict:
    """Карточка-подсказка для инлайн-режима: видна сразу после ввода @бота."""
    example = make_answer(parse_query(INLINE_EXAMPLE))
    example_plain = _TAG_RE.sub("", example.text)
    if problem:
        title = f"⚠️ {problem}"
        description = f"Пишите: заявка+заявка курс\nПример: {INLINE_EXAMPLE} → {example_plain}"
    else:
        title = "Пишите: заявка+заявка (пробел) курс"
        description = (
            f"Пример: {INLINE_EXAMPLE} → {example_plain}\n"
            "Ещё пара через пробел: 500+500 50 300 30 — сложится"
        )
    return {
        "type": "article",
        "id": f"hint-{query_id}"[:64],
        "title": title,
        "description": description,
        "input_message_content": {
            "message_text": (
                "Считаю <b>сумма ÷ курс</b>.\n"
                f"Пример: <code>{INLINE_EXAMPLE}</code> → {example_plain}"
            ),
            "parse_mode": "HTML",
        },
    }


def handle_inline_query(api: TelegramAPI, username: str, inline_query: dict) -> bool:
    query = (inline_query.get("query") or "").strip()
    results: list[dict] = []
    log.info(
        "inline from=%s q=%r",
        (inline_query.get("from") or {}).get("id"),
        query[:80],
    )

    answer = None
    problem = ""
    if query:
        try:
            answer = make_answer(parse_query(query))
        except QueryError as exc:
            log.info("inline: запрос не разобран: %s", exc)
            problem = str(exc)
        except Exception:
            log.exception("inline: сбой при подсчёте")
            problem = "Не получилось посчитать."
        if answer is not None:
            result = {
                "type": "article",
                "id": inline_query.get("id", "1"),
                "title": _TAG_RE.sub("", answer.text),
                "description": answer.formula,
                "input_message_content": {
                    "message_text": answer.text,
                    "parse_mode": "HTML",
                },
            }
            if COPY_BUTTON:
                result["reply_markup"] = _copy_keyboard(answer.copy_text)
            results.append(result)

    if answer is None:
        # пустой или неполный запрос — показываем над клавиатурой, как писать
        results.append(_inline_hint(inline_query.get("id", "1"), problem))

    params = {
        "inline_query_id": inline_query.get("id"),
        "results": json.dumps(results, ensure_ascii=False),
        "cache_time": 0,
        "is_personal": True,
        # кнопка «Инструкция» над результатами — открывает личку с ботом (/start help)
        "button": {"text": "📖 Инструкция", "start_parameter": "help"},
    }
    try:
        api.call("answerInlineQuery", params)
        log.info("inline ok: results=%d", len(results))
    except TelegramError as exc:
        if exc.code != 400:
            log.error("inline: Telegram отказал: %s", exc)
            raise
        log.warning("inline: 400 при ответе (%s), пробую без кнопок", exc)
        # кнопки не понравились серверу — повторяем без них
        params.pop("button", None)
        fallback = [
            {key: value for key, value in item.items() if key != "reply_markup"}
            for item in results
        ]
        params["results"] = json.dumps(fallback, ensure_ascii=False)
        try:
            api.call("answerInlineQuery", params)
            log.info("inline ok (без кнопки): results=%d", len(fallback))
        except TelegramError:
            log.exception("inline: не удалось ответить даже без кнопки")
            # пустой ответ, чтобы клиент не висел на загрузке
            params["results"] = "[]"
            try:
                api.call("answerInlineQuery", params)
            except TelegramError:
                log.exception("inline: пустой ответ тоже отклонён")
    return True


def process_update(api: TelegramAPI, username: str, update: dict) -> bool:
    if "message" in update:
        return handle_message(api, username, update["message"])
    if "inline_query" in update:
        return handle_inline_query(api, username, update["inline_query"])
    return False


# ---------------------------------------------------------------------------
#  Запуск
# ---------------------------------------------------------------------------


def load_token() -> str:
    # хостинги называют переменную по-разному: BOT_TOKEN, TOKEN, TELEGRAM_BOT_TOKEN…
    for name in (BOT_TOKEN_ENV, "TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "API_TOKEN"):
        token = os.environ.get(name, "").strip()
        if token:
            return token
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    return ""


def run_polling(api: TelegramAPI, username: str) -> int:
    log.info("Бот @%s запущен. Остановить: Ctrl+C", username)
    offset = 0
    while True:
        try:
            updates = api.get_updates(offset, POLL_TIMEOUT)
        except TelegramError as exc:
            if exc.code in (401, 404):
                log.error("Токен не подошёл: %s", exc)
                return 1
            if exc.code == 409:
                log.error("Конфликт getUpdates: у бота включён вебхук или он запущен дважды.")
                time.sleep(5)
                continue
            if exc.code == 429:
                log.warning("Слишком много запросов, жду %s с.", exc.retry_after or 3)
                time.sleep(exc.retry_after or 3)
                continue
            log.error("Ошибка Telegram: %s", exc)
            time.sleep(3)
            continue
        except KeyboardInterrupt:
            raise

        for update in updates:
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            try:
                process_update(api, username, update)
            except TelegramError as exc:
                log.error("Не удалось ответить: %s", exc)
            except Exception:  # noqa: BLE001 - бот не должен падать из-за одного апдейта
                log.exception("Неожиданная ошибка при обработке апдейта")


def _public_base_url() -> str:
    """Базовый HTTPS-адрес сервиса: WEBHOOK_URL, PUBLIC_URL или RENDER_EXTERNAL_URL."""
    for name in ("WEBHOOK_URL", "PUBLIC_URL", "RENDER_EXTERNAL_URL"):
        value = os.environ.get(name, "").strip().rstrip("/")
        if value:
            return value
    return ""


def run_webhook(api: TelegramAPI, username: str, base_url: str = "", port: int = 0) -> int:
    """
    Приём апдейтов по HTTPS вместо long polling.

    Telegram сам стучится на WEBHOOK_PATH, поэтому процессу не нужно держать
    исходящее соединение — режим переживает «сон» бесплатных хостингов:
    очередной апдейт будит сервис, а Telegram повторяет доставку, пока не получит 200.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    base = (base_url or _public_base_url()).rstrip("/")
    if not base:
        log.error("Не задан адрес сервиса: нужен WEBHOOK_URL (на Render — RENDER_EXTERNAL_URL).")
        return 1
    port = port or int(os.environ.get("PORT", "8080"))
    webhook_url = base + WEBHOOK_PATH

    set_params: dict = {
        "url": webhook_url,
        "allowed_updates": ["message", "inline_query"],
        "drop_pending_updates": True,
        "max_connections": 40,
    }
    if WEBHOOK_SECRET:
        set_params["secret_token"] = WEBHOOK_SECRET
    api.call("setWebhook", set_params)
    log.info("Webhook установлен: %s (порт %s)", webhook_url, port)

    class Handler(BaseHTTPRequestHandler):
        server_version = "sum-bot/1.0"

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - API базового класса
            log.debug("http %s - %s", self.address_string(), fmt % args)

        def _reply(self, code: int, body: bytes = b"ok") -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:  # health-check хостинга и пинг «не спать»
            self._reply(200, b"ok")

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0] != WEBHOOK_PATH:
                self._reply(404, b"not found")
                return
            if WEBHOOK_SECRET:
                got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                if got != WEBHOOK_SECRET:
                    log.warning("Отклонён POST с неверным секретом")
                    self._reply(403, b"forbidden")
                    return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            self._reply(200)  # ответ Telegram сразу, обработка — в отдельном потоке
            try:
                update = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                log.warning("Некорректный JSON в апдейте: %r", raw[:200])
                return
            threading.Thread(target=self._handle, args=(update,), daemon=True).start()

        @staticmethod
        def _handle(update: dict) -> None:
            try:
                process_update(api, username, update)
            except TelegramError as exc:
                log.error("Не удалось ответить: %s", exc)
            except Exception:  # noqa: BLE001 - один апдейт не должен ронять сервис
                log.exception("Ошибка в webhook-апдейте")

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    log.info("Бот @%s слушает 0.0.0.0:%s%s", username, port, WEBHOOK_PATH)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.")
    finally:
        server.server_close()
    return 0


def demo() -> None:
    samples = [
        "100+200 50",
        "100 + 200 50",
        "100,5+200 50",
        "500+250 1,2",
        "100 3",
        "10+20+30 7",
        "300 0",
        "100",
        "привет",
    ]
    for sample in samples:
        try:
            answer = make_answer(parse_query(sample))
            plain = _TAG_RE.sub("", answer.text)
            print(f"{sample:20} -> {plain:26} (в буфер: {answer.copy_text})")
        except QueryError as exc:
            print(f"{sample:20} -> ошибка: {exc}")


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:  # pragma: no cover
            pass


def main(argv: list[str]) -> int:
    _setup_console()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    if "--demo" in argv:
        demo()
        return 0

    webhook_mode = "--webhook" in argv

    token = load_token()
    if not token:
        print(
            "Не задан токен.\n"
            "1) Создайте бота у @BotFather и скопируйте токен.\n"
            "2) Положите его в файл token.txt рядом с bot.py\n"
            "   или задайте переменную окружения BOT_TOKEN.\n"
        )
        return 1

    api = TelegramAPI(token)
    try:
        me = api.call("getMe")
    except TelegramError as exc:
        print(f"Telegram отклонил токен: {exc}")
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"Нет связи с Telegram: {exc}")
        return 1

    username = (me or {}).get("username") or ""
    if not username:
        print("Не удалось получить имя бота (getMe).")
        return 1
    print(f"Подключено: @{username}")

    if "--check" in argv:
        print("Токен рабочий.")
        return 0

    try:
        api.call(
            "setMyCommands",
            {
                "commands": [
                    {"command": "start", "description": "Как пользоваться"},
                    {"command": "help", "description": "Помощь"},
                ]
            },
        )
    except TelegramError as exc:
        log.warning("Не удалось обновить меню команд: %s", exc)

    try:
        return run_webhook(api, username) if webhook_mode else run_polling(api, username)
    except KeyboardInterrupt:
        print("\nОстановлено.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
