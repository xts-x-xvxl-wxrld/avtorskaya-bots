"""«✖️ Отменить заказ» в боте команды (issues.md #50).

Заказ, по которому названа цена (quoted, discount_offered), а клиент молчит, админ закрывает
кнопкой на карточке: подтверждение → статус cancelled той же функцией, что и отмена клиентом
(agent._cancel_quotes, #75), заказ уходит из «Ждём клиента», фокус чата — на следующий открытый
заказ (#76). Клиенту ничего не отправляется. Когда реквизиты уже ушли (awaiting_*), кнопки нет.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, control_bot, db  # noqa: E402
from tests.test_home_queue import _data  # noqa: E402
from tests.test_menu_cards import ADMIN, WRITER  # noqa: E402
from tests.test_orders_actions import OrdersBase  # noqa: E402

ORDER = "irina-1-a"
OTHER = "irina-1-b"


class AdminCancelBase(OrdersBase):
    def setUp(self):
        super().setUp()
        sync = mock.patch.object(agent, "sync_order_to_sheet")
        self.sync = sync.start()
        self.addCleanup(sync.stop)
        events = mock.patch.object(agent.usage, "record_event")
        self.events = events.start()
        self.addCleanup(events.stop)


class CancelButton(AdminCancelBase):
    def test_quote_statuses_get_the_button(self):
        for status in ("quoted", "discount_offered"):
            self.seed(status=status, price=5000, saved=True)
            self.assertIn(f"o:cx:s0:{ORDER}", self.card_data("stalled"), status)

    def test_no_button_once_requisites_went_out_or_work_started(self):
        for status in ("awaiting_prepayment", "awaiting_final_payment"):
            self.seed(status=status, price=5000, saved=True)
            self.assertNotIn(f"o:cx:s0:{ORDER}", self.card_data("stalled"), status)
        self.seed(status="in_progress", claimed_by=WRITER, price=5000, saved=True)
        self.assertFalse([d for d in self.card_data("active") if d.startswith("o:cx")])


class CancelFlow(AdminCancelBase):
    async def test_confirm_first_then_cancel(self):
        self.seed(status="quoted", price=5000, saved=True)
        event = await self.tap_order(f"o:cx:s0:{ORDER}")
        text, rows = event.edits[0]
        self.assertIn("Отменить заказ?", text)
        self.assertIn("Клиенту ничего не отправится", text)
        self.assertIn(f"o:ycx:s0:{ORDER}", _data(rows))
        self.assertEqual(db.get_order(ORDER)["status"], "quoted", "пока не подтвердили — ничего не меняем")

        event = await self.tap_order(f"o:ycx:s0:{ORDER}")
        self.assertEqual(db.get_order(ORDER)["status"], "cancelled")
        self.assertEqual(db.list_stalled_quotes_and_invoices(), [], "ушёл из «Ждём клиента»")
        text, rows = event.edits[0]
        self.assertIn("✖️ Заказ отменён", text)
        self.assertIn("Отменён", text)
        self.assertEqual(_data(rows), ["m:cat:stalled:0", "m:home"])
        self.sync.assert_called_once()
        self.assertEqual(self.sync.call_args.args[3]["status"], "cancelled", "строка в таблице обновлена")
        event_names = [c.args[0] for c in self.events.call_args_list]
        self.assertIn("admin_cancelled", event_names)
        self.assertNotIn("client_cancelled", event_names)
        meta = self.events.call_args_list[event_names.index("admin_cancelled")].args[1]
        self.assertEqual(meta["actor"], ADMIN)

    async def test_old_button_after_requisites_went_out_is_refused(self):
        self.seed(status="awaiting_prepayment", price=5000, saved=True)
        event = await self.tap_order(f"o:ycx:s0:{ORDER}")
        self.assertEqual(event.answers, [(control_bot.ADMIN_CANCEL_REFUSED, True)])
        self.assertEqual(db.get_order(ORDER)["status"], "awaiting_prepayment")
        self.sync.assert_not_called()

    async def test_second_press_is_refused(self):
        self.seed(status="discount_offered", price=5000, saved=True)
        await self.tap_order(f"o:ycx:-:{ORDER}")
        event = await self.tap_order(f"o:ycx:-:{ORDER}")
        self.assertEqual(event.answers, [(control_bot.ADMIN_CANCEL_REFUSED, True)])
        self.assertEqual(self.sync.call_count, 1)

    async def test_writer_cannot_cancel(self):
        self.seed(status="quoted", price=5000, saved=True)
        event = await self.tap_order(f"o:ycx:-:{ORDER}", sender_id=WRITER)
        self.assertEqual(event.answers, [("Нет доступа.", True)])
        self.assertEqual(db.get_order(ORDER)["status"], "quoted")

    async def test_referral_credit_goes_back(self):
        self.seed(status="quoted", price=5000, saved=True, discount_type="referral_credit")
        with mock.patch.object(agent.db, "release_referral_credit", return_value=True) as release:
            await self.tap_order(f"o:ycx:-:{ORDER}")
        release.assert_called_once_with(ORDER)
        self.assertEqual(db.get_order(ORDER)["discount_type"], "none")


class CancelMovesFocus(AdminCancelBase):
    async def test_focus_moves_to_the_order_still_open(self):
        self.seed(order_id=OTHER, status="collecting", collected={"work_type": "эссе"})
        self.seed(order_id=ORDER, status="quoted", price=5000, saved=True, focus_order_id=ORDER)
        self.assertEqual(db.get_session("irina", 1)["focus_order_id"], ORDER)
        await self.tap_order(f"o:ycx:-:{ORDER}")
        self.assertEqual(db.get_session("irina", 1)["focus_order_id"], OTHER)

    async def test_focus_on_another_order_stays(self):
        self.seed(order_id=ORDER, status="quoted", price=5000, saved=True)
        self.seed(order_id=OTHER, status="collecting", collected={"work_type": "эссе"}, focus_order_id=OTHER)
        await self.tap_order(f"o:ycx:-:{ORDER}")
        self.assertEqual(db.get_order(ORDER)["status"], "cancelled")
        self.assertEqual(db.get_session("irina", 1)["focus_order_id"], OTHER)

    async def test_only_order_keeps_focus(self):
        self.seed(status="quoted", price=5000, saved=True)
        await self.tap_order(f"o:ycx:-:{ORDER}")
        self.assertEqual(db.get_session("irina", 1)["focus_order_id"], ORDER)


if __name__ == "__main__":
    unittest.main()
