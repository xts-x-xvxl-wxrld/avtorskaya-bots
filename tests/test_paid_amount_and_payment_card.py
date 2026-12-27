"""Офлайн-тесты issues.md #41 (найдено на живом тестовом заказе 2026-12-15).

1. После доплаты карточки показывали «оплачено <предоплата> ₽» — сумма бралась только из
   prepaid_amount. Теперь в awaiting_final_release / completed оплачена вся цена.
2. «🏠 Меню» на уведомлении о проверке оплаты заменяло это уведомление главной, и кнопка
   «⏸ Оплаты нет» пропадала (в меню проверки после уведомления нет). Теперь главная
   открывается новым сообщением, уведомление остаётся.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
from tests.test_card_buttons import ADMIN, ORDER, CardButtonsBase, StrictClient, _button_data  # noqa: E402
from tests.test_home_queue import Base as MenuBase  # noqa: E402


class PaidAmount(unittest.TestCase):
    def order(self, status):
        return {"status": status, "price": 1000, "prepaid_amount": 500}

    def test_before_final_payment_only_prepayment_is_paid(self):
        for status in ("in_progress", "awaiting_final_payment"):
            self.assertEqual(control_bot._money_line(self.order(status)), "💰 1000 ₽ · оплачено 500 ₽", status)

    def test_after_final_payment_full_price_is_paid(self):
        for status in ("awaiting_final_release", "completed"):
            self.assertEqual(control_bot._money_line(self.order(status)), "💰 1000 ₽ · оплачено 1000 ₽", status)

    def test_corrections_after_full_payment_show_the_full_price(self):
        """issues.md #70, живой тест 2026-12-23: курсовая 8190 ₽ на правках — «оплачено 4095 ₽»."""
        for status in ("revision_requested", "revision_in_progress"):
            self.assertEqual(control_bot._money_line(self.order(status)), "💰 1000 ₽ · оплачено 1000 ₽", status)

    def test_every_correction_status_counts_as_fully_paid(self):
        from bot import agent
        for status in agent._CORRECTION_STATUSES:
            self.assertIn(status, control_bot.FULLY_PAID_STATUSES)

    def test_no_price_falls_back_to_prepayment(self):
        self.assertEqual(control_bot._paid_amount({"status": "completed", "price": None, "prepaid_amount": 500}), 500)


class PaidAmountOnCards(CardButtonsBase):
    def test_full_and_broadcast_cards_show_full_payment_when_completed(self):
        order = self.seed(status="completed", price=1000, prepaid_amount=500)
        self.assertIn("💵 Уже оплачено: 1000 ₽", control_bot._full_card(order, "admin"))
        self.assertIn("💰 1000 ₽ · оплачено 1000 ₽", control_bot._format_order(order, "admin"))


class PaymentReviewMenuButton(CardButtonsBase):
    async def test_alert_menu_button_opens_a_new_message(self):
        order = self.seed(status="awaiting_final_release", payment_claim_note="Доплата 500 ₽")
        client = StrictClient()
        with mock.patch.object(db, "list_pending_payment_reviews", return_value=[order]):
            await control_bot._notify_payment_reviews(client)
        data = _button_data(client.messages[0][2])
        self.assertIn(f"pause_payment:{ORDER}".encode(), data)
        self.assertEqual(data[-1], b"m:homenew")
        self.assertNotIn(b"m:home", data, "«Меню», заменяющее уведомление, убрало бы «Оплаты нет»")


class HomeNewHandler(MenuBase):
    async def test_homenew_responds_and_does_not_edit(self):
        event = await self.tap("m:homenew")
        self.assertEqual(event.edits, [], "уведомление с «⏸ Оплаты нет» не должно меняться")
        self.assertEqual(len(event.responses), 1)
        text, _rows = event.responses[0]
        self.assertEqual(text, control_bot._menu_home_view("admin", ADMIN)[0])


if __name__ == "__main__":
    unittest.main()
