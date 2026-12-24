"""Карточка «💳 Проверьте оплату» обновляется, когда заказ берут или передают (issues.md #70).

Живой тест 2026-12-23: карточка ушла админу, пока заказ был свободен, и так и осталась с «🆓 Свободен» после
того, как исполнитель его взял. Теперь id разосланных карточек хранятся в заказе (payment_card_msgs).

Запуск:  python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
from tests.test_card_buttons import ADMIN, ORDER, WRITER, CardButtonsBase, _button_data  # noqa: E402


class Sent:
    def __init__(self, message_id):
        self.id = message_id


class EditingClient:
    """Отправка возвращает сообщение с id, правки записываются."""

    def __init__(self, fail_edit=False):
        self.messages, self.edits, self.fail_edit = [], [], fail_edit

    async def send_file(self, to, file, caption=None, **kwargs):
        return Sent(1)

    async def send_message(self, to, text, buttons=None, **kwargs):
        self.messages.append((to, text, buttons))
        return Sent(100 + len(self.messages))

    async def edit_message(self, chat, message_id, text, buttons=None):
        if self.fail_edit:
            raise RuntimeError("message to edit not found")
        self.edits.append((chat, message_id, text, buttons))

    async def get_entity(self, telegram_id):
        raise ValueError("unknown")


class PaymentCardRefresh(CardButtonsBase):
    def setUp(self):
        super().setUp()
        self._subs = mock.patch.object(db, "list_subscribers", return_value=[])
        self._subs.start()

    def tearDown(self):
        self._subs.stop()
        super().tearDown()

    async def push_card(self, client):
        order = self.seed(claimed_by=None, status="in_progress", payment_claim_note="Предоплата 500 ₽")
        with mock.patch.object(db, "list_pending_payment_reviews", return_value=[order]):
            await control_bot._notify_payment_reviews(client)
        return db.get_order(ORDER)

    async def test_card_ids_are_stored(self):
        order = await self.push_card(EditingClient())
        self.assertEqual(order["payment_card_msgs"], [[ADMIN, 101]])

    async def test_claim_updates_the_card(self):
        client = EditingClient()
        await self.push_card(client)
        self.assertIn("🆓 Свободен", client.messages[0][1], "при отправке заказ был свободен")
        self.assertTrue(await control_bot._apply_claim(client, ORDER, WRITER))
        self.assertEqual(len(client.edits), 1)
        chat, message_id, text, buttons = client.edits[0]
        self.assertEqual((chat, message_id), (ADMIN, 101))
        self.assertNotIn("🆓 Свободен", text)
        self.assertIn(f"pause_payment:{ORDER}".encode(), _button_data(buttons), "кнопка «Оплаты нет» на месте")
        self.assertEqual(_button_data(buttons)[-1], b"m:homenew")

    async def test_reassign_updates_the_card(self):
        client = EditingClient()
        await self.push_card(client)
        db.claim_order(ORDER, WRITER)
        order, error = await control_bot._apply_reassign(client, ORDER, None, ADMIN)
        self.assertIsNone(error)
        self.assertEqual(len(client.edits), 1)
        self.assertIn("🆓 Свободен", client.edits[0][2], "вернули в свободные — так и написано")

    async def test_after_no_payment_the_card_is_left_alone(self):
        client = EditingClient()
        await self.push_card(client)
        await control_bot._apply_pause_payment(client, ORDER)
        self.assertEqual(db.get_order(ORDER)["payment_card_msgs"], [])
        await control_bot._apply_claim(client, ORDER, WRITER)
        self.assertEqual(client.edits, [], "«⏸ Оплаты нет» нажата — карточку не возвращаем к прежним кнопкам")

    async def test_failed_edit_does_not_break_the_claim(self):
        client = EditingClient()
        await self.push_card(client)
        client.fail_edit = True
        self.assertTrue(await control_bot._apply_claim(client, ORDER, WRITER))
        self.assertEqual(db.get_order(ORDER)["claimed_by"], WRITER)

    async def test_orders_without_a_card_are_not_touched(self):
        client = EditingClient()
        self.seed(claimed_by=None, status="in_progress")
        self.assertTrue(await control_bot._apply_claim(client, ORDER, WRITER))
        self.assertEqual(client.edits, [])


class Migration(CardButtonsBase):
    def test_existing_database_gets_the_column(self):
        self.seed()   # таблицы созданы
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute("ALTER TABLE active_orders DROP COLUMN payment_card_msgs")
        conn.commit()
        conn.close()
        self.assertEqual(db.get_order(ORDER)["payment_card_msgs"], [], "колонка добавлена при запуске, по умолчанию []")


if __name__ == "__main__":
    unittest.main()
