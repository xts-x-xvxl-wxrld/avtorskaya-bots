"""Очередь чата и карточка оплаты (issues.md #113): ничего не теряется, деньги подтверждает только админ.

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db, inbox, one_loop, scheduler  # noqa: E402
from test_multi_order_agent import CHAT, ESSAY  # noqa: E402
from test_one_loop import Harness, act, says  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

ADMIN = 1


class Queue(Harness):
    def setUp(self):
        super().setUp()
        self.sent, self.number, self.script = [], 100, []
        inbox._failed.clear()
        inbox._receiving.clear()

        async def send(chat_id, text, **_):
            self.sent.append(text)
            return SimpleNamespace(id=900 + len(self.sent))
        self.client = SimpleNamespace(send_message=send)

    def message(self, text, number=None):
        if number is None:
            self.number += 1
            number = self.number

        async def sender():
            return SimpleNamespace(id=CHAT, username="client", first_name="Клиент", bot=False)
        return SimpleNamespace(chat_id=CHAT, raw_text=text, get_sender=sender,
                               message=SimpleNamespace(id=number, file=None, contact=None, reply_to_msg_id=None))

    async def write(self, *texts):
        for text in texts:
            await agent.handle_message("irina", "Ирина", self.message(text))

    async def tick(self, *responses, quiet=True):
        """Один круг цикла; quiet — клиент уже замолчал."""
        self.script[:] = responses
        with mock.patch.object(agent, "DEBOUNCE_SECONDS", 0 if quiet else 30):
            tasks = await inbox.tick(self.client, "irina", "Ирина")
        await asyncio.gather(*tasks)
        return db.get_session("irina", CHAT)

    def open(self):
        return [e["kind"] for e in db.open_events("irina", CHAT)]


class NothingIsLost(Queue):
    async def test_waits_for_silence_and_answers_everything_at_once(self):
        self.course()
        await self.write("э", "ну", "???", "где реквизиты", "ау")
        await self.tick(quiet=False)
        self.assertEqual((self.sent, len(self.open())), ([], 5), "клиент ещё пишет")
        session = await self.tick(text_resp("Уточните, Вы согласны с ценой?"), says())
        self.assertEqual((len(self.sent), self.open()), (1, []))
        self.assertEqual(session["messages"][-2]["content"], "э\nну\n???\nгде реквизиты\nау")

    async def test_endless_writing_is_answered_anyway(self):
        self.course()
        await self.write("а", "б")
        row = db.chats_with_open_events("irina")[0]
        self.assertFalse(inbox.ready(row, "irina", row["last"] + 5))
        self.assertTrue(inbox.ready({**row, "first": row["last"] - inbox.MAX_WAIT_SECONDS}, "irina", row["last"] + 5))

    async def test_restart_before_the_answer(self):
        self.course()
        await self.write("сколько стоит?")
        agent._pending_texts.clear()        # память процесса пропала, база осталась
        await self.tick(text_resp("7000 ₽"), says())
        self.assertEqual((self.sent, self.open()), (["7000 ₽"], []))

    async def test_same_message_twice(self):
        self.course()
        for _ in range(2):
            await agent.handle_message("irina", "Ирина", self.message("привет", 7))
        self.assertEqual(len(self.open()), 1)

    async def test_crash_is_tried_again_and_then_reported(self):
        self.course(history=[])
        await self.write("сколько стоит?")
        with mock.patch.object(inbox, "RETRY_AFTER_SECONDS", 0):
            for _ in range(2):
                session = await self.tick()     # «модель» не отвечает
                self.assertEqual((self.sent, session["paused"], self.open()), ([], 0, ["message"]))
            session = await self.tick()
        self.assertEqual((session["paused"], self.asked()), (0, ["failed"]), "третий сбой — команда знает, чат не остановлен")
        self.assertEqual(self.open(), ["message"], "вопрос клиента всё ещё ждёт")
        self.assertEqual(await self.tick(text_resp("7000 ₽"), says()) and self.sent, [], "следующая попытка — через десять минут")
        inbox._failed[("irina", CHAT)] = (3, 0, 0)
        session = await self.tick(text_resp("7000 ₽"), says())
        self.assertEqual((self.sent, self.open(), self.asked()), (["7000 ₽"], [], []), "ответила — вопрос снят")
        self.assertEqual([m["content"] for m in session["messages"] if m["role"] == "user"], ["сколько стоит?"], "без повторов в переписке")

    async def test_error_in_code_does_not_lose_the_message(self):
        self.course()
        await self.write("сколько стоит?")
        with mock.patch.object(one_loop.Turn, "run", side_effect=RuntimeError("сбой")), self.assertLogs("bot.inbox", "ERROR"):
            await self.tick()
        self.assertEqual((self.sent, self.open()), ([], ["message"]))
        self.assertEqual(await self.tick() and self.sent, [], "сразу не повторяет")

    async def test_written_while_the_answer_was_being_prepared(self):
        self.course()
        await self.write("сколько стоит?")
        inner = one_loop.Turn.check
        done = []

        async def check(turn, reply):
            if not done:
                done.append(1)
                await self.write("и какой срок?")
            return await inner(turn, reply)
        with mock.patch.object(one_loop.Turn, "check", check):
            session = await self.tick(text_resp("7000 ₽"), says(), text_resp("7000 ₽, срок 20 января"), says(ready_date="2027-01-20"))
        self.assertEqual((self.sent, self.open()), (["7000 ₽, срок 20 января"], []))
        self.assertEqual(session["messages"][-2]["content"], "сколько стоит?\nи какой срок?")

    async def test_edited_message(self):
        self.course()
        await self.write("нужно 3 страницы")
        await inbox.edited("irina", self.message("нужно 3 страницы", self.number))       # реакция, предпросмотр ссылки
        await inbox.edited("irina", self.message("нужно 10 страниц", self.number))
        session = await self.tick(text_resp("Хорошо, 10 страниц"), says())
        self.assertEqual(session["messages"][-2]["content"], "нужно 10 страниц", "ответа ещё не было — видим сразу новое")
        await inbox.edited("irina", self.message("нужно 15 страниц", self.number))
        session = await self.tick(text_resp("Поняла, 15 страниц"), says())
        self.assertIn("«нужно 10 страниц», теперь там:] нужно 15 страниц", session["messages"][-2]["content"])
        await inbox.edited("irina", self.message("старое, до очереди", 5))
        self.assertEqual(self.open(), [])

    async def test_messages_missed_while_the_bot_was_off(self):
        self.course(history=[{"role": "user", "content": "уже сохранено"}])
        now = datetime.now(timezone.utc)

        def old(number, text, out=False, hours=0):
            m = self.message(text, number)
            return SimpleNamespace(id=number, out=out, date=now - timedelta(hours=hours), raw_text=text, get_sender=m.get_sender, file=None,
                                   contact=None, reply_to_msg_id=None)
        history = [old(12, "ау"), old(11, "сколько?"), old(10, "уже сохранено"), old(9, "ответ", out=True), old(8, "до ответа")]
        dialogs = [SimpleNamespace(id=CHAT, is_user=True, message=history[0]), SimpleNamespace(id=5, is_user=True, message=old(3, "x", out=True)),
                   SimpleNamespace(id=6, is_user=True, message=old(4, "давно", hours=30)), SimpleNamespace(id=7, is_user=False, message=old(5, "группа"))]

        def walk(items):
            async def go(*_a, **_k):
                for item in items:
                    yield item
            return go
        client = SimpleNamespace(iter_dialogs=walk(dialogs), iter_messages=walk(history))
        await inbox.catch_up(client, "irina")
        await inbox.catch_up(client, "irina")
        self.assertEqual([e["payload"]["text"] for e in db.open_events("irina", CHAT)], ["сколько?", "ау"])

    async def test_file_the_old_code_has_already_taken_is_not_taken_again(self):
        """При переходе на один путь событий ещё нет: файл без подписи узнаём по времени."""
        self.course()
        session = db.get_session("irina", CHAT)
        session["last_activity_at"] = agent._now()
        db.persist_session("irina", CHAT, session)
        now = datetime.now(timezone.utc)

        def photo(number, date):
            event = self.message("", number)
            return SimpleNamespace(id=number, raw_text="", out=False, date=date, file=None, contact=None, reply_to_msg_id=None,
                                   get_sender=event.get_sender)
        old, new = photo(7, now - timedelta(minutes=5)), photo(8, now + timedelta(minutes=5))

        async def dialogs(limit):
            yield SimpleNamespace(id=CHAT, is_user=True, message=new)

        async def history(chat_id, limit):
            for message in (new, old):
                yield message
        await inbox.catch_up(SimpleNamespace(iter_dialogs=dialogs, iter_messages=history), "irina")
        self.assertEqual([e["tg_id"] for e in db.open_events("irina", CHAT)], [8])

    async def test_other_chats_keep_the_old_way(self):
        with mock.patch.object(agent, "ONE_LOOP", "off"), mock.patch.object(agent, "DEBOUNCE_SECONDS", 999):
            await self.write("привет")
        self.assertEqual(self.open(), [])
        agent._pending_tasks.pop(("irina", CHAT)).cancel()
        agent._pending_texts.clear()


class Pause(Queue):
    """Чат молчит, только пока его ведёт человек."""
    async def paused(self):
        self.course()
        control_bot._apply_pause_chat("irina", CHAT)

    async def resume(self, *responses):
        await control_bot._apply_resume_generic(self.client, "irina", CHAT)
        self.sent.clear()
        return await self.tick(*responses)

    async def test_what_was_written_during_the_pause_is_answered(self):
        await self.paused()
        await self.write("а можно в рассрочку?", "алло")
        session = await self.tick()
        self.assertEqual((self.sent, session["messages"][-1]["content"]), ([], "а можно в рассрочку?\nалло"), "молчим, но в переписке есть")
        session = await self.resume(text_resp("Частями не получится"), says())
        self.assertEqual((self.sent, self.open()), (["Частями не получится"], []))
        self.assertEqual([m["content"] for m in session["messages"] if m["role"] == "user"], ["а можно в рассрочку?\nалло"])

    async def test_a_person_answered_by_hand(self):
        self.course("in_progress", prepaid_amount=3500)
        await self.write("верните деньги")
        await self.tick(tool_resp("ask_team", {"why": "money_back", "question": "возврат"}), text_resp("Узнаю и напишу"), says(comes_back=True))
        await self.write("алло")
        await agent.handle_manual_admin_message("irina", "Ирина", SimpleNamespace(
            chat_id=CHAT, raw_text="Здравствуйте, вернём завтра", message=SimpleNamespace(id=5, file=None), id=5))
        self.assertEqual((self.open(), self.asked()), ([], []), "на вопрос ответил человек")
        contents = [m["content"] for m in db.get_session("irina", CHAT)["messages"]]
        self.assertLess(contents.index("алло"), len(contents) - 1)
        await self.resume()
        self.assertEqual(self.sent, [])


class Money(Queue):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(control_bot, "_admin_ids", return_value=[ADMIN, 2])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.edits = []

        async def edit(chat_id, message_id, text, buttons=None):
            self.edits.append((chat_id, text))
        self.bot = SimpleNamespace(send_message=mock.AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(id=50)), send_file=mock.AsyncMock(),
                                   edit_message=edit, get_entity=mock.AsyncMock(side_effect=ValueError))

    async def claimed(self, status="awaiting_prepayment", words="перевела"):
        self.course(status, prepaid_amount=3500)
        await self.write(words)
        await self.tick(act("payment_sent", words), text_resp("Проверяем поступление"), says())
        self.sent.clear()
        return self.claims()[-1]["id"]

    def cards(self):
        return [(c.args[0], c.args[1]) for c in self.bot.send_message.call_args_list]

    async def test_prepayment(self):
        payment = await self.claimed()
        await control_bot._notify_money(self.bot)
        self.assertEqual([to for to, _ in self.cards()], [ADMIN, 2])
        self.assertIn("3500 ₽", self.cards()[0][1])
        self.assertIn("Деньги пришли", await control_bot._money_decide(self.bot, payment, "yes", ADMIN))
        self.assertEqual(db.get_order("A")["status"], "awaiting_prepayment", "бот команды сам заказ не трогает")
        session = await self.tick(text_resp("Деньги пришли, работа у исполнителя"), says(payment_noted=True, payment_orders=[1]))
        self.assertEqual((session["status"], self.sent, self.open()), ("in_progress", ["Деньги пришли, работа у исполнителя"], []))
        self.assertEqual([to for to, _ in self.edits], [ADMIN, 2], "карточки закрылись у обоих админов")

    async def test_files_only_after_the_button_and_even_during_a_pause(self):
        """#111: слово «доплатил» файлы не отправляет."""
        payment = await self.claimed("awaiting_final_payment", "доплатила")
        with mock.patch.object(scheduler, "send_files_with_text", mock.AsyncMock(return_value=SimpleNamespace(id=1))) as files:
            await scheduler.check_final_release(self.client, "irina", "Ирина")
            files.assert_not_called()
            control_bot._apply_pause_chat("irina", CHAT)
            await control_bot._money_decide(self.bot, payment, "yes", ADMIN)
            await self.tick()
            await scheduler.check_final_release(self.client, "irina", "Ирина")
            files.assert_called_once()
        self.assertEqual((db.get_order("A")["status"], self.sent), ("completed", []), "о файлах скажет сообщение с файлами")

    async def test_old_release_on_a_pause_still_waits(self):
        self.course("awaiting_final_release", prepaid_amount=3500, paused=True)
        with mock.patch.object(scheduler, "send_files_with_text", mock.AsyncMock()) as files:
            await scheduler.check_final_release(self.client, "irina", "Ирина")
            files.assert_not_called()

    async def test_not_found_and_another_amount(self):
        for decision, amount, news in (("no", None, "проверили и не нашли"), ("part", 1000, "не хватает 2500 ₽")):
            with self.subTest(decision):
                payment = await self.claimed()
                await control_bot._money_decide(self.bot, payment, decision, ADMIN, amount)
                session = await self.tick(text_resp("Проверьте, пожалуйста, перевод"), says())
                self.assertEqual((session["status"], len(self.sent)), ("awaiting_prepayment", 1))
                self.assertIn(news, self.state_text(-2))
                self.assertIn("ничего не писал", self.state_text(-2))

    async def test_change_left_for_later_is_offered_when_the_money_comes(self):
        """Деньги пришли, а клиент ждал ещё и ответа о 50 страницах: доплату она считает и называет сама."""
        payment = await self.claimed(words="перевела, и давайте 50 страниц")
        await control_bot._money_decide(self.bot, payment, "yes", ADMIN)
        reply = "Деньги пришли, работа у исполнителя. 50 страниц это плюс 1000 ₽ к доплате, согласны?"
        await self.tick(act("save_details", "давайте 50 страниц", page_count=50), text_resp(reply), says(payment_noted=True))
        self.assertEqual((self.sent, self.open(), self.asked()), ([reply], [], []))
        self.assertEqual(db.get_order("A")["price"], 7000, "без согласия цена прежняя")

    async def test_anger_about_a_payment_being_checked_is_seen_on_its_card(self):
        payment = await self.claimed()
        await self.write("вы мошенники, где файл")
        call = tool_resp("ask_team", {"why": "complaint", "question": "ругается"})
        await self.tick(call, text_resp("Проверяем поступление, напишу, как только придёт"), says(comes_back=True))
        self.assertEqual((len(self.sent), self.asked()), (1, []))
        self.assertIn("мошенники", control_bot._money_card(db.get_payment(payment))[0], "админ видит, что клиент сердится")
        await self.write("верните деньги")
        await self.tick(tool_resp("ask_team", {"why": "money_back", "question": "возврат"}), text_resp("Узнаю и напишу"), says(comes_back=True))
        self.assertEqual(self.asked(), ["money_back"])
        self.assertIsNone(db.get_payment(payment)["decision"])

    async def test_client_insists_after_not_found(self):
        await control_bot._money_decide(self.bot, await self.claimed(), "no", ADMIN)
        call = tool_resp("ask_team", {"why": "complaint", "question": "не нашли"})
        session = await self.tick(call, text_resp("Перевод не нашёлся, пришлите чек"), says())
        self.assertEqual((len(self.sent), session["paused"]), (1, 0), "сказать итог может она сама")
        await self.write("я точно перевела, мошенники")
        session = await self.tick(call, act("payment_sent", "точно перевела"), text_resp("Проверим ещё раз"), says(comes_back=True))
        self.assertIn("проверили и не нашли", str(self.seen_messages[-3]))
        self.assertEqual((len(db.open_payments()), session["paused"]), (1, 0))

    async def test_second_transfer_after_a_part(self):
        payment = await self.claimed()
        await control_bot._money_decide(self.bot, payment, "part", ADMIN, 1000)
        await self.tick(text_resp("Не хватает 2500 ₽"), says())
        await self.write("доперевела")
        await self.tick(act("payment_sent", "доперевела"), text_resp("Проверяем"), says())
        text, _ = control_bot._money_card(self.claims()[-1])
        self.assertIn("Проверьте поступление: 2500 ₽", text)
        self.assertIn("Раньше уже пришло 1000 ₽ из 3500 ₽", text)
        await control_bot._money_decide(self.bot, self.claims()[-1]["id"], "yes", ADMIN)
        await self.tick(text_resp("Деньги пришли"), says(payment_noted=True))
        self.assertEqual(db.get_order("A")["status"], "in_progress")
        self.assertEqual(db.arrived_before(self.claims(), [{"order_id": "A", "due": 3500, "final": True}]), 0, "к доплате не относится")

    async def test_decided_once(self):
        payment = await self.claimed()
        await control_bot._money_decide(self.bot, payment, "yes", ADMIN)
        self.assertIn("Уже решено", await control_bot._money_decide(self.bot, payment, "no", 2))
        self.assertEqual((db.get_payment(payment)["decision"], db.get_payment(payment)["decided_by"]), ("yes", ADMIN))
        await self.tick(text_resp("Деньги пришли"), says(payment_noted=True))
        await self.tick()
        self.assertEqual(len(self.sent), 1)

    async def test_first_press_only_asks(self):
        payment = db.get_payment(await self.claimed())
        for action in ("yes", "no"):
            text, buttons = control_bot._money_card(payment, action)
            self.assertIn("❓", text)
            data = [control_bot._callback_data(b) for row in buttons for b in row]
            self.assertEqual(data, [f"money:{action}!:{payment['id']}".encode(), f"money:back:{payment['id']}".encode()])

    async def test_amount_typed_by_the_admin(self):
        payment = db.get_payment(await self.claimed())
        self.assertEqual(control_bot._money_amount(payment, "1 500 руб."), (1500, ""))
        for text in ("", "много", "0", "3500", "9000", "-5"):
            self.assertIsNone(control_bot._money_amount(payment, text)[0], text)

    async def test_card_waits_in_the_queue_and_can_be_muted(self):
        payment = await self.claimed()
        self.assertEqual([s["_q"] for s in control_bot._cat_queue_fetch(ADMIN)], ["pay"])
        await control_bot._notify_money(self.bot)
        await control_bot._notify_money(self.bot)
        self.assertEqual(len(self.cards()), 2, "раньше срока не повторяем")
        db.update_payment(payment, last_notified_at="2026-01-01 00:00:00")
        await control_bot._notify_money(self.bot)
        self.assertEqual(len(self.cards()), 4)
        db.update_payment(payment, last_notified_at="2026-01-01 00:00:00", muted=1)
        await control_bot._notify_money(self.bot)
        self.assertEqual(len(self.cards()), 4)
        self.assertEqual(len(control_bot._cat_queue_fetch(ADMIN)), 1, "решения она всё равно ждёт")

    async def test_client_is_not_asked_whether_they_paid_while_it_is_checked(self):
        await self.claimed()
        with mock.patch.object(scheduler, "SILENCE_NUDGE_HOURS", 0):
            await scheduler.check_silence(self.client, "irina", "Ирина")
        self.assertEqual(self.sent, [])

    async def test_writers_never_hear_about_money(self):
        # created_at: иначе, если между заказами сменилась секунда, номер 1 достаётся ему
        self.order("B", ESSAY, "in_progress", price=1000, prepaid_amount=500, claimed_by=77, created_at="2099-01-01 00:00:00")
        await self.claimed()
        await control_bot._notify_money(self.bot)
        self.assertNotIn(77, [to for to, _ in self.cards()])
        self.assertTrue(control_bot._MENU_CATEGORIES["queue"]["admin_only"])


class Tables(unittest.TestCase):
    def test_new_tables_appear_in_an_old_database(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(db, "DB_PATH", Path(folder) / "old.db"):
            db.save_session("irina", 1, messages=[], collected={"topic": "т"}, greeted=True, done=False, status="quoted", order_id="A")
            conn = db._connect()
            conn.executescript("DROP TABLE events; DROP TABLE payments;")
            conn.close()
            self.assertEqual((db.open_events("irina", 1), db.open_payments()), ([], []))
            self.assertEqual(db.get_order("A")["status"], "quoted")


if __name__ == "__main__":
    unittest.main()
