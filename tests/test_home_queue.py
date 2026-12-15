"""Офлайн-тесты шага 2 редизайна бота команды (bot/control_bot.py, issues.md #40).

- главная своя у исполнителя и у админа, со счётчиками;
- у админа одна очередь «📥 Ждут решения»: эскалации, потом сдачи и ответы на правки,
  от старых к новым;
- уведомления — те же карточки, плюс ряд «📖 Подробнее · 🏠 Меню»;
- после действия карточка остаётся на месте с отметкой «кто и когда», кнопки действий
  уходят, навигация остаётся;
- вопрос «напишите следующим сообщением» снимается кнопкой «✖ Отмена».

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from telethon import Button

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
from tests.test_menu_cards import ADMIN, WRITER, CardsBase, _texts  # noqa: E402
from tests.test_submit_button import (FakeCallbackEvent, FakeTelegramClient, _StopLoop,  # noqa: E402
                                      _button_data)


def _data(buttons) -> list[str]:
    return [b.decode() for b in _button_data(buttons)]


class CardEvent(FakeCallbackEvent):
    """Нажатие на карточке с настоящими кнопками (у FakeCallbackEvent сообщение без кнопок)."""

    def __init__(self, builder, data, sender_id, text, buttons):
        super().__init__(builder, data, sender_id)
        self._message = mock.Mock(text=text, buttons=buttons)

    async def get_message(self):
        return self._message


class Base(CardsBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"CONTROL_BOT_TOKEN": "t", "API_ID": "1", "API_HASH": "h"})
        env.start()
        self.addCleanup(env.stop)
        patch = mock.patch.object(control_bot, "TelegramClient", FakeTelegramClient)
        patch.start()
        self.addCleanup(patch.stop)
        names = mock.patch.object(control_bot, "_display_name", mock.AsyncMock(return_value="@boss"))
        names.start()
        self.addCleanup(names.stop)
        with self.assertRaises(_StopLoop):
            control_bot.run_control_bot()

    async def tap(self, data: str, sender_id: int = ADMIN, handler: str = "_cb_menu") -> FakeCallbackEvent:
        builder, fn = FakeTelegramClient.last.handler(handler)
        event = FakeCallbackEvent(builder, data, sender_id)
        await fn(event)
        return event

    def escalate(self, order_id="irina-1-a", chat_id=1, at="2026-12-15 09:00:00", **extra):
        return self.seed(order_id=order_id, chat_id=chat_id, paused=True, escalated_at=at,
                         escalation_reason="Клиент просит скидку", **extra)


class HomeScreens(Base):
    def test_writer_home_has_only_writer_sections(self):
        self.seed(order_id="irina-1-a", chat_id=1)
        self.seed(order_id="irina-2-a", chat_id=2, claimed_by=WRITER,
                  collected={"deadline": (date.today() + timedelta(days=1)).isoformat()})
        text, rows = control_bot._menu_home_view("worker", WRITER)
        self.assertEqual(_data(rows), ["m:cat:orders:0", "m:cat:my:0", "m:set"])
        self.assertEqual(_texts(rows), ["🆕 Свободные заказы (1)", "📋 Мои заказы (1)", "⚙️ Настройки"])
        self.assertIn("✍️ У вас в работе: 1", text)
        self.assertIn("⏰ Срок сегодня, завтра или уже прошёл: 1", text)
        self.assertNotIn("Ждут", text)

    def test_admin_home_counts_the_queue(self):
        self.seed(order_id="irina-1-a", chat_id=1, claimed_by=WRITER, delivered_at="2026-12-15 10:00:00")
        self.escalate(order_id="irina-2-a", chat_id=2)
        text, rows = control_bot._menu_home_view("admin", ADMIN)
        self.assertEqual(_data(rows), ["m:cat:queue:0", "m:cat:my:0", "m:orders", "m:staff", "m:set"])
        self.assertEqual(_texts(rows)[0], "📥 Ждут решения (2)")
        self.assertIn("📥 Ждут вашего решения: 2", text)
        self.assertIn("✍️ У вас в работе пока ничего нет", text)

    def test_home_has_no_typed_commands_or_chat_ids(self):
        self.seed(claimed_by=WRITER)
        for role, sender in (("worker", WRITER), ("admin", ADMIN)):
            text, _ = control_bot._menu_home_view(role, sender)
            self.assertNotIn("/", text, role)
            self.assertNotIn("chat_id", text, role)

    async def test_writer_cannot_open_admin_screens(self):
        for data in ("m:cat:queue:0", "m:orders"):
            event = await self.tap(data, sender_id=WRITER)
            self.assertEqual(event.answers, [("Нет доступа.", True)], data)
            self.assertEqual(event.edits, [], data)

    async def test_orders_submenu_and_back_button(self):
        self.seed(order_id="irina-1-a", chat_id=1, claimed_by=WRITER)
        self.seed(order_id="irina-2-a", chat_id=2)
        event = await self.tap("m:orders")
        text, rows = event.edits[0]
        self.assertEqual(_data(rows), ["m:cat:active:0", "m:cat:orders:0", "m:cat:stalled:0",
                                       "m:cat:problem:0", "m:cat:payout:0", "m:home"])
        self.assertEqual(_texts(rows)[:2], ["🛠 В работе (1)", "🆕 Свободные заказы (1)"])
        event = await self.tap("m:cat:active:0")
        _, rows = event.edits[0]
        self.assertEqual(_data(rows)[-2:], ["m:orders", "m:home"], "«◀️ Назад» ведёт в «🗂 Заказы»")
        event = await self.tap("m:cat:my:0", sender_id=WRITER)
        self.assertNotIn("m:orders", _data(event.edits[0][1]), "у исполнителя подменю нет")


class DecisionQueue(Base):
    def test_escalations_first_then_reviews_oldest_first(self):
        self.seed(order_id="irina-1-a", chat_id=1, claimed_by=WRITER, delivered_at="2026-12-15 12:00:00")
        self.seed(order_id="irina-2-a", chat_id=2, claimed_by=WRITER, status="revision_in_progress",
                  worker_replied_at="2026-12-15 08:00:00", worker_reply_text="Исправил")
        self.escalate(order_id="irina-3-a", chat_id=3, at="2026-12-15 14:00:00")
        self.escalate(order_id="irina-4-a", chat_id=4, at="2026-12-15 07:00:00")
        ids = [s["_card_id"] for s in control_bot._cat_queue_fetch(ADMIN)]
        self.assertEqual(ids, ["e-irina-4", "e-irina-3", "r-irina-2-a", "d-irina-1-a"])

    async def test_escalation_and_review_of_one_order_open_separately(self):
        self.escalate(order_id="irina-1-a", chat_id=1, claimed_by=WRITER, delivered_at="2026-12-15 10:00:00")
        event = await self.tap("m:full:queue:0:d-irina-1-a")
        text, rows = event.edits[0]
        self.assertIn("Работа на проверку", text)
        self.assertIn("approve_delivery:irina-1-a", _data(rows))
        self.assertIn("m:cat:queue:1:d-irina-1-a", _data(rows), "«Свернуть» — к той же карточке")
        event = await self.tap("m:cat:queue:0:e-irina-1")
        self.assertIn("Нужна помощь админа", event.edits[0][0])

    def test_escalation_card_has_no_chat_id_or_typed_commands(self):
        session = self.escalate()
        text, rows = control_bot._escalation_card(session)
        self.assertNotIn("chat_id", text)
        self.assertNotIn("/resume", text)
        self.assertIn("Клиент просит скидку", text)
        self.assertEqual(_texts(rows)[0], "▶️ Включить бота")

    def test_review_card_keeps_warning_about_newer_remarks(self):
        session = self.seed(status="revision_in_progress", claimed_by=WRITER, worker_replied_at="2026-12-15 08:00:00",
                            worker_reply_text="Исправил", correction_requested_at="2026-12-15 09:00:00")
        text, _, _ = control_bot._reply_review_card(session)
        self.assertIn("Клиент дописал правки после этого ответа", text)

    def test_alert_nav_row(self):
        self.assertEqual(_data([control_bot._alert_nav_row("d-irina-1-a")]),
                         ["m:full:queue:0:d-irina-1-a", "m:home"])
        self.assertEqual(_data([control_bot._alert_nav_row(None)]), ["m:home"])
        long_id = "d-albert-7012345678-1765800000123456789"
        self.assertLessEqual(len(_data([control_bot._alert_nav_row(long_id)])[0].encode()),
                             control_bot.CALLBACK_DATA_LIMIT)


class InPlaceStamp(Base):
    async def test_approve_stamps_card_and_keeps_only_navigation(self):
        self.seed(claimed_by=WRITER, delivered_at="2026-12-15 10:00:00")
        builder, fn = FakeTelegramClient.last.handler("_cb_approve_delivery")
        buttons = [[Button.inline("✅ Одобрить", b"approve_delivery:irina-1-a")],
                   [Button.inline("📖 Подробнее", b"m:full:queue:0:d-irina-1-a")],
                   [Button.inline("◀️", b"m:cat:queue:1"), Button.inline("1 / 2", b"m:noop"),
                    Button.inline("▶️", b"m:cat:queue:1")],
                   [Button.inline("🏠 Меню", b"m:home")]]
        event = CardEvent(builder, "approve_delivery:irina-1-a", ADMIN, "📦 Работа на проверку", buttons)
        await fn(event)
        self.assertEqual(event.answers, [(None, False)], "успех — без всплывающего окна")
        text, rows = event.edits[0]
        self.assertTrue(text.startswith("📦 Работа на проверку\n\n✅ Одобрено"))
        self.assertIn("· @boss, сегодня в ", text)
        self.assertEqual(_data(rows), ["m:cat:queue:1", "m:noop", "m:cat:queue:1", "m:home"])
        self.assertTrue(db.get_order("irina-1-a")["deliverable_approved"])

    async def test_second_admin_gets_already_handled_toast(self):
        self.seed(claimed_by=WRITER, delivered_at="2026-12-15 10:00:00", deliverable_approved=True)
        event = await self.tap("approve_delivery:irina-1-a", handler="_cb_approve_delivery")
        self.assertTrue(event.answers[0][1])
        self.assertEqual(event.edits, [])

    async def test_pause_payment_keeps_found_button(self):
        self.seed(claimed_by=WRITER, payment_claim_at="2026-12-15 10:00:00")
        with mock.patch.object(control_bot, "_apply_pause_payment",
                               mock.AsyncMock(return_value=(db.get_order("irina-1-a"), None))):
            event = await self.tap("pause_payment:irina-1-a", handler="_cb_pause_payment")
        text, rows = event.edits[0]
        self.assertIn("⏸ Оплаты нет", text)
        self.assertEqual(_data(rows), ["resume_payment:irina-1-a", "m:home"])


class CancelButton(Base):
    async def test_reject_prompt_cancels_with_a_button(self):
        self.seed(claimed_by=WRITER, delivered_at="2026-12-15 10:00:00")
        event = await self.tap("reject_delivery:irina-1-a", handler="_cb_reject_delivery")
        prompt, rows = event.responses[0]
        self.assertNotIn("команд", prompt)
        self.assertEqual(_data(rows), ["m:cancel:reject_delivery"])
        self.assertEqual(db.get_pending_admin_input(ADMIN)["kind"], "reject_delivery")

        event = await self.tap("m:cancel:reject_delivery")
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        self.assertIn("✖ Отменено", event.edits[0][0])
        self.assertFalse(db.get_order("irina-1-a")["deliverable_approved"], "работа по-прежнему ждёт решения")

        event = await self.tap("m:cancel:reject_delivery")
        self.assertEqual(event.answers[0], ("Уже нечего отменять.", False))

    async def test_old_cancel_button_does_not_cancel_a_newer_question(self):
        db.set_pending_admin_input(ADMIN, control_bot.CLIENT_TEXT_KIND, "irina-1-a")
        await self.tap("m:cancel:reject_delivery")
        self.assertEqual(db.get_pending_admin_input(ADMIN)["kind"], control_bot.CLIENT_TEXT_KIND)

    async def test_client_text_prompt_has_cancel_button(self):
        self.seed(claimed_by=WRITER, delivered_at="2026-12-15 10:00:00")
        event = await self.tap("cdt:set:irina-1-a", handler="_cb_client_delivery_text")
        prompt, rows = event.responses[0]
        self.assertIn("Напишите следующим сообщением", prompt)
        self.assertNotIn("Любая команда", prompt)
        self.assertEqual(_data(rows), [f"m:cancel:{control_bot.CLIENT_TEXT_KIND}"])


if __name__ == "__main__":
    unittest.main()
