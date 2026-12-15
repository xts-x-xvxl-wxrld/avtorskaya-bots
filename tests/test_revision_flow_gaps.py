"""issues.md #28: мелкие дыры в потоке сдачи/правок.

- отклонённые (и заменённые) файлы сдачи/ответа оставались на диске в data/deliverables;
- /active не показывал заказы на правках;
- никто не напоминал о правках, которые исполнитель так и не ответил.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_submit_button import ADMIN, ORDER, WRITER, SubmitButtonBase, _button_data  # noqa: E402
from test_client_facing_text import RecordingClient  # noqa: E402


def _hours_ago(hours: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - hours * 3600))


class Base(SubmitButtonBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(control_bot, "_display_name", mock.AsyncMock(return_value="@writer"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def file(self, name: str) -> str:
        path = control_bot.DELIVERABLES_DIR / ORDER / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
        return str(path)


class RejectedFilesDeleted(Base):
    async def test_rejected_deliverable_files_removed(self):
        work = self.file("work.docx")
        self.seed(delivered_at="2026-11-18 10:00:00", deliverable_paths=[work])
        _, error = await control_bot._apply_reject_deliverable(RecordingClient(), ORDER, "переделай", ADMIN)
        self.assertIsNone(error)
        self.assertFalse(Path(work).exists())

    async def test_rejected_reply_files_removed(self):
        reply = self.file("reply.docx")
        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00",
                  worker_reply_text="x", worker_reply_paths=[reply])
        _, error = await control_bot._apply_reject_reply(RecordingClient(), ORDER, "не то", ADMIN)
        self.assertIsNone(error)
        self.assertFalse(Path(reply).exists())

    async def test_files_outside_deliverables_dir_untouched(self):
        outside = Path(self._tmp.name) / "elsewhere.docx"
        outside.write_bytes(b"data")
        self.seed(delivered_at="2026-11-18 10:00:00", deliverable_paths=[str(outside)])
        await control_bot._apply_reject_deliverable(RecordingClient(), ORDER, "переделай", ADMIN)
        self.assertTrue(outside.exists())


class ActiveIncludesRevisions(Base):
    def test_revision_orders_listed(self):
        for i, status in enumerate(("in_progress", "revision_requested", "revision_in_progress", "completed")):
            db.save_session("irina", 10 + i, messages=[], collected={}, greeted=True, done=False,
                            order_id=f"o-{status}", status=status, claimed_by=WRITER)
        ids = {s["order_id"] for s in db.list_active_orders()}
        self.assertEqual(ids, {"o-in_progress", "o-revision_requested", "o-revision_in_progress"})

    def test_company_deadlines_skip_revisions(self):
        db.save_session("irina", 20, messages=[], collected={"deadline": "2020-01-01"}, greeted=True,
                        done=False, order_id="old-rev", status="revision_in_progress", claimed_by=WRITER)
        text, _ = control_bot._menu_home_view("worker", WRITER)
        self.assertNotIn("⏰", text, "срок сдачи у заказа на правках не считаем")
        self.assertIn("Правки ждут вашего ответа: 1", text)


class UnansweredCorrectionReminders(Base):
    def seed_round(self, hours, urgent=False, **extra):
        self.seed(status="revision_in_progress", correction_text="Поправьте введение",
                  correction_notified=True, correction_requested_at=_hours_ago(hours),
                  correction_urgent=urgent, **extra)

    def to(self, client, telegram_id):
        return [t for to, t in client.messages if to == telegram_id]

    async def test_nothing_before_threshold(self):
        self.seed_round(5)
        client = RecordingClient()
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(client.messages, [])

    async def test_writer_then_admins_once_each(self):
        self.seed_round(25)
        client = RecordingClient()
        await control_bot._notify_unanswered_corrections(client)
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(len(self.to(client, WRITER)), 1, "одно напоминание, не на каждом тике")
        self.assertEqual(self.to(client, ADMIN), [])

        order = self.order()
        order["correction_requested_at"] = order["correction_reminder_for"] = _hours_ago(49)
        control_bot._save(order)
        await control_bot._notify_unanswered_corrections(client)
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(len(self.to(client, WRITER)), 2)
        self.assertEqual(len(self.to(client, ADMIN)), 1)
        self.assertNotIn("/reassign", self.to(client, ADMIN)[0])
        admin_buttons = [b for to, b in client.buttons if to == ADMIN][0]
        self.assertIn(f"o:pk:-:{ORDER}".encode(), _button_data(admin_buttons), "кнопка «👉 Передать заказ»")

    async def test_long_downtime_sends_only_top_stage(self):
        self.seed_round(72)
        client = RecordingClient()
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(len(self.to(client, WRITER)), 1)
        self.assertEqual(len(self.to(client, ADMIN)), 1)

    async def test_urgent_uses_shorter_thresholds(self):
        self.seed_round(4, urgent=True)
        client = RecordingClient()
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(len(self.to(client, WRITER)), 1)
        self.assertIn("СРОЧНО", self.to(client, WRITER)[0])

    async def test_new_remarks_restart_the_round(self):
        self.seed_round(25)
        client = RecordingClient()
        await control_bot._notify_unanswered_corrections(client)
        order = self.order()
        order["correction_requested_at"] = _hours_ago(26)  # клиент дописал — новый штамп
        control_bot._save(order)
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(len(self.to(client, WRITER)), 2)

    async def test_no_reminder_while_reply_under_review(self):
        self.seed_round(30, worker_replied_at=_hours_ago(1), worker_reply_text="x")
        client = RecordingClient()
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(client.messages, [])

    async def test_removed_writer_goes_to_admins(self):
        db.add_staff(44, "ex_writer", "worker", ADMIN)
        self.seed_round(25, claimed_by=44)
        db.remove_staff(44)
        client = RecordingClient()
        await control_bot._notify_unanswered_corrections(client)
        self.assertEqual(self.to(client, 44), [])
        self.assertEqual(len(self.to(client, ADMIN)), 1)

    async def test_reminder_has_reply_button(self):
        self.seed_round(25)
        sent = []

        class ButtonClient(RecordingClient):
            async def send_message(self, to, text, **kwargs):
                sent.append(kwargs.get("buttons"))
                await super().send_message(to, text, **kwargs)

        await control_bot._notify_unanswered_corrections(ButtonClient())
        self.assertIn(f"sub:r:{ORDER}".encode(), _button_data(sent[0]))


if __name__ == "__main__":
    unittest.main()
