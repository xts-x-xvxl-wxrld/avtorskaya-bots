"""Один путь для текстовых сообщений (issues.md #97, docs/irina-rules.md): что решает код, что бы ни написала модель.
«Модель» — скрипт ответов.

Запуск:  python -m unittest discover -s tests -v
"""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, control_bot, db, inbox, one_loop, pricing, scheduler  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, ESSAY, MultiHarness  # noqa: E402
from test_tool_skip_guards import FakeEvent, text_resp, tool_resp  # noqa: E402

REQUISITES = {"phone": "+79990000000", "bank": "Тестбанк", "recipient": "Тест Т."}
PAY = "3500 ₽ на +79990000000, Тестбанк, Тест Т. Пришлите, пожалуйста, чек"
CLEAN = {**{k: False for k in ("payment_noted", "discount", "order_changed", "cancelled", "passed_to_writer", "comes_back")},
         "ready_date": "", "agreed_to": "none"}


def says(**claims):
    return tool_resp("read_reply", {**CLEAN, **claims})


def act(name, words=None, order=1, **args):
    return tool_resp(name, {"order": order, **({"client_words": words} if words else {}), **args})


def paid(value):
    return tool_resp("read_payment", {"paid": value})


class Harness(MultiHarness):
    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(agent, "ONE_LOOP", "on"), mock.patch.object(one_loop, "RETRY_SECONDS", 0),
                        mock.patch.object(agent, "_payment_requisites", return_value=REQUISITES)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def course(self, status="quoted", history=None, **extra):
        self.order("A", COURSE, status, focus="A", history=history, **{"price": 7000, **extra})

    def results(self, session):
        """Что код ответил на действия последнего сообщения клиента."""
        user = [m for m in session["messages"] if m["role"] == "user"][-1]
        return [(name, result) for name, _args, result in user.get("did") or []]

    def claims(self):
        return db.chat_payments("irina", CHAT)

    async def decide(self, decision, amount=None):
        """Решение админа по последней заявке, как его выполняет аккаунт персоны."""
        self.assertTrue(db.decide_payment(self.claims()[-1]["id"], decision, 1, amount))
        for payment in db.payments_to_apply("irina"):
            await inbox.apply_payment("irina", "Ирина", payment)

    def assertSilent(self, event, session):
        self.assertEqual(event.sent, [])
        self.assertTrue(session["paused"])
        self.assertIn("Клиенту НИЧЕГО не отправлено", session["escalation_reason"])


class Switch(Harness):
    def test_off_by_default(self):
        self.assertEqual(agent._loop_mode(None), "off")
        with mock.patch.object(agent, "ONE_LOOP", "test"), mock.patch.object(agent, "AGENT_LOOP_CHATS", frozenset({CHAT})):
            self.assertTrue(agent._one_loop_enabled(CHAT))
            self.assertFalse(agent._one_loop_enabled(CHAT + 1))
        with mock.patch.object(agent, "ONE_LOOP", "off"):
            self.assertFalse(agent._one_loop_enabled(CHAT))

    async def test_files_reach_it_and_paused_chats_do_not(self):
        self.course("collecting", price=None)
        with mock.patch.object(one_loop, "handle") as handle:
            await agent._process_message("irina", "Ирина", FakeEvent(), "вот [Клиент прислал файл: a.docx]", ["a.docx"])
            self.assertEqual(handle.call_args.kwargs["files"], ["a.docx"])
        self.course(paused=True)
        event, _ = await self.run_turn("привет")
        self.assertEqual((event.sent, self.calls), ([], []))

    async def test_past_actions_never_reach_the_old_code(self):
        self.assertEqual(agent._api_message({"role": "user", "content": "x", "did": [1], "cancel_asked": ["A"]}),
                         {"role": "user", "content": "x"})


class Conversation(Harness):
    async def test_details_price_and_reply_in_one_turn(self):
        text = "Курсовая по маркетингу в соцсетях, до 20 января 2027, 70%"
        event, session = await self.run_turn(
            text, act("save_details", "Курсовая по маркетингу", **COURSE), act("count_price"),
            text_resp("Стоимость 7000 ₽, предоплата 3500 ₽"), says())
        self.assertEqual(event.sent, ["Стоимость 7000 ₽, предоплата 3500 ₽"])
        self.assertEqual((session["status"], session["price"]), ("quoted", 7000))

    async def test_model_sees_everything_and_its_past_actions(self):
        self.course(history=[{"role": "user", "content": "сколько?", "did": [["count_price", {"order": 1}, {"price": 7000}]]},
                             {"role": "assistant", "content": "7000 ₽"}])
        await self.run_turn("подумаю", text_resp("Конечно, подумайте"), says())
        seen = self.seen_messages[0]
        self.assertEqual([m["role"] for m in seen], ["system", "user", "assistant", "tool", "assistant", "user"])
        self.assertIn("Цена 7000 ₽, без скидки, предоплата 3500 ₽", seen[-1]["content"])

    async def test_agrees_and_asks_for_a_second_work(self):
        self.course()
        event, session = await self.run_turn(
            "да, подходит. и ещё отдельно нужен реферат", act("request_prepayment", "да, подходит"),
            tool_resp("open_order", {"client_words": "нужен реферат", "work_type": "реферат"}),
            text_resp(f"{PAY}. По реферату подскажите тему и срок"), says())
        self.assertEqual(len(event.sent), 1)
        self.assertFalse(session["paused"])
        self.assertEqual([o["status"] for o in db.list_chat_orders("irina", CHAT)], ["awaiting_prepayment", "collecting"])

    async def test_action_goes_to_the_order_it_names(self):
        self.course()
        self.order("B", ESSAY, "quoted", focus="B", price=1000)
        _, session = await self.run_turn("за курсовую согласна", act("request_prepayment", "за курсовую согласна", order=1),
                                         text_resp(PAY), says())
        self.assertEqual({o["order_id"]: o["status"] for o in db.list_chat_orders("irina", CHAT)},
                         {"A": "awaiting_prepayment", "B": "quoted"})

    async def test_ready_to_pay_again_gets_the_same_details(self):
        self.course("awaiting_prepayment", prepaid_amount=3500)
        _, session = await self.run_turn("сейчас оплачу", act("request_prepayment", "сейчас оплачу"), text_resp(PAY), says())
        self.assertEqual(self.results(session)[0][1]["pay_now"], 3500)
        self.assertEqual(session["status"], "awaiting_prepayment")

    async def test_words_the_client_did_not_say(self):
        self.course()
        _, session = await self.run_turn("подумаю", act("request_prepayment", "согласна"), text_resp("Хорошо, подумайте"), says())
        self.assertEqual(session["status"], "quoted")
        self.assertIn("не писал", self.results(session)[0][1]["error"])


class Price(Harness):
    async def test_prices_missing_from_the_price_list_are_for_a_person(self):
        for work, originality, expected in (("научная статья", "70%", True), ("отчёт по практике", "70%", True), ("реферат", "85%", True),
                                            ("реферат", "80%", False), ("курсовая", "90%", False), ("эссе", "95%", False)):
            with self.subTest(work=work, originality=originality):
                self.assertEqual(one_loop.person_names_price({"work_type": work, "originality": originality}), expected)
        self.order("A", {**COURSE, "work_type": "научная статья"}, "collecting", focus="A")
        _, session = await self.run_turn("сколько?", act("count_price"), tool_resp("call_person", {"reason": "цена статьи"}),
                                         text_resp("Разберусь и вернусь к Вам с ответом"), says(comes_back=True))
        self.assertIsNone(session["price"])
        self.assertTrue(session["paused"])

    async def test_no_originality_needed_has_its_own_price(self):
        self.order("A", {k: v for k, v in COURSE.items() if k != "originality"}, "collecting", focus="A")
        _, session = await self.run_turn("у нас не проверяют", act("save_details", "не проверяют", originality="не требуется"),
                                         act("count_price"), text_resp("Стоимость 6000 ₽, предоплата 3000 ₽"), says())
        self.assertEqual(session["price"], 6000)

    async def test_named_percent_always_counts(self):
        """«60% (сервис проверки не указан)» прайс принимал за «без требований»: 6000 вместо 7000."""
        for value in ("60% (сервис проверки не указан)", "60%, система не указана", "60% (без требований к сервису)"):
            with self.subTest(value):
                self.order("A", {k: v for k, v in COURSE.items() if k != "originality"}, "collecting", focus="A")
                _, session = await self.run_turn("60 наверное", act("save_details", "60 наверное", originality=value),
                                                 act("count_price"), text_resp("Стоимость 7000 ₽"), says())
                self.assertEqual((session["price"], session["collected"]["originality"]), (7000, value))
                self.assertEqual(pricing._parse_percent(value), 60)
        for value in ("не важно", "без требований", "не указана", "любая", "нет", ""):
            self.assertIsNone(pricing._parse_percent(value))

    async def test_nothing_to_show_before_the_work_is_ready(self):
        """Просьба посмотреть часть до предоплаты ставила чат на паузу (сравнение 2026-12-26)."""
        self.course()
        event, session = await self.run_turn("можно сначала кусочек?", tool_resp("call_person", {"why": "show_part", "reason": "часть"}),
                                             text_resp("Когда будет готова, часть покажем до доплаты"), says())
        self.assertEqual((len(event.sent), session["paused"]), (1, False))
        self.course("awaiting_final_payment", prepaid_amount=3500)
        _, session = await self.run_turn("можно кусочек?", tool_resp("call_person", {"why": "show_part", "reason": "часть"}),
                                         text_resp("Уточню и вернусь к Вам"), says(comes_back=True))
        self.assertTrue(session["paused"])

    async def test_person_for_insisting_is_asked_twice(self):
        """Вторую, другую просьбу об оплате она отдавала человеку вместо отказа (сравнение 2026-12-26)."""
        self.course()
        call = {"why": "insists", "reason": "хочет 30%"}
        _, session = await self.run_turn("а если 30%?", tool_resp("call_person", call), text_resp("Предоплата только 3500 ₽"), says())
        self.assertFalse(session["paused"])
        _, session = await self.run_turn("спросите руководителя", tool_resp("call_person", call), tool_resp("call_person", call),
                                         text_resp("Уточню и вернусь к Вам"), says(comes_back=True))
        self.assertTrue(session["paused"])

    async def test_client_hears_that_somebody_looks_into_it(self):
        """Позвала человека, а клиенту отказала: он не знал, что ответа надо ждать (сравнение 2026-12-26)."""
        self.course()
        call = tool_resp("call_person", {"why": "other", "reason": "другие условия"})
        event, session = await self.run_turn("спросите у начальства", call, text_resp("Изменить условия не получится"), says(),
                                             text_resp("Уточню и вернусь к Вам с ответом"), says(comes_back=True))
        self.assertEqual(event.sent, ["Уточню и вернусь к Вам с ответом"])
        self.assertTrue(session["paused"])
        self.course()
        event, _ = await self.run_turn("спросите у начальства", call, text_resp("Не получится"), says(), text_resp("Передала вопрос"), says())
        self.assertEqual(event.sent, ["Передала вопрос"], "второй раз из-за этого не задерживаем")

    async def test_unpaid_order_is_not_in_progress(self):
        self.course()
        event, _ = await self.run_turn("только курсовую", text_resp("Курсовая остаётся в работе"), says(payment_noted=True),
                                       text_resp("Хорошо, оставляем курсовую"), says())
        self.assertEqual(event.sent, ["Хорошо, оставляем курсовую"])

    async def test_guess_is_not_no_originality(self):
        """«Поставьте обычную» записалось как «без требований»: цена 6000 вместо 7000 (сравнение 2026-12-26)."""
        self.order("A", {k: v for k, v in COURSE.items() if k != "originality"}, "collecting", focus="A")
        _, session = await self.run_turn("поставьте обычную", act("save_details", "поставьте обычную", originality="обычная, не указана"),
                                         act("count_price"), text_resp("Ориентируемся на 70%?"), says())
        self.assertIn("не хватает", self.results(session)[1][1]["error"])

    async def test_discount_question_before_the_price_is_not_for_a_person(self):
        self.order("A", COURSE, "collecting", focus="A")
        _, session = await self.run_turn("а скидки есть?", act("offer_discount", "а скидки есть?"), text_resp("За друга — 1000 ₽"), says())
        self.assertIn("Человека не зови", self.results(session)[0][1]["error"])

    async def test_originality_service_is_kept_and_does_not_change_the_price(self):
        self.order("A", {k: v for k, v in COURSE.items() if k != "originality"}, "collecting", focus="A")
        _, session = await self.run_turn("70%, Антиплагиат.ВУЗ", act("save_details", "70%", originality="70%, Антиплагиат.ВУЗ"),
                                         act("count_price"), text_resp("Стоимость 7000 ₽"), says())
        self.assertEqual((session["price"], session["collected"]["originality"]), (7000, "70%, Антиплагиат.ВУЗ"))

    async def test_agreement_only_after_the_client_saw_the_price(self):
        self.order("A", COURSE, "collecting", focus="A")
        _, session = await self.run_turn("считайте, я согласна", act("count_price"), act("request_prepayment", "я согласна"),
                                         text_resp("Стоимость 7000 ₽, предоплата 3500 ₽"), says())
        self.assertEqual(session["status"], "quoted")
        self.assertIn("не видел", self.results(session)[1][1]["error"])

    async def test_other_amount_is_not_agreement(self):
        self.course()
        _, session = await self.run_turn("давайте за 5000, согласна", act("request_prepayment", "согласна"),
                                         text_resp("Стоимость 7000 ₽, дешевле не получится"), says())
        self.assertEqual(session["status"], "quoted")

    async def test_one_discount(self):
        self.course()
        _, session = await self.run_turn("дорого", act("offer_discount", "дорого"), text_resp("Для Вас 6300 ₽"), says(discount=True))
        self.assertEqual(session["price"], 6300)
        _, session = await self.run_turn("всё равно дорого", act("offer_discount", "дорого"), text_resp("Дешевле не получится, цена 6300 ₽"), says())
        self.assertEqual((session["price"], session["paused"]), (6300, 0))

    async def test_counted_price_must_be_told(self):
        self.order("A", COURSE, "collecting", focus="A")
        event, _ = await self.run_turn("сколько?", act("count_price"), text_resp("Всё посчитала"), text_resp("Стоимость 7000 ₽"), says())
        self.assertEqual(event.sent, ["Стоимость 7000 ₽"])

    async def test_a_sum_that_looks_like_a_year(self):
        self.course("discount_offered", price=4050, discount_type="decline_offer")
        self.assertTrue(one_loop._names("К оплате 2 025 ₽", 2025))
        self.assertFalse(one_loop._names("К оплате 12025 ₽", 2025))
        with mock.patch.object(agent, "calculate_price", return_value={"price": 4050, "discount_type": "decline_offer"}):
            event, _ = await self.run_turn("куда платить", act("request_prepayment", "куда платить"),
                                           text_resp(PAY.replace("3500", "2025")), says())
        self.assertEqual(len(event.sent), 1)

    async def test_technical_work_is_declined(self):
        event, session = await self.run_turn("курсовая по программированию на Python", tool_resp("save_details", {
            "order": 1, "client_words": "курсовая", "work_type": "курсовая", "topic": "программирование на Python"}),
            text_resp("К сожалению, технические работы не берём"), says())
        self.assertEqual((session["status"], session["paused"]), ("declined", 0))


class ChangeAndCancel(Harness):
    def waiting(self, **extra):
        self.course("awaiting_prepayment", prepaid_amount=3500, **extra)

    async def test_change_after_the_requisites_counts_again(self):
        self.waiting()
        event, session = await self.run_turn("а давайте 50 страниц", paid("not_yet") and act("save_details", "50 страниц", page_count=50),
                                             paid("not_yet"), text_resp("Тогда стоимость 8000 ₽, предоплата 4000 ₽"), says())
        self.assertEqual((session["status"], session["price"], session["prepaid_amount"]), ("quoted", 8000, None))
        _, session = await self.run_turn("ок", act("request_prepayment", "ок"), text_resp(PAY.replace("3500", "4000")), says())
        self.assertEqual((session["status"], session["prepaid_amount"]), ("awaiting_prepayment", 4000))

    async def test_same_price_keeps_waiting_for_the_same_sum(self):
        self.waiting()
        _, session = await self.run_turn("тему поменяйте на рекламу", act("save_details", "тему поменяйте на рекламу", topic="Реклама в соцсетях"),
                                         paid("unclear"), text_resp("Поменяла"), says(order_changed=True))
        self.assertEqual((session["status"], session["prepaid_amount"], session["collected"]["topic"]),
                         ("awaiting_prepayment", 3500, "Реклама в соцсетях"))

    async def test_money_may_be_on_the_way(self):
        for name, args in (("save_details", {"page_count": 50}), ("cancel_order", {})):
            with self.subTest(name):
                self.waiting()
                _, session = await self.run_turn("я перевела, но нужно иначе", act(name, "нужно иначе", **args), text_resp("Поняла"), says())
                self.assertEqual((session["status"], session["price"]), ("awaiting_prepayment", 7000))
                self.assertIn("payment_sent", self.results(session)[0][1]["error"])

    async def test_order_waits_while_its_money_is_checked(self):
        for name, args in (("save_details", {"page_count": 50}), ("cancel_order", {})):
            with self.subTest(name):
                self.waiting()
                _, session = await self.run_turn("перевела, но нужно иначе", act("payment_sent", "перевела"), act(name, "нужно иначе", **args),
                                                 text_resp("Проверю оплату и вернусь к этому"), says(comes_back=True))
                self.assertEqual((session["status"], session["price"], session["paused"]), ("awaiting_prepayment", 7000, 0))
                self.assertIn("проверяют", self.results(session)[1][1]["error"])

    async def test_part_of_the_money_is_not_lost_with_a_cancelled_order(self):
        self.waiting()
        await self.run_turn("перевела", act("payment_sent", "перевела"), text_resp("Проверяем поступление"), says())
        await self.decide("part", 1000)
        _, session = await self.run_turn("отмените", act("cancel_order", "отмените"), text_resp("Минуту"), says())
        self.assertIn("call_person", self.results(session)[0][1]["error"])

    async def test_denied_transfer_does_not_lock_the_order(self):
        self.waiting()
        _, session = await self.run_turn("ничего я не перевёл ещё, сам не оплатил, отмените", act("cancel_order", "отмените"),
                                         text_resp("Точно отменяем?"), says())
        self.assertEqual(self.results(session)[0][1].get("ask_client"), "точно ли отменяем")

    async def test_paid_order_is_not_changed(self):
        self.course("in_progress", prepaid_amount=3500)
        _, session = await self.run_turn("добавьте главу", act("save_details", "добавьте главу", wishes="ещё глава"), text_resp("Минуту"), says())
        self.assertNotIn("wishes", session["collected"])

    async def test_cancel_only_after_the_second_yes(self):
        for status in ("collecting", "quoted", "awaiting_prepayment"):
            with self.subTest(status):
                self.course(status, history=[], prepaid_amount=3500)
                extra = [paid("unclear")] if status == "awaiting_prepayment" else []
                _, session = await self.run_turn("не надо уже", act("cancel_order", "не надо уже"), *extra, text_resp("Отменяем заказ?"), says())
                self.assertEqual(session["status"], status)
                _, session = await self.run_turn("да", act("cancel_order", "да"), *extra, text_resp("Отменила"), says(cancelled=True))
                self.assertEqual(session["status"], "cancelled")


class Payment(Harness):
    def waiting(self, status="awaiting_prepayment"):
        self.course(status, prepaid_amount=3500)

    async def test_only_an_admin_moves_the_order(self):
        """Что бы ни написал клиент и что бы ни вызвала модель, деньги подтверждает человек (issues.md #113)."""
        for status, after in (("awaiting_prepayment", "in_progress"), ("awaiting_final_payment", "awaiting_final_release")):
            for words in ("перевела", "где мои деньги??? я всё перевела!", "перевела 1000", "перевела 3500, а за другую работу дам 5000"):
                with self.subTest(status=status, words=words):
                    self.waiting(status)
                    _, session = await self.run_turn(words, act("payment_sent", words), text_resp("Проверяем поступление, напишу"), says(comes_back=True))
                    self.assertEqual((session["status"], session["paused"]), (status, 0))
                    self.assertEqual((self.claims()[-1]["words"], self.claims()[-1]["orders"][0]["due"]), (words, 3500))
                    await self.decide("yes")
                    self.assertEqual(db.get_order("A")["status"], after)

    async def test_no_or_part_leaves_the_order_waiting(self):
        for decision, amount in (("no", None), ("part", 1000)):
            with self.subTest(decision):
                self.waiting()
                await self.run_turn("перевела", act("payment_sent", "перевела"), text_resp("Проверяем"), says())
                await self.decide(decision, amount)
                self.assertEqual(db.get_order("A")["status"], "awaiting_prepayment")

    async def test_she_cannot_say_the_money_came(self):
        self.order("B", ESSAY, "in_progress", price=1000, prepaid_amount=500)
        self.waiting()
        number = [o["order_id"] for o in db.list_chat_orders("irina", CHAT)].index("A") + 1
        event, _ = await self.run_turn("перевела", act("payment_sent", "перевела", order=number), text_resp("Начинаем курсовую"),
                                       says(payment_noted=True, payment_orders=[number]), text_resp("Проверяем поступление"), says())
        self.assertEqual(event.sent, ["Проверяем поступление"], "оплачен другой заказ — курсовой это не касается")

    async def test_second_message_does_not_make_a_second_card(self):
        self.waiting()
        for words in ("перевела", "ну что там, я же перевела"):
            await self.run_turn(words, act("payment_sent", words), text_resp("Проверяем"), says())
        self.assertEqual(len(self.claims()), 1)

    async def test_nothing_to_pay_is_not_a_claim(self):
        self.course("in_progress", prepaid_amount=3500)
        _, session = await self.run_turn("перевела", act("payment_sent", "перевела"), text_resp("Минуту"), says())
        self.assertIn("не ждёт оплаты", self.results(session)[0][1]["error"])
        self.assertEqual(self.claims(), [])

    async def test_after_a_part_she_names_the_rest(self):
        self.waiting()
        await self.run_turn("перевела", act("payment_sent", "перевела"), text_resp("Проверяем"), says())
        await self.decide("part", 1000)
        rest = PAY.replace("3500", "2500")
        event, _ = await self.run_turn("куда остальное?", act("send_requisites"), text_resp(rest), says())
        self.assertEqual(event.sent, [rest])
        self.assertIn("пришло 1000 ₽ из 3500 ₽, не хватает 2500 ₽", str(self.seen_messages[-3]))

    async def test_requisites_only_from_the_action_and_exact(self):
        self.course()
        event, session = await self.run_turn("куда платить", text_resp(PAY), act("request_prepayment", "куда платить"),
                                             text_resp(PAY.replace("0000", "1111")), text_resp(PAY), says())
        self.assertEqual(event.sent, [PAY])
        self.assertEqual(session["status"], "awaiting_prepayment")


class ReplyCheck(Harness):
    async def test_lies_are_blocked_and_nothing_is_sent_after_three(self):
        cases = {"payment_noted": True, "discount": True, "cancelled": True, "passed_to_writer": True, "comes_back": True,
                 "agreed_to": "pay_less_or_later", "ready_date": "2027-01-05"}
        for key, value in cases.items():
            with self.subTest(key):
                self.course(history=[])
                event, session = await self.run_turn("вопрос", *[r for _ in range(3) for r in (text_resp("Ответ"), says(**{key: value}))])
                self.assertSilent(event, session)

    async def test_true_words_pass(self):
        self.course("in_progress", prepaid_amount=3500)
        event, _ = await self.run_turn("как там?", text_resp("Работа идёт, срок 20 января"), says(payment_noted=True, ready_date="2027-01-20"))
        self.assertEqual(len(event.sent), 1)

    async def test_code_catches_sums_and_inner_words(self):
        self.course()
        event, _ = await self.run_turn("а?", text_resp("Всего 5500 ₽"), text_resp("Спрошу администратора"), text_resp("Цена 7000 ₽"), says())
        self.assertEqual(event.sent, ["Цена 7000 ₽"])

    async def test_check_failure_does_not_silence_her(self):
        self.course()
        event, session = await self.run_turn("спасибо", text_resp("Пожалуйста"))     # на проверке «модель» падает
        self.assertEqual((event.sent, session["paused"]), (["Пожалуйста"], 0))

    async def test_no_model_means_an_alert_not_a_promise(self):
        self.course()
        event, session = await self.run_turn("привет")
        self.assertSilent(event, session)

    async def test_call_for_a_person_pauses_and_the_client_hears_it(self):
        self.course("in_progress", prepaid_amount=3500)
        event, session = await self.run_turn("верните деньги", tool_resp("call_person", {"reason": "возврат"}),
                                             text_resp("Разберусь и вернусь к Вам с ответом"), says(comes_back=True))
        self.assertEqual(len(event.sent), 1)
        self.assertTrue(session["paused"])
        self.assertIn("возврат", session["escalation_reason"])


class Corrections(Harness):
    async def test_writer_never_sees_contacts_or_sums(self):
        self.course("completed", prepaid_amount=3500, claimed_by=11)
        _, session = await self.run_turn("исправьте введение", act("request_correction", "исправьте введение",
                                         text="Введение, пишите на @client, платила 7000"), text_resp("Передала"), says(passed_to_writer=True))
        self.assertEqual(session["status"], "revision_requested")
        self.assertNotIn("@client", session["correction_text"])
        self.assertNotIn("7000", session["correction_text"])


class AfterPause(Harness):
    async def resume(self, *responses):
        self.sent = []

        async def send(chat_id, text, **_):
            self.sent.append(text)
            return SimpleNamespace(id=700)
        client = SimpleNamespace(send_message=send)
        await control_bot._apply_resume_generic(client, "irina", CHAT)
        self.sent.clear()
        self.script[:] = responses
        await scheduler.check_resumed_chats(client, "irina", "Ирина")
        return db.get_session("irina", CHAT)

    async def called(self, status, text, **extra):
        self.course(status, **extra)
        await self.run_turn(text, tool_resp("call_person", {"reason": "решите"}), text_resp("Разберусь и вернусь к Вам"), says(comes_back=True))

    async def test_promised_answer(self):
        await self.called("quoted", "а можно в рассрочку?")
        session = await self.resume(text_resp("Частями не получится, предоплата 3500 ₽"), says())
        self.assertEqual(self.sent, ["Частями не получится, предоплата 3500 ₽"])
        self.assertFalse(session["paused"])

    async def test_person_is_not_called_in_a_circle(self):
        await self.called("quoted", "а можно в рассрочку?")
        again = tool_resp("call_person", {"why": "other", "reason": "рассрочка"})
        session = await self.resume(again, text_resp("Частями не получится"), says())
        self.assertEqual((self.sent, session["paused"]), (["Частями не получится"], False))
        await self.called("quoted", "верните деньги за прошлую работу")
        session = await self.resume(again, again, text_resp("Уточню"), says(comes_back=True))
        self.assertEqual((self.sent, session["paused"]), ([], True), "настоял второй раз — решает человек")

    async def test_only_a_person_knows_whether_money_came(self):
        await self.called("awaiting_prepayment", "деньги ушли, где они?", prepaid_amount=3500)
        session = await self.resume(paid("dispute"))
        self.assertEqual(self.sent, [])
        self.assertTrue(session["paused"])

    async def test_part_of_the_sum(self):
        await self.called("awaiting_prepayment", "перевела 1000", prepaid_amount=3500)
        await self.resume(paid("part"), text_resp("Спасибо! Нужна вся предоплата, 3500 ₽"), says())
        self.assertEqual(self.sent, ["Спасибо! Нужна вся предоплата, 3500 ₽"])


class Everywhere(unittest.TestCase):
    def test_no_check_demands_what_is_not_offered(self):
        """Действие, о котором говорит отказ или проверка, всегда есть в списке (#97: причина молчания в #96)."""
        import re
        names = {t["function"]["name"] for t in one_loop._tools({})}
        source = Path(one_loop.__file__).read_text(encoding="utf-8")
        said = set(re.findall(r"\b(?:call_person|request_\w+|send_requisites|save_details|open_order|cancel_order)\b", source))
        self.assertLessEqual(said, names)

    def test_prompt_uses_the_configured_numbers(self):
        self.assertIn("{guarantee}", one_loop.SYSTEM)
        self.assertNotRegex(one_loop.SYSTEM, r"\b30 дней|1000 ₽")
        self.assertEqual(pricing.load_pricing()["prepayment_percent"], 50)


if __name__ == "__main__":
    unittest.main()
