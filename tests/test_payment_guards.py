"""Офлайн-тесты страховок оплаты из живого теста 2026-12-15 (issues.md #43, #44).

#43 — реквизиты ушли клиенту текстом модели, а заказ остался «Названа цена»: оплату потом некуда
записать. #44 — после незаписанной оплаты ответ «Работа уже передана исполнителю».

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from bot.pricing import calculate_price  # noqa: E402
from test_tool_skip_guards import FULL, SAFE, FakeEvent, GuardHarness, text_resp, tool_resp  # noqa: E402

ENV = {"IRINA_PAYMENT_PHONE": "+79990001122", "IRINA_PAYMENT_BANK": "Тестбанк",
       "IRINA_PAYMENT_RECIPIENT": "Тестова Т."}
BASE = calculate_price(discount_type="none", **agent._price_kwargs(FULL))["price"]
PREPAY = round(BASE * 0.5)

# Форма сообщения из живого теста (23:14): реквизиты текстом модели, с меткой заказа из истории.
SELF_WRITTEN_REQUISITES = (f"[курсовая] Предоплата за курсовую: {PREPAY} ₽\n"
                           "Переведите по реквизитам:\nТестбанк\n+7 999 000-11-22\nТестова Т.")
GOOD_REQUISITES = f"Предоплата за курсовую: {PREPAY} ₽\nТестбанк\n+7 999 000-11-22\nТестова Т."
# Дословно из живого теста (23:18–23:19).
CLIENT_PAID_NO_SCREEN = f"Скрин сейчас не могу сделать, но {PREPAY} уже перевёл"
FALSE_HANDED_OVER = ("Принято. Чек пришлите, пожалуйста, позже для отчётности. "
                     "Работа уже передана исполнителю")


class RequisitesDetection(unittest.TestCase):
    def test_phone_in_any_format_and_recipient_are_found(self):
        with mock.patch.dict(os.environ, ENV):
            for text in ["+7 999 000-11-22", "8 (999) 000 11 22", "79990001122", "получатель Тестова Т.",
                         SELF_WRITTEN_REQUISITES]:
                with self.subTest(text):
                    self.assertTrue(agent._reply_has_requisites(text, "irina"))
            for text in ["Предоплата 6000 ₽", "Позвоните на 8 800 555 35 35", "Пришлите скриншот перевода",
                         "Реквизиты пришлю, когда работа будет готова"]:
                with self.subTest(text):
                    self.assertFalse(agent._reply_has_requisites(text, "irina"))

    def test_without_configured_requisites_nothing_is_found(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(agent._reply_has_requisites(SELF_WRITTEN_REQUISITES, "irina"))


class PaymentDoneClaim(unittest.TestCase):
    def test_claims(self):
        for text in [FALSE_HANDED_OVER, "Оплату получила, спасибо!", "Предоплата получена",
                     "Передала заказ исполнителю", "Приняла заказ в работу", "Работа уже в работе",
                     "Зафиксировала предоплату"]:
            with self.subTest(text):
                self.assertRegex(text, agent._PAYMENT_DONE_CLAIM_RE)

    def test_not_claims(self):
        for text in ["После оплаты работа будет передана исполнителю",
                     "Как только оплатите, передам исполнителю",
                     "Пришлите, пожалуйста, скриншот перевода",
                     "Оплату пока не вижу, пришлите чек, пожалуйста"]:
            with self.subTest(text):
                self.assertNotRegex(text, agent._PAYMENT_DONE_CLAIM_RE)


class RequisitesGuardFlow(GuardHarness):
    async def run_turn(self, client_text, *responses):
        with mock.patch.dict(os.environ, ENV):
            return await super().run_turn(client_text, *responses)

    async def test_self_written_requisites_are_retried_and_go_out_via_the_tool(self):
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")
        event, session = await self.run_turn(
            "Да, подходит", text_resp(SELF_WRITTEN_REQUISITES), tool_resp("request_prepayment"),
            text_resp(GOOD_REQUISITES))
        self.assertIn("request_prepayment", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [GOOD_REQUISITES])
        self.assertEqual(session["status"], "awaiting_prepayment", "оплату теперь есть куда записать")
        self.assertEqual([e["event"] for e in self.events()], ["requisites_guard"])
        self.assertFalse(session["paused"])

    async def test_requisites_twice_without_payment_state_are_replaced_and_escalated(self):
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")
        event, session = await self.run_turn(
            "Да, подходит", text_resp(SELF_WRITTEN_REQUISITES), text_resp(SELF_WRITTEN_REQUISITES))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(event.sent, [SAFE], "реквизиты без ожидания оплаты клиенту не уходят")
        self.assertTrue(session["paused"])
        self.assertTrue(session["escalation_reason"].startswith("Автоэскалация"))
        self.assertIn("реквизиты", session["escalation_reason"])
        self.assertEqual(session["status"], "quoted")
        self.assertEqual([e["event"] for e in self.events()], ["requisites_guard", "requisites_guard_fallback"])

    async def test_repeating_requisites_while_payment_is_awaited_is_fine(self):
        self.seed("awaiting_prepayment", price=BASE, prepaid_amount=PREPAY, order_id="irina-4242-1")
        event, session = await self.run_turn("Напомните, куда переводить?", text_resp(GOOD_REQUISITES))
        self.assertEqual(event.sent, [GOOD_REQUISITES])
        self.assertEqual(self.events(), [])


class PaymentClaimGuardFlow(GuardHarness):
    async def test_live_test_turn_false_handover_is_retried_and_escalated_by_the_model(self):
        # 23:18–23:19: заказ «Названа цена», клиент пишет, что перевёл; модель — «работа уже передана»
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")
        honest = "Поняла, сейчас проверю поступление и вернусь к Вам"
        event, session = await self.run_turn(
            CLIENT_PAID_NO_SCREEN, text_resp(FALSE_HANDED_OVER),
            tool_resp("escalate_to_admin", {"reason": "клиент пишет, что перевёл, а оплата не ожидается"}),
            text_resp(honest))
        self.assertIn("НЕ передана", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [honest], "ложное «передана исполнителю» клиенту не ушло")
        self.assertTrue(session["paused"], "оплату, о которой пишет клиент, проверит человек")
        self.assertEqual([e["event"] for e in self.events()], ["payment_claim_guard"])

    async def test_claim_after_failed_confirm_twice_is_replaced_and_escalated(self):
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")
        event, session = await self.run_turn(
            CLIENT_PAID_NO_SCREEN, tool_resp("confirm_payment_sent"), text_resp(FALSE_HANDED_OVER),
            text_resp(FALSE_HANDED_OVER))
        self.assertIn("оплата не ожидается", self.calls[1]["last_tool"])
        self.assertEqual(event.sent, [SAFE])
        self.assertTrue(session["paused"])
        self.assertIn("Проверьте поступление", session["escalation_reason"])
        self.assertEqual(session["status"], "quoted", "оплата не записана задним числом")
        self.assertEqual([e["event"] for e in self.events()],
                         ["payment_claim_guard", "payment_claim_guard_fallback"])

    async def test_true_claim_after_successful_confirm_is_sent(self):
        self.seed("awaiting_prepayment", price=BASE, prepaid_amount=PREPAY, order_id="irina-4242-1")
        reply = "Оплату получила, спасибо! Передала заказ исполнителю"
        event, session = await self.run_turn(
            CLIENT_PAID_NO_SCREEN, tool_resp("confirm_payment_sent"), text_resp(reply))
        self.assertEqual(session["status"], "in_progress")
        self.assertEqual(event.sent, [reply])
        self.assertEqual(self.events(), [])

    async def test_already_paid_order_can_be_described_as_in_work(self):
        self.seed("in_progress", price=BASE, prepaid_amount=PREPAY, order_id="irina-4242-1")
        reply = "Да, предоплата получена, работа уже у исполнителя"
        event, session = await self.run_turn("Я же перевёл вчера, всё в порядке?", text_resp(reply))
        self.assertEqual(event.sent, [reply])
        self.assertEqual(self.events(), [])


class BalancePayment(GuardHarness):
    """Живая проверка 2026-12-23 (issues.md #66): эссе ждёт доплату, клиент пишет «Доплатил», модель
    отвечает «Файлы отправятся автоматически» без confirm_payment_sent. «Доплатил» не узнавался как
    сообщение об оплате, а страховка #44 не смотрела на доплату."""
    FILES_COMING = "Спасибо! Файлы работы отправятся Вам автоматически в течение нескольких минут"

    def seed_final(self):
        self.seed("awaiting_final_payment", price=BASE, prepaid_amount=PREPAY, order_id="irina-4242-1")

    def test_balance_words_count_as_paid(self):
        for text in ["Доплатил", "доплатила только что", "Предоплатил вчера", "Я доплатил 1000 за эссе"]:
            with self.subTest(text):
                self.assertRegex(text, agent._PAYMENT_SENT_RE)
        for text in ["Ещё не доплатил", "Сколько доплатить?"]:
            with self.subTest(text):
                self.assertNotRegex(text, agent._PAYMENT_SENT_RE)

    def test_files_promise_is_a_claim(self):
        for text in [self.FILES_COMING, "Файлы скоро придут", "Сейчас отправлю Вам файлы"]:
            with self.subTest(text):
                self.assertRegex(text, agent._FILES_COMING_CLAIM_RE)
        for text in ["Пришлите, пожалуйста, чек", "После доплаты файлы отправятся автоматически"]:
            with self.subTest(text):
                self.assertNotRegex(text, agent._FILES_COMING_CLAIM_RE)

    async def test_bare_doplatil_gets_the_payment_nudge_and_is_recorded(self):
        self.seed_final()
        event, session = await self.run_turn(
            "Доплатил", text_resp(self.FILES_COMING), tool_resp("confirm_payment_sent"),
            text_resp(self.FILES_COMING))
        self.assertIn("confirm_payment_sent", self.calls[1]["last_user"])
        self.assertEqual(session["status"], "awaiting_final_release", "доплата записана — файлы уйдут")
        self.assertEqual(event.sent, [self.FILES_COMING])

    async def test_files_promise_without_a_recorded_balance_is_replaced_and_escalated(self):
        self.seed_final()
        event, session = await self.run_turn("Доплатил", text_resp(self.FILES_COMING), text_resp(self.FILES_COMING))
        self.assertEqual(event.sent, [SAFE], "обещание файлов без записанной доплаты клиенту не ушло")
        self.assertTrue(session["paused"])
        self.assertIn("Проверьте поступление", session["escalation_reason"])
        self.assertEqual(session["status"], "awaiting_final_payment")
        self.assertIn("payment_claim_guard_fallback", [e["event"] for e in self.events()])

    async def test_files_promise_after_failed_confirm_gets_one_retry(self):
        self.seed_final()
        honest = "Поняла, сейчас проверю поступление и вернусь к Вам"
        with mock.patch.object(agent, "_tool_confirm_payment_sent_multi", return_value={"error": "нет заказа"}):
            event, session = await self.run_turn(
                "Доплатил", tool_resp("confirm_payment_sent"), text_resp(self.FILES_COMING), text_resp(honest))
        self.assertIn("НЕ записана", self.calls[2]["last_user"])
        self.assertIn("файлы", self.calls[2]["last_user"])
        self.assertEqual(event.sent, [honest])
        self.assertEqual([e["event"] for e in self.events()], ["payment_claim_guard"])

    def test_only_the_balance_counts_as_received(self):
        self.assertRegex("Доплату получила, спасибо!", agent._BALANCE_DONE_CLAIM_RE)
        self.assertNotRegex("Предоплата получена, осталось доплатить — пришлите, пожалуйста, чек",
                            agent._BALANCE_DONE_CLAIM_RE)

    async def test_true_files_promise_after_a_recorded_balance_is_sent(self):
        self.seed_final()
        event, session = await self.run_turn(
            "Доплатил", tool_resp("confirm_payment_sent"), text_resp(self.FILES_COMING))
        self.assertEqual(session["status"], "awaiting_final_release")
        self.assertEqual(event.sent, [self.FILES_COMING])
        self.assertEqual(self.events(), [])



# Дословно из повторной живой проверки 2026-12-23 (21:16): согласие на цену, реквизитов нет (issues.md #71).
REQUISITES_PROMISE = "Отлично! Сейчас пришлю реквизиты для предоплаты"


class RequisitesPromise(GuardHarness):
    async def run_turn(self, client_text, *responses):
        with mock.patch.dict(os.environ, ENV):
            return await super().run_turn(client_text, *responses)

    def test_promises(self):
        for text in [REQUISITES_PROMISE, "Хорошо, реквизиты сейчас пришлю", "Скину реквизиты через минуту.",
                     "Принято! Отправлю Вам реквизиты"]:
            with self.subTest(text):
                self.assertTrue(agent._promises_requisites(text))

    def test_not_promises(self):
        for text in [None, "", "Цена эссе — 1400 ₽. Подходит? Если да — пришлю реквизиты.",
                     "Как только подтвердите, пришлю реквизиты", "Прислать реквизиты для предоплаты?",
                     "Реквизиты для оплаты — в сообщении выше"]:
            with self.subTest(text):
                self.assertFalse(agent._promises_requisites(text))

    async def test_live_promise_is_retried_and_requisites_go_out_via_the_tool(self):
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")
        event, session = await self.run_turn(
            "Да, подходит", text_resp(REQUISITES_PROMISE), tool_resp("request_prepayment"),
            text_resp(GOOD_REQUISITES))
        self.assertIn("request_prepayment", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [GOOD_REQUISITES], "пустое обещание клиенту не ушло")
        self.assertEqual(session["status"], "awaiting_prepayment")
        self.assertEqual([e["event"] for e in self.events()], ["requisites_promise_nudge"])
        self.assertFalse(session["paused"])

    async def test_promise_twice_is_replaced_and_escalated(self):
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")
        event, session = await self.run_turn(
            "Да, подходит", text_resp(REQUISITES_PROMISE), text_resp(REQUISITES_PROMISE))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(event.sent, [SAFE])
        self.assertTrue(session["paused"])
        self.assertIn("реквизиты", session["escalation_reason"])
        self.assertEqual(session["status"], "quoted")
        self.assertEqual([e["event"] for e in self.events()],
                         ["requisites_promise_nudge", "requisites_promise_fallback"])

    async def test_conditional_offer_with_the_price_is_fine(self):
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")
        reply = "Подскажите, подходит ли цена? Если да — пришлю реквизиты для предоплаты."
        event, session = await self.run_turn("А можно подумать?", text_resp(reply))
        self.assertEqual(event.sent, [reply])
        self.assertEqual(self.events(), [])

    async def test_promise_after_the_tool_ran_is_fine(self):
        self.seed("awaiting_prepayment", price=BASE, prepaid_amount=PREPAY, order_id="irina-4242-1")
        event, session = await self.run_turn("Куда переводить?", text_resp("Сейчас пришлю реквизиты ещё раз"))
        self.assertEqual(self.events(), [], "заказ уже ждёт оплату — проверка не для этой стадии")



def seed_old_discounted_order():
    """Живой ретест #80, 2026-12-24: в чате давно сданный заказ со скидкой (8190 ₽, decline_offer)."""
    old = db.create_order("irina", FakeEvent.chat_id)
    db.save_order_state(old, status="completed", price=8190, discount_type="decline_offer")
    return old


class DiscountClaim(GuardHarness):
    """issues.md #69, живая проверка 2026-12-23: «Скидка уже учтена в цене 2000 ₽ — это итоговая сумма»
    при заказе без скидки."""

    LIVE = f"Поняла Вас. Скидка уже учтена в цене {BASE} ₽ — это итоговая сумма."
    FILES = "Как я писал в начале — всё в файлах, там и требования к оформлению"
    GOOD = f"Поняла, требования возьмём из файлов. Цена — {BASE} ₽, подходит?"

    def setUp(self):
        super().setUp()
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")

    def test_claims(self):
        for text in [self.LIVE, "Цена со скидкой — 1800 ₽.", "Я уже сделала Вам скидку 10%.",
                     "С учётом скидки выходит 1800 ₽.", "Скидка применена."]:
            with self.subTest(text):
                self.assertTrue(agent._claims_discount(text))

    def test_not_claims(self):
        for text in [None, "", "К сожалению, скидка не положена — это наша обычная цена.", "Скидка не учтена.",
                     "Можно ли сделать скидку?", "Цена без скидки — 2000 ₽.",
                     "Скидка за рекомендацию действует, если друг закажет.",
                     "Понимаю! Давайте посмотрю, что можно сделать со скидкой"]:
            with self.subTest(text):
                self.assertFalse(agent._claims_discount(text))

    async def test_live_claim_is_retried(self):
        event, session = await self.run_turn(self.FILES, text_resp(self.LIVE), text_resp(self.GOOD))
        self.assertIn("скидк", self.calls[1]["last_user"].lower())
        self.assertEqual(event.sent, [self.GOOD], "ложная скидка клиенту не ушла")
        self.assertEqual([e["event"] for e in self.events()], ["discount_claim_nudge"])
        self.assertEqual(session["price"], BASE)

    async def test_claim_twice_drops_the_sentence(self):
        event, session = await self.run_turn(self.FILES, text_resp(self.LIVE), text_resp(self.LIVE))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(event.sent, ["Поняла Вас."])
        self.assertFalse(session["paused"])
        self.assertEqual([e["event"] for e in self.events()], ["discount_claim_nudge", "discount_claim_stripped"])

    async def test_nothing_left_is_replaced_and_escalated(self):
        only = "Скидка уже учтена в цене."
        event, session = await self.run_turn(self.FILES, text_resp(only), text_resp(only))
        self.assertEqual(event.sent, [SAFE])
        self.assertTrue(session["paused"])
        self.assertIn("скидка", session["escalation_reason"])

    async def test_model_is_told_the_price_has_no_discount(self):
        """Причина #69: в блоке состояния не было ни цены заказа, ни того, есть ли в ней скидка."""
        await self.run_turn(self.FILES, text_resp(self.GOOD))
        state = self.calls[0]["last_user"]
        self.assertIn(f"Названная цена: {BASE} ₽, скидки в этой цене нет", state)

    def test_price_note(self):
        self.assertEqual(agent._price_note({"status": "collecting", "price": None}), "")
        self.assertEqual(agent._price_note({"status": "cancelled", "price": BASE}), "", "отменённый — цена не действует")
        self.assertIn("скидки в этой цене нет", agent._price_note({"status": "quoted", "price": BASE,
                                                                    "discount_type": "none"}))
        note = agent._price_note({"status": "discount_offered", "price": 1800, "discount_type": "decline_offer"})
        self.assertIn("1800 ₽, в ней уже учтена разовая скидка", note)
        self.assertIn("скидка за рекомендацию", agent._price_note({"status": "in_progress", "price": 1000,
                                                                    "discount_type": "referral_credit"}))

    async def test_old_order_discount_does_not_switch_it_off(self):
        """issues.md #80 (ретест): скидка закрытого заказа того же клиента не разрешает «скидка учтена» в новом."""
        seed_old_discounted_order()
        event, _ = await self.run_turn(self.FILES, text_resp(self.LIVE), text_resp(self.GOOD))
        self.assertEqual(event.sent, [self.GOOD])
        self.assertEqual([e["event"] for e in self.events()], ["discount_claim_nudge"])

    async def test_a_real_discount_may_be_mentioned(self):
        db.save_order_state("irina-4242-1", discount_type="hesitation")
        event, _ = await self.run_turn(self.FILES, text_resp(self.LIVE))
        self.assertEqual(event.sent, [self.LIVE])
        self.assertEqual(self.events(), [])


class RepeatedReply(GuardHarness):
    """issues.md #68, живой тест 2026-12-23: на тот же вопрос про антиплагиат ушёл тот же ответ слово в слово
    (12:16 и 12:26), «Принято! Передала замечания исполнителю…» — дважды за минуту."""

    ANTIPLAGIAT = ("Антиплагиат клиент проверяет сам в системе своего вуза. Если процент будет ниже нужного — "
                   "поднимем его бесплатно до требуемого уровня")
    REWORDED = "Как и писала выше: проверка — в системе Вашего вуза, а если процент не хватит, поднимем бесплатно."
    QUESTION = "А антиплагиат кто проверяет?"

    def history(self, *replies):
        out = []
        for r in replies:
            out += [{"role": "user", "content": self.QUESTION}, {"role": "assistant", "content": r}]
        return out

    def test_detection(self):
        hist = self.history(self.ANTIPLAGIAT)
        self.assertEqual(agent._repeats_earlier_reply(self.ANTIPLAGIAT, hist), self.ANTIPLAGIAT)
        self.assertTrue(agent._repeats_earlier_reply(self.ANTIPLAGIAT.replace("—", "-") + "!", hist), "почти дословно")
        self.assertTrue(agent._repeats_earlier_reply("[эссе] " + self.ANTIPLAGIAT, hist), "метка заказа не мешает")
        self.assertIsNone(agent._repeats_earlier_reply(self.REWORDED, hist))
        self.assertIsNone(agent._repeats_earlier_reply("Хорошо, спасибо!", self.history("Хорошо, спасибо!")),
                          "короткие ответы законно повторяются")
        old = self.history(self.ANTIPLAGIAT) + self.history(*[f"Другой ответ номер {i}, достаточно длинный текст"
                                                              for i in range(agent.REPEAT_LOOKBACK)])
        self.assertIsNone(agent._repeats_earlier_reply(self.ANTIPLAGIAT, old), "дальше окна не смотрим")

    async def test_live_repeat_is_retried(self):
        self.seed("in_progress", history=self.history(self.ANTIPLAGIAT))
        event, _ = await self.run_turn(self.QUESTION, text_resp(self.ANTIPLAGIAT), text_resp(self.REWORDED))
        self.assertIn("повторяет", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [self.REWORDED])
        self.assertEqual([e["event"] for e in self.events()], ["repeat_nudge"])

    async def test_repeat_twice_goes_out_and_is_logged(self):
        self.seed("in_progress", history=self.history(self.ANTIPLAGIAT))
        event, session = await self.run_turn(self.QUESTION, text_resp(self.ANTIPLAGIAT), text_resp(self.ANTIPLAGIAT))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(event.sent, [self.ANTIPLAGIAT])
        self.assertFalse(session["paused"], "без эскалации")
        self.assertEqual([e["event"] for e in self.events()], ["repeat_nudge", "repeat_reply_sent"])

    async def test_new_reply_is_untouched(self):
        self.seed("in_progress", history=self.history(self.ANTIPLAGIAT))
        event, _ = await self.run_turn(self.QUESTION, text_resp(self.REWORDED))
        self.assertEqual(event.sent, [self.REWORDED])
        self.assertEqual(self.events(), [])

    def test_different_numbers_are_not_a_repeat(self):
        """issues.md #81, живой тест 2026-12-24: цена нового реферата сочтена повтором цены прежнего (отменённого)."""
        hist = [{"role": "assistant", "content": "Цена реферата — 1400 ₽. Подходит ли Вам эта цена?"}]
        self.assertIsNone(agent._repeats_earlier_reply("Цена реферата — 4500 ₽. Подходит ли Вам эта цена?", hist))
        self.assertTrue(agent._repeats_earlier_reply("Цена реферата — 1400 ₽. Подходит ли Вам эта цена?", hist),
                        "те же числа — по-прежнему повтор")

    def test_prompt_line_is_safe_to_copy(self):
        prompt = agent._static_system_prompt()
        self.assertNotIn("Оригинальность клиент проверяет", prompt)
        self.assertIn("Оригинальность Вы проверяете сами", prompt)


class DiscountOffer(GuardHarness):
    """issues.md #80, живой тест 2026-12-24: на «Ой, дороговато…» постоянному клиенту ушло «Понимаю. Могу
    предложить разовую скидку на первый заказ — пересчитаю цену?» — без вызова offer_decline_discount."""

    LIVE = "Понимаю. Могу предложить разовую скидку на первый заказ — пересчитаю цену?"
    GOOD = f"Понимаю. Это наша обычная цена — подходит ли Вам {BASE} ₽?"
    # «Ой, дороговато…» теперь сразу ведёт к вызову инструмента кодом (#83, DiscountToolByCode). Гард #80 —
    # на случай, когда модель предлагает скидку без сомнения клиента в цене.
    HESITATE = "Хм, надо подумать"

    def setUp(self):
        super().setUp()
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")

    def test_offers(self):
        for text in [self.LIVE, "Готова сделать Вам скидку 10%.",
                     "Скидку могу сделать небольшую.", "Предлагаю скидку 500 ₽."]:
            with self.subTest(text):
                self.assertTrue(agent._offers_discount(text))

    def test_not_offers(self):
        for text in [None, "", "К сожалению, на этот заказ скидку сделать не можем — это наша обычная цена.",
                     "Скидку на этот заказ сделать не могу.", "Скидки нет, это наша обычная цена.",
                     "Если порекомендуете нас знакомому — на ваш следующий заказ будет скидка.", self.GOOD,
                     "Понимаю! Давайте посмотрю, что можно сделать со скидкой"]:   # как в #69: не предложение
            with self.subTest(text):
                self.assertFalse(agent._offers_discount(text))

    async def test_live_offer_is_retried(self):
        event, session = await self.run_turn(self.HESITATE, text_resp(self.LIVE), text_resp(self.GOOD))
        self.assertIn("offer_decline_discount", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [self.GOOD], "самодельная скидка клиенту не ушла")
        self.assertEqual([e["event"] for e in self.events()], ["discount_offer_nudge"])
        self.assertEqual(session["price"], BASE)

    async def test_offer_twice_drops_the_sentence(self):
        event, session = await self.run_turn(self.HESITATE, text_resp(self.LIVE), text_resp(self.LIVE))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(event.sent, ["Понимаю."])
        self.assertFalse(session["paused"])
        self.assertEqual([e["event"] for e in self.events()], ["discount_offer_nudge", "discount_offer_stripped"])

    async def test_nothing_left_is_replaced_and_escalated(self):
        only = "Могу предложить скидку 10%."
        event, session = await self.run_turn(self.HESITATE, text_resp(only), text_resp(only))
        self.assertEqual(event.sent, [SAFE])
        self.assertTrue(session["paused"])

    async def test_after_a_refusing_tool_an_offer_is_still_caught(self):
        """issues.md #83: инструмент скидку не дал (повторный клиент) — предлагать её всё равно нельзя."""
        seed_old_discounted_order()
        reply = "Могу предложить скидку — пересчитаю цену."
        event, _ = await self.run_turn(self.HESITATE, tool_resp("offer_decline_discount"), text_resp(reply),
                                       text_resp(self.GOOD))
        self.assertIn("discount_offer_nudge", [e["event"] for e in self.events()])
        self.assertEqual(event.sent, [self.GOOD])

    async def test_old_order_discount_does_not_switch_it_off(self):
        """Ретест 2026-12-24: «Могу пересчитать со скидкой для первого заказа. Проверить?» ушло, потому что
        у давно сданного заказа в чате была скидка."""
        seed_old_discounted_order()
        retest = "Могу пересчитать со скидкой для первого заказа. Проверить?"
        self.assertTrue(agent._offers_discount(retest))
        event, _ = await self.run_turn(self.HESITATE, text_resp(retest), text_resp(self.GOOD))
        self.assertEqual(event.sent, [self.GOOD])
        self.assertEqual([e["event"] for e in self.events()], ["discount_offer_nudge"])

    async def test_a_real_discount_may_be_offered_back(self):
        db.save_order_state("irina-4242-1", discount_type="decline_offer")
        event, _ = await self.run_turn(self.HESITATE, text_resp(self.LIVE))
        self.assertEqual(event.sent, [self.LIVE])
        self.assertEqual(self.events(), [])


class DiscountToolByCode(GuardHarness):
    """issues.md #83: на сомнение в названной цене offer_decline_discount вызывает код, до модели. Живые тесты
    2026-12-24: модель на «Ой, дороговато…» трижды сама предлагала скидку вместо вызова инструмента."""

    HESITATE = "Ой, дороговато…"

    def setUp(self):
        super().setUp()
        self.seed("quoted", price=BASE, prepaid_amount=None, order_id="irina-4242-1")

    def test_doubts(self):
        for text in [self.HESITATE, "Ой, дороговато за реферат…", "А можно подешевле?", "Есть скидка?",
                     "Многовато для меня", "Не потяну такую сумму", "У меня бюджет 8000 рублей"]:
            with self.subTest(text):
                self.assertTrue(agent._doubts_price(text))
        for text in [None, "", "Хорошо, подходит. Как оплатить?", "Недорого, беру", "Без скидки нормально",
                     "Дороговато, но давайте оплачу", "Когда будет готово?", "Хм, надо подумать"]:
            with self.subTest(text):
                self.assertFalse(agent._doubts_price(text))

    async def test_new_client_gets_the_tool_result_before_the_model_writes(self):
        reply = "Понимаю! Могу сделать скидку 10% на первый заказ."
        event, session = await self.run_turn(self.HESITATE, text_resp(reply))
        self.assertEqual(len(self.calls), 1, "одного вызова модели хватает")
        self.assertIn('"discount_amount"', self.calls[0]["last_tool"], "результат инструмента модель видит сразу")
        self.assertEqual(session["status"], "discount_offered")
        self.assertEqual(session["discount_type"], "decline_offer")
        self.assertLess(session["price"], BASE)
        self.assertEqual(event.sent, [reply], "скидка записана кодом — о ней можно говорить")
        self.assertEqual([e["event"] for e in self.events()], ["discount_tool_by_code"])

    async def test_returning_client_is_refused_and_an_offer_is_caught(self):
        seed_old_discounted_order()
        offer = "Понимаю. Могу предложить разовую скидку на первый заказ — пересчитаю цену?"
        good = f"Это наша обычная цена — {BASE} ₽."
        event, session = await self.run_turn(self.HESITATE, text_resp(offer), text_resp(good))
        self.assertIn("Скидки по этому заказу нет", self.calls[0]["last_tool"])
        self.assertEqual(session["status"], "discount_offered")
        self.assertEqual(session["price"], BASE)
        self.assertEqual(event.sent, [good])
        self.assertEqual([e["event"] for e in self.events()], ["discount_tool_by_code", "discount_offer_nudge"])

    async def test_agreement_is_not_a_doubt(self):
        reply = "Хорошо, договорились"
        event, session = await self.run_turn("Дороговато, но давайте оплачу", text_resp(reply))
        self.assertNotIn("discount_tool_by_code", [e["event"] for e in self.events()])
        self.assertEqual(session["status"], "quoted")

    async def test_only_at_the_quoted_stage(self):
        db.save_order_state("irina-4242-1", status="discount_offered")
        reply = f"Понимаю. Цена остаётся {BASE} ₽."
        event, session = await self.run_turn(self.HESITATE, text_resp(reply))
        self.assertNotIn("discount_tool_by_code", [e["event"] for e in self.events()])
        self.assertEqual(self.calls[0]["last_tool"], "")


class QuoteBeforePrepayment(GuardHarness):
    """issues.md #84, живой тест 2026-12-24 22:53: на заказ со всеми данными клиент получил сразу «Предоплата
    …: 800 ₽ / Реквизиты…» — без итоговой цены и без своего согласия. Модель написала цену, предоплату и
    реквизиты одним сообщением; гард реквизитов (#43) велел вызвать request_prepayment, и заказ ушёл в
    ожидание предоплаты на том же ходу, где цена только появилась."""

    ORDER = "Здравствуйте! Нужна курсовая, все данные выше"
    LIVE = f"Стоимость курсовой — {BASE} ₽\n\nПредоплата: {PREPAY} ₽\n\nРеквизиты:\nТестбанк, +7 999 000-11-22, Тестова Т."
    PAGES = agent._assumed_pages(calculate_price(discount_type="none", **agent._price_kwargs(FULL)))
    QUOTE = f"Стоимость курсовой — {BASE} ₽ из расчёта {PAGES} страниц"   # объём подставлен — называем (#33)

    async def run_turn(self, client_text, *responses):
        with mock.patch.dict(os.environ, ENV):
            return await super().run_turn(client_text, *responses)

    def setUp(self):
        super().setUp()
        self.seed("collecting", price=None, prepaid_amount=None)

    async def test_live_turn_gives_the_price_and_waits(self):
        event, session = await self.run_turn(
            self.ORDER, tool_resp("calculate_price"), tool_resp("save_order"), text_resp(self.LIVE),
            text_resp(self.QUOTE))
        self.assertIn("Клиент ещё не видел цену", self.calls[3]["last_user"])
        self.assertNotIn("вызови request_prepayment прямо сейчас", self.calls[3]["last_user"])
        self.assertEqual(event.sent, [self.QUOTE], "клиент видит цену, а не реквизиты")
        self.assertEqual(session["status"], "quoted")
        self.assertIsNone(session["prepaid_amount"])

    async def test_prepayment_on_the_quote_turn_is_refused(self):
        event, session = await self.run_turn(
            self.ORDER, tool_resp("calculate_price"), tool_resp("save_order"), tool_resp("request_prepayment"),
            text_resp(self.QUOTE))
        self.assertIn("Клиент ещё не видел цену", self.calls[3]["last_tool"])
        self.assertEqual(event.sent, [self.QUOTE])
        self.assertEqual(session["status"], "quoted")
        self.assertIsNone(session["prepaid_amount"])
        self.assertIn("prepayment_before_quote", [e["event"] for e in self.events()])

    async def test_agreement_on_the_next_turn_goes_through(self):
        db.save_session("irina", FakeEvent.chat_id, messages=[], collected=FULL, greeted=True, done=False,
                        status="quoted", price=BASE, prepaid_amount=None, saved=True)
        event, session = await self.run_turn(
            "Хорошо, подходит", tool_resp("request_prepayment"), text_resp(GOOD_REQUISITES))
        self.assertEqual(session["status"], "awaiting_prepayment")
        self.assertEqual(event.sent, [GOOD_REQUISITES])
        self.assertNotIn("prepayment_before_quote", [e["event"] for e in self.events()])


if __name__ == "__main__":
    unittest.main()
