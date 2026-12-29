"""Часть работы клиенту до сдачи: отправляет админ, Ирина об этом знает (issues.md #133).

Запуск:  python -m unittest discover -s tests -v
"""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import control_bot, db, scheduler  # noqa: E402
from fake_telegram import Telegram  # noqa: E402
from test_delivery import Killed  # noqa: E402
from test_inbox import ADMIN  # noqa: E402
from test_one_loop import act, says  # noqa: E402
from test_submit_button import FakeCallbackEvent, FakeMessage, _button_data  # noqa: E402
from test_team_questions import WRITER, Team, ask  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402


class Preview(Team):
    def setUp(self):
        super().setUp()
        self.client = Telegram(self.sent)
        control_bot._submit_locks.clear()
        patcher = mock.patch.object(control_bot, "DELIVERABLES_DIR", self.tmp / "deliverables")
        patcher.start()
        self.addCleanup(patcher.stop)

    async def press(self, action, sender=ADMIN):
        builder, handler = self.bot.handler("_cb_submit")
        event = FakeCallbackEvent(builder, f"sub:{action}:A", sender)
        await handler(event)
        return event

    async def attach(self, name="Глава 1.docx", text=""):
        said = []

        async def respond(text, buttons=None):
            said.append((text, buttons))
        await control_bot._submit_collect(SimpleNamespace(sender_id=ADMIN, respond=respond), [FakeMessage(name)] if name else [
            SimpleNamespace(file=None, grouped_id=None)], text)
        return said[-1]

    async def send(self, text=""):
        await self.press("p")
        await self.attach(text=text)
        await self.press("ok")

    async def scheduler_tick(self):
        for check in (scheduler.check_previews, scheduler.check_deliveries):
            await check(self.client, "irina", "Ирина")
        return db.get_order("A")

    async def test_admin_sends_a_part_and_the_order_stays_in_work(self):
        self.work()
        await self.press("p")
        view, buttons = await self.attach()
        self.assertIn(scheduler.PREVIEW_TEXT, view, "админ видит, что получит клиент")
        self.assertIn(b"sub:ok:A", _button_data(buttons))
        await self.press("ok")
        await self.tick()
        self.assertEqual(self.sent, [], "общая очередь решений файл не трогает и клиенту сама не пишет")
        order = await self.scheduler_tick()
        self.assertEqual(self.sent, [f"Глава 1.docx: {scheduler.PREVIEW_TEXT}"])
        self.assertEqual((order["status"], order["delivered_at"], order["deliverable_paths"], order["price"], order["prepaid_amount"], order["owes_balance"]),
                         ("in_progress", None, [], 7000, 3500, False))
        self.assertEqual(order["messages"][-1]["content"], scheduler.PREVIEW_TEXT)
        await self.scheduler_tick()
        self.assertEqual((len(self.sent), db.questions_to_apply("irina"), self.open()), (1, [], []))

    async def test_admins_own_text_is_sent_word_for_word(self):
        self.work()
        await self.send("Вот введение, посмотрите")
        await self.scheduler_tick()
        self.assertEqual(self.sent, ["Глава 1.docx: Вот введение, посмотрите"])

    async def test_nothing_goes_without_a_file_or_after_cancel(self):
        self.work()
        await self.press("p")
        _, buttons = await self.attach(None, "Посмотрите")
        self.assertNotIn(b"sub:ok:A", _button_data(buttons))
        await self.press("ok")
        self.assertEqual(db.questions_to_apply("irina"), [])
        await self.attach()
        await self.press("no")
        await self.scheduler_tick()
        self.assertEqual((self.sent, list((self.tmp / "deliverables").rglob("*.docx"))), ([], []))

    async def test_only_admin_and_only_while_the_work_is_written(self):
        self.work()
        await self.press("p", WRITER)
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertIn(b"sub:p:A", _button_data(control_bot._order_actions(db.get_order("A"), None)))
        self.assertIn(b"sub:p:A", _button_data(control_bot._deliverable_review_card({**db.get_order("A"), "delivered_at": "2026-12-29 10:00:00"})[1]))
        self.assertNotIn(b"sub:p:A", _button_data(control_bot._my_order_buttons(db.get_order("A"), WRITER)))
        for status in ("quoted", "awaiting_prepayment", "awaiting_final_payment", "completed"):
            db.save_order_state("A", status=status)
            await self.press("p")
            self.assertIsNone(db.get_pending_admin_input(ADMIN), status)
            self.assertNotIn(b"sub:p:A", _button_data(control_bot._order_actions(db.get_order("A"), None)))

    async def test_part_is_sent_once_even_if_the_bot_dies(self):
        self.work()
        await self.send()
        with mock.patch.object(scheduler, "_record_outbound", side_effect=Killed), self.assertRaises(Killed):
            await self.scheduler_tick()
        order = await self.scheduler_tick()
        self.assertEqual((len(self.sent), bool(order["client_sending"]), db.questions_to_apply("irina")), (1, False, []))

    async def test_part_is_retried_and_the_failure_is_counted(self):
        self.work()
        await self.send()
        self.client.fail_at_file = 0
        self.assertEqual((await self.scheduler_tick())["client_send_failures"], 1)
        self.client.fail_at_file = None
        self.assertEqual((await self.scheduler_tick())["client_send_failures"], 0)
        self.assertEqual(len(self.sent), 1)

    async def test_part_is_dropped_when_the_order_is_closed(self):
        self.work()
        await self.send()
        db.save_order_state("A", status="cancelled")
        await self.scheduler_tick()
        self.assertEqual((self.sent, db.questions_to_apply("irina")), ([], []))

    async def test_client_asks_and_the_admin_answers_with_a_file(self):
        self.work()
        await self.client_writes("можно посмотреть, что уже есть?", ask("preview", "Клиент просит показать часть"), text_resp("Узнаю, что можно показать, и напишу"),
                                 says(comes_back=True))
        question = db.open_questions()[-1]
        text, buttons = control_bot._ask_card(question)
        self.assertIn("Клиент просит показать часть работы", text)
        self.assertEqual(_button_data(buttons)[0], b"sub:p:A")
        await self.send()
        self.assertEqual((db.get_question(question["id"])["decision"], db.open_questions()), ("shown", []))
        await self.scheduler_tick()
        await self.client_writes("спасибо", text_resp("Пожалуйста"), says())
        self.assertIn("отправили часть работы на ознакомление", self.state_text(-2))

    async def test_before_the_prepayment_there_is_nothing_to_show(self):
        self.course("quoted")
        await self.client_writes("покажите кусочек", ask("preview"), text_resp("Пока показать нечего, работа начнётся после предоплаты"), says())
        self.assertEqual(db.open_questions(), [])

    async def remarks(self):
        await self.send()
        await self.scheduler_tick()
        fix = act("request_correction", "сделайте введение короче", text="сделать введение короче")
        await self.client_writes("сделайте введение короче", fix, text_resp("Хорошо, учту"), says(passed_to_writer=True))
        return db.get_order("A")

    async def test_remarks_reach_the_writer_and_the_order_stays_in_work(self):
        self.work()
        order = await self.remarks()
        self.assertIn("сделать введение короче", order["collected"]["wishes"])
        self.assertEqual((order["status"], order["price"], self.sent), ("in_progress", 7000, ["Хорошо, учту"]))
        await control_bot._notify_questions(self.bot)
        self.assertTrue(any(to == WRITER and "введение короче" in text for to, text, *_ in self.bot.sent), self.bot.sent)

    async def test_remarks_to_submitted_work_reach_the_admins_too(self):
        self.work(delivered_at="2026-12-29 10:00:00", deliverable_review_notified=True)
        order = await self.remarks()
        self.assertFalse(order["deliverable_review_notified"], "карточка проверки придёт ещё раз")
        self.assertIn("введение короче", control_bot._deliverable_review_card(order)[0])

    async def test_without_a_shown_part_nothing_changes_for_corrections(self):
        self.work()
        await self.client_writes("исправьте введение", act("request_correction", "исправьте введение", text="исправить введение"), text_resp("Учту"), says())
        self.assertNotIn("исправить введение", str(db.get_order("A")["collected"].get("wishes")))
