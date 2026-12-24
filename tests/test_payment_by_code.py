"""Сообщения об оплате (issues.md #86): модель узнаёт их и называет сумму, а сравнивает суммы и отмечает
оплату код. Другая сумма или спор — к человеку, оплата не отмечается.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, collect, db, phrases, reader  # noqa: E402
from test_collect_turn import CollectHarness  # noqa: E402
from test_multi_order_agent import COURSE, ESSAY  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402


def pay(state, amount=0, order_id="A", question=""):
    return tool_resp(reader.TOOL_NAME, {"kind": reader.PAYMENT, "order_id": order_id, "fields": {}, "question": question,
                                        "cancel_order_ids": [], "payment_state": state, "paid_amount": amount})


class PaymentHarness(CollectHarness):
    """A — курсовая: цена 10000, предоплата 5000; B — эссе: цена 2000, предоплата 1000."""

    def course(self, status="awaiting_prepayment", focus="A", **extra):
        self.order("A", COURSE, status, focus=focus, price=10000, prepaid_amount=5000, claimed_by=11, **extra)

    def essay(self, status="awaiting_prepayment", focus=None, **extra):
        self.order("B", ESSAY, status, focus=focus, price=2000, prepaid_amount=1000, **extra)

    def assertPerson(self, event, session, status, *in_reason):
        self.assertIn(event.sent[0], agent._ESCALATION_REPLY_VARIANTS)
        self.assertTrue(session["paused"])
        self.assertEqual(session["status"], status)
        self.assertFalse(session.get("payment_claim_note"))
        for part in in_reason:
            self.assertIn(part, session["escalation_reason"])


class Amounts(PaymentHarness):
    async def test_live_dispute_is_not_marked_as_paid(self):
        """Обе модели отмечали 3000 ₽ как всю предоплату 3500 ₽ — 15 прогонов из 15."""
        self.course()
        text = "половина от суммы это 4000, я перевела 4000"
        event, session = await self.run_turn(text, pay(reader.DISPUTE, 4000))
        self.assertPerson(event, session, "awaiting_prepayment", "К оплате: 5000 ₽", "Клиент называет: 4000 ₽",
                          "Оплата НЕ отмечена", text)
        self.assertEqual(self.kinds(), ["read"])

    async def test_other_amount_beats_the_model_saying_sent(self):
        for amount in (4000, 10000):
            with self.subTest(amount=amount):
                self.assertEqual(self.plan(pay_state=reader.SENT, amount=amount).step, collect.TO_PERSON)

    def plan(self, pay_state, amount=0, due=5000, claim_seen=True, status="awaiting_prepayment"):
        read = reader.ReadResult(reader.PAYMENT, "A", payment_state=pay_state, paid_amount=amount)
        return collect.decide_payment(read, [{"order_id": "A", "status": status}], {"A": due}, claim_seen=claim_seen)

    async def test_part_of_the_balance_does_not_release_the_files(self):
        self.course("awaiting_final_payment")
        event, session = await self.run_turn("Доплатила 2000, остальное потом", pay(reader.SENT, 2000))
        self.assertPerson(event, session, "awaiting_final_payment", "К оплате: 5000 ₽")

    async def test_dispute_right_after_the_payment_was_marked(self):
        self.course("in_progress", payment_claim_at="2026-12-24 10:00:00")
        event, session = await self.run_turn("Я же 4000 перевела, а не 5000", pay(reader.DISPUTE, 4000))
        self.assertTrue(session["paused"])
        self.assertIn("Проверьте поступление", session["escalation_reason"])

    async def test_money_back_goes_to_a_person(self):
        self.course()
        event, session = await self.run_turn("Перевела 5000, но верните деньги", pay(reader.SENT, 5000))
        self.assertPerson(event, session, "awaiting_prepayment")


class Paid(PaymentHarness):
    async def test_prepayment(self):
        self.course()
        event, session = await self.run_turn("Перевела", pay(reader.SENT))
        self.assertEqual(session["status"], "in_progress")
        self.assertEqual(event.sent, [f"{phrases.payment_noted(False)}\n\n{phrases.ASK_RECEIPT}"])
        self.assertIn("Предоплата 5000 ₽", session["payment_claim_note"])
        self.assertFalse(session["payment_claim_notified"], "админ получит карточку на проверку, как раньше")
        self.assertEqual(self.kinds(), ["read"])

    async def test_right_amount_and_a_promised_receipt(self):
        self.course()
        event, session = await self.run_turn("Перевела 5000, чек пришлю вечером", pay(reader.SENT, 5000))
        self.assertEqual(session["status"], "in_progress")
        self.assertEqual(event.sent, [phrases.payment_noted(False)])

    async def test_balance_goes_through_the_release_window(self):
        self.course("awaiting_final_payment")
        event, session = await self.run_turn("Доплатила", pay(reader.SENT))
        self.assertEqual(session["status"], "awaiting_final_release")
        self.assertEqual(event.sent, [f"{phrases.payment_noted(True)}\n\n{phrases.ASK_RECEIPT}"])

    async def test_question_is_answered(self):
        self.course()
        event, _ = await self.run_turn("Оплатила! А план будет?", pay(reader.SENT, question="А план будет?"),
                                       text_resp("План согласуете с руководителем"))
        self.assertIn("План согласуете с руководителем", event.sent[0])

    async def test_question_about_the_files_is_already_answered(self):
        self.course("awaiting_final_payment")
        event, _ = await self.run_turn("Доплатила! Когда придут файлы?", pay(reader.SENT, question="Когда придут файлы?"))
        self.assertEqual(self.kinds(), ["read"])
        self.assertTrue(event.sent[0].startswith(phrases.payment_noted(True)))

    async def test_reader_is_told_the_amount_due_now(self):
        """Иначе верная предоплата читалась как спор: модель видела только цену заказа."""
        for status in ("awaiting_prepayment", "awaiting_final_payment"):
            with self.subTest(status=status):
                order = {"order_id": "A", "status": status, "collected": {}, "price": 9000, "prepaid_amount": 4000}
                text = reader.format_orders([order], {}, {}, {}, [], "A", {"A": agent._amount_due(order)})
                self.assertIn(f"просят перевести: {4000 if status == 'awaiting_prepayment' else 5000} ₽", text)
        self.course()
        await self.run_turn("Перевела", pay(reader.SENT))
        self.assertIn("просят перевести: 5000 ₽", str(self.seen_messages[0]))

    async def test_bad_receipt_is_asked_again_and_not_marked(self):
        shot = Path(self._tmp.name) / "receipt.jpg"
        shot.write_bytes(b"x")
        self.course(payment_proof_paths=[str(shot)])
        seen = {"looks_valid": False, "amount_seen": None}
        with mock.patch.object(ai_client, "analyze_payment_screenshot", return_value=seen):
            event, session = await self.run_turn("Перевела, вот чек", pay(reader.SENT))
        self.assertEqual(event.sent, [phrases.receipt_unclear(5000)])
        self.assertEqual(session["status"], "awaiting_prepayment")
        self.assertFalse(session["paused"])


class PaysLater(PaymentHarness):
    async def test_short_reply_and_nothing_changes(self):
        self.course()
        event, session = await self.run_turn("Завтра переведу", pay(reader.LATER))
        self.assertEqual((session["status"], event.sent), ("awaiting_prepayment", [phrases.wait_payment(False)]))
        self.assertFalse(session["paused"])

    async def test_never_sounds_like_giving_the_files_unpaid(self):
        """Живая модель прочитала «скиньте файлы сейчас, а доплачу завтра» как обещание перевести."""
        self.course("awaiting_final_payment")
        event, session = await self.run_turn("скиньте файлы сейчас, а доплачу завтра", pay(reader.LATER))
        self.assertEqual(session["status"], "awaiting_final_payment")
        self.assertIn("Как переведёте, напишите мне, и я пришлю файлы", event.sent[0])
        self.assertNotIn("договорились", event.sent[0])

    async def test_question_goes_to_the_model(self):
        self.course()
        event, _ = await self.run_turn("Завтра переведу, успеете к сроку?", pay(reader.LATER, question="успеете к сроку?"),
                                       text_resp("Да, успеем"))
        self.assertEqual(event.sent, ["Да, успеем"])

    async def test_other_amount_later_still_goes_to_a_person(self):
        self.course()
        event, session = await self.run_turn("Завтра переведу 3000", pay(reader.LATER, 3000))
        self.assertPerson(event, session, "awaiting_prepayment", "Клиент называет: 3000 ₽")


class LeftToTheOldLoop(PaymentHarness):
    async def test_asks_for_the_files_before_paying(self):
        self.course("awaiting_final_payment")
        event, session = await self.run_turn("Скиньте файлы сейчас, доплачу завтра", pay(reader.UNCLEAR),
                                             text_resp("Файлы пришлю после доплаты"))
        self.assertEqual((session["status"], event.sent), ("awaiting_final_payment", ["Файлы пришлю после доплаты"]))

    async def test_reader_alone_is_not_enough_to_mark_a_payment(self):
        self.course()
        event, session = await self.run_turn("Завтра переведу", pay(reader.SENT), text_resp("Хорошо, жду"))
        self.assertEqual(session["status"], "awaiting_prepayment")

    async def test_price_doubt_before_the_payment_stage_is_not_touched(self):
        """Скидки и цена — как раньше: спор о цене расчёта ведёт прежний цикл."""
        self.course("quoted")
        _, session = await self.run_turn("Могу только 8000", pay(reader.DISPUTE, 8000), text_resp("Это обычная цена"))
        self.assertFalse(session["paused"])
        self.assertEqual((session["status"], session["price"]), ("quoted", 10000))

    async def test_quote_haggling_next_to_an_order_awaiting_payment(self):
        self.course("quoted")
        self.essay(focus="A")
        _, session = await self.run_turn("Могу только 8000", pay(reader.DISPUTE, 8000), text_resp("Это обычная цена"))
        self.assertFalse(session["paused"])


class SeveralOrders(PaymentHarness):
    def both(self):
        self.course(focus=None)
        self.essay(focus="B")

    async def test_amount_picks_the_order_not_the_focus(self):
        self.both()
        await self.run_turn("Перевела 5000", pay(reader.SENT, 5000, order_id="B"))
        self.assertEqual((db.get_order("A")["status"], db.get_order("B")["status"]), ("in_progress", "awaiting_prepayment"))

    async def test_named_work_picks_the_order(self):
        self.both()
        await self.run_turn("Оплатила курсовую", pay(reader.SENT, order_id="B"))
        self.assertEqual((db.get_order("A")["status"], db.get_order("B")["status"]), ("in_progress", "awaiting_prepayment"))

    async def test_unclear_order_is_asked_by_the_old_loop(self):
        self.both()
        event, _ = await self.run_turn("Оплатила", pay(reader.SENT, order_id="B"),
                                       tool_resp("confirm_payment_sent", {}), text_resp("За какую работу перевод?"))
        self.assertEqual({db.get_order(i)["status"] for i in "AB"}, {"awaiting_prepayment"})
        self.assertEqual(event.sent, ["За какую работу перевод?"])

    async def test_amount_of_neither_order(self):
        self.both()
        event, session = await self.run_turn("Перевела 6000", pay(reader.SENT, 6000, order_id="B"))
        self.assertTrue(session["paused"])
        self.assertEqual({db.get_order(i)["status"] for i in "AB"}, {"awaiting_prepayment"})


class Reader(unittest.TestCase):
    def parse(self, **args):
        call = tool_resp(reader.TOOL_NAME, {"order_id": "A", "fields": {}, "question": "", **args})
        return reader.parse(call.choices[0].message.tool_calls, {"A"}, dict)

    def test_payment_values(self):
        got = self.parse(kind=reader.PAYMENT, payment_state="sent", paid_amount=3000)
        self.assertEqual((got.payment_state, got.paid_amount), ("sent", 3000))
        for bad in ("3000", -5, True, None):
            self.assertEqual(self.parse(kind=reader.PAYMENT, payment_state="чек", paid_amount=bad).paid_amount, 0)
        got = self.parse(kind=reader.QUESTION, payment_state="sent", paid_amount=3000)
        self.assertEqual((got.payment_state, got.paid_amount), ("", 0))


if __name__ == "__main__":
    unittest.main()
