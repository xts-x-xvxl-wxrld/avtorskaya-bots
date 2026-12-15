"""issues.md #23: комментарий исполнителя при сдаче работы — только для команды,
клиенту всегда уходит DEFAULT_COMPLETION_TEXT; комментарий отклонённой сдачи не
переживает повторную сдачу; карточки проверки прямо говорят, что получит клиент."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, control_bot, scheduler  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_submit_button import (  # noqa: E402
    ORDER, WRITER, FakeClient, FakeMessage, SubmitButtonBase,
)

SECRET = "антиплагиат 62%, дотянул вручную"


class RecordingClient:
    def __init__(self):
        self.files = []      # (chat_id, paths, caption)
        self.messages = []   # (chat_id, text)
        self.buttons = []    # (chat_id, buttons) — кнопки под каждым send_message, в том же порядке

    async def send_file(self, to, paths, caption=None, **kwargs):
        self.files.append((to, paths, caption))

    async def send_message(self, to, text, **kwargs):
        self.messages.append((to, text))
        self.buttons.append((to, kwargs.get("buttons")))


class ClientNeverSeesWriterNote(SubmitButtonBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(agent, "sync_order_to_sheet")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _everything_client_saw(self, client):
        return [c for _, _, c in client.files] + [t for _, t in client.messages]

    async def test_nothing_left_to_pay(self):
        self.seed(price=1000, prepaid_amount=1000, delivered_at="2026-11-18 10:00:00",
                  deliverable_approved=True, deliverable_paths=["/x/work.docx"], deliverable_note=SECRET)
        client = RecordingClient()
        await scheduler.check_deliveries(client, "irina", "Ирина")
        self.assertEqual(client.files, [(1, ["/x/work.docx"], scheduler.DEFAULT_COMPLETION_TEXT)])
        self.assertNotIn(SECRET, " ".join(self._everything_client_saw(client)))

    async def test_final_release(self):
        self.seed(status="awaiting_final_release", deliverable_paths=["/x/work.docx"], deliverable_note=SECRET)
        client = RecordingClient()
        await scheduler.check_final_release(client, "irina", "Ирина")
        self.assertEqual(client.files, [(1, ["/x/work.docx"], scheduler.DEFAULT_COMPLETION_TEXT)])
        self.assertEqual(self.order()["status"], "completed")
        self.assertNotIn(SECRET, " ".join(self._everything_client_saw(client)))
        self.assertNotIn(SECRET, " ".join(m["content"] for m in self.order()["messages"]))

    async def test_revision_reply_is_still_relayed_as_is(self):
        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00",
                  worker_reply_approved=True, worker_reply_text="Исправила введение")
        client = RecordingClient()
        await scheduler.check_correction_replies(client, "irina", "Ирина")
        self.assertEqual(client.messages, [(1, "Исправила введение")])


class StaleNoteOnResubmission(SubmitButtonBase):
    async def test_reject_clears_note_and_resubmit_without_text_has_none(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        await control_bot._submit_collect(_Evt(), [FakeMessage("a.docx")], SECRET)
        self.assertIsNone(await control_bot._submit_confirm(WRITER, ORDER))
        self.assertEqual(self.order()["deliverable_note"], SECRET)

        _, error = await control_bot._apply_reject_deliverable(FakeClient(), ORDER, "переделай", 900)
        self.assertIsNone(error)
        self.assertIsNone(self.order()["deliverable_note"])

        await control_bot._submit_start(WRITER, "w", ORDER)
        await control_bot._submit_collect(_Evt(), [FakeMessage("b.docx")], "")
        self.assertIsNone(await control_bot._submit_confirm(WRITER, ORDER))
        self.assertIsNone(self.order()["deliverable_note"])


class ReviewCardsSayWhatClientGets(SubmitButtonBase):
    def test_deliverable_card(self):
        self.seed(delivered_at="2026-11-18 10:00:00", deliverable_note=SECRET)
        text, _, _ = control_bot._deliverable_review_card(self.order())
        self.assertIn(SECRET, text)
        self.assertIn("клиенту не уходит", text)
        self.assertIn(scheduler.DEFAULT_COMPLETION_TEXT, text)

    def test_reply_card(self):
        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00",
                  worker_reply_text="Исправила введение")
        text, _, _ = control_bot._reply_review_card(self.order())
        self.assertIn("Клиент получит этот текст как есть", text)
        self.assertIn("Исправила введение", text)

        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00", worker_reply_text=None)
        text, _, _ = control_bot._reply_review_card(self.order())
        self.assertIn(scheduler.DEFAULT_REVISION_REPLY_TEXT, text)

    def test_writer_prompts(self):
        work, _ = control_bot._submit_draft_view(ORDER, "w", {}, intro=True)
        self.assertIn("клиенту он не отправляется", work)
        reply, _ = control_bot._submit_draft_view(ORDER, "r", {}, intro=True)
        self.assertIn("уйдёт клиенту как есть", reply)


class _Evt:
    sender_id = WRITER

    def __init__(self):
        self.replies = []

    async def respond(self, text, buttons=None):
        self.replies.append(text)


if __name__ == "__main__":
    unittest.main()
