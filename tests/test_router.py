"""Офлайн-тесты маршрутизатора, шаг 1: новые заказы решает код по метке разбора (issues.md #53),
что исправляет #52 (неоплаченный расчёт эссе, клиент просит курсовую — модель пишет «Завожу новый
заказ» и ничего не открывает).

Таблица bot/router.py проверяется построчно (RouterTable), дальше — целые ходы через настоящий
_process_message: «модель» — скрипт ответов, первым идёт ответ разбора (classify_message).

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db, router  # noqa: E402
from test_multi_order_agent import CHAT, MultiHarness  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

PHILOSOPHY = {"work_type": "Эссе", "topic": "Свобода воли у Канта", "deadline": "2027-01-10",
              "originality": "60%", "page_count": 5, "wishes": "нет"}
SOCIOLOGY = {"work_type": "Эссе", "topic": "Социальные сети и одиночество", "deadline": "2027-01-12",
             "originality": "60%", "page_count": 4, "wishes": "нет"}
ESSAY_DRAFT = {"work_type": "Эссе", "topic": "Философия Канта"}

# Дословно из живого чата #52 (2026-12-16, 23:52)
LIVE_ASK = "Здравствуйте, можно заказать работу?"
LIVE_ASK_REPLY = ("Здравствуйте! Да, конечно. Вы хотите оформить новый заказ или речь про эссе по социологии, "
                  "которое мы уже обсудили?")
LIVE_COURSE = "Курсовая"

REFUSED = "Новые заказы открывает система"


def classify(intent):
    return tool_resp("classify_message", {"intent": intent})


def o(order_id, status, collected=None):
    return {"order_id": order_id, "status": status, "collected": collected or {}}


class RouterTable(unittest.TestCase):
    """По одному тесту на строку таблицы — пропущенная клетка становится упавшим тестом."""

    def test_new_order_opens_next_to_any_stage(self):
        for status in ("in_progress", "completed", "declined", "awaiting_prepayment", "quoted",
                       "discount_offered", "revision_requested"):
            with self.subTest(status):
                self.assertEqual(router.decide_new_order("new_order", [o("A", status, PHILOSOPHY)]).action,
                                 router.OPEN)

    def test_new_order_with_an_empty_order_uses_it(self):
        d = router.decide_new_order("new_order", [o("A", "quoted", SOCIOLOGY), o("B", "collecting")])
        self.assertEqual((d.action, d.target), (router.FOCUS_EMPTY, "B"))

    def test_new_order_next_to_an_order_being_collected_says_so(self):
        d = router.decide_new_order("new_order", [o("A", "collecting", ESSAY_DRAFT)])
        self.assertEqual((d.action, d.in_collecting, d.unpaid_quotes), (router.OPEN, ["A"], []))

    def test_new_order_next_to_an_unpaid_quote_asks_about_it(self):
        d = router.decide_new_order("new_order", [o("P", "completed", PHILOSOPHY), o("S", "quoted", SOCIOLOGY),
                                                  o("Q", "discount_offered", SOCIOLOGY)])
        self.assertEqual((d.action, d.unpaid_quotes), (router.OPEN, ["S", "Q"]))

    def test_replace_work_on_a_quote_asks(self):
        d = router.decide_new_order("replace_work", [o("S", "quoted", SOCIOLOGY)])
        self.assertEqual((d.action, d.unpaid_quotes), (router.ASK_REPLACE, ["S"]))

    def test_replace_work_without_a_quote_does_nothing(self):
        for status in ("collecting", "in_progress", "completed"):
            with self.subTest(status):
                self.assertEqual(router.decide_new_order("replace_work", [o("A", status, ESSAY_DRAFT)]).action,
                                 router.NONE)

    def test_other_labels_do_nothing(self):
        for intent in ("existing_order", "payment", "other", None, "мусор"):
            with self.subTest(intent):
                self.assertEqual(router.decide_new_order(intent, [o("S", "quoted", SOCIOLOGY)]).action, router.NONE)


class RouterHarness(MultiHarness):
    def setUp(self):
        super().setUp()
        self._router = agent.ROUTER_NEW_ORDERS
        agent.MESSAGE_INTENT = True        # GuardHarness выключает, его tearDown вернёт прежнее значение
        agent.ROUTER_NEW_ORDERS = True

    def tearDown(self):
        agent.ROUTER_NEW_ORDERS = self._router
        super().tearDown()

    def chat_52(self, history=None):
        """Чат из живого теста #52: эссе по философии сдано, эссе по социологии посчитано и не оплачено."""
        self.order("P", PHILOSOPHY, "completed", price=1500, prepaid_amount=750)
        self.order("S", SOCIOLOGY, "quoted", focus="S", price=1200, history=history)

    def intent_calls(self):
        return [m for m in self.seen_messages if m and m[0].get("content") == agent._INTENT_SYSTEM]

    def chat_calls(self):
        return [m for m in self.seen_messages if m and m[0].get("content") != agent._INTENT_SYSTEM]

    def chat_state(self, call=0) -> str:
        return self.chat_calls()[call][-1]["content"]

    def decisions(self):
        return [(e["intent"], e["action"]) for e in self.events() if e["event"] == "router_decision"]


class Live52(RouterHarness):
    """Живой тест #52 заново: теперь заказ открывает код, а модель только говорит об этом."""

    async def test_request_next_to_an_unpaid_quote_opens_the_new_order(self):
        self.chat_52()
        event, session = await self.run_turn(LIVE_ASK, classify("new_order"),
                                             text_resp("Здравствуйте! Какая работа нужна?"))
        self.assertNotIn(session["order_id"], ("P", "S"))
        self.assertEqual(session["status"], "collecting")
        s = db.get_order("S")
        self.assertEqual((s["status"], s["price"], s["collected"]), ("quoted", 1200, SOCIOLOGY), "расчёт не тронут")
        state = self.chat_state()
        self.assertIn("Только что (решение системы, уже выполнено)", state)
        self.assertIn("Клиенту об этом не сообщай", state)
        self.assertIn("цена уже названа, но не оплачена", state)
        self.assertIn("Социальные сети", state, "вопрос — про конкретный расчёт")
        self.assertIn("Текущая стадия заказа: collecting", state, "инструкция стадии — нового заказа, не quoted")
        self.assertEqual(self.decisions(), [("new_order", "open")])
        self.assertEqual([e["by"] for e in self.events() if e["event"] == "auto_new_order"], ["router"])

    async def test_course_answer_after_the_clarifying_question_opens_it_and_keeps_the_topic(self):
        history = [{"role": "user", "content": LIVE_ASK, "order": "S"},
                   {"role": "assistant", "content": LIVE_ASK_REPLY, "order": "S"}]
        self.chat_52(history)
        agent.FIELD_EXTRACTION = True
        event, session = await self.run_turn(LIVE_COURSE, classify("new_order"),
                                             tool_resp("update_order", {"work_type": "Курсовая"}),
                                             text_resp("Какая тема у курсовой?"))
        self.assertNotIn(session["order_id"], ("P", "S"))
        self.assertEqual(session["collected"].get("work_type"), "Курсовая", "вид работы — в новый заказ")
        self.assertEqual(db.get_order("S")["collected"], SOCIOLOGY, "в расчёт ничего не попало")
        request = self.intent_calls()[0][1]["content"]
        self.assertIn(LIVE_ASK_REPLY, request, "разбор видит вопрос менеджера")
        self.assertIn("стадия: " + agent._STATUS_HUMAN["quoted"], request)

    async def test_model_calling_start_new_order_too_does_not_open_a_second_one(self):
        self.chat_52()
        event, session = await self.run_turn(LIVE_ASK, classify("new_order"), tool_resp("start_new_order"),
                                             text_resp("Какая работа нужна?"))
        # сданное эссе по философии ушло в историю (_tool_start_new_order), остались расчёт и один новый
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2, "расчёт и ровно один новый заказ")
        self.assertIn("уже открыт системой", self.calls[-1]["last_tool"])

    async def test_static_system_prompt_is_unchanged(self):
        self.chat_52()
        await self.run_turn(LIVE_ASK, classify("new_order"), text_resp("Какая работа нужна?"))
        call = self.chat_calls()[0]
        self.assertEqual(call[0]["content"], agent._static_system_prompt(), "заметка — только в блоке состояния")
        self.assertNotIn("Только что", call[0]["content"])


class RouterKeepsTheOrder(RouterHarness):
    async def test_existing_order_or_other_opens_nothing(self):
        for intent in ("existing_order", "other", "payment"):
            with self.subTest(intent):
                self.chat_52()
                self.seen_messages.clear()
                event, session = await self.run_turn("А сколько страниц будет?", classify(intent),
                                                     text_resp("Четыре страницы"))
                self.assertEqual(session["order_id"], "S")
                self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2)
                self.assertNotIn("Только что", self.chat_state())

    async def test_model_cannot_open_an_order_the_router_did_not(self):
        self.chat_52()
        event, session = await self.run_turn(LIVE_COURSE, classify("existing_order"), tool_resp("start_new_order"),
                                             text_resp("Уточните, пожалуйста: курсовая — это отдельная работа?"))
        self.assertEqual(session["order_id"], "S")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2)
        self.assertIn(REFUSED, self.calls[-1]["last_tool"])
        self.assertEqual(event.sent, ["Уточните, пожалуйста: курсовая — это отдельная работа?"])

    async def test_replace_work_on_a_quote_asks_and_changes_nothing(self):
        self.chat_52()
        event, session = await self.run_turn("А можно вместо эссе курсовую?", classify("replace_work"),
                                             text_resp("Изменить этот заказ или оформить отдельный?"))
        self.assertEqual(session["order_id"], "S")
        self.assertEqual(db.get_order("S")["collected"], SOCIOLOGY)
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2)
        state = self.chat_state()
        self.assertIn("изменить этот заказ или оформить отдельный новый", state)
        self.assertEqual(self.decisions(), [("replace_work", "ask_replace")])


class RouterWhileCollecting(RouterHarness):
    """Вопрос 1 владельца: явная новая работа при заказе в сборе данных — открыть. Клиенту об этом не
    сообщать (решение владельца 2026-12-17, issues.md #59) — сразу спросить, чего не хватает."""

    async def test_clear_new_work_opens_a_separate_order_without_announcing_it(self):
        self.order("A", ESSAY_DRAFT, "collecting", focus="A")
        event, session = await self.run_turn("И ещё нужен реферат по истории", classify("new_order"),
                                             text_resp("Хорошо, реферат оформлю отдельным заказом. Какая тема?"))
        self.assertNotEqual(session["order_id"], "A")
        a = db.get_order("A")
        self.assertEqual((a["status"], a["collected"]), ("collecting", ESSAY_DRAFT), "эссе сохранено как было")
        state = self.chat_state()
        self.assertIn("Клиенту об этом не сообщай", state)
        self.assertNotIn("скажи клиенту", state)
        self.assertIn("остаётся как было", state, "модель знает, что эссе не трогали")

    async def test_details_of_the_order_being_collected_open_nothing(self):
        self.order("A", ESSAY_DRAFT, "collecting", focus="A")
        event, session = await self.run_turn("Срок — к пятнице", classify("existing_order"),
                                             text_resp("Записала. Какая оригинальность нужна?"))
        self.assertEqual(session["order_id"], "A")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)
        self.assertEqual(len(self.intent_calls()), 1, "при сборе данных разбор теперь идёт")

    async def test_new_order_when_an_empty_one_already_exists_switches_to_it(self):
        self.order("B", {}, "collecting")
        self.chat_52()
        event, session = await self.run_turn(LIVE_ASK, classify("new_order"), text_resp("Какая работа нужна?"))
        self.assertEqual(session["order_id"], "B")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 3, "второй пустой не появился")


class RouterIsNotCalled(RouterHarness):
    """Лишний вызов — лишние деньги и задержка: разбор только там, где есть что решать."""

    async def test_not_on_an_empty_order_in_focus(self):
        self.order("A", {}, "collecting", focus="A")
        await self.run_turn("Нужна курсовая", text_resp("Какая тема?"))
        self.assertEqual(self.intent_calls(), [])

    async def test_not_for_payment_claims(self):
        self.order("A", PHILOSOPHY, "awaiting_prepayment", focus="A", price=1500, prepaid_amount=750)
        await self.run_turn("Перевела предоплату", tool_resp("confirm_payment_sent"), text_resp("Спасибо!"))
        self.assertEqual(self.intent_calls(), [])

    async def test_not_for_remarks_on_a_delivered_work(self):
        self.order("A", PHILOSOPHY, "completed", focus="A", price=1500, prepaid_amount=750)
        await self.run_turn("Нужно исправить введение, есть замечания", text_resp("Поняла"))
        self.assertEqual(self.intent_calls(), [])

    async def test_remark_words_while_collecting_are_still_classified(self):
        # «добавьте» без сданной работы — не замечания, а детали; разбор нужен
        self.order("A", ESSAY_DRAFT, "collecting", focus="A")
        await self.run_turn("Добавьте ещё, что нужен список литературы", classify("existing_order"),
                            text_resp("Хорошо. Какой нужен срок?"))
        self.assertEqual(len(self.intent_calls()), 1)

    async def test_not_when_switched_off_and_the_quote_case_stays_as_before(self):
        agent.ROUTER_NEW_ORDERS = False
        self.chat_52()
        event, session = await self.run_turn(LIVE_ASK, text_resp("Вы хотите новый заказ?"))
        self.assertEqual(self.intent_calls(), [], "путь #51 при расчёте разбор не запускает")
        self.assertEqual(session["order_id"], "S")

    async def test_not_in_a_paused_chat(self):
        self.order("S", SOCIOLOGY, "quoted", focus="S", price=1200, paused=True)
        await self.run_turn(LIVE_ASK)
        self.assertEqual(self.intent_calls(), [])


class RouterFallback(RouterHarness):
    """Разбор не удался — ход как раньше: модель сама может открыть заказ."""

    async def test_broken_answer_leaves_start_new_order_to_the_model(self):
        for bad in (text_resp("new_order"), classify("что-то другое"), SimpleNamespace(choices=[])):
            with self.subTest(bad):
                for oid in [x["order_id"] for x in db.list_chat_orders("irina", CHAT)]:
                    db.archive_order("irina", CHAT, db.get_session("irina", CHAT, oid))
                self.chat_52()
                event, session = await self.run_turn(LIVE_ASK, bad, tool_resp("start_new_order"),
                                                     text_resp("Какая работа нужна?"))
                self.assertNotIn(session["order_id"], ("P", "S"))
                self.assertNotIn(REFUSED, self.calls[-1]["last_tool"])
                self.assertEqual(self.decisions(), [])


class RouterTableFreshOrder(unittest.TestCase):
    def test_new_order_while_a_fresh_order_is_collected_does_nothing(self):
        d = router.decide_new_order("new_order", [o("S", "quoted", SOCIOLOGY), o("C", "collecting", COURSE_NEW)],
                                    fresh_focus="C")
        self.assertEqual(d.action, router.NONE)

    def test_fresh_flag_only_counts_for_a_collecting_order(self):
        d = router.decide_new_order("new_order", [o("S", "quoted", SOCIOLOGY)], fresh_focus="S")
        self.assertEqual(d.action, router.OPEN)


COURSE_NEW = {"work_type": "курсовая", "topic": "Влияние цифрового маркетинга на поведение потребителей"}
# Дословно из живого теста 2026-12-17 (первый ход после выкладки шага 1)
LIVE17_ASK = "Мне нужна курсовая, отдельным заказом. Тема: влияние цифрового маркетинга на поведение потребителей"
LIVE17_REPLY = "Хорошо, новый заказ заведён\n\nПодскажите, к какому числу нужна курсовая"
LIVE17_DEADLINE = "к 25 декабря"


class Live17(RouterHarness):
    """Живой тест 2026-12-17: на ответ «к 25 декабря» код открыл второй заказ на ту же курсовую, а
    вопрос про неоплаченный расчёт модель пропустила."""

    def chat_after_first_turn(self, extra_client_msgs=0):
        self.order("P", PHILOSOPHY, "completed", price=1500, prepaid_amount=750)
        self.order("S", SOCIOLOGY, "quoted", price=1200)
        history = [{"role": "user", "content": LIVE_ASK, "order": "S"},
                   {"role": "assistant", "content": LIVE_ASK_REPLY, "order": "S"},
                   {"role": "user", "content": LIVE17_ASK, "order": "C"},
                   {"role": "assistant", "content": LIVE17_REPLY, "order": "C"}]
        for i in range(extra_client_msgs):
            history += [{"role": "user", "content": f"ответ {i}", "order": "C"},
                        {"role": "assistant", "content": "Записала. Что ещё?", "order": "C"}]
        self.order("C", COURSE_NEW, "collecting", focus="C", history=history)

    async def test_deadline_answer_does_not_open_a_second_order(self):
        self.chat_after_first_turn()
        event, session = await self.run_turn(LIVE17_DEADLINE, classify("new_order"), tool_resp("start_new_order"),
                                             text_resp("Поняла, ориентируемся на 25 декабря"))
        self.assertEqual(session["order_id"], "C")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 3, "философия, расчёт и одна курсовая")
        self.assertEqual(self.decisions(), [("new_order", "none")])
        self.assertIn(REFUSED, self.calls[-1]["last_tool"], "и модель второй заказ не открыла")

    async def test_after_the_fresh_window_clear_new_work_opens_again(self):
        self.chat_after_first_turn(extra_client_msgs=agent.FRESH_ORDER_CLIENT_MSGS)
        event, session = await self.run_turn("И ещё нужен реферат по истории, это отдельно", classify("new_order"),
                                             text_resp("Хорошо, реферат оформлю отдельно. Какая тема?"))
        self.assertNotIn(session["order_id"], ("P", "S", "C"))

    async def test_request_marks_the_order_in_focus(self):
        self.chat_after_first_turn()
        await self.run_turn(LIVE17_DEADLINE, classify("existing_order"), text_resp("Поняла. Какая оригинальность?"))
        request = self.intent_calls()[0][1]["content"]
        self.assertRegex(request, r"«курсовая».*сейчас разговор о нём")
        self.assertNotRegex(request, r"социальн[^\n]*сейчас разговор о нём")
        self.assertIn("только для ПОСЛЕДНЕГО сообщения", agent._INTENT_SYSTEM)


class Live17Evening(RouterHarness):
    """Живой тест 2026-12-17, 20:01 МСК (issues.md #59): заказ на курсовую с одним ответом клиента
    час спустя всё ещё считался «только что открытым», и явная просьба о реферате ничего не открыла —
    модель написала «Завожу новый заказ», и чат встал."""

    LIVE59_ASK = "Ещё нужен реферат по истории России, отдельным заказом"

    def chat_with_course_in_collecting(self):
        self.order("S", SOCIOLOGY, "quoted", price=1200)
        history = [{"role": "user", "content": LIVE_ASK, "order": "S"},
                   {"role": "assistant", "content": LIVE_ASK_REPLY, "order": "S"},
                   {"role": "user", "content": LIVE17_DEADLINE, "order": "C"},
                   {"role": "assistant", "content": "Поняла, ориентируемся на 25 декабря\n\n"
                                                     "Подскажите, какая требуется оригинальность работы", "order": "C"}]
        self.order("C", COURSE_NEW, "collecting", focus="C", history=history)

    async def test_clear_request_for_other_work_opens_an_order(self):
        self.chat_with_course_in_collecting()
        event, session = await self.run_turn(self.LIVE59_ASK, classify("new_order"),
                                             text_resp("Подскажите, к какому числу нужен реферат"))
        self.assertNotIn(session["order_id"], ("S", "C"))
        self.assertEqual(self.decisions(), [("new_order", "open")])
        self.assertEqual(db.get_order("C")["collected"], COURSE_NEW, "курсовая как была")
        self.assertTrue(event.sent[0].endswith("Вам ещё актуален?"), "и вопрос про расчёт эссе")

    async def test_same_kind_of_work_still_stays_on_the_fresh_order(self):
        self.chat_with_course_in_collecting()
        event, session = await self.run_turn("Нужна курсовая на 30 страниц", classify("new_order"),
                                             text_resp("Хорошо. Какая оригинальность нужна?"))
        self.assertEqual(session["order_id"], "C")
        self.assertEqual(self.decisions(), [("new_order", "none")])

    async def test_short_answer_still_stays_on_the_fresh_order(self):
        self.chat_with_course_in_collecting()
        event, session = await self.run_turn("70%", classify("new_order"), text_resp("Хорошо. Какой объём?"))
        self.assertEqual(session["order_id"], "C")
        self.assertEqual(self.decisions(), [("new_order", "none")])


class NoInternalSteps(unittest.TestCase):
    """Решение владельца 2026-12-17 (issues.md #59): клиенту не рассказывать о внутренних шагах."""

    def test_system_prompt_forbids_narrating_internal_steps(self):
        prompt = agent._static_system_prompt()
        self.assertIn("Клиенту не рассказывай, что делаешь внутри", prompt)
        self.assertIn("«завожу/заведу/открываю заказ»", prompt)

    def test_router_notes_never_ask_to_tell_the_client(self):
        labels = {"A": "эссе", "S": "эссе: соцсети"}
        for d in (router.Decision(router.OPEN, unpaid_quotes=["S"], in_collecting=["A"]),
                  router.Decision(router.OPEN), router.Decision(router.FOCUS_EMPTY, target="A")):
            note = agent._router_note(d, labels)
            self.assertNotIn("скажи клиенту", note)
            self.assertNotIn("оформляешь", note)


class QuoteQuestion(RouterHarness):
    """Вопрос 5 владельца: про неоплаченный расчёт спрашивает код, а не модель по подсказке."""

    async def test_question_is_added_to_the_reply_and_the_history(self):
        self.chat_52()
        event, session = await self.run_turn(LIVE17_ASK, classify("new_order"), text_resp(LIVE17_REPLY))
        self.assertEqual(len(event.sent), 1, "одним сообщением")
        sent = event.sent[0]
        self.assertTrue(sent.startswith(LIVE17_REPLY))
        self.assertTrue(sent.endswith("по которому уже названа цена, Вам ещё актуален?"))
        self.assertIn("«эссе: Социальные сети и одиночество»", sent)
        self.assertEqual(session["messages"][-1]["content"], sent)
        self.assertIn("система допишет", self.chat_state(), "модель знает, что спрашивать не надо")

    async def test_question_is_asked_once_per_quote(self):
        # issues.md #74: ответ клиента пока ничего не меняет, поэтому второй раз не спрашиваем
        self.chat_52(history=[{"role": "assistant", "content": "…Вам ещё актуален?", "quote_asked": ["S"]}])
        event, session = await self.run_turn(LIVE17_ASK, classify("new_order"), text_resp(LIVE17_REPLY))
        self.assertEqual(event.sent, [LIVE17_REPLY])
        self.assertNotIn("quote_asked", session["messages"][-1])

    async def test_router_question_marks_the_reply(self):
        self.chat_52()
        event, session = await self.run_turn(LIVE17_ASK, classify("new_order"), text_resp(LIVE17_REPLY))
        self.assertEqual(session["messages"][-1]["quote_asked"], ["S"])

    async def test_no_question_without_a_quote(self):
        self.order("A", PHILOSOPHY, "in_progress", focus="A", price=1500, prepaid_amount=750)
        event, session = await self.run_turn("Можно заказать ещё одну работу?", classify("new_order"),
                                             text_resp("Конечно! Какая работа нужна?"))
        self.assertEqual(event.sent, ["Конечно! Какая работа нужна?"])

    async def test_no_question_when_the_router_opened_nothing(self):
        self.chat_52()
        event, session = await self.run_turn("Дороговато", classify("existing_order"),
                                             tool_resp("offer_decline_discount"), text_resp("Могу предложить скидку"))
        self.assertNotIn("актуален", event.sent[-1])


if __name__ == "__main__":
    unittest.main()
