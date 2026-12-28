"""issues.md #26: неудачная отправка клиенту не двигает статус заказа и после
нескольких неудач подряд даёт алерт админам; длинный текст не ломает отправку;
флаг *_review_notified ставится, только если карточку получил хоть один админ."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, control_bot, db, scheduler, tg_limits  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_submit_button import ADMIN, ORDER, SubmitButtonBase  # noqa: E402


class TelegramLikeClient:
    """Отклоняет, как настоящий Telegram, подпись > 1024 и сообщение > 4096;
    fail=True — любая отправка падает (клиент заблокировал аккаунт и т.п.)."""

    def __init__(self, fail=False):
        self.fail = fail
        self.files = []      # (to, paths, caption)
        self.messages = []   # (to, text, buttons)

    async def send_file(self, to, paths, caption=None, **kwargs):
        if self.fail:
            raise ConnectionError("boom")
        if caption and tg_limits.tg_len(caption) > tg_limits.CAPTION_LIMIT:
            raise ValueError("MediaCaptionTooLongError")
        self.files.append((to, paths, caption))

    async def iter_messages(self, chat_id, limit=None):
        for message in ():      # неудачные отправки до клиента не дошли
            yield message

    async def send_message(self, to, text, buttons=None, **kwargs):
        if self.fail:
            raise ConnectionError("boom")
        if tg_limits.tg_len(text) > tg_limits.MESSAGE_LIMIT:
            raise ValueError("MessageTooLongError")
        self.messages.append((to, text, buttons))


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


class StatusStaysOnFailure(Base):
    async def test_nothing_left_to_pay(self):
        self.seed(price=1000, prepaid_amount=1000, delivered_at="2026-11-18 10:00:00",
                  deliverable_approved=True, deliverable_paths=["/x/work.docx"])
        await scheduler.check_deliveries(TelegramLikeClient(fail=True), "irina", "Ирина")
        order = self.order()
        self.assertEqual(order["status"], "in_progress", "работа не ушла — заказ не завершён")
        self.assertEqual(order["client_send_failures"], 1)
        self.assertIn("boom", order["client_send_failure_info"])

        client = TelegramLikeClient()
        await scheduler.check_deliveries(client, "irina", "Ирина")
        order = self.order()
        self.assertEqual(order["status"], "completed")
        self.assertEqual(client.files, [(1, ["/x/work.docx"], scheduler.DEFAULT_COMPLETION_TEXT)])
        self.assertEqual(order["client_send_failures"], 0)
        self.assertIsNone(order["client_send_failure_info"])

    async def test_final_payment_requisites(self):
        self.seed(price=1000, prepaid_amount=500, delivered_at="2026-11-18 10:00:00",
                  deliverable_approved=True, payment_proof_paths=["/x/proof.jpg"])
        await scheduler.check_deliveries(TelegramLikeClient(fail=True), "irina", "Ирина")
        order = self.order()
        self.assertEqual(order["status"], "in_progress", "реквизиты не ушли — доплату не ждём")
        self.assertEqual(order["payment_proof_paths"], ["/x/proof.jpg"])
        self.assertEqual(order["messages"], [])

        client = TelegramLikeClient()
        await scheduler.check_deliveries(client, "irina", "Ирина")
        self.assertEqual(self.order()["status"], "awaiting_final_payment")
        self.assertIn("500 ₽", client.messages[0][1])

    async def test_final_release_and_reply_count_failures(self):
        self.seed(status="awaiting_final_release", deliverable_paths=["/x/work.docx"])
        await scheduler.check_final_release(TelegramLikeClient(fail=True), "irina", "Ирина")
        self.assertEqual(self.order()["status"], "awaiting_final_release")
        self.assertEqual(self.order()["client_send_failures"], 1)

        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00",
                  worker_reply_approved=True, worker_reply_text="Исправила")
        await scheduler.check_correction_replies(TelegramLikeClient(fail=True), "irina", "Ирина")
        self.assertEqual(self.order()["status"], "revision_in_progress")
        self.assertIsNotNone(self.order()["worker_replied_at"])
        self.assertEqual(self.order()["client_send_failures"], 1)


class AdminAlert(Base):
    async def test_alert_once_after_n_failures_and_reset_on_success(self):
        self.seed(status="awaiting_final_release", deliverable_paths=["/x/work.docx"])
        bot = TelegramLikeClient()
        for i in range(control_bot.CLIENT_SEND_ALERT_AFTER):
            await control_bot._notify_client_send_failures(bot)
            self.assertEqual(bot.messages, [], f"до {control_bot.CLIENT_SEND_ALERT_AFTER} неудач алерта нет")
            await scheduler.check_final_release(TelegramLikeClient(fail=True), "irina", "Ирина")

        await control_bot._notify_client_send_failures(bot)
        self.assertEqual(len(bot.messages), 1)
        to, text, _ = bot.messages[0]
        self.assertEqual(to, ADMIN)
        self.assertIn(control_bot.briefs.title(ORDER), text)
        self.assertIn("сданная работа после доплаты", text)

        await scheduler.check_final_release(TelegramLikeClient(fail=True), "irina", "Ирина")
        await control_bot._notify_client_send_failures(bot)
        self.assertEqual(len(bot.messages), 1, "алерт один на серию неудач")

        await scheduler.check_final_release(TelegramLikeClient(), "irina", "Ирина")
        order = self.order()
        self.assertEqual(order["status"], "completed")
        self.assertEqual(order["client_send_failures"], 0)
        self.assertFalse(order["client_send_alerted"])

    async def test_new_order_resets_counter(self):
        self.seed(status="completed", client_send_failures=5, client_send_alerted=True)
        session = db.get_session("irina", 1)
        agent._tool_start_new_order("irina", 1, session)
        self.assertEqual(session["client_send_failures"], 0)
        self.assertFalse(session["client_send_alerted"])


class LongText(Base):
    async def test_long_revision_reply_goes_as_separate_message(self):
        long_reply = "Исправила введение. " * 120  # ~2400 символов > 1024
        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00",
                  worker_reply_approved=True, worker_reply_text=long_reply, worker_reply_paths=["/x/v2.docx"])
        client = TelegramLikeClient()
        await scheduler.check_correction_replies(client, "irina", "Ирина")
        self.assertEqual(client.files, [(1, ["/x/v2.docx"], None)])
        self.assertEqual([t for _, t, _ in client.messages], [long_reply])
        self.assertEqual(self.order()["status"], "completed")

    async def test_very_long_text_is_split(self):
        text = ("абзац " * 50 + "\n") * 40  # ~12000 символов
        client = TelegramLikeClient()
        await tg_limits.send_long_message(client, 1, text, buttons="B")
        self.assertGreater(len(client.messages), 1)
        self.assertEqual([b for _, _, b in client.messages][-1], "B", "кнопки — на последнем куске")
        self.assertIsNone(client.messages[0][2])
        self.assertEqual("".join(t for _, t, _ in client.messages).replace("\n", "").replace(" ", ""),
                         text.replace("\n", "").replace(" ", ""))

    def test_split_counts_utf16(self):
        text = "😀" * 3000  # 6000 UTF-16 units
        chunks = tg_limits.split_text(text)
        self.assertTrue(all(tg_limits.tg_len(c) <= tg_limits.MESSAGE_LIMIT for c in chunks))
        self.assertEqual("".join(chunks), text)

    async def test_long_review_card_still_reaches_admin(self):
        self.seed(delivered_at="2026-11-18 10:00:00", deliverable_note="x" * 5000,
                  deliverable_paths=["/x/work.docx"])
        bot = TelegramLikeClient()
        await control_bot._notify_pending_deliveries(bot)
        self.assertTrue(self.order()["deliverable_review_notified"])
        self.assertIsNotNone(bot.messages[-1][2], "кнопки на месте")


class ReviewNotifiedOnlyWhenDelivered(Base):
    async def test_deliverable_review(self):
        self.seed(delivered_at="2026-11-18 10:00:00", deliverable_paths=["/x/work.docx"])
        await control_bot._notify_pending_deliveries(TelegramLikeClient(fail=True))
        self.assertFalse(self.order()["deliverable_review_notified"])
        await control_bot._notify_pending_deliveries(TelegramLikeClient())
        self.assertTrue(self.order()["deliverable_review_notified"])

    async def test_reply_review(self):
        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00", worker_reply_text="x")
        await control_bot._notify_pending_replies(TelegramLikeClient(fail=True))
        self.assertFalse(self.order()["worker_reply_review_notified"])
        await control_bot._notify_pending_replies(TelegramLikeClient())
        self.assertTrue(self.order()["worker_reply_review_notified"])

    async def test_payment_review(self):
        self.seed(status="awaiting_final_release", payment_claim_at="2026-11-18 10:00:00",
                  payment_claim_note="клиент заявил доплату")
        with mock.patch.object(control_bot, "_uploaded_files", return_value=[]):
            await control_bot._notify_payment_reviews(TelegramLikeClient(fail=True))
            self.assertFalse(self.order()["payment_claim_notified"])
            await control_bot._notify_payment_reviews(TelegramLikeClient())
            self.assertTrue(self.order()["payment_claim_notified"])


if __name__ == "__main__":
    unittest.main()
