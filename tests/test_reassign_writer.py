"""issues.md #25: снятый через /remove_writer исполнитель оставался в claimed_by — заказ
зависал (передать было нечем), а правки и файлы клиента продолжали уходить ему.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_submit_button import ADMIN, ORDER, WRITER, SubmitButtonBase, _button_data  # noqa: E402
from test_client_facing_text import RecordingClient  # noqa: E402

REMOVED = 44  # добавлен через /add_writer, потом снят


class FailingClient(RecordingClient):
    async def send_message(self, to, text, **kwargs):
        if to == WRITER:
            raise RuntimeError("blocked")
        await super().send_message(to, text, **kwargs)


class ReassignBase(SubmitButtonBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(control_bot, "_uploaded_files", return_value=["/tmp/client.pdf"])
        patcher.start()
        self.addCleanup(patcher.stop)
        db.add_staff(REMOVED, "ex_writer", "worker", ADMIN)

    def remove(self):
        self.assertTrue(db.remove_staff(REMOVED))

    def to(self, client, telegram_id):
        return [t for to, t in client.messages if to == telegram_id]


class RemovedWriterGetsNothing(ReassignBase):
    async def test_corrections_not_sent_to_removed_writer_admins_alerted_once(self):
        self.seed(status="revision_requested", claimed_by=REMOVED, correction_text="Поправьте введение")
        self.remove()
        client = RecordingClient()
        await control_bot._notify_corrections(client)
        await control_bot._notify_corrections(client)
        self.assertEqual(self.to(client, REMOVED), [])
        self.assertFalse([f for f in client.files if f[0] == REMOVED], "файлы клиента не уходят снятому")
        alerts = self.to(client, ADMIN)
        self.assertEqual(len(alerts), 1, "алерт один раз, не на каждом тике")
        self.assertNotIn("/reassign", alerts[0])
        admin_buttons = [b for to, b in client.buttons if to == ADMIN][0]
        self.assertIn(f"o:pk:-:{ORDER}".encode(), _button_data(admin_buttons), "кнопка «👉 Передать заказ»")
        order = self.order()
        self.assertEqual(order["status"], "revision_requested")
        self.assertFalse(order["correction_notified"], "правки ждут нового исполнителя")

    async def test_other_notices_skip_removed_writer(self):
        self.seed(claimed_by=REMOVED)
        self.remove()
        client = RecordingClient()
        await control_bot._apply_pause_payment(client, ORDER)
        await control_bot._apply_resume_payment(client, ORDER)
        self.assertEqual(self.to(client, REMOVED), [])

    def test_admin_card_flags_orphaned_order(self):
        self.seed(claimed_by=REMOVED)
        self.assertNotIn("больше не в команде", control_bot._format_order(self.order(), "admin"))
        self.remove()
        self.assertIn("больше не в команде", control_bot._format_order(self.order(), "admin"))
        self.assertNotIn("больше не в команде", control_bot._format_order(self.order(), "worker"))

    async def test_repeated_send_failure_alerts_admins(self):
        self.seed(status="revision_requested", correction_text="Поправьте введение")
        client = FailingClient()
        for _ in range(control_bot.CORRECTION_NOTIFY_ALERT_AFTER + 2):
            await control_bot._notify_corrections(client)
        self.assertEqual(len(self.to(client, ADMIN)), 1)
        self.assertFalse(self.order()["correction_notified"], "попытки продолжаются")


class RemoveWriterListsOrders(ReassignBase):
    def test_lists_open_orders_with_unclaim_button(self):
        self.seed(claimed_by=REMOVED)
        db.save_session("irina", 2, messages=[], collected={"work_type": "Реферат"}, greeted=True, done=False,
                        order_id="irina-2-b", status="revision_in_progress", claimed_by=REMOVED)
        db.save_session("irina", 3, messages=[], collected={}, greeted=True, done=False,
                        order_id="irina-3-c", status="completed", claimed_by=REMOVED)
        text, buttons = control_bot._removed_writer_orders_view(REMOVED)
        self.assertIn("(В работе)", text)
        self.assertIn("Реферат (Правки в работе)", text)
        self.assertNotIn("/reassign", text)
        # По кнопке на каждый открытый заказ — она открывает карточку с «Передать» / «В свободные».
        self.assertEqual(_button_data(buttons), [f"o:cd:-:{ORDER}".encode(), b"o:cd:-:irina-2-b"],
                         "завершённый заказ не предлагается")

    def test_no_open_orders(self):
        text, buttons = control_bot._removed_writer_orders_view(REMOVED)
        self.assertIn("нет", text)
        self.assertIsNone(buttons)


class Reassign(ReassignBase):
    async def test_reassign_in_progress_to_new_writer(self):
        self.seed(claimed_by=REMOVED)
        self.remove()
        client = RecordingClient()
        order, error = await control_bot._apply_reassign(client, ORDER, WRITER, ADMIN)
        self.assertIsNone(error)
        order = self.order()
        self.assertEqual(order["claimed_by"], WRITER)
        self.assertIsNotNone(order["claimed_at"])
        self.assertTrue(any(ORDER in t for t in self.to(client, WRITER)))
        self.assertEqual(self.to(client, REMOVED), [])
        self.assertIsNotNone(control_bot._submit_button(order, WRITER), "новый исполнитель может сдать")

    async def test_reassign_revision_requeues_remarks_for_new_writer(self):
        self.seed(status="revision_in_progress", claimed_by=REMOVED, correction_text="Поправьте введение",
                  correction_notified=True, orphan_alerted=True)
        self.remove()
        await control_bot._apply_reassign(RecordingClient(), ORDER, WRITER, ADMIN)
        order = self.order()
        self.assertEqual(order["status"], "revision_requested")
        self.assertFalse(order["correction_notified"])
        self.assertFalse(order["orphan_alerted"])
        client = RecordingClient()
        await control_bot._notify_corrections(client)
        self.assertTrue(any("Поправьте введение" in t for t in self.to(client, WRITER)))
        self.assertEqual(self.order()["status"], "revision_in_progress")

    async def test_reply_under_review_is_kept(self):
        self.seed(status="revision_in_progress", claimed_by=REMOVED, worker_replied_at="2026-11-26 10:00:00")
        await control_bot._apply_reassign(RecordingClient(), ORDER, WRITER, ADMIN)
        order = self.order()
        self.assertEqual(order["status"], "revision_in_progress")
        self.assertEqual(order["worker_replied_at"], "2026-11-26 10:00:00")

    async def test_old_writers_draft_is_discarded(self):
        self.seed()
        db.set_pending_admin_input(WRITER, "submit_work", ORDER, {"paths": [], "note": None})
        await control_bot._apply_reassign(RecordingClient(), ORDER, ADMIN, ADMIN)
        self.assertIsNone(db.get_pending_admin_input(WRITER))

    async def test_unclaim_returns_to_pool_and_rebroadcasts(self):
        self.seed(claimed_by=REMOVED, broadcast_sent=True)
        order, error = await control_bot._apply_reassign(RecordingClient(), ORDER, None, ADMIN)
        self.assertIsNone(error)
        order = self.order()
        self.assertIsNone(order["claimed_by"])
        self.assertFalse(order["broadcast_sent"])
        self.assertIn(ORDER, [o["order_id"] for o in db.list_unclaimed_orders()])
        self.assertTrue(db.claim_order(ORDER, WRITER))

    async def test_refusals(self):
        client = RecordingClient()
        self.assertIsNotNone((await control_bot._apply_reassign(client, "nope", WRITER, ADMIN))[1])
        self.seed(status="completed")
        self.assertIsNotNone((await control_bot._apply_reassign(client, ORDER, ADMIN, ADMIN))[1])
        self.seed()
        self.assertIsNotNone((await control_bot._apply_reassign(client, ORDER, WRITER, ADMIN))[1], "тот же")
        self.seed(status="revision_requested")
        self.assertIsNotNone((await control_bot._apply_reassign(client, ORDER, None, ADMIN))[1], "правки")
        self.seed(delivered_at="2026-11-26 10:00:00")
        self.assertIsNotNone((await control_bot._apply_reassign(client, ORDER, None, ADMIN))[1], "сдано")
        self.seed(claimed_by=None)
        self.assertIsNotNone((await control_bot._apply_reassign(client, ORDER, None, ADMIN))[1], "свободен")
        self.assertEqual(self.order()["claimed_by"], None)

    async def test_resolve_staff(self):
        client = RecordingClient()
        self.assertEqual(await control_bot._resolve_staff(client, "me", ADMIN), ADMIN)
        self.assertEqual(await control_bot._resolve_staff(client, str(WRITER), ADMIN), WRITER)
        self.assertEqual(await control_bot._resolve_staff(client, "@Ex_Writer", ADMIN), REMOVED)
        self.remove()
        self.assertIsNone(await control_bot._resolve_staff(client, str(REMOVED), ADMIN), "снятому не передать")
        self.assertIsNone(await control_bot._resolve_staff(client, "@nobody", ADMIN))


if __name__ == "__main__":
    unittest.main()
