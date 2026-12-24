"""Просьбы изменить работу, которая уже делается или сдана (issues.md #85): модель только узнаёт такую
просьбу (reader.CHANGE), а что с ней делать, решает код по стадии заказа. Клиенту не говорят «передала
исполнителю», если исполнителю ничего не ушло.

Запуск:  python -m unittest discover -s tests -v
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, collect, db, phrases, reader  # noqa: E402
from test_collect_turn import CollectHarness  # noqa: E402
from test_multi_order_agent import COURSE, ESSAY, hours_ago  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

URGENT = "Научрук просит поправить введение, срочно, нужно до вечера"
CHAPTER = "нужна отдельная глава про ключевую ставку цб и источники не старше 2020го. передайте автору"
PASSED = tuple(phrases.correction_passed(i) for i in range(2))


def change(order_id="", question="", urgent=False, new_scope=False):
    return tool_resp(reader.TOOL_NAME, {"kind": reader.CHANGE, "order_id": order_id, "fields": {}, "question": question,
                                        "cancel_order_ids": [], "urgent": urgent, "new_scope": new_scope})


def read(kind, order_id="", fields=None):
    return tool_resp(reader.TOOL_NAME, {"kind": kind, "order_id": order_id, "fields": fields or {}, "question": "",
                                        "cancel_order_ids": []})


class ChangeHarness(CollectHarness):
    def course(self, status, focus="A", **extra):
        extra = {"claimed_by": 11, **extra}
        self.order("A", COURSE, status, focus=focus, price=10000, prepaid_amount=5000, **extra)

    def essay(self, status, focus=None, **extra):
        extra = {"claimed_by": 12, **extra}
        self.order("B", ESSAY, status, focus=focus, price=2000, prepaid_amount=1000, **extra)

    def assertPerson(self, event, session):
        self.assertIn(event.sent[0], agent._ESCALATION_REPLY_VARIANTS)
        self.assertTrue(session["paused"])
        self.assertIn("Исполнителю это не передано", session["escalation_reason"])


class Delivered(ChangeHarness):
    async def test_remarks_reach_the_writer_without_a_second_model_call(self):
        self.course("completed", delivered_at=hours_ago(2))
        event, session = await self.run_turn(URGENT, change("A"))
        self.assertEqual(self.kinds(), ["read"])
        self.assertIn(event.sent[0], PASSED)
        self.assertEqual((session["status"], session["correction_text"]), ("revision_requested", URGENT))
        self.assertTrue(session["correction_urgent"], "«срочно» видит и код")
        self.assertFalse(session["paused"])

    async def test_urgency_the_reader_saw(self):
        self.course("completed", delivered_at=hours_ago(2))
        _, session = await self.run_turn("Поправьте введение, завтра защита", change("A", urgent=True))
        self.assertTrue(session["correction_urgent"])

    async def test_second_remark_is_added_to_the_first(self):
        self.course("revision_requested", correction_text="Поправить введение", correction_requested_at=hours_ago(1))
        _, session = await self.run_turn("И ещё опечатка на 5 странице", change("A"))
        self.assertIn("Поправить введение", session["correction_text"])
        self.assertIn("опечатка на 5 странице", session["correction_text"])

    async def test_a_question_next_to_the_remarks_is_answered(self):
        self.course("completed", delivered_at=hours_ago(2))
        event, session = await self.run_turn("Поправьте введение. Это бесплатно?", change("A", question="Это бесплатно?"),
                                             text_resp("Да, правки в рамках темы бесплатные"))
        self.assertEqual(session["status"], "revision_requested")
        self.assertIn("Да, правки в рамках темы бесплатные", event.sent[0])
        self.assertTrue(event.sent[0].startswith(PASSED))

    async def test_failed_answer_does_not_hide_that_remarks_were_passed(self):
        self.course("completed", delivered_at=hours_ago(2))
        event, session = await self.run_turn("Поправьте введение. Сколько стоит?", change("A", question="Сколько стоит?"),
                                             text_resp("Это будет 500 ₽"))
        self.assertIn(event.sent[0], PASSED)
        self.assertEqual(session["status"], "revision_requested")

    async def test_no_writer_goes_to_a_person_and_promises_nothing(self):
        self.course("completed", claimed_by=None, delivered_at=hours_ago(2))
        event, session = await self.run_turn(URGENT, change("A"))
        self.assertPerson(event, session)
        self.assertEqual(session["status"], "completed")
        self.assertIn(URGENT, session["escalation_reason"])

    async def test_new_chapter_is_a_separate_agreement(self):
        self.course("completed", delivered_at=hours_ago(2))
        event, session = await self.run_turn("Допишите ещё главу про зарубежный опыт", change("A", new_scope=True))
        self.assertPerson(event, session)
        self.assertEqual(session["status"], "completed")

    async def test_after_the_guarantee_a_person_decides(self):
        self.course("completed", delivered_at=hours_ago(24 * 40))
        event, session = await self.run_turn("Поправьте введение", change("A"))
        self.assertPerson(event, session)

    async def test_money_back_with_remarks_goes_to_a_person(self):
        self.course("completed", delivered_at=hours_ago(2))
        event, session = await self.run_turn("Исправьте введение или верните мне деньги", change("A"))
        self.assertPerson(event, session)
        self.assertEqual(session["status"], "completed")

    async def test_remarks_leave_a_quoted_order_in_focus_alone(self):
        """Живой чат #67: в фокусе расчёт, замечания — к сданной работе."""
        self.course("completed", focus=None, delivered_at=hours_ago(2))
        self.order("B", ESSAY, "quoted", focus="B", price=2000)
        _, session = await self.run_turn("Научрук вернул курсовую: нет заключения", change("A"))
        self.assertEqual(db.get_order("A")["status"], "revision_requested")
        self.assertEqual(db.get_order("B")["status"], "quoted")


class InWork(ChangeHarness):
    async def test_new_requirement_goes_to_a_person_not_into_a_promise(self):
        """Живой тест 2026-12-18: «Принято, передала исполнителю» — а исполнителю ничего не ушло."""
        for status in collect.PAID:
            self.assertNotIn(status, collect.DELIVERED)
        self.course("in_progress")
        event, session = await self.run_turn(CHAPTER, change("A", new_scope=True))
        self.assertPerson(event, session)
        self.assertNotIn("передал", event.sent[0].lower())
        self.assertIn(CHAPTER, session["escalation_reason"])
        self.assertEqual(session["status"], "in_progress")

    async def test_waiting_for_the_balance(self):
        self.course("awaiting_final_payment")
        event, session = await self.run_turn("Поправьте введение", change("A"))
        self.assertPerson(event, session)


class BeforePayment(ChangeHarness):
    async def test_change_while_collecting_is_an_ordinary_detail(self):
        self.order("C", {"work_type": "Курсовая", "topic": "Маркетинг"}, "collecting", focus="C")
        response = tool_resp(reader.TOOL_NAME, {"kind": reader.CHANGE, "order_id": "C", "question": "",
                                                "fields": {"originality": "80%"}, "cancel_order_ids": []})
        _, session = await self.run_turn("Измените оригинальность на 80%", response)
        self.assertEqual(session["collected"]["originality"], "80%")
        self.assertFalse(session["paused"])

    async def test_change_of_a_quote_goes_to_the_old_loop(self):
        self.order("C", COURSE, "quoted", focus="C", price=10000)
        event, session = await self.run_turn("А можно объём побольше?", change("C"), text_resp("Какой объём нужен?"))
        self.assertEqual(self.kinds(), ["read", "chat"])
        self.assertEqual(event.sent, ["Какой объём нужен?"])


class WhichOrder(ChangeHarness):
    def two_delivered(self):
        self.course("completed", focus=None, delivered_at=hours_ago(3))
        self.essay("completed", focus="B", delivered_at=hours_ago(2))

    async def ask(self):
        self.two_delivered()
        event, session = await self.run_turn("Поправьте введение, срочно", change(urgent=True))
        self.assertIn("?", event.sent[0])
        self.assertEqual({db.get_order(i)["status"] for i in "AB"}, {"completed"}, "пока не ясно — никому не ушло")
        return session

    async def test_asks_once_and_keeps_the_request(self):
        await self.ask()
        event, _ = await self.run_turn("по курсовой", read(reader.DETAILS, "B"))
        order = db.get_order("A")
        self.assertIn(event.sent[-1], PASSED)
        self.assertEqual(order["status"], "revision_requested")
        self.assertIn("Поправьте введение, срочно", order["correction_text"])
        self.assertTrue(order["correction_urgent"])
        self.assertEqual(db.get_order("B")["status"], "completed", "слово клиента важнее догадки разбора")

    async def test_unclear_answer_goes_to_a_person(self):
        await self.ask()
        event, session = await self.run_turn("ну ту самую", read(reader.OTHER))
        self.assertPerson(event, session)
        self.assertIn("Поправьте введение, срочно", session["escalation_reason"])

    async def test_another_topic_drops_the_question(self):
        await self.ask()
        _, session = await self.run_turn("Нужен ещё реферат", read(reader.NEW_WORK, fields={"work_type": "Реферат"}))
        self.assertFalse(session["paused"])
        self.assertEqual(session["collected"]["work_type"], "Реферат")

    async def test_the_kept_request_never_reaches_the_model(self):
        await self.ask()
        await self.run_turn("по курсовой", read(reader.DETAILS, "A"))
        self.assertNotIn("change_request", json.dumps(self.seen_messages, ensure_ascii=False))
        self.assertNotIn("change_request", agent._api_message({"role": "assistant", "content": "x", "change_request": {}}))


class WriterPrivacy(unittest.TestCase):
    def test_contacts_and_order_money_are_hidden_other_numbers_stay(self):
        text = agent._for_writer(
            "Я заплатила 5000 из 10 000 руб, мой номер +7 999 123-45-67, @masha_k, t.me/masha_k, masha@mail.ru. "
            "На стр. 25 выручка 7500 руб, источники 2019-2020",
            {"price": 10000, "prepaid_amount": 5000})
        for secret in ("5000", "10 000", "999", "masha"):
            self.assertNotIn(secret, text)
        for kept in ("стр. 25", "7500", "2019-2020"):
            self.assertIn(kept, text)


class Reader(unittest.TestCase):
    def parse(self, **args):
        call = tool_resp(reader.TOOL_NAME, {"order_id": "A", "fields": {}, "question": "", **args})
        return reader.parse(call.choices[0].message.tool_calls, {"A"}, dict)

    def test_flags_belong_to_change_only(self):
        got = self.parse(kind=reader.CHANGE, urgent=True, new_scope=True)
        self.assertEqual((got.kind, got.urgent, got.new_scope), (reader.CHANGE, True, True))
        got = self.parse(kind=reader.DETAILS, urgent=True, new_scope=True)
        self.assertEqual((got.urgent, got.new_scope), (False, False))
        self.assertFalse(self.parse(kind=reader.CHANGE).urgent)


if __name__ == "__main__":
    unittest.main()
