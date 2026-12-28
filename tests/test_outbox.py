"""Ответы клиентам переживают гибель процесса (issues.md #125): ни потерянных, ни двойных.

Гибель — исключение, которое код нигде не ловит, на выбранном шаге; потом «перезапуск»: память процесса пуста, база прежняя.

Запуск:  python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db, inbox, one_loop, outbox  # noqa: E402
from test_inbox import Queue  # noqa: E402
from test_multi_order_agent import CHAT  # noqa: E402
from test_one_loop import act, says  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402

PRICE = "7000 ₽"


class Killed(BaseException):
    """Процесс убит."""


class Case(Queue):
    def setUp(self):
        super().setUp()
        self.restart()

    async def killed(self, *responses, at):
        """Круг цикла, в котором процесс гибнет на шаге at — (объект, имя функции, до или после неё)."""
        target, name, after = at
        inner = getattr(target, name)

        def die(*args, **kwargs):
            if after:
                inner(*args, **kwargs)
            raise Killed
        with mock.patch.object(target, name, die), self.assertRaises(Killed):
            await self.tick(*responses)
        self.restart()

    def restart(self):
        agent._chat_locks.clear()
        agent._pending_bot_sends.clear()
        inbox._failed.clear()

    def replies(self):
        return [m["content"] for m in db.get_session("irina", CHAT)["messages"] if m["role"] == "assistant"]

    def waiting(self):
        return [r["text"] for r in db.waiting_outgoing("irina")]


class Replies(Case):
    async def asyncSetUp(self):
        self.course(history=[])
        await self.write("сколько стоит?")

    async def assertAnsweredOnce(self):
        self.assertEqual((self.sent, self.replies(), self.open(), self.waiting()), ([PRICE], [PRICE], [], []))
        session = await self.tick()
        self.assertEqual(self.sent, [PRICE], "следующий круг ничего не добавляет")
        self.assertEqual(session["messages"][-1]["tg_id"], 901, "ответ клиента на это сообщение узнаем")
        self.assertEqual([m["content"] for m in session["messages"] if m["role"] == "user"], ["сколько стоит?"])

    async def test_killed_while_the_end_of_the_turn_is_being_saved(self):
        for at in ((db, "add_outgoing", False), (db, "add_outgoing", True), (agent, "_record_reply", True), (db, "close_events", False),
                   (db, "close_events", True)):
            with self.subTest(at[1:]):
                await self.killed(text_resp(PRICE), says(), at=at)
                self.assertEqual((self.sent, self.replies(), self.open(), self.waiting()), ([], [], ["message"], []), "не записано ничего")
        await self.tick(text_resp(PRICE), says())
        await self.assertAnsweredOnce()

    async def test_killed_before_sending(self):
        await self.killed(text_resp(PRICE), says(), at=(outbox, "send", False))
        self.assertEqual((self.sent, self.open(), self.waiting()), ([], [], [PRICE]))
        await self.tick()       # модель не нужна
        await self.assertAnsweredOnce()

    async def test_killed_after_sending(self):
        await self.killed(text_resp(PRICE), says(), at=(db, "outgoing_sent", False))
        self.assertEqual((self.sent, self.waiting()), ([PRICE], [PRICE]))
        await self.tick()
        await self.assertAnsweredOnce()

    async def test_repeat_is_refused_even_if_the_chat_does_not_show_the_reply(self):
        await self.killed(text_resp(PRICE), says(), at=(db, "outgoing_sent", False))
        with mock.patch.object(outbox, "_find", return_value=None), self.assertLogs("bot.outbox", "INFO"):
            await self.tick()
        self.assertEqual((self.sent, self.waiting()), ([PRICE], []))
        self.assertEqual(agent._pending_bot_sends, {}, "следующее сообщение — уже слова админа")

    async def test_telegram_quietly_accepts_the_repeat(self):
        """Живой Telegram на повтор отдал номер прежнего сообщения, без ошибки. Нового события нет — нет и метки для него."""
        await self.killed(text_resp(PRICE), says(), at=(db, "outgoing_sent", False))
        self.client.refuses = False
        with mock.patch.object(outbox, "_find", return_value=None):
            await self.tick()
        await self.assertAnsweredOnce()
        self.assertEqual(agent._pending_bot_sends, {}, "следующее сообщение — уже слова админа")

    async def test_a_reply_that_waited_for_days_is_not_taken_for_a_person(self):
        await self.killed(text_resp(PRICE), says(), at=(db, "add_outgoing", True))
        row = db.add_outgoing("irina", CHAT, "Ответ из прошлой недели", [])
        db._execute("UPDATE outgoing SET created_at=created_at-7*86400 WHERE id=?", (row["id"],))
        event = SimpleNamespace(chat_id=CHAT, raw_text="Ответ из прошлой недели")
        self.assertTrue(outbox.ours("irina", event))
        db.outgoing_sent(row, 950)
        self.assertTrue(outbox.ours("irina", event), "событие пришло сразу после отправки")

    async def test_repeat_is_not_sent_even_if_telegram_forgot_the_number(self):
        await self.killed(text_resp(PRICE), says(), at=(db, "outgoing_sent", False))
        self.client.remembers = False
        await self.tick()
        await self.assertAnsweredOnce()

    async def test_connection_lost_before_and_after_delivery(self):
        for moment in ("fail_before", "fail_after"):
            with self.subTest(moment):
                setattr(self.client, moment, ConnectionError("нет связи"))
                with mock.patch.object(inbox, "RETRY_AFTER_SECONDS", 0), self.assertLogs("bot.inbox", "ERROR"):
                    await self.tick(*([text_resp(PRICE), says()] if moment == "fail_before" else []))
                setattr(self.client, moment, None)
                self.assertEqual(self.waiting(), [PRICE])
        self.assertEqual(agent._pending_bot_sends, {})
        inbox._failed.clear()
        await self.tick()
        await self.assertAnsweredOnce()

    async def test_team_learns_that_replies_do_not_leave(self):
        self.client.fail_before = ConnectionError("нет связи")
        with mock.patch.object(inbox, "RETRY_AFTER_SECONDS", 0), self.assertLogs("bot.inbox", "ERROR"):
            await self.tick(text_resp(PRICE), says())
            for _ in range(2):
                await self.tick()
        self.assertEqual(self.asked(), ["failed"])
        self.assertIn(PRICE, db.open_questions()[0]["words"])
        self.client.fail_before = None
        inbox._failed[("irina", CHAT)] = (3, 0, 0)
        await self.tick()
        self.assertEqual((self.sent, self.asked()), ([PRICE], []))

    async def test_saved_reply_goes_before_the_next_answer(self):
        await self.killed(text_resp(PRICE), says(), at=(outbox, "send", False))
        await self.write("а срок?")
        await self.tick()
        self.assertEqual(self.sent, [PRICE])
        await self.tick(text_resp("Срок 20 января"), says())
        self.assertEqual(self.sent, [PRICE, "Срок 20 января"])

    async def test_person_who_took_the_chat_is_not_talked_over(self):
        await self.killed(text_resp(PRICE), says(), at=(outbox, "send", False))
        await inbox.person_took_over("irina", "Ирина", CHAT)
        await self.tick()
        self.assertEqual((self.sent, self.replies(), self.open(), self.waiting()), ([], [], [], []), "в переписке нет того, чего клиент не видел")

    async def test_paused_chat_keeps_the_question(self):
        await self.killed(text_resp(PRICE), says(), at=(outbox, "send", False))
        db.persist_session("irina", CHAT, {**db.get_session("irina", CHAT), "paused": True})
        await self.tick()
        self.assertEqual((self.sent, self.replies(), self.open(), self.waiting()), ([], [], ["message"], []))
        db.persist_session("irina", CHAT, {**db.get_session("irina", CHAT), "paused": False})
        await self.tick(text_resp(PRICE), says())
        self.assertEqual(self.sent, [PRICE])

    async def test_own_reply_is_not_taken_for_a_person(self):
        self.client.fail_after = ConnectionError("нет связи")
        with self.assertLogs("bot.inbox", "ERROR"):
            await self.tick(text_resp(PRICE), says())
        event = lambda text: SimpleNamespace(chat_id=CHAT, raw_text=text)     # noqa: E731
        self.assertTrue(outbox.ours("irina", event(PRICE)))
        self.assertFalse(outbox.ours("irina", event("Здравствуйте, это менеджер")))

    async def test_actions_before_the_kill_are_remembered(self):
        await self.write("и нужно 15 источников")
        inner, calls = one_loop.Turn.act, []

        async def act_once(turn, name, args):
            if calls:
                raise Killed
            calls.append(name)
            return await inner(turn, name, args)
        with mock.patch.object(one_loop.Turn, "act", act_once), self.assertRaises(Killed):
            await self.tick(act("save_details", "нужно 15 источников", wishes="15 источников"), act("count_price"))
        self.restart()
        seen = len(self.seen_messages)
        await self.tick(text_resp(PRICE), says())
        self.assertIn("ты уже начинала отвечать", self.seen_messages[seen][-1]["content"])
        self.assertIn("save_details", self.seen_messages[seen][-1]["content"])

    async def test_price_the_client_never_saw_is_named_after_the_kill(self):
        """Живая модель спрашивала «оформляем?», не назвав цену: повтор хода не знал, что клиент её не видел."""
        self.course("collecting", price=None, history=[])
        await self.killed(act("count_price"), text_resp(PRICE), says(), at=(db, "add_outgoing", False))
        price = db.get_order("A")["price"]
        self.assertTrue(price)
        await self.tick(text_resp("Здравствуйте! Оформляем заказ?"), says(), text_resp(f"Стоимость {price} ₽, оформляем?"), says())
        self.assertEqual(self.sent, [f"Стоимость {price} ₽, оформляем?"])

    async def test_no_payment_details_for_a_price_the_client_never_saw(self):
        self.course("collecting", price=None, history=[])
        await self.killed(act("count_price"), text_resp(PRICE), says(), at=(db, "add_outgoing", False))
        await self.write("хорошо, куда платить?")
        price = db.get_order("A")["price"]
        await self.tick(act("request_prepayment", "куда платить"), text_resp(f"Стоимость {price} ₽, подходит?"), says())
        self.assertEqual((self.sent, db.get_order("A")["status"]), ([f"Стоимость {price} ₽, подходит?"], "quoted"))


class Decisions(Case):
    """Решение админа: заказ, «выполнено» и «сказать клиенту» — вместе или никак."""
    def saved(self):
        order = db.get_order("A")
        return order["status"], self.open(), len(db.payments_to_apply("irina")) + len(db.questions_to_apply("irina"))

    async def test_payment(self):
        self.course("awaiting_prepayment")
        db.decide_payment(db.add_payment("irina", CHAT, [{"order_id": "A", "due": 3500, "final": False}], "перевела", [], ""), "yes", 1)
        for at in ((db, "save_order_state", True), (db, "payment_applied", False), (db, "payment_applied", True)):
            with self.subTest(at[1:]):
                await self.killed(at=at)
                self.assertEqual(self.saved(), ("awaiting_prepayment", [], 1))
        await self.tick(text_resp("Деньги пришли, начинаем"), says(payment_noted=True))
        self.assertEqual((self.saved(), self.sent), (("in_progress", [], 0), ["Деньги пришли, начинаем"]))

    async def test_price_from_the_team(self):
        self.course("collecting", price=None)
        question = db.add_question("irina", CHAT, "A", "price", "нужна цена")
        db.decide_question(question, "price", 1, amount=9000)
        for at in ((db, "save_order_state", True), (db, "question_applied", False), (db, "question_applied", True)):
            with self.subTest(at[1:]):
                await self.killed(at=at)
                self.assertEqual(self.saved(), ("collecting", [], 1))
        await self.tick(text_resp("Стоимость 9000 ₽"), says())
        self.assertEqual((self.saved(), db.get_order("A")["price"], self.sent), (("quoted", [], 0), 9000, ["Стоимость 9000 ₽"]))


class Transaction(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        patcher = mock.patch.object(db, "DB_PATH", Path(folder.name) / "t.db")
        patcher.start()
        self.addCleanup(patcher.stop)

    def texts(self):
        return [t for _, t in db.rules()]

    def test_all_or_nothing(self):
        with self.assertRaises(RuntimeError), db.transaction():
            db.add_rule("а", 1)
            self.assertEqual(self.texts(), ["а"], "внутри видно своё")
            raise RuntimeError
        self.assertEqual(self.texts(), [])
        with db.transaction():
            db.add_rule("а", 1)
            with db.transaction():
                db.add_rule("б", 1)
        self.assertEqual(self.texts(), ["а", "б"])

    def test_function_that_failed_inside_leaves_nothing(self):
        with db.transaction():
            db.add_rule("а", 1)
            conn = db._connect()
            conn.execute("INSERT INTO rules (text, created_at) VALUES ('половина', '')")
            conn.close()            # до commit не дошло
            db.add_rule("б", 1)
        self.assertEqual(self.texts(), ["а", "б"])

    def test_nobody_else_sees_a_half(self):
        db.add_rule("а", 1)
        other = sqlite3.connect(db.DB_PATH)
        self.addCleanup(other.close)
        with db.transaction():
            db.add_rule("б", 1)
            self.assertEqual(other.execute("SELECT COUNT(*) FROM rules").fetchone()[0], 1)
        self.assertEqual(other.execute("SELECT COUNT(*) FROM rules").fetchone()[0], 2)

    def test_table_appears_in_an_old_database(self):
        db.save_session("irina", 1, messages=[], collected={"topic": "т"}, greeted=True, done=False, status="quoted", order_id="A")
        conn = db._connect()
        conn.execute("DROP TABLE outgoing")
        conn.close()
        self.assertEqual((db.waiting_outgoing("irina"), db.get_order("A")["status"]), ([], "quoted"))

    def test_old_replies_are_removed_and_waiting_ones_stay(self):
        sent, waiting = db.add_outgoing("irina", 1, "ушёл", []), db.add_outgoing("irina", 1, "ждёт", [])
        db.outgoing_sent(sent, 5)
        db.prune_outgoing(days=-1)
        self.assertEqual([r["id"] for r in db.recent_outgoing("irina", 1)], [waiting["id"]])


if __name__ == "__main__":
    unittest.main()
