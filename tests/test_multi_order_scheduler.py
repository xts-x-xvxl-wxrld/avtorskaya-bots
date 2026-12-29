"""Офлайн-тесты планировщика и бота команды при нескольких открытых заказах одного клиента
(issues.md #36): сообщения клиенту называют работу и переводят фокус на неё, напоминание о
тишине — одно на чат, два заказа одного чата в одном тике не затирают переписку друг друга,
карточки команды говорят, какой это из заказов клиента, а о паузе чата узнают все исполнители.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db, scheduler  # noqa: E402
from test_submit_button import ADMIN, OTHER_WRITER, WRITER, SubmitButtonBase  # noqa: E402

CHAT = 1
COURSE = {"work_type": "Курсовая", "topic": "Маркетинг"}
ESSAY = {"work_type": "Эссе", "topic": "Кант"}


def hours_ago(h: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - h * 3600))


class Client:
    """Как Telegram: send_message/send_file возвращают сообщение с id."""

    def __init__(self):
        self.messages = []
        self.files = []
        self._next = 100

    def _msg(self):
        self._next += 1
        return SimpleNamespace(id=self._next)

    async def send_message(self, to, text, buttons=None, **kwargs):
        self.messages.append((to, text))
        return self._msg()

    async def send_file(self, to, paths, caption=None, **kwargs):
        self.files.append((to, list(paths), caption))
        return self._msg()


class Base(SubmitButtonBase):
    def setUp(self):
        super().setUp()
        for target, name, kw in (
            (agent, "sync_order_to_sheet", {}),
            (agent, "_payment_requisites", {"return_value": {"phone": "+7", "recipient": "И.", "bank": "Банк"}}),
        ):
            patcher = mock.patch.object(target, name, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)

    def order(self, order_id, collected, status, **extra):
        db.save_session("irina", CHAT, messages=extra.pop("messages", []), collected=collected, greeted=True,
                        done=False, order_id=order_id, status=status, **extra)


class SchedulerMessages(Base):
    async def test_delivery_of_one_order_names_the_work_and_takes_focus(self):
        self.order("A", COURSE, "in_progress", claimed_by=WRITER, price=10000, prepaid_amount=5000)
        self.order("B", ESSAY, "in_progress", claimed_by=OTHER_WRITER, price=3000, prepaid_amount=1500,
                   delivered_at=hours_ago(1), deliverable_approved=True, deliverable_paths=["/x/essay.docx"])
        self.assertEqual(db.get_session("irina", CHAT)["focus_order_id"], "A")
        client = Client()
        await scheduler.check_deliveries(client, "irina", "Ирина")
        (to, text), = client.messages
        self.assertTrue(text.startswith("Это по эссе. Работа готова!"), text)
        self.assertIn("1500 ₽", text)
        session = db.get_session("irina", CHAT)
        self.assertEqual(session["focus_order_id"], "B", "исходящее по заказу переводит фокус на него")
        self.assertEqual(session["messages"][-1]["order"], "B")
        self.assertEqual(session["messages"][-1]["tg_id"], 101)
        self.assertEqual(db.get_order("A")["status"], "in_progress")
        # следующему ходу агента это видно: «спасибо, но введение короткое» — про эссе
        orders = db.list_chat_orders("irina", CHAT)
        block = agent._orders_block(session, orders, agent._order_labels(orders))
        self.assertIn("В фокусе — «эссе»", block)

    async def test_single_order_text_is_unchanged(self):
        self.order("A", COURSE, "in_progress", claimed_by=WRITER, price=10000, prepaid_amount=5000,
                   delivered_at=hours_ago(1), deliverable_approved=True, deliverable_paths=["/x/c.docx"])
        client = Client()
        await scheduler.check_deliveries(client, "irina", "Ирина")
        self.assertTrue(client.messages[0][1].startswith("Работа готова! Для получения файлов"))

    async def test_two_orders_of_one_chat_in_one_tick_keep_both_messages(self):
        for oid, collected in (("A", COURSE), ("B", ESSAY)):
            self.order(oid, collected, "awaiting_final_release", claimed_by=WRITER, price=1000, prepaid_amount=500,
                       deliverable_paths=[f"/x/{oid}.docx"])
        client = Client()
        await scheduler.check_final_release(client, "irina", "Ирина")
        self.assertEqual(len(client.files), 2)
        session = db.get_session("irina", CHAT)
        self.assertEqual([m["order"] for m in session["messages"]], ["A", "B"], "переписка не затёрта вторым заказом")
        self.assertEqual({db.get_order(i)["status"] for i in "AB"}, {"completed"})

    async def test_silence_nudge_is_sent_once_per_chat(self):
        self.order("A", COURSE, "quoted", price=10000, last_activity_at=hours_ago(48))
        self.order("B", ESSAY, "awaiting_prepayment", price=3000, prepaid_amount=1500, last_activity_at=hours_ago(48))
        client = Client()
        await scheduler.check_silence(client, "irina", "Ирина")
        self.assertEqual(len(client.messages), 1)
        self.assertEqual(client.messages[0][1], scheduler.PAYMENT_SILENCE_NUDGE_TEXT, "оплата важнее решения по цене")
        self.assertTrue(db.get_order("A")["nudged_at"] and db.get_order("B")["nudged_at"])
        await scheduler.check_silence(client, "irina", "Ирина")
        self.assertEqual(len(client.messages), 1, "повторно не шлём")

    async def test_payment_pause_notice_names_the_work(self):
        self.order("A", COURSE, "in_progress", claimed_by=WRITER, payment_pause_client_pending=True)
        self.order("B", ESSAY, "collecting")
        client = Client()
        await scheduler.check_payment_pause_notices(client, "irina", "Ирина")
        self.assertTrue(client.messages[0][1].startswith("Добрый день! Я по курсовой. "))
        self.assertFalse(db.get_order("A")["payment_pause_client_pending"])

    def test_two_works_of_one_kind_are_told_apart(self):
        for label, text in (("курсовая: маркетинг в соцсетях", "Это по курсовой, маркетинг в соцсетях. Готово"), ("реферат №2", "Это по реферату №2. Готово"),
                            (None, "Готово")):
            self.assertEqual(scheduler._named("Готово", label), text)


class StaffCards(Base):
    def test_card_says_which_of_the_clients_orders_it_is(self):
        self.order("A", COURSE, "in_progress", claimed_by=WRITER)
        self.order("B", ESSAY, "awaiting_prepayment")
        admin = control_bot._format_order(db.get_order("A"), "admin")
        self.assertTrue(admin.startswith("📚 Курсовая «Маркетинг»"), admin)
        self.assertIn("🗂 Открытых заказов у клиента: 2", admin)
        self.assertIn("• Эссе «Кант» — ⏳", admin)
        worker = control_bot._format_order(db.get_order("A"), "worker")
        self.assertTrue(worker.startswith("📚 Курсовая «Маркетинг»"), worker)
        self.assertNotIn("Эссе", worker, "исполнителю — без чужих заказов")

    def test_single_order_card_has_no_extra_line(self):
        self.order("A", COURSE, "in_progress", claimed_by=WRITER)
        self.assertNotIn("🗂", control_bot._format_order(db.get_order("A"), "admin"))

    async def test_escalation_warns_every_writer_of_the_chat_and_says_pause_is_chat_wide(self):
        self.order("A", COURSE, "in_progress", claimed_by=WRITER)
        self.order("B", ESSAY, "revision_requested", claimed_by=OTHER_WRITER,
                   paused=True, escalation_reason="спор", escalated_at=hours_ago(1))
        client = Client()
        with mock.patch.object(control_bot, "_mention_markdown", mock.AsyncMock(return_value="@admin")):
            await control_bot._notify_escalations(client)
        recipients = {to for to, _ in client.messages}
        self.assertEqual(recipients, {ADMIN, WRITER, OTHER_WRITER})
        admin_text = next(t for to, t in client.messages if to == ADMIN)
        self.assertIn("пауза действует на весь чат", admin_text)

    async def test_writers_are_not_disturbed_when_there_is_no_dispute(self):
        """Админ сам написал клиенту или нажал «⏸ Пауза бота»: работу не останавливаем и потом не «возобновляем» (#128)."""
        for source, reason, notified in (("manual", "Админ написал клиенту", False), (None, control_bot.MANUAL_PAUSE_REASON, True)):
            with self.subTest(reason=reason):
                self.order("A", COURSE, "in_progress", claimed_by=WRITER, paused=True, escalation_source=source,
                           escalation_reason=reason, escalation_notified=notified, escalated_at=hours_ago(1))
                client = Client()
                with mock.patch.object(control_bot, "_mention_markdown", mock.AsyncMock(return_value="@admin")):
                    await control_bot._notify_escalations(client)
                self.assertTrue(await control_bot._apply_resume_generic(client, "irina", CHAT))
                self.assertNotIn(WRITER, {to for to, _ in client.messages})
                self.assertFalse(db.get_order("A")["paused"])

    async def test_resume_tells_every_writer_of_the_chat(self):
        self.order("A", COURSE, "in_progress", claimed_by=WRITER)
        self.order("B", ESSAY, "in_progress", claimed_by=OTHER_WRITER, paused=True, escalated_at=hours_ago(1))
        client = Client()
        self.assertTrue(await control_bot._apply_resume_generic(client, "irina", CHAT))
        self.assertEqual({to for to, _ in client.messages}, {WRITER, OTHER_WRITER})
        self.assertFalse(db.get_order("A")["paused"])


if __name__ == "__main__":
    unittest.main()
