"""issues.md #24: клиент дописал правки, пока ответ исполнителя на прежние ждёт проверки
админа. Раньше новые правки затирали старые, а после отправки старого ответа заказ
закрывался как completed — дописанное оставалось без ответа и никто об этом не знал.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, control_bot, scheduler  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_submit_button import ORDER, WRITER, FakeClient, SubmitButtonBase, _button_data  # noqa: E402
from test_client_facing_text import RecordingClient  # noqa: E402

FIRST = "Поправьте введение"
SECOND = "И ещё список литературы по ГОСТу"
REPLIED_AT = "2026-11-26 10:00:00"


class SecondRoundRemarks(SubmitButtonBase):
    def setUp(self):
        super().setUp()
        for target, name in ((agent, "sync_order_to_sheet"), (control_bot, "_uploaded_files")):
            patcher = mock.patch.object(target, name, return_value=[])
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, text, urgent=False):
        session = self.order()
        result = agent._tool_request_correction("Ирина", 1, None, session, text, urgent)
        control_bot._save(session)
        return result

    def seed_reply_under_review(self, **extra):
        self.seed(status="revision_in_progress", correction_text=FIRST, correction_notified=True,
                  correction_requested_at="2026-11-26 09:00:00", worker_replied_at=REPLIED_AT,
                  worker_reply_text="Исправила введение", **extra)

    # --- agent: дописывание вместо затирания ---

    def test_remarks_appended_while_reply_under_review(self):
        self.seed_reply_under_review()
        self.assertEqual(self.request(SECOND, urgent=True), {"ok": True})
        order = self.order()
        self.assertIn(FIRST, order["correction_text"])
        self.assertIn(SECOND, order["correction_text"])
        self.assertEqual(order["status"], "revision_requested")
        self.assertFalse(order["correction_notified"])
        self.assertTrue(order["correction_urgent"])

    def test_urgent_flag_is_not_dropped_by_a_calm_addition(self):
        self.seed_reply_under_review(correction_urgent=True)
        self.request(SECOND)
        self.assertTrue(self.order()["correction_urgent"])

    def test_remarks_accepted_before_writer_was_notified(self):
        self.seed(status="revision_requested", correction_text=FIRST, correction_notified=False)
        self.assertEqual(self.request(SECOND), {"ok": True})
        self.assertIn(FIRST, self.order()["correction_text"])
        self.assertIn(SECOND, self.order()["correction_text"])

    def test_new_round_after_completion_replaces_text(self):
        self.seed(status="completed", correction_text=FIRST, correction_urgent=True)
        self.request(SECOND)
        self.assertEqual(self.order()["correction_text"], SECOND)
        self.assertFalse(self.order()["correction_urgent"])

    # --- control_bot: уведомление исполнителю, пока ответ на проверке ---

    async def test_writer_told_to_wait_while_reply_under_review(self):
        self.seed_reply_under_review()
        self.request(SECOND)
        client = FakeClient()
        await control_bot._notify_corrections(client)
        [(to, text, buttons)] = client.sent
        self.assertEqual(to, WRITER)
        self.assertIn(SECOND, text)
        self.assertIn("на проверке", text)
        self.assertEqual(_button_data(buttons), [], "ответить сейчас всё равно нельзя")
        self.assertEqual(self.order()["status"], "revision_in_progress")

    def test_admin_card_warns_about_newer_remarks(self):
        self.seed_reply_under_review()
        self.request(SECOND)
        text, _, _ = control_bot._reply_review_card(self.order())
        self.assertIn("Клиент дописал правки после этого ответа", text)

    def test_admin_card_has_no_warning_without_newer_remarks(self):
        self.seed_reply_under_review()
        text, _, _ = control_bot._reply_review_card(self.order())
        self.assertNotIn("дописал", text)

    # --- scheduler: не закрывать заказ, если дописанное без ответа ---

    async def test_relay_without_newer_remarks_completes(self):
        self.seed_reply_under_review(worker_reply_approved=True)
        await scheduler.check_correction_replies(RecordingClient(), "irina", "Ирина")
        self.assertEqual(self.order()["status"], "completed")

    async def _approve_old_reply_and_relay(self):
        _, error = await control_bot._apply_approve_reply(ORDER, 900)
        self.assertIsNone(error)
        client = RecordingClient()
        await scheduler.check_correction_replies(client, "irina", "Ирина")
        self.assertEqual(client.messages, [(1, "Исправила введение")])
        order = self.order()
        self.assertEqual(order["status"], "revision_requested")
        self.assertFalse(order["correction_notified"])
        self.assertIsNone(order["worker_replied_at"])
        self.assertIn(SECOND, order["correction_text"])

        # Исполнитель получает дописанное с рабочей кнопкой ответа.
        bot = FakeClient()
        await control_bot._notify_corrections(bot)
        [(to, text, buttons)] = bot.sent
        self.assertEqual(to, WRITER)
        self.assertIn(SECOND, text)
        self.assertEqual(_button_data(buttons), [f"sub:r:{ORDER}".encode()])
        self.assertIsNotNone(control_bot._submit_button(self.order(), WRITER))

    async def test_relay_after_writer_was_told_reopens_round(self):
        self.seed_reply_under_review()
        self.request(SECOND)
        await control_bot._notify_corrections(FakeClient())  # «дождитесь проверки»
        await self._approve_old_reply_and_relay()

    async def test_relay_before_writer_was_told_still_reaches_writer(self):
        # Тик планировщика раньше тика бота — раньше заказ закрывался и
        # list_pending_corrections (нужен revision_requested) правки уже не видел.
        self.seed_reply_under_review()
        self.request(SECOND)
        await self._approve_old_reply_and_relay()


if __name__ == "__main__":
    unittest.main()
