"""Находки живого теста полного заказа 2026-12-25 (issues.md #92, #93, #94).

#92 — после неверной суммы «доплатила, всё перевела» снова читалось как старая сумма.
#93 — «система сразу пришлёт работу» в ответе клиенту.
#94 — карточка показывала запрошенную предоплату как оплаченную и считала сданные заказы открытыми.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, reader  # noqa: E402
from test_payment_by_code import PaymentHarness, pay  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402

LIVE_92 = "За курсовую доплатила, всё перевела"
LIVE_93 = "К сожалению, файлы отправляем только после полной оплаты. Как переведёте остаток — система сразу пришлёт работу"


class OldAmount(PaymentHarness):
    async def test_live_topped_up_is_accepted(self):
        self.course()
        event, session = await self.run_turn(LIVE_92, pay(reader.DISPUTE, 4000))
        self.assertFalse(session["paused"])
        self.assertEqual(session["status"], "in_progress")
        self.assertTrue(session["payment_claim_note"])

    async def test_other_ways_to_say_everything_is_paid(self):
        for text in ("Доплатила", "Только что доплатила остальное", "Я уже всё перевела", "Перевела всю сумму"):
            for state in (reader.DISPUTE, reader.SENT):
                with self.subTest(text=text, state=state):
                    self.assertEqual(self.read_after(text, state), (reader.SENT, 0))

    async def test_a_person_still_decides(self):
        for text in ("Я же перевела", "Доплатила часть", "Доплатила две тысячи", "Доплатила 1000", "Всё перевела, но дорого",
                     "Не доплатила ещё", "Доплатила, остальное потом", "Всё перевела, вы обещали скидку",
                     "Доплатила?", "Завтра всё переведу", "Доплатила пятьсот рублей",
                     "Доплатила шестьсот", "Доплатила двести пятьдесят"):
            with self.subTest(text=text):
                self.assertEqual(self.read_after(text, reader.DISPUTE), (reader.DISPUTE, 4000))

    async def test_repeating_paid_after_a_part_goes_to_a_person(self):
        self.course()
        event, session = await self.run_turn("Я же перевела за курсовую", pay(reader.SENT, 4000))
        self.assertPerson(event, session, "awaiting_prepayment", "Клиент называет: 4000 ₽")

    async def test_dispute_without_an_old_amount_is_kept(self):
        self.assertEqual(self.read_after("Всё перевела", reader.DISPUTE, amount=0), (reader.DISPUTE, 0))

    async def test_receipt_amount_is_not_forgotten(self):
        read = self.read(reader.DISPUTE, 4000)
        agent._plan_payment(read, [{"order_id": "A", "status": "awaiting_prepayment", "prepaid_amount": 5000}],
                            "Всё перевела", ["чек.pdf"])
        self.assertEqual((read.payment_state, read.paid_amount), (reader.DISPUTE, 4000))

    def read(self, state, amount):
        return reader.ReadResult(reader.PAYMENT, "A", payment_state=state, paid_amount=amount)

    def read_after(self, text, state, amount=4000):
        read = self.read(state, amount)
        agent._forget_old_amount(read, {"A": 5000}, text)
        return read.payment_state, read.paid_amount


class NoSystem(PaymentHarness):
    async def test_live_reply_is_sent_in_first_person(self):
        self.course("awaiting_final_payment")
        event, _ = await self.run_turn("Скиньте файл сейчас, а я завтра доплачу", pay(reader.UNCLEAR), text_resp(LIVE_93))
        self.assertEqual(event.sent, [LIVE_93.replace("система сразу пришлёт", "сразу пришлю")])

    def test_wordings(self):
        for text, expected in {
            "Система автоматически отправит файлы": "Отправлю файлы",
            "После оплаты файлы пришлёт система": "После оплаты файлы пришлю",
            "Файлы отправит автоматически система.": "Файлы отправлю.",
            "Потом система сама напомнит о сроке": "Потом напомню о сроке",
        }.items():
            with self.subTest(text):
                self.assertEqual(agent._hide_system(text), expected)

    def test_subject_matter_is_left_alone(self):
        for text in ("Тема: «Избирательная система РФ»", "Оригинальность проверяете в системе вуза",
                     "Нервная система передаст сигнал", "Как это проверит система антиплагиата — увидите в отчёте"):
            with self.subTest(text):
                self.assertEqual(agent._hide_system(text), text)


class StaffCard(unittest.TestCase):
    def test_requested_prepayment_is_not_shown_as_paid(self):
        order = {"status": "awaiting_prepayment", "price": 4500, "prepaid_amount": 2250}
        self.assertEqual(control_bot._money_line(order), "💰 4500 ₽ · ждём предоплату 2250 ₽")
        self.assertIsNone(control_bot._paid_amount(order))

    def test_accepted_prepayment_is_shown_as_paid(self):
        order = {"status": "in_progress", "price": 4500, "prepaid_amount": 2250}
        self.assertEqual(control_bot._money_line(order), "💰 4500 ₽ · оплачено 2250 ₽")

    def note(self, *statuses):
        orders = [{"order_id": str(i), "status": s} for i, s in enumerate(statuses)]
        with mock.patch.object(control_bot.db, "list_chat_orders", return_value=orders):
            return control_bot._paused_scope_note({"persona": "irina", "chat_id": 1})

    def test_finished_orders_are_not_counted_as_open(self):
        note = self.note("awaiting_prepayment", "in_progress", *["completed"] * 4)
        self.assertIn("открытых заказов: 2, сданных на гарантии: 4 — пауза", note)

    def test_only_one_kind(self):
        self.assertIn("У клиента открытых заказов: 2 — пауза", self.note("in_progress", "quoted", "cancelled"))
        self.assertIn("У клиента сданных на гарантии: 2 — пауза", self.note("completed", "completed"))
        self.assertEqual(self.note("in_progress"), "")


if __name__ == "__main__":
    unittest.main()
