"""Офлайн-тесты защиты от выдуманных сумм (bot/agent.py: _rub_amounts, _known_amounts, цикл _process_message).

Исходный провал — дословные ответы модели из A/B (E4, «клиент сомневается в цене»): вместо вызова
offer_decline_discount модель писала скидку от себя, и называла неверную сумму (10000 ₽ вместо 10800 ₽).

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent  # noqa: E402
from bot.pricing import calculate_price  # noqa: E402
from test_tool_skip_guards import AB_REPLIES, FULL, GuardHarness, text_resp, tool_resp  # noqa: E402

# дословные ответы модели, где инструмент пропущен и названа сумма от себя
E4_MAX_AB = "Понимаю. Могу предложить скидку — тогда стоимость будет 10800 ₽ вместо 12000 ₽. Как Вам такой вариант?"
E4_MAX_REASONING_RUN = "Понимаю. Могу сделать скидку — 10000 ₽ вместо 12000 ₽. Так подойдёт?"   # 10000 — неверно, реально 10800
CLIENT_HESITATES = "Дороговато как-то, у других вроде подешевле. Подумаю"
# Сомнение в цене теперь сразу ведёт к вызову offer_decline_discount кодом (issues.md #83). Здесь проверяется,
# что будет, если модель сама выдумает скидку, — для этого клиент колеблется, не говоря о цене.
CLIENT_WAVERS = "Хм, надо подумать"


class AmountExtraction(unittest.TestCase):
    def test_rub_amounts(self):
        cases = {
            "Могу предложить скидку — тогда стоимость будет 10800 ₽ вместо 12000 ₽": [10800, 12000],
            "Стоимость 10 800 руб., предоплата 5 400 рублей": [10800, 5400],
            "Переведите 6000р на карту": [6000],
            "Раньше Ирина говорила от 35 тысяч": [35000],
            "Нужна оригинальность 70%, срок 14 дней, 40 страниц": [],
            "Позвоните на 8800 555 35 35": [],
            "Стоимость — 12000 ₽": [12000],
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(agent._rub_amounts(text), expected)

    def test_only_the_e4_replies_name_amounts_among_all_real_ab_replies(self):
        named = {label: agent._rub_amounts(text) for label, text, _ in AB_REPLIES if agent._rub_amounts(text)}
        self.assertEqual(named, {"E4 max": [10800, 12000]})


class KnownAmounts(unittest.TestCase):
    SYS = {"role": "system", "content": "статика, 30 дней гарантии"}

    def unknown(self, text, session=None, extra_messages=()):
        msgs = [self.SYS, *extra_messages]
        return agent._unknown_rub_amounts(text, {"price": 12000, "prepaid_amount": 6000, **(session or {})}, msgs, len(msgs))

    def test_session_amounts_and_derived_prepayment_and_remainder_are_known(self):
        self.assertEqual(self.unknown("Стоимость — 12000 ₽, предоплата 50% — 6000 ₽"), [])
        self.assertEqual(self.unknown("Остаток 8000 ₽", {"prepaid_amount": 4000}), [])
        # предоплата, которую ещё не считал request_prepayment, но которая выводится из цены
        self.assertEqual(self.unknown("Предоплата 6000 ₽", {"prepaid_amount": None}), [])

    def test_referral_discount_from_the_price_list_is_known(self):
        # issues.md #63: «1000 ₽ за приведённого клиента» — из прайса и промпта, не выдумка
        self.assertEqual(self.unknown("За каждого приведённого клиента — скидка 1000 ₽ на следующий заказ"), [])
        self.assertEqual(self.unknown("Скидка 1500 ₽ за подругу"), [1500])

    def test_invented_amount_is_flagged(self):
        self.assertEqual(self.unknown(E4_MAX_AB), [10800])
        self.assertEqual(self.unknown(E4_MAX_REASONING_RUN), [10000])

    def test_amounts_from_tool_results_and_client_words_are_known(self):
        tool = {"role": "tool", "tool_call_id": "c1", "name": "offer_decline_discount",
                "content": '{"price": 10800, "discount_amount": 1200}'}
        self.assertEqual(self.unknown(E4_MAX_AB, extra_messages=[tool]), [])
        self.assertEqual(self.unknown("Скидка 1200 ₽, итого 10800 ₽, предоплата 5400 ₽", extra_messages=[tool]), [])
        client = {"role": "user", "content": "У меня бюджет 8000 рублей, подойдёт?"}
        self.assertEqual(self.unknown("Понимаю, 8000 ₽ меньше нашей цены в 12000 ₽", extra_messages=[client]), [])

    def test_price_before_discount_is_derived_from_the_tool_result(self):
        # после offer_decline_discount в сессии уже цена со скидкой, а прежней цены в переписке может не быть
        tool = {"role": "tool", "tool_call_id": "c", "name": "offer_decline_discount",
                "content": '{"price": 10800, "discount_amount": 1200}'}
        text = "Могу предложить скидку: 10800 ₽ вместо 12000 ₽"
        self.assertEqual(self.unknown(text, {"price": 10800, "prepaid_amount": None}, [tool]), [])
        self.assertEqual(self.unknown("вместо 13000 ₽", {"price": 10800, "prepaid_amount": None}, [tool]), [13000])

    def test_models_own_text_and_our_hints_from_this_turn_never_count_as_sources(self):
        # регрессия: при повторе в working_messages попадает ответ модели с выдуманной суммой и наша
        # подсказка, где эта сумма названа — они не должны «легализовать» её на втором проходе
        user = {"role": "user", "content": "Дороговато как-то"}
        invented_reply = {"role": "assistant", "content": E4_MAX_REASONING_RUN}
        hint = {"role": "user", "content": "В твоём ответе названа сумма 10000 ₽, которой нет ни в заказе"}
        msgs = [self.SYS, user, invented_reply, hint]
        session = {"price": 12000, "prepaid_amount": None}
        self.assertEqual(agent._unknown_rub_amounts(E4_MAX_REASONING_RUN, session, msgs, history_end=2), [10000])
        # а числа из ответов инструментов этого хода остаются источником
        tool = {"role": "tool", "tool_call_id": "c", "name": "offer_decline_discount", "content": '{"price": 10000}'}
        self.assertEqual(agent._unknown_rub_amounts(E4_MAX_REASONING_RUN, session, [*msgs, tool], history_end=2), [])

    def test_texts_without_amounts_never_flag(self):
        self.assertEqual(self.unknown("Хорошо, к 20 октября, оригинальность 70%"), [])


class PriceGuardFlow(GuardHarness):
    def real_prices(self):
        base = calculate_price(discount_type="none", **agent._price_kwargs(FULL))["price"]
        decline = calculate_price(discount_type="decline_offer", **agent._price_kwargs(FULL))["price"]
        return base, decline

    async def test_invented_discount_is_retried_then_goes_through_via_the_real_tool(self):
        base, decline = self.real_prices()
        self.seed("quoted", price=base, prepaid_amount=None)
        invented = f"Понимаю. Могу предложить скидку — тогда стоимость будет {decline - 7} ₽ вместо {base} ₽. Как Вам такой вариант?"
        final = f"Понимаю. Могу предложить скидку — стоимость {decline} ₽ вместо {base} ₽. Как Вам такой вариант?"
        event, session = await self.run_turn(
            CLIENT_WAVERS, text_resp(invented), tool_resp("offer_decline_discount"), text_resp(final))
        self.assertEqual(len(self.calls), 3)
        self.assertIn(f"{decline - 7} ₽", self.calls[1]["last_user"])
        self.assertIn("offer_decline_discount", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [final], "выдуманная сумма клиенту не уходит")
        self.assertEqual(session["status"], "discount_offered", "скидка зафиксирована реальным инструментом")
        self.assertEqual([e["event"] for e in self.events()], ["price_guard"])
        self.assertFalse(session["paused"])

    async def test_exact_ab_reply_with_unrecorded_discount_is_caught(self):
        self.seed("quoted", price=12000, prepaid_amount=None)
        event, session = await self.run_turn(CLIENT_WAVERS, text_resp(E4_MAX_AB), text_resp("Минутку"))
        self.assertEqual([e["event"] for e in self.events()][:1], ["price_guard"])
        self.assertEqual(self.events()[0]["amounts"], [10800])

    async def test_invented_amount_twice_in_a_row_is_replaced_and_escalated(self):
        self.seed("quoted", price=12000, prepaid_amount=None)
        event, session = await self.run_turn(
            CLIENT_WAVERS, text_resp(E4_MAX_REASONING_RUN), text_resp(E4_MAX_REASONING_RUN))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(event.sent, [agent._SAFE_HANDOFF_REPLY], "выдуманная цена клиенту не уходит")
        self.assertTrue(session["paused"])
        self.assertTrue(session["escalation_reason"].startswith("Автоэскалация"))
        self.assertIn("10000 ₽", session["escalation_reason"])
        self.assertIn(E4_MAX_REASONING_RUN, session["escalation_reason"])
        self.assertEqual([e["event"] for e in self.events()], ["price_guard", "price_guard_fallback"])

    async def test_normal_quote_flow_is_not_flagged(self):
        base, _ = self.real_prices()
        self.seed("collecting", price=None, prepaid_amount=None)
        # объём не назван — нормальный ответ называет подставленный объём (issues.md #33)
        pages = agent._assumed_pages(calculate_price(discount_type="none", **agent._price_kwargs(FULL)))
        text = f"Стоимость — {base} ₽ из расчёта {pages} страниц, предоплата 50% — {round(base * 0.5)} ₽. Подходит?"
        event, session = await self.run_turn(
            "Пожеланий нет", tool_resp("calculate_price"), tool_resp("save_order"), text_resp(text))
        self.assertEqual(event.sent, [text])
        self.assertEqual(self.events(), [], "цена из calculate_price и производная предоплата — не выдумка")
        self.assertEqual(session["price"], base)

    async def test_prepayment_amount_from_tool_is_not_flagged(self):
        base, _ = self.real_prices()
        self.seed("quoted", price=base, prepaid_amount=None, order_id="irina-4242-1")
        amount = round(base * 0.5)
        env = {"IRINA_PAYMENT_PHONE": "+70000000000", "IRINA_PAYMENT_BANK": "Банк", "IRINA_PAYMENT_RECIPIENT": "Получатель"}
        with mock.patch.dict(os.environ, env):
            event, session = await self.run_turn(
                "Да, подходит", tool_resp("request_prepayment"), text_resp(f"Отлично. Предоплата {amount} ₽, реквизиты выше"))
        self.assertEqual(session["status"], "awaiting_prepayment")
        self.assertEqual(self.events(), [])
        self.assertEqual(len(event.sent), 1)

    async def test_amount_named_by_the_client_can_be_repeated(self):
        self.seed("quoted", price=12000, prepaid_amount=None)
        text = "Понимаю, 8000 ₽ меньше нашей цены в 12000 ₽"
        event, session = await self.run_turn("У меня бюджет 8000 рублей, подойдёт?", text_resp(text))
        self.assertEqual(event.sent, [text])
        # «бюджет» — сомнение в цене: инструмент скидки вызвал код (issues.md #83), страховки не сработали
        self.assertEqual([e["event"] for e in self.events()], ["discount_tool_by_code"])


if __name__ == "__main__":
    unittest.main()
