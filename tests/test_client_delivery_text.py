"""issues.md #29: админ может добавить к готовой работе свой текст клиенту
(«✏️ Текст клиенту» на карточке проверки). Текст идёт перед стандартным,
меняется только до одобрения, сбрасывается при отклонении и новом заказе."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, control_bot, db, scheduler  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_submit_button import (ADMIN, ORDER, WRITER, FakeCallbackEvent, FakeMessage,  # noqa: E402
                                FakeNewMessageEvent, FakeTelegramClient, SubmitButtonBase, _StopLoop,
                                _button_data)
from test_client_send_failures import TelegramLikeClient  # noqa: E402

PENDING = dict(delivered_at="2026-11-27 10:00:00")
CUSTOM = "Отчёт об антиплагиате — во втором файле."


class Base(SubmitButtonBase):
    def setUp(self):
        super().setUp()
        for target, name in ((agent, "sync_order_to_sheet"),):
            patcher = mock.patch.object(target, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(agent, "_payment_requisites",
                                    return_value={"phone": "+7", "recipient": "И.", "bank": "Банк"})
        patcher.start()
        self.addCleanup(patcher.stop)


class FieldAndScheduler(Base):
    def test_round_trips_through_db(self):
        self.seed(**PENDING)
        self.assertIsNone(self.order()["client_delivery_text"])
        self.seed(client_delivery_text=CUSTOM, **PENDING)
        self.assertEqual(self.order()["client_delivery_text"], CUSTOM)

    def test_completion_text(self):
        self.assertEqual(scheduler.completion_text({"client_delivery_text": None}), scheduler.DEFAULT_COMPLETION_TEXT)
        self.assertEqual(scheduler.completion_text({"client_delivery_text": "  "}), scheduler.DEFAULT_COMPLETION_TEXT)
        self.assertEqual(scheduler.completion_text({"client_delivery_text": CUSTOM}),
                         f"{CUSTOM}\n\n{scheduler.THANKS_TEXT}")

    def test_admin_text_replaces_the_ready_phrase(self):
        """«Смотрите … Работа готова, отправляю!» — после живого текста готовая фраза выдавала автомат (issues.md #134)."""
        self.assertEqual(scheduler.ready_text({"client_delivery_text": CUSTOM}), CUSTOM)
        self.assertEqual(scheduler.ready_text({"client_delivery_text": None}), scheduler.READY_TEXT)

    async def test_nothing_left_to_pay_uses_custom_text(self):
        self.seed(price=1000, prepaid_amount=1000, deliverable_approved=True, deliverable_paths=["/x/w.docx"],
                  client_delivery_text=CUSTOM, **PENDING)
        client = TelegramLikeClient()
        await scheduler.check_deliveries(client, "irina", "Ирина")
        expected = f"{CUSTOM}\n\n{scheduler.THANKS_TEXT}"
        self.assertEqual(client.files, [(1, ["/x/w.docx"], expected)])
        self.assertEqual(self.order()["messages"][-1]["content"], expected)

    async def test_final_release_uses_custom_text(self):
        self.seed(status="awaiting_final_release", deliverable_paths=["/x/w.docx"],
                  client_delivery_text=CUSTOM, **PENDING)
        client = TelegramLikeClient()
        await scheduler.check_final_release(client, "irina", "Ирина")
        self.assertEqual(client.files, [(1, ["/x/w.docx"], f"{CUSTOM}\n\n{scheduler.THANKS_TEXT}")])

    async def test_default_when_null(self):
        self.seed(status="awaiting_final_release", deliverable_paths=["/x/w.docx"], **PENDING)
        client = TelegramLikeClient()
        await scheduler.check_final_release(client, "irina", "Ирина")
        self.assertEqual(client.files, [(1, ["/x/w.docx"], scheduler.DEFAULT_COMPLETION_TEXT)])

    async def test_long_custom_text_goes_as_separate_message(self):
        long_text = "а" * 2000
        self.seed(status="awaiting_final_release", deliverable_paths=["/x/w.docx"],
                  client_delivery_text=long_text, **PENDING)
        client = TelegramLikeClient()
        await scheduler.check_final_release(client, "irina", "Ирина")
        self.assertEqual(client.files, [(1, ["/x/w.docx"], None)])
        self.assertTrue(client.messages[0][1].startswith(long_text))


class Resets(Base):
    async def test_reject_clears_it(self):
        self.seed(client_delivery_text=CUSTOM, **PENDING)
        order, error = await control_bot._apply_reject_deliverable(TelegramLikeClient(), ORDER, "переделать", ADMIN)
        self.assertIsNone(error)
        self.assertIsNone(self.order()["client_delivery_text"])

    def test_new_order_clears_it(self):
        self.seed(status="completed", client_delivery_text=CUSTOM, **PENDING)
        session = db.get_session("irina", 1)
        self.assertEqual(session["client_delivery_text"], CUSTOM)
        agent._tool_start_new_order("irina", 1, session)
        self.assertIsNone(session["client_delivery_text"])


class Card(Base):
    def test_card_shows_default_and_set_button(self):
        self.seed(**PENDING)
        text, buttons, _ = control_bot._deliverable_review_card(self.order())
        self.assertIn(f"«{scheduler.DEFAULT_COMPLETION_TEXT}»", text)
        data = _button_data(buttons)
        self.assertIn(f"cdt:set:{ORDER}".encode(), data)
        self.assertNotIn(f"cdt:reset:{ORDER}".encode(), data)

    def test_card_shows_custom_text_and_reset_button(self):
        self.seed(client_delivery_text=CUSTOM, **PENDING)
        text, buttons, _ = control_bot._deliverable_review_card(self.order())
        self.assertIn(f"«{CUSTOM}\n\n{scheduler.THANKS_TEXT}»", text)
        self.assertIn(f"cdt:reset:{ORDER}".encode(), _button_data(buttons))


class Handlers(Base):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"CONTROL_BOT_TOKEN": "t", "API_ID": "1", "API_HASH": "h"})
        env.start()
        self.addCleanup(env.stop)
        patch = mock.patch.object(control_bot, "TelegramClient", FakeTelegramClient)
        patch.start()
        self.addCleanup(patch.stop)
        with self.assertRaises(_StopLoop):
            control_bot.run_control_bot()
        self.client = FakeTelegramClient.last
        self.cb_builder, self.cb = self.client.handler("_cb_client_delivery_text")
        self.catch = self.client.handler("_catch_pending_admin_input")[1]

    async def tap(self, data, sender_id=ADMIN):
        event = FakeCallbackEvent(self.cb_builder, data, sender_id)
        await self.cb(event)
        return event

    async def type_text(self, text, sender_id=ADMIN):
        event = FakeNewMessageEvent(FakeMessage(None), raw_text=text, sender_id=sender_id)
        await self.catch(event)
        return event

    async def test_writer_gets_no_access(self):
        self.seed(**PENDING)
        event = await self.tap(f"cdt:set:{ORDER}", sender_id=WRITER)
        self.assertEqual(event.answers, [("Нет доступа.", True)])
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        event = await self.tap(f"cdt:reset:{ORDER}", sender_id=WRITER)
        self.assertEqual(event.answers, [("Нет доступа.", True)])

    async def test_admin_sets_text_and_card_is_resent(self):
        self.seed(**PENDING)
        start = await self.tap(f"cdt:set:{ORDER}")
        self.assertIn("Напишите следующим сообщением", start.responses[0][0])
        reply = await self.type_text(CUSTOM)
        self.assertIn("сохранён", reply.replies[0][0])
        order = self.order()
        self.assertEqual(order["client_delivery_text"], CUSTOM)
        self.assertFalse(order["deliverable_approved"])
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        cards = [t for to, t, _ in self.client.sent if to == ADMIN and "Работа на проверку" in t]
        self.assertEqual(len(cards), 1)
        self.assertIn(CUSTOM, cards[0])

    async def test_too_long_keeps_waiting(self):
        self.seed(**PENDING)
        await self.tap(f"cdt:set:{ORDER}")
        reply = await self.type_text("я" * (scheduler.CLIENT_DELIVERY_TEXT_LIMIT + 1))
        self.assertIn("Слишком длинно", reply.replies[0][0])
        self.assertIsNotNone(db.get_pending_admin_input(ADMIN))
        self.assertIsNone(self.order()["client_delivery_text"])

    async def test_command_cancels(self):
        self.seed(**PENDING)
        await self.tap(f"cdt:set:{ORDER}")
        await self.type_text("/orders")
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        self.assertIsNone(self.order()["client_delivery_text"])

    async def test_not_editable_after_approval(self):
        self.seed(deliverable_approved=True, **PENDING)
        event = await self.tap(f"cdt:set:{ORDER}")
        self.assertTrue(event.answers[0][1])
        self.assertIn("только до одобрения", event.answers[0][0])
        self.assertIsNone(db.get_pending_admin_input(ADMIN))

    async def test_approved_while_typing(self):
        self.seed(**PENDING)
        await self.tap(f"cdt:set:{ORDER}")
        self.seed(deliverable_approved=True, **PENDING)
        reply = await self.type_text(CUSTOM)
        self.assertIn("только до одобрения", reply.replies[0][0])
        self.assertIsNone(self.order()["client_delivery_text"])

    async def test_reset_to_standard(self):
        self.seed(client_delivery_text=CUSTOM, **PENDING)
        event = await self.tap(f"cdt:reset:{ORDER}")
        self.assertFalse(event.answers[0][1])
        self.assertIsNone(self.order()["client_delivery_text"])
        # issues.md #40: кнопки действий со старой карточки убраны, остаётся только навигация.
        self.assertEqual(_button_data(event.edits[0][1]), [b"m:home"], "кнопки со старой карточки убраны")
        self.assertIn("Текст сброшен", event.edits[0][0])


if __name__ == "__main__":
    unittest.main()
