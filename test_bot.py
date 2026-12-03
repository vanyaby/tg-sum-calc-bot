#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тесты логики бота: python -m unittest -v"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot  # noqa: E402


class FakeAPI:
    """Запоминает вызовы вместо обращения к Telegram."""

    def __init__(self, fail_markup: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.fail_markup = fail_markup

    def call(self, method, params=None, http_timeout=30):
        params = dict(params or {})
        self.calls.append((method, params))
        if self.fail_markup and params.get("reply_markup"):
            raise bot.TelegramError("Bad Request: BUTTON_COPY_TEXT_INVALID", 400)
        return {"message_id": 1}

    def methods(self):
        return [m for m, _ in self.calls]

    def last(self, method):
        for name, params in reversed(self.calls):
            if name == method:
                return params
        raise AssertionError(f"{method} не вызывался, были: {self.methods()}")


USERNAME = "calc_bot"


def group_message(text: str, from_bot: bool = False, thread_id: int | None = None) -> dict:
    message = {
        "message_id": 42,
        "date": 0,
        "chat": {"id": -1001234567890, "type": "supergroup", "title": "Тест"},
        "from": {"id": 777, "is_bot": from_bot, "first_name": "Иван"},
        "text": text,
        "entities": [],
    }
    pos = text.lower().find("@" + USERNAME)
    if pos >= 0:
        message["entities"].append(
            {"type": "mention", "offset": pos, "length": len(USERNAME) + 1}
        )
    if thread_id is not None:
        message["message_thread_id"] = thread_id
    return message


def private_message(text: str) -> dict:
    return {
        "message_id": 5,
        "date": 0,
        "chat": {"id": 777, "type": "private", "first_name": "Иван"},
        "from": {"id": 777, "is_bot": False, "first_name": "Иван"},
        "text": text,
    }


class ParseTests(unittest.TestCase):
    def test_basic(self):
        parsed = bot.parse_query("100+200 50")
        self.assertEqual(parsed.terms, (bot.Decimal(100), bot.Decimal(200)))
        self.assertEqual(parsed.rate, bot.Decimal(50))

    def test_spaces_around_plus(self):
        parsed = bot.parse_query("100 + 200 50")
        self.assertEqual(parsed.terms, (bot.Decimal(100), bot.Decimal(200)))
        self.assertEqual(parsed.rate, bot.Decimal(50))

    def test_decimal_comma(self):
        parsed = bot.parse_query("100,5+200 50")
        self.assertEqual(parsed.terms[0], bot.Decimal("100.5"))
        self.assertEqual(parsed.rate, bot.Decimal(50))

    def test_decimal_dot(self):
        parsed = bot.parse_query("10.5+20 1.5")
        self.assertEqual(parsed.terms[0], bot.Decimal("10.5"))
        self.assertEqual(parsed.rate, bot.Decimal("1.5"))

    def test_words_around(self):
        parsed = bot.parse_query("посчитай 100+200 курс 50 спасибо")
        self.assertEqual(parsed.rate, bot.Decimal(50))
        self.assertEqual(len(parsed.terms), 2)

    def test_single_number(self):
        parsed = bot.parse_query("100 3")
        self.assertEqual(parsed.terms, (bot.Decimal(100),))

    def test_missing_rate(self):
        with self.assertRaises(bot.QueryError):
            bot.parse_query("100+200")

    def test_no_numbers(self):
        with self.assertRaises(bot.QueryError):
            bot.parse_query("привет")

    def test_zero_rate(self):
        with self.assertRaises(bot.QueryError) as ctx:
            bot.parse_query("100+200 0")
        self.assertIn("больше нуля", str(ctx.exception))

    def test_empty(self):
        with self.assertRaises(bot.QueryError):
            bot.parse_query("   ")

    def test_too_many_terms(self):
        with self.assertRaises(bot.QueryError):
            bot.parse_query("+".join(["1"] * (bot.MAX_TERMS + 1)) + " 2")


class ParseExtrasTests(unittest.TestCase):
    """Разделители тысяч, пунктуация, вычитание, числа вида .5."""

    def rate_and_total(self, query):
        parsed = bot.parse_query(query)
        return sum(parsed.terms, bot.Decimal(0)), parsed.rate

    def test_thousands_space_gives_hint(self):
        # пробел между тысячами неотличим от пробела между парами — просим писать слитно
        for query in ("1 000+200 50", "1 000 000+5 50"):
            with self.assertRaises(bot.QueryError) as ctx:
                bot.parse_query(query)
            self.assertIn("слитно", str(ctx.exception))

    def test_thousands_nbsp(self):
        self.assertEqual(self.rate_and_total("1 000+200 50"), (1200, 50))
        self.assertEqual(self.rate_and_total("1 000 50"), (1000, 50))

    def test_two_numbers_not_merged(self):
        # «сумма курс» без операции — не склеиваем
        self.assertEqual(self.rate_and_total("100 200"), (100, 200))
        self.assertEqual(self.rate_and_total("200+1 500"), (201, 500))

    def test_trailing_punctuation(self):
        self.assertEqual(self.rate_and_total("100+200, 50"), (300, 50))
        self.assertEqual(self.rate_and_total("100+200 50."), (300, 50))
        self.assertEqual(self.rate_and_total("(100+200) 50!"), (300, 50))

    def test_minus(self):
        parsed = bot.parse_query("100+200-50 5")
        self.assertEqual(parsed.terms, (bot.Decimal(100), bot.Decimal(200), bot.Decimal(-50)))
        self.assertEqual(parsed.rate, 5)

    def test_minus_with_spaces_and_unicode(self):
        self.assertEqual(self.rate_and_total("300 - 100 2"), (200, 2))
        self.assertEqual(self.rate_and_total("300−100 2"), (200, 2))
        self.assertEqual(self.rate_and_total("300 – 100 2"), (200, 2))

    def test_leading_minus(self):
        self.assertEqual(self.rate_and_total("-100+50 2"), (-50, 2))

    def test_leading_dot(self):
        self.assertEqual(self.rate_and_total(".5+1,5 ,5"), (2, bot.Decimal("0.5")))

    def test_minus_rendered(self):
        answer = bot.make_answer(bot.parse_query("100-40 3"))
        self.assertEqual(answer.text, "(<code>20</code>) (100,-40) (3)")


class PairsTests(unittest.TestCase):
    """Несколько пар «сумма курс» подряд — результаты складываются."""

    def test_two_pairs_parsed(self):
        parsed = bot.parse_query("500+500 50 300 30")
        self.assertEqual(len(parsed.groups), 2)
        self.assertEqual(parsed.groups[1].terms, (bot.Decimal(300),))
        self.assertEqual(parsed.groups[1].rate, 30)

    def test_two_pairs_answer(self):
        answer = bot.make_answer(bot.parse_query("500+500 50 300 30"))
        self.assertEqual(answer.text, "(<code>30</code>) (500,500) (50) (300) (30)")
        self.assertEqual(answer.copy_text, "30")

    def test_three_pairs_with_sums(self):
        answer = bot.make_answer(bot.parse_query("100+200 50 30+60 3 10 4"))
        self.assertEqual(answer.copy_text, "38.5")  # 6 + 30 + 2.5

    def test_rounding_applied_to_total(self):
        # 1/3 + 1/3 = 0.666… -> 0.67 (а не 0.33+0.33=0.66)
        answer = bot.make_answer(bot.parse_query("1 3 1 3"))
        self.assertEqual(answer.copy_text, "0.67")

    def test_second_pair_sum_starts_with_three_digits(self):
        # «50 300+300» — это курс 50 и следующая сумма, а не 50300+300
        answer = bot.make_answer(bot.parse_query("500+500 50 300+300 20"))
        self.assertEqual(answer.text, "(<code>50</code>) (500,500) (50) (300,300) (20)")

    def test_second_pair_without_rate(self):
        with self.assertRaises(bot.QueryError) as ctx:
            bot.parse_query("500+500 50 300")
        self.assertIn("300", str(ctx.exception))

    def test_second_pair_zero_rate(self):
        with self.assertRaises(bot.QueryError):
            bot.parse_query("500 50 300 0")

    def test_words_after_pair_ignored(self):
        self.assertEqual(len(bot.parse_query("500+500 50 руб").groups), 1)

    def test_inline_description_shows_formula(self):
        api = FakeAPI()
        bot.handle_inline_query(api, USERNAME, {"id": "p1", "query": "500+500 50 300 30", "from": {"id": 1}})
        result = json.loads(api.last("answerInlineQuery")["results"])[0]
        self.assertEqual(result["description"], "1000 ÷ 50 + 300 ÷ 30")


class MinusAfterRateTests(unittest.TestCase):
    """После курса без пробела «-»: вычесть USDT (число с дробной частью) или заявки."""

    def answer(self, query):
        return bot.make_answer(bot.parse_query(query))

    def test_minus_usdt_dot_zero(self):
        a = self.answer("500+500+2500 50-359.0")
        self.assertEqual(a.copy_text, "-289")
        self.assertEqual(a.text, "(<code>-289</code>) (500,500,2500) (50) (-359.0)")

    def test_minus_usdt_with_cents(self):
        self.assertEqual(self.answer("500+500+2500 50-359.25").copy_text, "-289.25")
        self.assertEqual(self.answer("500+500+2500 50-359,25").copy_text, "-289.25")

    def test_minus_orders_same_rate(self):
        a = self.answer("500+500+2500 50-300+200")
        self.assertEqual(a.copy_text, "60")
        self.assertEqual(a.text, "(<code>60</code>) (500,500,2500) (50) (-300,200) (50)")

    def test_minus_orders_other_rate(self):
        a = self.answer("500+500+2500 50-300+200 40")
        self.assertEqual(a.copy_text, "57.5")
        self.assertEqual(a.text, "(<code>57.5</code>) (500,500,2500) (50) (-300,200) (40)")

    def test_minus_orders_then_usdt(self):
        self.assertEqual(self.answer("500+500+2500 50-300 40-359.0").copy_text, "-296.5")

    def test_two_minuses_in_one_token(self):
        # 70 - 300/50 - 359 = -295
        self.assertEqual(self.answer("500+500+2500 50-300-359.0").copy_text, "-295")

    def test_spaces_around_minus(self):
        self.assertEqual(self.answer("500+500+2500 50 - 359.0").copy_text, "-289")

    def test_with_pairs(self):
        # 1000/50 + 300/30 - 100/40 = 20 + 10 - 2.5
        self.assertEqual(self.answer("500+500 50 300 30-100 40").copy_text, "27.5")

    def test_next_pair_after_minus_keeps_rate(self):
        # 1000/50 - 100/50 + 1500/30 = 20 - 2 + 50
        self.assertEqual(self.answer("500+500 50-100 1000+500 30").copy_text, "68")

    def test_trailing_minus_while_typing(self):
        self.assertEqual(self.answer("500+500 50-").copy_text, "20")

    def test_minus_rate_zero(self):
        with self.assertRaises(bot.QueryError):
            bot.parse_query("500 50-300 0")

    def test_inline_formula(self):
        a = self.answer("500+500+2500 50-300+200 40-359.0")
        self.assertEqual(a.formula, "3500 ÷ 50 − 500 ÷ 40 − 359")

    def test_old_minus_inside_sum_unchanged(self):
        self.assertEqual(self.answer("100+200-50 5").copy_text, "50")


class FormatTests(unittest.TestCase):
    def test_tiny_result_not_zero(self):
        answer = bot.make_answer(bot.parse_query("0,001 1000"))
        self.assertEqual(answer.copy_text, "0.000001")

    def test_tiny_result_two_significant(self):
        answer = bot.make_answer(bot.parse_query("1 3000"))
        self.assertEqual(answer.copy_text, "0.00033")


    def render(self, text: str) -> bot.Answer:
        return bot.make_answer(bot.parse_query(text))

    def test_exact_user_format(self):
        answer = self.render("100+200 50")
        self.assertEqual(answer.text, "(<code>6</code>) (100,200) (50)")
        self.assertEqual(answer.copy_text, "6")

    def test_copy_text_is_plain_result(self):
        answer = self.render("100+200 50")
        self.assertNotIn("<", answer.copy_text)

    def test_rounding_two_decimals(self):
        answer = self.render("100 3")
        self.assertEqual(answer.copy_text, "33.33")

    def test_rounding_half_up(self):
        # 1 / 8 = 0.125 -> 0.13 (округление вверх, а не к чётному)
        answer = self.render("1 8")
        self.assertEqual(answer.copy_text, "0.13")

    def test_trailing_zero_removed(self):
        answer = self.render("100 8")
        self.assertEqual(answer.copy_text, "12.5")

    def test_decimal_terms_rendered(self):
        answer = self.render("100,5+200 50")
        self.assertEqual(answer.text, "(<code>6.01</code>) (100.5,200) (50)")

    def test_rate_with_comma(self):
        answer = self.render("600 1,5")
        self.assertEqual(answer.copy_text, "400")

    def test_total_and_rate_kept(self):
        answer = self.render("100+200 50")
        self.assertEqual(answer.total, bot.Decimal(300))
        self.assertEqual(answer.rate, bot.Decimal(50))

    def test_big_numbers(self):
        answer = self.render("1000000+2000000 7")
        self.assertEqual(answer.copy_text, "428571.43")

    def test_zero_sum(self):
        answer = self.render("0+0 5")
        self.assertEqual(answer.copy_text, "0")


class MessageHandlerTests(unittest.TestCase):
    def test_reply_with_copy_button(self):
        api = FakeAPI()
        handled = bot.handle_message(api, USERNAME, group_message("@calc_bot 100+200 50"))
        self.assertTrue(handled)
        params = api.last("sendMessage")
        self.assertEqual(params["chat_id"], -1001234567890)
        self.assertEqual(params["text"], "(<code>6</code>) (100,200) (50)")
        self.assertEqual(params["parse_mode"], "HTML")
        self.assertEqual(params["reply_parameters"]["message_id"], 42)

        button = params["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["copy_text"], {"text": "6"})
        self.assertIn("Скопировать", button["text"])

    def test_text_before_mention(self):
        api = FakeAPI()
        bot.handle_message(api, USERNAME, group_message("переведи @calc_bot 100+200 50"))
        self.assertEqual(api.last("sendMessage")["text"], "(<code>6</code>) (100,200) (50)")

    def test_other_bot_mention_ignored(self):
        api = FakeAPI()
        handled = bot.handle_message(api, USERNAME, group_message("@other_bot 100+200 50"))
        self.assertFalse(handled)
        self.assertEqual(api.calls, [])

    def test_plain_group_message_ignored(self):
        api = FakeAPI()
        self.assertFalse(bot.handle_message(api, USERNAME, group_message("100+200 50")))
        self.assertEqual(api.calls, [])

    def test_own_message_ignored(self):
        api = FakeAPI()
        self.assertFalse(
            bot.handle_message(api, USERNAME, group_message("@calc_bot 100+200 50", from_bot=True))
        )
        self.assertEqual(api.calls, [])

    def test_private_without_mention(self):
        api = FakeAPI()
        bot.handle_message(api, USERNAME, private_message("100+200 50"))
        params = api.last("sendMessage")
        self.assertEqual(params["chat_id"], 777)
        self.assertNotIn("reply_parameters", params)

    def test_thread_id_preserved(self):
        api = FakeAPI()
        bot.handle_message(api, USERNAME, group_message("@calc_bot 100+200 50", thread_id=99))
        self.assertEqual(api.last("sendMessage")["message_thread_id"], 99)

    def test_bad_query_with_digits_gets_hint(self):
        api = FakeAPI()
        bot.handle_message(api, USERNAME, group_message("@calc_bot 100+200"))
        text = api.last("sendMessage")["text"]
        self.assertIn("курс", text.lower())

    def test_casual_talk_ignored(self):
        api = FakeAPI()
        handled = bot.handle_message(api, USERNAME, group_message("@calc_bot привет как дела"))
        self.assertTrue(handled)
        self.assertEqual(api.calls, [])

    def test_start_command(self):
        api = FakeAPI()
        bot.handle_message(api, USERNAME, private_message("/start"))
        self.assertIn("100+200 50", api.last("sendMessage")["text"])

    def test_group_start_without_username_ignored(self):
        api = FakeAPI()
        bot.handle_message(api, USERNAME, group_message("/start"))
        self.assertEqual(api.calls, [])

    def test_reply_to_bot_without_mention(self):
        api = FakeAPI()
        message = group_message("100+200 50")
        message["reply_to_message"] = {
            "message_id": 41,
            "from": {"id": 1, "is_bot": True, "username": USERNAME},
            "text": "(<code>6</code>) (100,200) (50)",
        }
        self.assertTrue(bot.handle_message(api, USERNAME, message))
        self.assertEqual(api.last("sendMessage")["text"], "(<code>6</code>) (100,200) (50)")

    def test_reply_to_other_user_ignored(self):
        api = FakeAPI()
        message = group_message("100+200 50")
        message["reply_to_message"] = {
            "message_id": 41,
            "from": {"id": 2, "is_bot": False, "username": "someone"},
            "text": "привет",
        }
        self.assertFalse(bot.handle_message(api, USERNAME, message))
        self.assertEqual(api.calls, [])

    def test_markup_rejected_falls_back(self):
        api = FakeAPI(fail_markup=True)
        bot.handle_message(api, USERNAME, group_message("@calc_bot 100+200 50"))
        calls = [p for m, p in api.calls if m == "sendMessage"]
        self.assertEqual(len(calls), 2)
        self.assertIn("reply_markup", calls[0])
        self.assertNotIn("reply_markup", calls[1])
        self.assertEqual(calls[1]["text"], "(<code>6</code>) (100,200) (50)")


class InlineTests(unittest.TestCase):
    def test_inline_result(self):
        api = FakeAPI()
        update = {
            "update_id": 1,
            "inline_query": {"id": "q1", "from": {"id": 777}, "query": "100+200 50", "offset": ""},
        }
        self.assertTrue(bot.process_update(api, USERNAME, update))
        params = api.last("answerInlineQuery")
        results = json.loads(params["results"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "(6) (100,200) (50)")
        self.assertEqual(results[0]["input_message_content"]["message_text"], "(<code>6</code>) (100,200) (50)")
        self.assertEqual(results[0]["reply_markup"]["inline_keyboard"][0][0]["copy_text"], {"text": "6"})

    def test_inline_empty_query_shows_hint(self):
        api = FakeAPI()
        bot.handle_inline_query(api, USERNAME, {"id": "q2", "query": "", "from": {"id": 1}})
        params = api.last("answerInlineQuery")
        results = json.loads(params["results"])
        self.assertEqual(len(results), 1)
        self.assertIn("500+500 50", results[0]["description"])
        self.assertEqual(params["button"]["start_parameter"], "help")

    def test_inline_bad_query_shows_reason(self):
        api = FakeAPI()
        bot.handle_inline_query(api, USERNAME, {"id": "q3", "query": "100", "from": {"id": 1}})
        results = json.loads(api.last("answerInlineQuery")["results"])
        self.assertEqual(len(results), 1)
        self.assertIn("Не указан курс", results[0]["title"])
        self.assertIn("500+500 50", results[0]["description"])

    def test_inline_trailing_plus_says_missing_rate(self):
        api = FakeAPI()
        bot.handle_inline_query(api, USERNAME, {"id": "q6", "query": "5000+6000+", "from": {"id": 1}})
        results = json.loads(api.last("answerInlineQuery")["results"])
        self.assertIn("Не указан курс", results[0]["title"])

    def test_inline_good_query_has_no_hint(self):
        api = FakeAPI()
        bot.handle_inline_query(api, USERNAME, {"id": "q4", "query": "100+200 50", "from": {"id": 1}})
        self.assertEqual(len(json.loads(api.last("answerInlineQuery")["results"])), 1)

    def test_inline_button_dropped_on_400(self):
        class NoButtonAPI(FakeAPI):
            def call(self, method, params=None, http_timeout=30):
                if method == "answerInlineQuery" and (params or {}).get("button"):
                    self.calls.append((method, dict(params)))
                    raise bot.TelegramError("Bad Request: can't parse button", 400)
                return super().call(method, params, http_timeout)

        api = NoButtonAPI()
        bot.handle_inline_query(api, USERNAME, {"id": "q5", "query": "", "from": {"id": 1}})
        last = api.last("answerInlineQuery")
        self.assertNotIn("button", last)
        self.assertEqual(len(json.loads(last["results"])), 1)


class HttpTests(unittest.TestCase):
    """Проверяем, что JSON реально уходит в Bot API правильным запросом."""

    def setUp(self):
        self.requests: list[tuple[str, dict]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.requests.append((self.path, json.loads(body)))
                if json.loads(body).get("text") == "":
                    payload = json.dumps(
                        {"ok": False, "error_code": 400, "description": "Bad Request: message text is empty"}
                    ).encode()
                else:
                    payload = json.dumps({"ok": True, "result": {"message_id": 10}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_send_message_request(self):
        port = self.server.server_address[1]
        api = bot.TelegramAPI("123:ABC", base=f"http://127.0.0.1:{port}")
        bot.handle_message(api, USERNAME, group_message("@calc_bot 100+200 50"))

        path, body = self.requests[-1]
        self.assertEqual(path, "/bot123:ABC/sendMessage")
        self.assertEqual(body["chat_id"], -1001234567890)
        self.assertEqual(body["parse_mode"], "HTML")
        self.assertEqual(body["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"], "6")

    def test_api_error_raises(self):
        port = self.server.server_address[1]
        api = bot.TelegramAPI("123:ABC", base=f"http://127.0.0.1:{port}")
        with self.assertRaises(bot.TelegramError):
            # сервер всегда отвечает ok, поэтому проверяем разбор ошибки отдельно
            api.call("sendMessage", {"chat_id": 1, "text": ""})

    def test_get_updates_offline(self):
        api = bot.TelegramAPI("123:ABC", base="http://127.0.0.1:1")  # закрытый порт
        self.assertEqual(api.get_updates(0, 0), [])


class PollingLoopTests(unittest.TestCase):
    """Проверяем сам цикл: сдвиг offset и передачу апдейта в обработчик."""

    def test_offset_advances_and_update_is_dispatched(self):
        class ScriptAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.get_updates_calls: list[int] = []
                self.pending = [
                    {
                        "update_id": 5,
                        "message": group_message("@calc_bot 100+200 50"),
                    }
                ]

            def get_updates(self, offset, timeout):
                self.get_updates_calls.append(offset)
                if self.pending:
                    batch, self.pending = self.pending, []
                    return batch
                raise SystemExit  # останавливаем цикл

        api = ScriptAPI()
        thread = threading.Thread(target=bot.run_polling, args=(api, USERNAME), daemon=True)
        thread.start()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(api.get_updates_calls[:2], [0, 6])
        self.assertEqual(api.last("sendMessage")["text"], "(<code>6</code>) (100,200) (50)")


class LoadTokenTests(unittest.TestCase):
    NAMES = ("BOT_TOKEN", "TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "API_TOKEN")

    def setUp(self):
        import os
        self.os = os
        self.saved = {n: os.environ.pop(n, None) for n in self.NAMES}
        self.saved_file = bot.TOKEN_FILE
        bot.TOKEN_FILE = Path("не-существует.txt")

    def tearDown(self):
        bot.TOKEN_FILE = self.saved_file
        for n in self.NAMES:
            self.os.environ.pop(n, None)
        for n, v in self.saved.items():
            if v is not None:
                self.os.environ[n] = v

    def test_bot_token_name(self):
        self.os.environ["BOT_TOKEN"] = " abc "
        self.assertEqual(bot.load_token(), "abc")

    def test_other_names(self):
        for name in ("TOKEN", "TELEGRAM_BOT_TOKEN"):
            self.os.environ.pop("TOKEN", None)
            self.os.environ[name] = "xyz"
            self.assertEqual(bot.load_token(), "xyz")
            del self.os.environ[name]

    def test_bot_token_wins(self):
        self.os.environ["TOKEN"] = "second"
        self.os.environ["BOT_TOKEN"] = "first"
        self.assertEqual(bot.load_token(), "first")

    def test_nothing_set(self):
        self.assertEqual(bot.load_token(), "")


class TelegramErrorParsingTests(unittest.TestCase):
    def test_error_payload(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                payload = json.dumps(
                    {"ok": False, "error_code": 429, "description": "Too Many Requests",
                     "parameters": {"retry_after": 7}}
                ).encode()
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            api = bot.TelegramAPI("1:x", base=f"http://127.0.0.1:{port}")
            with self.assertRaises(bot.TelegramError) as ctx:
                api.call("sendMessage", {"chat_id": 1, "text": "hi"})
            self.assertEqual(ctx.exception.code, 429)
            self.assertEqual(ctx.exception.retry_after, 7)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
