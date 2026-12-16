"""Офлайн-тесты: разбор сообщения клиента коротким вызовом модели открывает новый заказ там, где
регулярка _NEW_WORK_REQUEST_RE молчит (issues.md #51 — живой тест 2026-12-16).

В живом тесте у клиента был диплом в работе. Он написал «Здравствуйте / Можно заказать работу»,
на вопрос «Это презентация для текущего диплома или отдельная работа?» ответил «Отдельная работа»,
потом «Курсовая» — и новый заказ так и не открылся: регулярка эти слова не ловит, а модель дважды
написала «заведу новый заказ», не вызвав start_new_order.

«Модель» — скрипт ответов: первым идёт ответ разбора (classify_message), дальше — как обычно.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from test_multi_order_agent import CHAT, MultiHarness  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

DIPLOMA = {"work_type": "диплом", "topic": "Психолого-педагогическое сопровождение старшеклассников",
           "deadline": "2027-01-20", "originality": "70-80%"}

# Дословно из живого чата 2026-12-16
LIVE_ASK = "Здравствуйте\nМожно заказать работу"
LIVE_DEC1 = "хочу сделать еще один заказ можна"
LIVE_FILE_QUESTION = "Вижу, Вы прислали файл\nЭто презентация для текущего диплома или отдельная работа?"
LIVE_SEPARATE = "Отдельная работа"
LIVE_WHICH_WORK = "Хорошо, заведу новый заказ\nПо какой работе вопрос (презентация, курсовая, реферат и т.д.)?"
LIVE_COURSE = "Курсовая"


def classify(intent):
    return tool_resp("classify_message", {"intent": intent})


class LivePhrasesMissTheRegex(unittest.TestCase):
    """Почему понадобился разбор: живые формулировки регулярка не ловит. Если регулярку расширят,
    этот тест подскажет, что часть случаев теперь решается без вызова модели."""

    def test_live_phrases(self):
        session = {"order_id": "D", "paused": False}
        orders = [{"order_id": "D", "status": "in_progress"}]
        for text in (LIVE_ASK, LIVE_DEC1, LIVE_SEPARATE, LIVE_COURSE):
            with self.subTest(text):
                self.assertFalse(agent._wants_new_order(text, session, orders))
                self.assertTrue(agent._new_order_possible(session, orders))


class IntentHarness(MultiHarness):
    def setUp(self):
        super().setUp()
        agent.MESSAGE_INTENT = True          # GuardHarness выключает, tearDown вернёт прежнее значение
        # Здесь — путь #51 (он же откат маршрутизатора: ROUTER_NEW_ORDERS=off); маршрутизатор — test_router.py
        self._router = agent.ROUTER_NEW_ORDERS
        agent.ROUTER_NEW_ORDERS = False

    def tearDown(self):
        agent.ROUTER_NEW_ORDERS = self._router
        super().tearDown()

    def diploma(self, history=None):
        self.order("D", DIPLOMA, "in_progress", focus="D", price=31000, prepaid_amount=15500, claimed_by=11,
                   history=history)

    def intent_calls(self):
        return [m for m in self.seen_messages if m and m[0].get("content") == agent._INTENT_SYSTEM]


class IntentOpensNewOrder(IntentHarness):
    async def test_live_request_opens_the_new_order(self):
        self.diploma()
        event, session = await self.run_turn(LIVE_ASK, classify("new_order"),
                                             text_resp("Здравствуйте! Какая работа нужна?"))
        self.assertNotEqual(session["order_id"], "D")
        self.assertEqual(session["status"], "collecting")
        self.assertEqual(event.sent, ["Здравствуйте! Какая работа нужна?"])
        self.assertEqual(session["messages"][-2]["order"], session["order_id"], "сообщение — к новому заказу")
        self.assertEqual(db.get_order("D")["status"], "in_progress", "диплом не тронут")
        auto = [e for e in self.events() if e["event"] == "auto_new_order"]
        self.assertEqual([e["by"] for e in auto], ["intent"])

    async def test_separate_work_answer_opens_the_new_order(self):
        history = [{"role": "user", "content": "[Клиент прислал файл: Презентация.pptx]", "order": "D"},
                   {"role": "assistant", "content": LIVE_FILE_QUESTION, "order": "D"}]
        self.diploma(history)
        event, session = await self.run_turn(LIVE_SEPARATE, classify("new_order"), text_resp("Какая работа?"))
        self.assertNotEqual(session["order_id"], "D")
        request = self.intent_calls()[0][1]["content"]
        self.assertIn(LIVE_FILE_QUESTION, request, "разбор видит вопрос менеджера")
        self.assertTrue(request.rstrip().endswith("последнего сообщения клиента."))
        self.assertIn(f"Клиент: {LIVE_SEPARATE}", request)

    async def test_work_type_from_the_same_message_lands_in_the_new_order(self):
        # Разбор открыл заказ — дальше захват полей пишет «Курсовая» уже в него (как #47 для регулярки)
        history = [{"role": "user", "content": LIVE_SEPARATE, "order": "D"},
                   {"role": "assistant", "content": LIVE_WHICH_WORK, "order": "D"}]
        self.diploma(history)
        agent.FIELD_EXTRACTION = True
        event, session = await self.run_turn(LIVE_COURSE, classify("new_order"),
                                             tool_resp("update_order", {"work_type": "Курсовая"}),
                                             text_resp("Какая тема у курсовой?"))
        self.assertNotEqual(session["order_id"], "D")
        self.assertEqual(session["collected"].get("work_type"), "Курсовая")
        self.assertEqual(db.get_order("D")["collected"]["work_type"], "диплом")

    async def test_request_shows_open_orders_and_the_system_prompt_is_static(self):
        self.diploma()
        await self.run_turn(LIVE_ASK, classify("new_order"), text_resp("Какая работа?"))
        system, user = self.intent_calls()[0]
        self.assertEqual(system["content"], agent._INTENT_SYSTEM, "system — статичный, кешируется")
        self.assertIn("«диплом»", user["content"])
        self.assertIn("стадия: " + agent._STATUS_HUMAN["in_progress"], user["content"])


class IntentDoesNotOpenAnOrder(IntentHarness):
    async def test_existing_order_and_other_keep_the_focus(self):
        for intent in ("existing_order", "other"):
            with self.subTest(intent):
                self.setUp_clean()
                self.diploma()
                event, session = await self.run_turn("Как там диплом?", classify(intent),
                                                     text_resp("Работа у исполнителя"))
                self.assertEqual(session["order_id"], "D")
                self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)
                self.assertEqual(event.sent, ["Работа у исполнителя"])

    async def test_payment_is_only_logged(self):
        self.diploma()
        event, session = await self.run_turn("скинула", classify("payment"), text_resp("Спасибо!"))
        self.assertEqual(session["order_id"], "D")
        self.assertEqual(session["status"], "in_progress", "по метке оплаты код ничего не фиксирует")
        logged = [e for e in self.events() if e["event"] == "message_intent"]
        self.assertEqual([e["intent"] for e in logged], ["payment"])

    async def test_broken_or_empty_answer_leaves_the_turn_as_before(self):
        for bad in (text_resp("new_order"), classify("что-то другое"), SimpleNamespace(choices=[])):
            with self.subTest(bad):
                self.setUp_clean()
                self.diploma()
                event, session = await self.run_turn(LIVE_ASK, bad, text_resp("Здравствуйте!"))
                self.assertEqual(event.sent, ["Здравствуйте!"])
                self.assertEqual(session["order_id"], "D")
                self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)

    def setUp_clean(self):
        for o in db.list_chat_orders("irina", CHAT):
            db.archive_order("irina", CHAT, db.get_session("irina", CHAT, o["order_id"]))
        self.seen_messages.clear()


class IntentIsNotCalled(IntentHarness):
    """Лишний вызов модели — лишние деньги и задержка: разбор только там, где он может что-то решить."""

    async def test_not_when_the_regex_already_decided(self):
        self.diploma()
        event, session = await self.run_turn("Нужна курсовая по маркетингу", text_resp("Какая тема?"))
        self.assertNotEqual(session["order_id"], "D")
        self.assertEqual(self.intent_calls(), [])
        self.assertEqual([e["by"] for e in self.events() if e["event"] == "auto_new_order"], ["regex"])

    async def test_not_while_an_order_is_being_collected_or_quoted(self):
        self.order("A", {"work_type": "Эссе"}, "collecting", focus="A")
        await self.run_turn(LIVE_ASK, text_resp("Конечно"))
        self.assertEqual(self.intent_calls(), [])

    async def test_not_for_remarks_or_payment_claims(self):
        for text in ("Нужно исправить введение, есть замечания", "Перевела предоплату"):
            with self.subTest(text):
                self.seen_messages.clear()
                self.diploma()
                await self.run_turn(text, text_resp("Поняла"))
                self.assertEqual(self.intent_calls(), [])

    async def test_not_when_switched_off(self):
        self.diploma()
        agent.MESSAGE_INTENT = False
        await self.run_turn(LIVE_ASK, text_resp("Здравствуйте!"))
        self.assertEqual(self.intent_calls(), [])

    async def test_not_in_a_paused_chat(self):
        self.order("D", DIPLOMA, "in_progress", focus="D", price=31000, prepaid_amount=15500, claimed_by=11,
                   paused=True)
        await self.run_turn(LIVE_ASK)
        self.assertEqual(self.intent_calls(), [])
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)


if __name__ == "__main__":
    unittest.main()
