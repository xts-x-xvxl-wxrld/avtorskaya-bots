"""Готовая работа доходит до клиента один раз, а Google Таблица догоняет заказ, даже если процесс погиб (issues.md #126).

Гибель — исключение, которое код нигде не ловит, на выбранном шаге; потом следующий круг планировщика на той же базе.

Запуск:  python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db, outbox, scheduler, sheets  # noqa: E402
from fake_telegram import Telegram  # noqa: E402
from test_multi_order_agent import CHAT, COURSE  # noqa: E402
from test_one_loop import Harness  # noqa: E402

DONE = {"price": 7000, "prepaid_amount": 3500, "delivered_at": "2026-12-28 10:00:00", "deliverable_approved": True, "claimed_by": 5}


class Killed(BaseException):
    """Процесс убит."""


class Delivery(Harness):
    def setUp(self):
        super().setUp()
        self.client = Telegram()
        self.sent = self.client.sent

    def work(self, status="in_progress", paths=("/x/work.docx",), **extra):
        self.course(status, history=[{"role": "user", "content": "жду", "tg_id": 700}],
                    **{**DONE, "deliverable_paths": list(paths), **extra})

    async def tick(self):
        for check in (scheduler.check_deliveries, scheduler.check_final_release, scheduler.check_correction_replies):
            await check(self.client, "irina", "Ирина")
        return db.get_order("A")

    async def killed(self, target=scheduler, name="_record_outbound"):
        """По умолчанию — работа уже у клиента, а в базе этого ещё нет."""
        with mock.patch.object(target, name, side_effect=Killed), self.assertRaises(Killed):
            await self.tick()

    async def assertOnce(self, status, files, text):
        order = await self.tick()
        self.assertEqual((order["status"], bool(order["client_sending"]), order["client_send_failures"]), (status, False, 0))
        self.assertEqual(sum("work" in s for s in self.sent), files, self.sent)
        self.assertEqual(sum(text in s for s in self.sent), 1, self.sent)
        said = [m for m in order["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(said), 1)
        self.assertIn(text, said[0]["content"])
        self.assertGreater(said[0]["tg_id"], 900, "ответ клиента на это сообщение узнаем")
        before = list(self.sent)
        await self.tick()
        self.assertEqual(self.sent, before, "следующий круг ничего не добавляет")

    async def test_killed_after_the_work_was_sent(self):
        self.work()
        await self.killed()
        self.assertEqual(len(self.sent), 1)
        await self.assertOnce("awaiting_final_payment", 1, "3500 ₽")

    async def test_killed_before_the_work_was_sent(self):
        self.work()
        await self.killed(scheduler, "send_files_with_text")
        self.assertEqual(self.sent, [])
        await self.assertOnce("awaiting_final_payment", 1, "3500 ₽")

    async def test_fully_paid_work(self):
        self.work(prepaid_amount=7000)
        await self.killed()
        await self.assertOnce("completed", 1, "Работа готова")

    async def test_release_after_the_second_payment(self):
        self.work("awaiting_final_release")
        await self.killed()
        await self.assertOnce("completed", 1, "Работа готова")

    async def test_text_only_when_the_client_already_has_the_work(self):
        self.work("awaiting_final_release", owes_balance=True)
        await self.killed()
        await self.assertOnce("completed", 0, "деньги пришли")

    async def test_answer_to_corrections(self):
        self.work("revision_in_progress", worker_replied_at="2026-12-28 11:00:00", worker_reply_approved=True,
                  worker_reply_text="Введение исправлено", worker_reply_paths=["/x/work_v2.docx"])
        await self.killed()
        await self.assertOnce("completed", 1, "Введение исправлено")

    async def test_photos_have_no_names_but_are_not_sent_twice(self):
        self.work(paths=["/x/work1.jpg", "/x/work2.png"])
        await self.killed()
        await self.assertOnce("awaiting_final_payment", 2, "3500 ₽")

    async def test_only_the_missing_files_are_sent(self):
        self.work(paths=[f"/x/work{n}.docx" for n in range(12)])
        self.client.fail_at_file = 10
        order = await self.tick()
        self.assertEqual((order["status"], order["client_send_failures"], len(self.sent)), ("in_progress", 1, 10))
        self.client.fail_at_file = None
        await self.assertOnce("awaiting_final_payment", 12, "3500 ₽")

    async def test_files_arrived_and_the_long_text_did_not(self):
        self.work(client_delivery_text="Пояснения к работе. " * 80)
        await self.killed(self.client, "send_message")
        self.assertEqual(self.sent, ["work.docx"])
        await self.assertOnce("awaiting_final_payment", 1, "3500 ₽")

    async def test_new_version_is_sent_even_if_the_old_one_arrived(self):
        self.work()
        await self.killed()
        db.save_order_state("A", deliverable_paths=["/x/work_new.docx"])
        order = await self.tick()
        self.assertTrue(self.sent[-1].startswith("work_new.docx"), self.sent)
        self.assertEqual(order["status"], "awaiting_final_payment")

    async def test_the_same_file_sent_earlier_does_not_count(self):
        """Прежняя работа с тем же именем файла лежит в чате выше: новая всё равно уходит."""
        self.client.deliver(CHAT, "Работа готова", "work.docx")
        self.course("in_progress", history=[{"role": "assistant", "content": "Работа готова", "tg_id": 901}],
                    **{**DONE, "deliverable_paths": ["/x/work.docx"]})
        await self.killed(scheduler, "send_files_with_text")
        await self.tick()
        self.assertEqual(len(self.sent), 2)

    async def test_nothing_is_sent_blindly_when_the_chat_cannot_be_read(self):
        self.work()
        await self.killed()
        with mock.patch.object(self.client, "iter_messages", side_effect=ConnectionError("boom")):
            order = await self.tick()
        self.assertEqual((len(self.sent), order["status"], order["client_send_failures"]), (1, "in_progress", 1))
        await self.assertOnce("awaiting_final_payment", 1, "3500 ₽")

    async def test_own_file_is_not_taken_for_a_person(self):
        self.work()
        await self.killed()
        event = lambda name, text="": SimpleNamespace(chat_id=CHAT, raw_text=text, file=SimpleNamespace(name=name))      # noqa: E731
        self.assertTrue(outbox.ours("irina", event("work.docx")))
        self.assertFalse(outbox.ours("irina", event("другое.docx")))
        await self.tick()
        self.assertFalse(outbox.ours("irina", event("work.docx")), "потом этот файл присылает уже человек")


class Sheet(Harness):
    def setUp(self):
        super().setUp()
        scheduler._sheet_retry_at.clear()
        patcher = mock.patch.object(sheets, "upsert_order")
        self.upsert = patcher.start()
        self.addCleanup(patcher.stop)

    async def check(self):
        """Что ушло в Таблицу за круг: стадия и цена каждой строки."""
        self.upsert.reset_mock()
        with mock.patch.object(agent, "sync_order_to_sheet", REAL_SYNC):
            await scheduler.check_sheet("irina", "Ирина")
        return [(c.args[1]["order_status"], c.args[1]["price"]) for c in self.upsert.call_args_list]

    async def test_row_follows_the_order_whoever_changed_it(self):
        self.course("quoted")
        self.assertEqual(await self.check(), [("quoted", 7000)])
        self.assertEqual(await self.check(), [], "ничего не изменилось")
        db.save_order_state("A", status="cancelled")        # так пишет бот команды: сам он в Таблицу не ходит
        self.assertEqual(await self.check(), [("cancelled", 7000)])

    async def test_killed_before_the_row_was_written(self):
        self.course("quoted")
        await self.check()
        db.save_order_state("A", status="in_progress")      # процесс погиб здесь: о Таблице никто не вспомнил
        self.assertEqual(await self.check(), [("in_progress", 7000)])

    async def test_google_is_down(self):
        self.course("quoted")
        self.upsert.side_effect = ConnectionError("503")
        self.assertEqual(len(await self.check()), 1)
        self.assertEqual(await self.check(), [], "пять минут не пробуем")
        scheduler._sheet_retry_at.clear()
        self.upsert.side_effect = None
        self.assertEqual(await self.check(), [("quoted", 7000)])
        self.assertEqual(db.get_sheet_sync_state()["consecutive_failures"], 0)

    async def test_direct_write_is_not_repeated(self):
        self.course("quoted")
        self.assertTrue(REAL_SYNC("Ирина", CHAT, "client", db.get_order("A")))
        self.assertEqual(await self.check(), [])

    async def test_discount_stays_in_the_row(self):
        price = agent.calculate_price(discount_type="decline_offer", **agent._price_kwargs(COURSE))
        self.course("in_progress", price=price["price"], discount_type="decline_offer")
        await self.check()
        self.assertEqual(self.upsert.call_args.args[1]["discount_amount"], price["discount_amount"])

    async def test_order_without_a_deal_has_no_row(self):
        self.course("collecting")
        self.assertEqual(await self.check(), [])

    async def test_old_rows_are_left_alone_until_the_order_changes(self):
        """Заказы, которые были в базе до этой колонки."""
        self.course("in_progress")
        with sqlite3.connect(db.DB_PATH) as conn:
            conn.execute("ALTER TABLE active_orders DROP COLUMN sheet_synced")
            conn.execute("ALTER TABLE active_orders DROP COLUMN client_sending")
        conn.close()
        before = db.get_order("A")
        self.assertEqual((before["status"], before["client_sending"]), ("in_progress", {}))
        self.assertEqual(await self.check(), [])
        db.save_order_state("A", status="completed")
        self.assertEqual(await self.check(), [("completed", 7000)])


REAL_SYNC = agent.sync_order_to_sheet

if __name__ == "__main__":
    unittest.main()
