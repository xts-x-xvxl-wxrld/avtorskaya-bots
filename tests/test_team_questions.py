"""Вопросы команде вместо пауз, изменения оплаченной работы, правила (issues.md #114), работа до второй оплаты (#115).

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from telethon.errors import MessageNotModifiedError  # noqa: E402

from bot import agent, control_bot, db, one_loop, outcomes, scheduler  # noqa: E402
from test_inbox import ADMIN, Queue  # noqa: E402
from test_multi_order_agent import CHAT, COURSE  # noqa: E402
from test_one_loop import PAY, act, says, suggests  # noqa: E402
from test_submit_button import FakeCallbackEvent, FakeTelegramClient, _button_data, _StopLoop  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

WRITER = 11
FAR = (date.today() + timedelta(days=60)).isoformat()
SOON = (date.today() + timedelta(days=4)).isoformat()


def ask(why, question="вопрос", order=1):
    return tool_resp("ask_team", {"why": why, "question": question, "order": order})


class Team(Queue):
    """Клиент пишет в очередь, админ и исполнитель нажимают настоящие кнопки бота команды."""
    def setUp(self):
        super().setUp()
        self.files = []

        async def send_file(chat_id, paths, **_):
            self.files.append([Path(p).name for p in paths])
            return SimpleNamespace(id=1)
        self.client.send_file = send_file
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        roles = {ADMIN: "admin", WRITER: "worker"}
        for patcher in (mock.patch.dict(os.environ, {"CONTROL_BOT_TOKEN": "t", "API_ID": "1", "API_HASH": "h"}),
                        mock.patch.object(control_bot, "TelegramClient", FakeTelegramClient),
                        mock.patch.object(control_bot, "_admin_ids", return_value={ADMIN}),
                        mock.patch.object(control_bot, "_worker_ids", return_value={WRITER}),
                        mock.patch.object(control_bot, "_role_for", side_effect=roles.get),
                        mock.patch.object(control_bot, "_display_name", mock.AsyncMock(return_value="Админ"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaises(_StopLoop):
            control_bot.run_control_bot()
        self.bot = FakeTelegramClient.last
        self.catch = self.bot.handler("_catch_pending_admin_input")[1]

    def work(self, status="in_progress", **extra):
        self.course(status, **{"claimed_by": WRITER, "prepaid_amount": 3500, "broadcast_sent": True, **extra})
        db.save_order_state("A", collected={**COURSE, "deadline": FAR})

    async def tap(self, action, sender=ADMIN, question=None):
        builder, handler = self.bot.handler("_cb_ask")
        question = question or db.open_questions()[-1]["id"]
        event = FakeCallbackEvent(builder, f"ask:{action}:{question}", sender)
        await handler(event)
        return event

    async def type(self, text, sender=ADMIN):
        said = []

        async def respond(text, buttons=None):
            said.append((text, buttons))
        await self.catch(SimpleNamespace(sender_id=sender, raw_text=text, respond=respond, message=SimpleNamespace(grouped_id=None, file=None)))
        return said

    async def client_writes(self, text, *responses):
        self.sent.clear()
        await self.write(text)
        return await self.tick(*responses)

    async def news(self, *responses):
        self.sent.clear()
        return await self.tick(*responses)


class SuggestedPrice(Team):
    """Работы нет в прайсе: цену предлагает модель, назначает админ (issues.md #122)."""
    TYPING = {"work_type": "набор текста с рукописи", "topic": "дневник", "deadline": FAR, "page_count": "40"}

    async def asked_price(self, *more):
        self.order("A", self.TYPING, "collecting", focus="A")
        await self.client_writes("сколько стоит?", act("count_price"), suggests(), *more, text_resp("Узнаю по цене и напишу"), says(comes_back=True))
        return db.open_questions()[-1]

    async def test_one_tap_and_the_client_hears_the_price(self):
        q = await self.asked_price()
        text, buttons = control_bot._ask_card(q)
        self.assertIn("💡 Предлагаю 3000 ₽: 40 страниц, перепечатка без написания", text)
        self.assertIn(f"ask:take3000:{q['id']}", [d.decode() for d in _button_data(buttons)])
        await self.tap("take3000")
        await self.news(text_resp("Набор 40 страниц 3000 ₽, предоплата 1500 ₽"), says())
        order = db.get_order("A")
        self.assertEqual((order["status"], order["price"], order["admin_price"]), ("quoted", 3000, 3000))
        self.assertEqual(self.sent, ["Набор 40 страниц 3000 ₽, предоплата 1500 ₽"])
        await self.client_writes("давайте", act("request_prepayment", "давайте"), text_resp(PAY.replace("3500", "1500")), says())
        self.assertEqual((db.get_order("A")["status"], len(self.sent)), ("awaiting_prepayment", 1))
        self.assertEqual(db.named_prices(), [(self.TYPING, 3000)], "следующему предложению — образец")

    async def test_another_price_is_typed(self):
        await self.asked_price()
        await self.tap("price")
        await self.type("4500")
        await self.news(text_resp("Набор 4500 ₽, предоплата 2250 ₽"), says())
        self.assertEqual(db.get_order("A")["price"], 4500)

    async def test_old_card_cannot_set_the_price_of_other_details(self):
        q = await self.asked_price()
        db.update_question(q["id"], notify_count=1)
        await self.client_writes("ой, там 80 страниц", act("save_details", "80 страниц", page_count="80"), act("count_price"), suggests(6000, "80 страниц"),
                                 text_resp("Записала, узнаю и напишу"), says(comes_back=True))
        again, = db.open_questions()
        self.assertEqual((again["id"], again["payload"]["suggest"], again["notify_count"]), (q["id"], 6000, 0), "карточка придёт заново")
        await self.tap("take3000")
        self.assertIsNone(db.get_question(q["id"])["decision"])
        await self.tap("take6000", sender=WRITER)
        self.assertIsNone(db.get_question(q["id"])["decision"], "цену назначает только админ")
        await self.tap("take6000")
        self.assertEqual(db.get_question(q["id"])["amount"], 6000)

    async def test_earlier_prices_help_the_next_suggestion(self):
        q = await self.asked_price()
        db.decide_question(q["id"], "price", ADMIN, amount=2700, applied=True)
        self.seen_messages.clear()
        await self.asked_price()
        self.assertIn("2700 ₽", next(m[-1]["content"] for m in self.seen_messages if "[Прайс]" in m[-1]["content"]))


class Questions(Team):
    async def asked_for_money(self, status="in_progress"):
        self.work(status)
        await self.client_writes("верните деньги", ask("money_back", "Клиент просит возврат"), text_resp("Узнаю и напишу"), says(comes_back=True))

    async def test_refund_made_by_staff_may_be_told(self):
        """После «Деньги вернули» проверка запрещала сказать это клиенту, и команду спрашивали снова (#122)."""
        await self.asked_for_money()
        await self.tap("refunded!")
        await self.news(text_resp("Деньги вернули переводом"), says(agreed_to="refund"))
        self.assertEqual((self.sent, db.open_questions("admin")), (["Деньги вернули переводом"], []))
        await self.client_writes("точно вернули?", ask("money_back", "возврат"), text_resp("Да, вернули"), says(agreed_to="refund", about_orders=[1]))
        self.assertEqual((self.sent, db.open_questions("admin")), (["Да, вернули"], []))

    async def test_refund_of_one_order_allows_nothing_about_another(self):
        self.work()
        self.order("B", COURSE, "in_progress", price=7000, prepaid_amount=3500)
        turn = one_loop.Turn("irina", "Ирина", CHAT, None, db.get_session("irina", CHAT), {}, "", [], None)
        turn.questions = [{"order_id": "A", "kind": "money_back", "decision": "refunded", "text": "возврат", "answer": None, "amount": None}]
        numbers = {o["order_id"]: n for n, o in enumerate(turn.orders(), 1)}
        self.assertEqual(turn.claims_problem({"agreed_to": "refund", "about_orders": [numbers["A"]]}), "")
        self.assertIn("вернуть деньги", turn.claims_problem({"agreed_to": "refund", "about_orders": [numbers["B"]]}))

    async def test_question_about_us_has_no_usual_conditions_button(self):
        self.course()
        await self.client_writes("чек самозанятого дадите?", ask("fact", "Даём ли чек самозанятого?"), text_resp("Узнаю по чеку и напишу"), says(comes_back=True))
        text, buttons = control_bot._ask_card(db.open_questions()[-1])
        data = [d.decode().split(":")[1] for d in _button_data(buttons)]
        self.assertIn("Клиент спрашивает о нас", text)
        self.assertEqual(data, ["text", "self", "mute"])

    async def test_cancelled_order_leaves_the_writers_list(self):
        self.work()
        self.assertEqual(len(db.list_claimed_orders(WRITER)), 1)
        db.save_order_state("A", status="cancelled")
        self.assertEqual(db.list_claimed_orders(WRITER), [])

    async def test_card_reaches_the_admin_and_the_answer_reaches_the_client(self):
        await self.asked_for_money()
        await control_bot._notify_questions(self.bot)
        self.assertEqual([to for to, *_ in self.bot.sent], [ADMIN])
        card = self.bot.sent[0][1]
        for part in ("Клиент просит вернуть деньги", "Клиент заплатил: 3500 ₽", "верните деньги", COURSE["topic"]):
            self.assertIn(part, card)
        await self.tap("text")
        said = await self.type("вернём половину, 1750, завтра")
        self.assertIn("Ирина напишет клиенту", said[0][0])
        session = await self.news(text_resp("Вернём 1750 ₽ завтра"), says(agreed_to="none"))
        self.assertEqual((self.sent, self.open(), self.asked(), session["paused"]), (["Вернём 1750 ₽ завтра"], [], [], 0))
        self.assertIn("вернём половину, 1750, завтра", self.state_text(-2))
        self.assertIn("[Разрешено]", self.state_text(-1), "проверка знает, что это разрешила команда")

    async def test_second_question_about_the_same_joins_the_first(self):
        await self.asked_for_money()
        await self.client_writes("так что с деньгами", ask("money_back", "снова"), text_resp("Ещё узнаю"), says(comes_back=True))
        self.assertEqual(self.asked(), ["money_back"])
        self.assertIn("верните деньги / так что с деньгами", db.open_questions()[0]["words"])

    async def test_answer_is_passed_on_once(self):
        """#118: отказ в возврате повторялся в каждом ответе."""
        await self.asked_for_money()
        await self.tap("text")
        await self.type("не вернём, половина уже написана")
        self.seen_messages.clear()
        await self.news(text_resp("Вернуть не получится, половина написана"), says())
        self.assertNotIn("клиент это знает", self.state_text(0))
        self.seen_messages.clear()
        await self.client_writes("ладно. а срок какой?", text_resp("Как договорились"), says())
        self.assertIn("клиент это знает. Сама не напоминай", self.state_text(0))
        self.assertIn("(курсовая) есть ответ: не вернём, половина уже написана.", self.state_text(0))

    async def test_refund_closes_the_order_only_after_the_second_tap(self):
        await self.asked_for_money()
        first = await self.tap("refunded")
        self.assertIn("уже переведены?", first.edits[0][0])
        self.assertEqual(self.asked(), ["money_back"])
        await self.tap("refunded!")
        await self.news(text_resp("Деньги вернули, заказ закрыли"), says(cancelled=True))
        self.assertEqual((db.get_order("A")["status"], len(self.sent)), ("cancelled", 1))
        await control_bot._notify_questions(self.bot)
        to, text = self.bot.sent[-1][:2]
        self.assertEqual(to, WRITER)
        self.assertIn("работу по нему остановите", text)

    async def test_refusal(self):
        await self.asked_for_money()
        await self.tap("refuse")
        await self.news(text_resp("Вернуть не получится, работа уже пишется"), says(payment_noted=True))
        self.assertIn("исключения нет", self.state_text(-2))
        self.assertEqual(len(self.sent), 1)
        await self.client_writes("алло", text_resp("Я на связи"), says())
        self.assertIn("О том же второй раз не спрашивай", self.state_text(-2))

    async def test_admin_writes_himself(self):
        await self.asked_for_money()
        await self.tap("self")
        self.assertTrue(db.get_session("irina", CHAT)["paused"])
        self.assertEqual((self.asked(), self.open()), ([], []))

    async def test_second_admin_and_strangers(self):
        await self.asked_for_money()
        question = db.open_questions()[0]["id"]
        self.assertEqual((await self.tap("refunded!", WRITER)).answers, [("Нет доступа.", True)])
        await self.tap("refuse")
        self.assertIn("Уже решено", (await self.tap("refunded!", question=question)).answers[0][0])

    async def test_nothing_paid_nothing_to_return(self):
        self.course()
        await self.client_writes("верните деньги", ask("money_back"), text_resp("Вы пока ничего не платили"), says())
        self.assertEqual((self.asked(), len(self.sent)), ([], 1))

    async def test_silence_reminder_waits_for_the_answer(self):
        self.course()
        db.add_question("irina", CHAT, "A", "other", "?")
        db.save_order_state("A", nudged_at=None)
        with mock.patch.object(scheduler, "_hours_since", return_value=99):
            await scheduler.check_silence(self.client, "irina", "Ирина")
        self.assertEqual(self.sent, [])

    def test_reminders_do_not_come_at_night(self):
        q = {"kind": "price", "notify_count": 0, "muted": 0, "last_notified_at": None}
        self.assertTrue(control_bot._ask_is_due(q, 3), "первая карточка — сразу")
        q["notify_count"] = 1
        self.assertEqual([control_bot._ask_is_due(q, h) for h in (3, 8, 12, 23)], [False, False, True, False])
        self.assertTrue(control_bot._ask_is_due({**q, "kind": "money_back"}, 3))
        with mock.patch.object(control_bot, "_minutes_since", return_value=60):
            self.assertTrue(control_bot._ask_is_due(q, 12))
            self.assertFalse(control_bot._ask_is_due({**q, "notify_count": 2}, 12))
        self.assertFalse(control_bot._ask_is_due({**q, "muted": 1}, 12))

    async def test_question_is_in_the_queue_of_decisions(self):
        await self.asked_for_money()
        item = control_bot._cat_queue_fetch(ADMIN)[0]
        self.assertIn("вернуть деньги", control_bot._queue_card(item, "admin", {})[0])


class PriceByAdmin(Team):
    async def test_card_shows_the_details_written_in_the_same_turn(self):
        seen = []
        add = db.add_question

        def spy(*args, **kwargs):
            seen.append(control_bot._ask_card({**db.get_question(add(*args, **kwargs))})[0])
            return db.chat_questions("irina", CHAT)[-1]["id"]
        self.work(created_at="2026-01-01 00:00:00")
        words = "нужна научная статья про выгорание, 10 страниц"
        with mock.patch.object(db, "add_question", spy):
            await self.client_writes(words, tool_resp("open_order", {"client_words": words, "work_type": "научная статья",
                                                                        "topic": "выгорание", "page_count": 10, "deadline": FAR, "originality": "80%"}),
                                     act("count_price", order=2), text_resp("Узнаю цену и напишу"), says(comes_back=True))
        self.assertIn("80%", seen[0], "этого в словах клиента нет: только из заказа")

    async def test_price_is_named_and_never_counted_again(self):
        self.order("A", {**COURSE, "work_type": "научная статья"}, "collecting", focus="A")
        await self.client_writes("сколько?", act("count_price"), text_resp("Узнаю цену и напишу"), says(comes_back=True))
        await self.tap("price")
        self.assertIn("числом", (await self.type("недорого"))[0][0])
        await self.type("6 000 ₽")
        session = await self.news(text_resp("Стоимость 6000 ₽, предоплата 3000 ₽"), says())
        self.assertEqual((session["status"], session["price"]), ("quoted", 6000))
        await self.client_writes("дорого, скидку", act("offer_discount", "скидку"), text_resp("Скидки на эту работу нет"), says())
        await self.client_writes("ладно", act("request_prepayment", "ладно"), text_resp(PAY.replace("3500", "3000")), says())
        order = db.get_order("A")
        self.assertEqual((order["status"], order["price"], order["prepaid_amount"], len(self.sent)), ("awaiting_prepayment", 6000, 3000, 1))

    async def test_paid_work_cannot_cost_less_than_was_paid(self):
        self.work()
        question = db.add_question("irina", CHAT, "A", "other", "?")
        await self.tap("price", question=question)
        self.assertIn("не может быть меньше", (await self.type("3000"))[0][0])
        await self.type("9000")
        await self.news(text_resp("Полная цена 9000 ₽, доплатить 5500 ₽, когда будет готова"), says())
        self.assertEqual((db.get_order("A")["status"], db.get_order("A")["price"], len(self.sent)), ("in_progress", 9000, 1))

    async def test_money_for_an_order_that_does_not_wait_for_it(self):
        self.course("cancelled")
        pay = act("payment_sent", "перевела")
        await self.client_writes("перевела", pay, pay, text_resp("Проверю и напишу"), says(comes_back=True))
        self.assertEqual((self.asked(), self.claims()), (["payment"], []))
        await self.tap("yes")
        await self.news(text_resp("Деньги пришли. Продолжаем заказ или вернуть их?"), says(payment_noted=True))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Узнай, чего он хочет", self.state_text(-2))
        self.assertEqual(db.get_order("A")["status"], "cancelled")

    async def test_corrections_after_the_guarantee(self):
        self.work("completed", delivered_at="2020-01-01 10:00:00")
        fix = act("request_correction", "исправьте выводы", text="исправить выводы")
        await self.client_writes("исправьте выводы", fix, ask("guarantee"), text_resp("Узнаю и напишу"), says(comes_back=True))
        self.assertEqual((self.asked(), db.get_order("A")["status"]), (["guarantee"], "completed"))
        await self.tap("yes")
        await self.news(fix, text_resp("Исправим бесплатно, замечания передала"), says(passed_to_writer=True))
        self.assertEqual((db.get_order("A")["status"], len(self.sent)), ("revision_requested", 1))

    async def test_paid_corrections_become_a_small_order(self):
        self.work("completed", delivered_at="2020-01-01 10:00:00")
        await self.client_writes("исправьте выводы", ask("guarantee"), text_resp("Узнаю и напишу"), says(comes_back=True))
        await self.tap("price")
        await self.type("1500")
        await self.news(text_resp("Доработка стоит 1500 ₽, предоплата 750 ₽"), says())
        self.assertEqual(sorted((o["status"], o["price"]) for o in db.list_chat_orders("irina", CHAT)), [("completed", 7000), ("quoted", 1500)])
        self.assertEqual(len(self.sent), 1)


class PaidWork(Team):
    """A–C владельца, 2026-12-26: доплату считает код, соглашается клиент, срок подтверждает исполнитель."""
    def result(self):
        return self.results(db.get_session("irina", CHAT))[0][1]

    async def test_more_pages(self):
        self.work()
        more = act("save_details", "50 страниц", page_count=50)
        await self.client_writes("надо 50 страниц", more, text_resp("Это плюс 1000 ₽ к доплате, согласны?"), says())
        self.assertEqual((self.result()["extra"], db.get_order("A")["price"], len(self.sent)), (1000, 7000, 1))
        await self.client_writes("да", act("save_details", "да", page_count=50, agreed=True), text_resp("Записала"), says(order_changed=True))
        order = db.get_order("A")
        self.assertEqual((order["price"], order["prepaid_amount"], str(order["collected"]["page_count"])), (8000, 3500, "50"))
        await control_bot._notify_questions(self.bot)
        to, text = self.bot.sent[-1][:2]
        self.assertEqual(to, WRITER)
        self.assertIn("• Страниц: 50", text)
        self.assertIn("Курсовая «Маркетинг в соцсетях»", text)
        self.assertNotIn("₽", text)
        self.assertEqual(db.open_questions(), [], "исполнителю сказали один раз")

    async def test_no_change_without_a_named_sum(self):
        self.work()
        await self.client_writes("давайте 50 страниц, согласна на всё", act("save_details", "согласна на всё", page_count=50, agreed=True),
                                 text_resp("Это плюс 1000 ₽, подходит?"), says())
        self.assertEqual((self.result()["not_changed"], db.get_order("A")["price"]), (True, 7000))

    async def test_five_pages_more_are_free_and_fewer_are_not_a_refund(self):
        self.work()
        await self.client_writes("45 страниц", act("save_details", "45 страниц", page_count=45), text_resp("Записала"), says(order_changed=True))
        self.assertEqual((self.result()["extra"], str(db.get_order("A")["collected"]["page_count"])), (0, "45"))
        await self.client_writes("нет, 60", act("save_details", "нет, 60", page_count=60), text_resp("Плюс 3000 ₽"), says())
        db.save_order_state("A", price=10000, collected={**COURSE, "deadline": FAR, "page_count": "60"})
        await self.client_writes("хватит 40", act("save_details", "хватит 40", page_count=40), text_resp("Так и оставим?"), says())
        self.assertIn("ask_team", self.result()["error"])

    async def test_topic(self):
        change = act("save_details", "тему на рекламу", topic="Реклама в соцсетях")
        self.work(claimed_by=None)
        await self.client_writes("поменяйте тему на рекламу", act("save_details", "поменяйте тему", topic="Реклама в соцсетях"), text_resp("Поменяла"), says())
        self.assertEqual((db.get_order("A")["collected"]["topic"], db.get_order("A")["price"]), ("Реклама в соцсетях", 7000))
        self.work()
        await self.client_writes("другую тему на рекламу", change, text_resp("Это будет отдельный заказ"), says())
        self.assertIn("open_order", self.result()["error"])
        self.assertEqual(db.get_order("A")["collected"]["topic"], COURSE["topic"])

    async def sooner(self):
        self.work()
        await self.client_writes("нужно раньше", act("save_details", "нужно раньше", deadline=SOON), text_resp("Плюс 2100 ₽ за срочность, согласны?"), says())
        self.assertEqual((self.result()["extra"], self.asked("writer")), (2100, []))
        await self.client_writes("согласна", act("save_details", "согласна", deadline=SOON, agreed=True), text_resp("Узнаю и напишу"), says(comes_back=True))
        self.assertEqual((self.asked("writer"), db.get_order("A")["collected"]["deadline"], db.get_order("A")["price"]), (["deadline"], FAR, 7000))
        await control_bot._notify_questions(self.bot)
        to, text = self.bot.sent[-1][:2]
        self.assertEqual(to, WRITER)
        for hidden in ("₽", "client", "2100"):
            self.assertNotIn(hidden, text)

    async def test_facts_say_what_is_paid_and_what_is_left(self):
        """#118: «Вы уже оплатили 4500» при оплаченных 2250 — модель видела только цену."""
        cases = (({"status": "in_progress"}, "Оплачено 3500 ₽, осталось 3500 ₽: клиент платит их, когда получит"),
                 ({"status": "in_progress", "price": 8000}, "Оплачено 3500 ₽, осталось 4500 ₽"),
                 ({"status": "awaiting_final_payment", "owes_balance": True}, "Оплачено 3500 ₽, осталось 3500 ₽. Сейчас к оплате: 3500"),
                 ({"status": "revision_in_progress", "owes_balance": True}, "Оплачено 3500 ₽, осталось 3500 ₽"),
                 ({"status": "revision_in_progress"}, "Оплачен полностью"), ({"status": "completed"}, "Оплачен полностью"))
        for fields, expected in cases:
            with self.subTest(fields):
                self.work(**fields)
                self.seen_messages.clear()
                await self.client_writes("сколько платить?", text_resp("Напишу"), says())
                self.assertIn(expected, self.state_text(0))

    async def test_wrong_paid_or_left_sum_is_noticed(self):
        self.work()
        await self.client_writes("я всё оплатила?", text_resp("Да, 7000 ₽ уже оплачены"), says(paid_sum=7000),
                                 text_resp("Оплачено 3500 ₽, осталось 3500 ₽"), says(paid_sum=3500, left_sum=3500))
        self.assertEqual(self.sent, ["Оплачено 3500 ₽, осталось 3500 ₽"])
        self.assertIn("уже оплачено 7000 ₽", self.state_text(2))
        await self.client_writes("а сколько ещё?", text_resp("Осталось 7000 ₽"), says(left_sum=7000), text_resp("Осталось 3500 ₽"), says(left_sum=3500))
        self.assertEqual(self.sent, ["Осталось 3500 ₽"])

    async def test_extra_is_explained_and_remembered(self):
        """#118: на «почему так много?» она объясняла другую сумму и забывала предложение."""
        self.work()
        await self.client_writes("50 страниц и раньше", act("save_details", "50 страниц и раньше", page_count=50, deadline=SOON),
                                 text_resp("Плюс 3400 ₽, согласны?"), says())
        offer = self.result()
        self.assertEqual((offer["extra"], offer["made_of"]), (3400, {"объём (страниц)": 1000, "срочность": 2400}))
        self.seen_messages.clear()
        await self.client_writes("почему так много?", text_resp("1000 ₽ за страницы и 2400 ₽ за срочность"), says())
        self.assertEqual(self.sent, ["1000 ₽ за страницы и 2400 ₽ за срочность"])
        self.assertIn("с доплатой 3400 ₽ (объём (страниц): 1000 ₽, срочность: 2400 ₽)", self.state_text(0))
        await self.client_writes("ок", act("save_details", "ок", page_count=50, deadline=SOON, agreed=True), text_resp("Узнаю"), says(comes_back=True))
        self.seen_messages.clear()
        await self.client_writes("ну что?", text_resp("Ещё узнаю"), says(comes_back=True))
        self.assertNotIn("с доплатой", self.state_text(0), "предложение принято")

    async def test_refused_deadline_keeps_the_rest_of_the_change(self):
        """#118: «Не успею» касалось срока, а пропали и страницы."""
        self.work()
        await self.client_writes("50 страниц и раньше", act("save_details", "50 страниц и раньше", page_count=50, deadline=SOON), text_resp("Плюс 3400 ₽, согласны?"), says())
        await self.client_writes("согласна", act("save_details", "согласна", page_count=50, deadline=SOON, agreed=True), text_resp("Узнаю"), says(comes_back=True))
        await self.tap("no", WRITER)
        self.seen_messages.clear()
        await self.news(act("save_details", "50 страниц", page_count=50), text_resp("Раньше не успеем. 50 страниц можно, плюс 1000 ₽, делаем?"), says())
        self.assertIn("объём (страниц): 50. Вызови save_details без нового срока", " ".join(str(m["content"]) for m in self.seen_messages[0]))
        self.assertEqual((db.get_order("A")["price"], len(self.sent)), (7000, 1))
        await self.client_writes("да", act("save_details", "да", page_count=50, agreed=True), text_resp("Записала"), says(order_changed=True))
        order = db.get_order("A")
        self.assertEqual((order["price"], str(order["collected"]["page_count"]), order["collected"]["deadline"]), (8000, "50", FAR))

    async def test_refused_deadline_is_remembered(self):
        """#119: исполнитель отказался, а она говорила «ответа ещё нет»."""
        await self.sooner()
        await self.tap("no", WRITER)
        self.seen_messages.clear()
        await self.news(text_resp("Раньше не успеем, срок прежний"), says())
        self.assertIn("прямо и мягко, что к ", self.state_text(0))
        self.assertNotIn("Уже было", self.state_text(0), "об этом она сейчас и пишет")
        self.seen_messages.clear()
        await self.client_writes("так что там со сроком?", text_resp("Раньше не успеем"), says())
        self.assertIn(f"Исполнитель ответил: к {agent._human_date(SOON)} не успеет (курсовая). Срок тогда не изменился", self.state_text(0))
        self.assertNotIn("Ответа ещё нет", self.state_text(0))

    async def left_in_notes(self, happened=None, **order) -> str:
        """Что она видит, когда о событии уже сказано, а из переписки оно ушло (в памяти диалога 20–30 сообщений)."""
        self.work(**order)
        if happened:
            happened()
            await self.news(text_resp("Сообщаю"), says())
        session = db.get_session("irina", CHAT)
        session["messages"] = []
        db.persist_session("irina", CHAT, session)
        self.seen_messages.clear()
        await self.client_writes("напомните, что там?", text_resp("Хорошо"), says())
        return self.state_text(0)

    async def test_every_decision_is_remembered(self):
        """#120: решение, о котором сказали один раз, потом исчезало. Новый вид вопроса или кнопки без следа в «[Сейчас]» здесь упадёт."""
        old = "2026-01-01 00:00:00"
        stage = {"guarantee": {"status": "completed", "delivered_at": old}, "payment": {"status": "quoted", "claimed_by": None},
                 "price": {"status": "collecting", "claimed_by": None, "price": None}}
        kinds = {*one_loop.WHY, *one_loop.WHY_BY_CODE, *control_bot.ASK_YES_NO}
        quiet = set(outcomes.SILENT) | {"self"}        # о «self» — test_kind_nobody_described: сообщать клиенту нечего
        for kind in sorted(kinds):
            buttons = [d for d, label in zip(("yes", "no"), control_bot.ASK_YES_NO.get(kind, ())) if label]
            texts = [] if kind == "deadline" else [d for d in control_bot.ASK_DECIDED if d not in quiet]
            for decision in buttons + texts:
                def happened(kind=kind, decision=decision):
                    db.add_question("irina", CHAT, "A", kind, "Суть вопроса.", "", {"fields": {"deadline": SOON}, "extra": 500} if kind == "deadline" else None,
                                    audience="writer" if kind == "deadline" else "admin")
                    db.decide_question(db.open_questions()[-1]["id"], decision, ADMIN, "ответ" if decision == "answer" else None,
                                       9000 if decision == "price" else None)
                with self.subTest(kind=kind, decision=decision):
                    db._execute("DELETE FROM questions")
                    db._execute("DELETE FROM active_orders WHERE order_id != 'A'")
                    db.save_order_state("A", admin_price=None) if db.get_order("A") else None
                    before = await self.left_in_notes(**stage.get(kind, {}))
                    self.assertNotEqual(await self.left_in_notes(happened, **stage.get(kind, {})), before)

    async def test_kind_nobody_described(self):
        """#121: вид вопроса и кнопка, о которых код ничего не знает, всё равно и сообщаются, и остаются в памяти."""
        self.work()

        def decide(kind, decision):
            db.add_question("irina", CHAT, "A", kind, "Можно ли прислать главы на бумаге?")
            db.decide_question(db.open_questions()[-1]["id"], decision, ADMIN)
        for kind, decision in (("выдуманный", "yes"), ("other", "выдуманная кнопка"), ("other", "self")):
            with self.subTest(kind=kind, decision=decision):
                notes = await self.left_in_notes(lambda: decide(kind, decision))
                self.assertIn("Уже было", notes)
                self.assertIn("прислать главы на бумаге» (курсовая)", notes.split("Уже было")[1])

    async def test_news_and_memory_are_the_same_words(self):
        """#121: второго текста, который можно забыть, нет."""
        self.work()
        for kind, decision, answer in (("other", "answer", "можно"), ("other", "refuse", None), ("guarantee", "yes", None), ("money_back", "refunded", None)):
            db.add_question("irina", CHAT, "A", kind, "Суть.")
            db.decide_question(db.open_questions()[-1]["id"], decision, ADMIN, answer)
        db.add_payment("irina", CHAT, [{"order_id": "A", "due": 3500, "final": False}], "", [], "")
        db.decide_payment(db.open_payments()[-1]["id"], "part", ADMIN, 1000)
        orders, payments, questions = [db.get_order("A")], db.chat_payments("irina", CHAT), db.chat_questions("irina", CHAT)
        told = outcomes.news(payments, questions, orders, payments)
        kept = "\n".join(outcomes.history(payments, questions, orders))
        self.assertEqual(len(told), 5)
        for outcome in [outcomes.of_payment(p, orders, payments) for p in payments] + [outcomes.of_question(q, orders) for q in questions]:
            self.assertIn(outcome.fact, "\n".join(told))
            self.assertIn(outcome.fact, kept)
        self.assertNotIn("Узнай", kept)
        with self.assertRaises(ValueError):
            outcomes.Outcome("")

    async def test_money_that_nobody_waited_for_is_not_asked_twice(self):
        def came(decision):
            def go():
                db.add_question("irina", CHAT, "A", "payment", "Пришли ли деньги?")
                db.decide_question(db.open_questions()[-1]["id"], decision, ADMIN)
            return go
        self.assertIn("второй раз платить не проси", await self.left_in_notes(came("yes"), status="quoted", claimed_by=None))
        self.assertIn("проверили и не нашли", await self.left_in_notes(came("no"), status="quoted", claimed_by=None))

    async def test_refund_and_guarantee_stay_with_the_order(self):
        def back():
            db.add_question("irina", CHAT, "A", "money_back", "Возврат")
            db.decide_question(db.open_questions()[-1]["id"], "refunded", ADMIN)
        self.assertIn("Деньги клиенту вернули переводом, заказ закрыт", await self.left_in_notes(back))
        self.assertIn("Гарантия вышла", await self.left_in_notes(status="completed", delivered_at="2026-01-01 00:00:00"))
        self.assertIn("Гарантия до ", await self.left_in_notes(status="completed", delivered_at=agent._now()))
        self.assertIn("Переданные правки: исправить введение.", await self.left_in_notes(status="revision_in_progress", correction_text="исправить введение"))
        self.assertIn("её нет; ждём решения", await self.left_in_notes(status="discount_offered", correction_text=None, delivered_at=None))

    async def test_two_orders_are_not_mixed_up(self):
        self.order("B", {**COURSE, "topic": "Вторая"}, "awaiting_prepayment", price=2000, prepaid_amount=1000, created_at="2099-01-01 00:00:00")

        def happened():
            for order, due in (("A", 3500), ("B", 1000)):
                db.add_payment("irina", CHAT, [{"order_id": order, "due": due, "final": False}], "заплатила", [], "")
            for payment in db.open_payments():
                db.decide_payment(payment["id"], "no", ADMIN)
        notes = await self.left_in_notes(happened, status="awaiting_prepayment", claimed_by=None)
        self.assertIn("Перевод 3500 ₽ (курсовая: Маркетинг в соцсетях, заказ 1) проверили и не нашли", notes)
        self.assertIn("Перевод 1000 ₽ (курсовая: Вторая, заказ 2) проверили и не нашли", notes)
        db.save_order_state("B", status="in_progress")
        db.add_question("irina", CHAT, "B", "deadline", "срок", payload={"fields": {"deadline": SOON}, "extra": 0}, audience="writer")
        db.add_question("irina", CHAT, "A", "money_back", "Просит возврат.")
        notes = await self.left_in_notes()
        self.assertIn(f"к новому сроку {agent._human_date(SOON)} (заказ 2)", notes)
        self.assertIn("Команда уже решает (заказ 1): Просит возврат.", notes)

    async def test_old_cancelled_order_does_not_excuse_a_claim_about_another(self):
        self.order("B", {**COURSE, "topic": "Вторая"}, "cancelled", price=2000, created_at="2099-01-01 00:00:00")
        self.course("quoted")
        await self.client_writes("передумала", text_resp("Отменила курсовую"), says(cancelled=True, about_orders=[1]), text_resp("Точно отменяем?"), says())
        self.assertEqual(self.sent, ["Точно отменяем?"])
        await self.client_writes("а вторая?", text_resp("Она отменена"), says(cancelled=True, about_orders=[2]))
        self.assertEqual(self.sent, ["Она отменена"])

    async def test_sums_of_a_regular_client(self):
        """#119: заказов больше восьми — верное «оплачено 3500» принимали за ошибку, а общий долг не давали назвать."""
        for n in range(10):
            self.order(f"old{n}", {**COURSE, "topic": f"тема {n}"}, "completed", price=1000 + n, prepaid_amount=500, created_at=f"2026-01-{n + 1:02d} 00:00:00")
        self.order("C", {**COURSE, "topic": "Вторая"}, "in_progress", price=1600, prepaid_amount=800, claimed_by=WRITER)
        self.work()
        await self.client_writes("сколько я оплатила и сколько должна за всё?", text_resp("Оплачено 3500 ₽, всего осталось 4300 ₽"), says(paid_sum=3500, left_sum=4300))
        self.assertEqual(self.sent, ["Оплачено 3500 ₽, всего осталось 4300 ₽"])
        self.assertEqual(one_loop.sums_of([]), set())

    async def test_writer_who_is_an_admin_too(self):
        """Карточку уже обновил _ask_decide: повторная правка тем же текстом — не ошибка."""
        await self.sooner()
        builder, handler = self.bot.handler("_cb_ask")
        event = FakeCallbackEvent(builder, f"ask:no:{db.open_questions()[-1]['id']}", WRITER)
        event.edit = mock.AsyncMock(side_effect=MessageNotModifiedError(None))
        await handler(event)
        event.edit.assert_awaited_once()

    async def test_earlier_deadline_when_the_writer_can(self):
        await self.sooner()
        await self.tap("yes", WRITER)
        await self.news(text_resp("Успеваем, доплата 2100 ₽ в конце"), says())
        order = db.get_order("A")
        self.assertEqual((order["collected"]["deadline"], order["price"], len(self.sent)), (SOON, 9100, 1))

    async def test_earlier_deadline_when_the_writer_cannot(self):
        await self.sooner()
        await self.tap("no", WRITER)
        await self.news(text_resp("К этому сроку не успеем, остаётся прежний"), says())
        order = db.get_order("A")
        self.assertEqual((order["collected"]["deadline"], order["price"], len(self.sent)), (FAR, 7000, 1))
        self.assertIn("не успеет", self.state_text(-2))

    async def test_price_does_not_grow_because_time_has_passed(self):
        """Срочность считается со дня заказа: иначе лишние страницы за неделю до срока стоили бы ещё и 30%."""
        self.work(order_started_at=(date.today() - timedelta(days=20)).isoformat() + " 10:00:00")
        db.save_order_state("A", collected={**COURSE, "deadline": SOON})
        await self.client_writes("50 страниц", act("save_details", "50 страниц", page_count=50), text_resp("Плюс 1000 ₽"), says())
        self.assertEqual(self.result()["extra"], 1000)

    async def test_written_work_does_not_change(self):
        for status, extra in (("in_progress", {"delivered_at": "2026-12-20 10:00:00"}), ("awaiting_final_payment", {}), ("completed", {})):
            with self.subTest(status):
                self.work(status, **extra)
                await self.client_writes("50 страниц", act("save_details", "50 страниц", page_count=50), text_resp("Это отдельный заказ"), says())
                self.assertIn("open_order", self.result()["error"])


    async def test_wishes_for_work_nobody_has_taken_yet(self):
        self.work(claimed_by=None)
        await self.client_writes("исправьте введение", act("request_correction", "исправьте введение", text="введение"), text_resp("Записала"), says())
        self.assertIn("wishes", self.result()["error"])
        self.assertIn("вместе с заказом", one_loop.Turn._writer_note({"status": "in_progress", "collected": COURSE}, {}))

    async def test_same_work_is_not_opened_twice(self):
        self.course()
        again = tool_resp("open_order", {"client_words": "ту же курсовую", "work_type": "курсовая", "topic": COURSE["topic"]})
        await self.client_writes("давайте ту же курсовую", again, text_resp("Она уже оформлена"), says())
        self.assertIn("уже оформляется", self.result()["error"])
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)


class FilesFirst(Team):
    """Готовая работа — сразу, вторая половина — после (решение владельца 2026-12-26, issues.md #115)."""
    async def deliver(self, **extra):
        self.work(delivered_at=agent._now(), deliverable_approved=True, deliverable_paths=["/x/work.docx"], **extra)
        files = []

        async def send_file(chat_id, paths, caption=None):
            files.append((list(paths), caption))
            return SimpleNamespace(id=1)
        self.client.send_file = send_file
        with mock.patch.object(agent, "_payment_requisites", return_value={"phone": "+79990000000", "recipient": "Тест Т.", "bank": "Тестбанк"}):
            await scheduler.check_deliveries(self.client, "irina", "Ирина")
            await scheduler.check_deliveries(self.client, "irina", "Ирина")
        return files

    async def pays(self):
        await self.client_writes("перевела остаток", act("payment_sent", "перевела остаток"), text_resp("Проверяем поступление"), says())
        return self.claims()[-1]

    async def test_work_goes_out_with_the_payment_details(self):
        (paths, text), = await self.deliver()
        self.assertEqual(paths, ["/x/work.docx"])
        for part in ("Работа готова, отправляю!", "3500 ₽", "+79990000000", "чек"):
            self.assertIn(part, text)
        order = db.get_order("A")
        self.assertEqual((order["status"], order["owes_balance"], control_bot._paid_amount(order), control_bot._client_due(order)),
                         ("awaiting_final_payment", True, 3500, 3500))
        await self.client_writes("а можно позже?", text_resp("Переведите, пожалуйста, остаток 3500 ₽"), says())
        self.assertIn("готовая работа уже у клиента, ждём вторую половину", self.state_text(-2))

    async def test_money_closes_the_order_and_files_do_not_go_twice(self):
        files = await self.deliver()
        payment = await self.pays()
        self.assertIn("файлы уже у клиента", control_bot._money_card(payment)[0])
        await control_bot._money_decide(self.bot, payment["id"], "yes", ADMIN)
        await self.news(text_resp("Деньги пришли, спасибо!"), says(payment_noted=True))
        await scheduler.check_final_release(self.client, "irina", "Ирина")
        order = db.get_order("A")
        self.assertEqual((order["status"], order["owes_balance"], len(files), self.sent), ("completed", False, 1, ["Деньги пришли, спасибо!"]))
        self.assertIn("работа уже у клиента", self.state_text(-2))
        self.assertEqual(control_bot._paid_amount(order), 7000)

    async def test_money_not_found_leaves_the_debt(self):
        await self.deliver()
        payment = await self.pays()
        await control_bot._money_decide(self.bot, payment["id"], "no", ADMIN)
        await self.news(text_resp("Перевод не нашли, пришлите, пожалуйста, чек"), says())
        self.assertEqual((db.get_order("A")["status"], agent._amount_due(db.get_order("A"))), ("awaiting_final_payment", 3500))

    async def fixes(self):
        await self.deliver()
        await self.client_writes("перепишите выводы", act("request_correction", "перепишите выводы", text="переписать выводы"),
                                 text_resp("Передала"), says(passed_to_writer=True))

    async def reply(self):
        db.save_order_state("A", worker_reply_text="Готово", worker_replied_at="2099-01-01 10:00:00", worker_reply_approved=True)
        await scheduler.check_correction_replies(self.client, "irina", "Ирина")

    async def test_corrections_before_the_money_do_not_forgive_the_debt(self):
        await self.fixes()
        order = db.get_order("A")
        self.assertEqual((order["status"], agent._amount_due(order), control_bot._paid_amount(order), control_bot._client_due(order)),
                         ("revision_requested", 3500, 3500, 3500))
        await self.reply()
        self.assertEqual((db.get_order("A")["status"], agent._amount_due(db.get_order("A"))), ("awaiting_final_payment", 3500))

    async def test_money_during_corrections_does_not_stop_them(self):
        await self.fixes()
        payment = await self.pays()
        await control_bot._money_decide(self.bot, payment["id"], "yes", ADMIN)
        await self.news(text_resp("Деньги пришли, правки делаем"), says(payment_noted=True, passed_to_writer=True))
        order = db.get_order("A")
        self.assertEqual((order["status"], agent._amount_due(order), len(self.sent)), ("revision_requested", None, 1))
        await self.reply()
        self.assertEqual(db.get_order("A")["status"], "completed")

    async def test_guarantee_ends_for_unpaid_work_too(self):
        self.work("awaiting_final_payment", owes_balance=True, delivered_at="2020-01-01 10:00:00")
        self.assertEqual(agent._guarantee_expired([db.get_order("A")]), {"A"})

    async def test_returned_money_leaves_no_debt(self):
        self.work("awaiting_final_payment", owes_balance=True)
        db.save_order_state("A", status="cancelled")
        self.assertIsNone(agent._amount_due(db.get_order("A")))

    async def test_failed_sending_is_tried_again(self):
        self.work(delivered_at=agent._now(), deliverable_approved=True, deliverable_paths=["/x/work.docx"])
        self.client.send_file = mock.AsyncMock(side_effect=OSError)
        with self.assertLogs("bot.scheduler", "ERROR"), mock.patch.object(
                agent, "_payment_requisites", return_value={"phone": "+7", "recipient": "Т", "bank": "Б"}):
            await scheduler.check_deliveries(self.client, "irina", "Ирина")
        self.assertEqual((db.get_order("A")["status"], db.get_order("A")["owes_balance"]), ("in_progress", False))

    async def test_old_chats_and_old_orders_still_pay_first(self):
        with mock.patch.object(agent, "_one_loop_enabled", return_value=False):
            self.assertEqual(await self.deliver(), [])
        self.assertEqual((db.get_order("A")["status"], db.get_order("A")["owes_balance"]), ("awaiting_final_payment", False))
        payment = await self.pays()
        self.assertIn("клиент получит файлы", control_bot._money_card(payment)[0])
        await control_bot._money_decide(self.bot, payment["id"], "yes", ADMIN)
        await self.tick()
        self.assertEqual(db.get_order("A")["status"], "awaiting_final_release")

    async def test_admin_sees_that_the_work_goes_before_the_money(self):
        self.work(delivered_at=agent._now(), deliverable_paths=["/x/work.docx"])
        card = control_bot._deliverable_review_card(db.get_order("A"))[0]
        self.assertIn("реквизиты второй части, 3500 ₽", card)


class OnlyTheNewLoop(Team):
    """При ONE_LOOP=on прежние пути не отвечают ни на что (#118)."""
    async def test_no_stage_reaches_the_old_code(self):
        old = [mock.patch.object(agent, name, side_effect=AssertionError(name)) for name in (
            "_debounced_process", "_collect_turn", "_collect_loop_turn", "_loop_turn", "_state_block", "_static_system_prompt", "_payment_after_resume")]
        for patcher in old:
            patcher.start()
            self.addCleanup(patcher.stop)
        for status in ("collecting", "quoted", "discount_offered", "awaiting_prepayment", "in_progress", "awaiting_final_payment",
                       "awaiting_final_release", "revision_requested", "revision_in_progress", "completed", "cancelled", "declined"):
            with self.subTest(status):
                self.work(status)
                await self.client_writes("ну что там?", text_resp("Всё идёт по плану"), says())
                self.assertEqual(self.sent, ["Всё идёт по плану"])
        for source in (None, "manual"):
            with self.subTest(pause=source):
                self.work()
                control_bot._apply_pause_chat("irina", CHAT)
                await self.client_writes("ау")
                self.assertEqual(self.sent, [])
                await control_bot._apply_resume_generic(self.client, "irina", CHAT)
                await self.news(text_resp("Я здесь"), says())
                await scheduler.check_resumed_chats(self.client, "irina", "Ирина")
                self.assertEqual(self.sent, ["Я здесь"])


class Rules(Team):
    async def test_answer_becomes_a_rule_for_everybody(self):
        self.work()
        await self.client_writes("а чай дарите?", ask("other"), ask("other"), text_resp("Узнаю"), says(comes_back=True))
        question = db.open_questions()[0]["id"]
        await self.tap("text")
        said = await self.type("чай не дарим")
        self.assertIn(f"ask:rule:{question}".encode(), _button_data(said[0][1]))
        await self.tap("rule", question=question)
        await self.type("Подарков к заказам нет")
        self.assertEqual([text for _, text in db.rules()], ["Подарков к заказам нет"])
        self.course()
        await self.client_writes("а подарок?", text_resp("Подарков нет"), says())
        self.assertIn("1) Подарков к заказам нет", self.state_text(-2))
        self.assertNotIn("Подарков к заказам нет", self.seen_messages[-2][0]["content"], "системный промпт не меняется: он в кэше")
        db.remove_rule(db.rules()[0][0])
        self.assertEqual(db.rules(), [])


class OldDatabase(unittest.TestCase):
    def test_new_tables_and_columns_appear_by_themselves(self):
        import sqlite3
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, mock.patch.object(db, "DB_PATH", Path(tmp) / "bot.db"):
            db.save_session("irina", 5, messages=[], collected=COURSE, greeted=True, done=False, order_id="X", status="in_progress", saved=True, price=7000)
            conn = sqlite3.connect(db.DB_PATH)
            for sql in ("DROP TABLE questions", "DROP TABLE rules", "ALTER TABLE active_orders DROP COLUMN admin_price", "ALTER TABLE active_orders DROP COLUMN owes_balance"):
                conn.execute(sql)
            conn.commit()
            conn.close()
            order = db.get_order("X")
            self.assertEqual((order["price"], order["admin_price"], order["owes_balance"]), (7000, None, False))
            self.assertEqual((db.open_questions(), db.rules()), ([], []))


if __name__ == "__main__":
    unittest.main()
