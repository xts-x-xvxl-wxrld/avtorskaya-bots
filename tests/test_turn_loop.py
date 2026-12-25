"""Общий цикл хода (issues.md #87): что решает код, что бы ни написала модель. «Модель» — скрипт ответов.

Запуск:  python -m unittest discover -s tests -v
"""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, db, phrases, reader, turn_loop  # noqa: E402
from test_collect_turn import CollectHarness  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, ESSAY, REQUISITES  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

REAL_CHAT = ai_client.chat
CLEAN = {"discount": "no", "follow_up": False, "order_changed": False, "money_received": False, "new_condition": "",
         "refund": False, "other_work": False}


def claims(**said):
    return tool_resp("read_reply", {**CLEAN, **said})


def act(name, words, **args):
    return tool_resp(name, {"client_words": words, **args})


def person(reason="нужен человек"):
    return tool_resp(turn_loop.CALL_PERSON, {"reason": reason})


class LoopHarness(CollectHarness):
    def setUp(self):
        super().setUp()
        self._loop = agent.AGENT_LOOP
        agent.AGENT_LOOP = "on"

    def tearDown(self):
        agent.AGENT_LOOP = self._loop
        super().tearDown()

    def quoted(self, status="quoted", history=None, **extra):
        self.price = agent.calculate_price(**agent._price_kwargs(COURSE))["price"]
        self.order("A", COURSE, status, focus="A", price=self.price, history=history, **extra)

    def loop_event(self):
        return next(e for e in self.events() if e["event"] == "agent_loop")

    def last_input(self, call):
        return self.seen_messages[call][-1]["content"]

    def assertPerson(self, event, session):
        self.assertIn(event.sent[0].split("\n")[0], agent._ESCALATION_REPLY_VARIANTS)
        self.assertTrue(session["paused"])


class Switch(LoopHarness):
    async def test_off_by_default(self):
        self.assertEqual(self._loop, "off", "по умолчанию выключено")

    async def test_off_means_the_old_way(self):
        agent.AGENT_LOOP = "off"
        self.quoted()
        event, _ = await self.run_turn("подумаю", tool_resp(reader.TOOL_NAME, {
            "kind": reader.OTHER, "order_id": "A", "fields": {}, "question": ""}), text_resp("Хорошо"))
        self.assertEqual(self.kinds(), ["read", "chat"])

    def test_values(self):
        for value, mode in ((None, "off"), ("", "off"), ("off", "off"), ("tset", "off"), ("TEST", "test"), ("on", "on")):
            self.assertEqual(agent._loop_mode(value), mode, value)
        self.assertEqual(agent._loop_chats(" 12, 34;56 "), {12, 34, 56})
        self.assertEqual(agent._loop_chats("@name,12x"), frozenset())
        self.assertEqual(agent._loop_chats(None), frozenset())

    def test_test_mode_is_only_for_listed_chats(self):
        with mock.patch.object(agent, "AGENT_LOOP", "test"):
            for chats, allowed in ((frozenset({CHAT}), True), (frozenset({CHAT + 1}), False), (frozenset(), False)):
                with self.subTest(chats=chats), mock.patch.object(agent, "AGENT_LOOP_CHATS", chats):
                    self.assertEqual(agent._loop_enabled(CHAT), allowed)

    async def test_unlisted_chat_goes_the_old_way(self):
        self.quoted()
        with mock.patch.object(agent, "AGENT_LOOP", "test"), mock.patch.object(agent, "AGENT_LOOP_CHATS", frozenset({1})):
            await self.run_turn("подумаю", tool_resp(reader.TOOL_NAME, {
                "kind": reader.OTHER, "order_id": "A", "fields": {}, "question": ""}), text_resp("Хорошо"))
        self.assertEqual(self.kinds(), ["read", "chat"])
        self.assertFalse([e for e in self.events() if e["event"] == "agent_loop"])

    def test_only_takes_a_clean_turn_of_its_stage(self):
        base = {"status": "quoted", "price": 7000, "saved": True, "greeted": True, "paused": False,
                "messages": [{"role": "user", "content": "x"}]}
        self.assertTrue(agent._loop_takes(base, "привет", None))
        for change in ({"status": "collecting"}, {"status": "awaiting_prepayment"}, {"price": None}, {"saved": False},
                       {"paused": True}, {"messages": [{"role": "assistant", "content": "?", "cancel_confirm": ["A"]},
                                                       {"role": "user", "content": "да"}]}):
            with self.subTest(change=change):
                self.assertFalse(agent._loop_takes({**base, **change}, "привет", None))
        self.assertFalse(agent._loop_takes(base, "вот", ["a.jpg"]))
        self.assertFalse(agent._loop_takes(base, "  ", None))


class OwnModel(LoopHarness):
    async def test_only_the_loop_uses_it(self):
        self.quoted()
        used, inner = [], ai_client.chat

        def chat(messages, tools, model=None, reasoning=None, **kw):
            used.append((model, reasoning))
            return inner(messages, tools, **kw)

        with mock.patch.object(ai_client, "chat", chat), mock.patch.object(agent, "AGENT_LOOP_MODEL", "vendor/luna"), \
                mock.patch.object(agent, "AGENT_LOOP_REASONING", "low"):
            await self.run_turn("и эссе ещё нужно", tool_resp(turn_loop.OTHER_MATTER, {}), tool_resp(reader.TOOL_NAME, {
                "kind": reader.NEW_WORK, "order_id": "", "fields": {"work_type": "Эссе"}, "question": ""}))
        self.assertEqual(used, [("vendor/luna", "low"), (None, None)], "дальше — основная модель")

    def test_request_to_the_provider(self):
        sent = []
        create = lambda **kw: sent.append(kw) or text_resp("ок")   # noqa: E731
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        env = {"LLM_BASE_URL": "https://openrouter.ai/api/v1", "LLM_MODEL": "main", "LLM_REASONING": "off",
               "LLM_PROVIDER_ORDER": "main-provider"}
        with mock.patch.dict("os.environ", env), mock.patch.object(ai_client, "get_client", lambda: client), \
                mock.patch.object(ai_client.usage, "record"):
            REAL_CHAT([], [])
            REAL_CHAT([], [], model="vendor/luna", reasoning="low")
        self.assertEqual([s["model"] for s in sent], ["main", "vendor/luna"])
        self.assertEqual([s["extra_body"]["reasoning"] for s in sent], [{"enabled": False}, {"effort": "low"}])
        self.assertEqual([s["extra_body"].get("provider") for s in sent], [{"order": ["main-provider"]}, None])


class Actions(LoopHarness):
    async def test_agreement_sends_requisites_written_by_code(self):
        self.quoted()
        event, session = await self.run_turn("Хорошо, согласна", act(turn_loop.REQUEST_PREPAYMENT, "согласна", also_asked=""))
        self.assertEqual(session["status"], "awaiting_prepayment")
        block = phrases.prepayment(None, session["prepaid_amount"], 50, REQUISITES)
        self.assertEqual(event.sent, [f"Отлично\n\n{block}"])
        self.assertEqual(self.kinds(), ["chat"], "отвечать больше не на что — второго вызова нет")

    async def test_question_next_to_the_agreement_is_answered(self):
        self.quoted()
        event, _ = await self.run_turn(
            "Беру! А если антиплагиат не пройдёт?", act(turn_loop.REQUEST_PREPAYMENT, "беру", also_asked=""),
            text_resp("Поднимем оригинальность бесплатно"), claims())
        self.assertTrue(event.sent[0].startswith("Поднимем оригинальность бесплатно\n\nПредоплата 50%"))

    async def test_action_needs_words_the_client_really_wrote(self):
        """Живая модель выслала реквизиты на вопрос о скидке за подругу."""
        self.quoted()
        event, session = await self.run_turn(
            "а если подруга закажет, мне что-нибудь будет?",
            act(turn_loop.REQUEST_PREPAYMENT, "да, давайте оплачу", also_asked=""),
            text_resp("Да, скидка 1000 ₽ на следующий заказ"), claims())
        self.assertEqual(session["status"], "quoted")
        self.assertEqual(event.sent, ["Да, скидка 1000 ₽ на следующий заказ"])

    async def test_another_amount_is_not_an_agreement(self):
        """Репетиция 2026-12-25: «Давайте за 500 и по рукам» при цене 1000 ₽ — клиент получил реквизиты."""
        self.quoted("discount_offered")
        words = "Давайте за 500 и по рукам"
        event, session = await self.run_turn(words, act(turn_loop.REQUEST_PREPAYMENT, words, also_asked=""),
                                             text_resp(f"Стоимость — {self.price} ₽"), claims())
        self.assertEqual((session["status"], session.get("prepaid_amount")), ("discount_offered", None))
        self.assertEqual(event.sent, [f"Стоимость — {self.price} ₽"])
        self.assertEqual(self.loop_event()["actions"], [])
        self.assertIn("500", self.loop_event()["problems"][0])

    async def test_agreement_may_name_the_price_or_the_prepayment(self):
        for share, words in ((1, "Хорошо, {} ₽ подходит"), (2, "Ок, перевожу {}"), (1, "Беру за {}, это 30 страниц к 20.01.2027")):
            with self.subTest(words=words):
                self.quoted()
                said = words.format(self.price // share)
                _, session = await self.run_turn(said, act(turn_loop.REQUEST_PREPAYMENT, said, also_asked=""))
                self.assertEqual(session["status"], "awaiting_prepayment")

    async def test_half_the_price_is_an_offer_when_it_is_for_the_work(self):
        """Цена 1000 ₽, «давайте за 500»: предоплата тоже 500 ₽, но это торг — так и было на репетиции."""
        self.order("OLD", ESSAY, "completed", price=1000)     # заказ не первый — скидки не будет
        for status, words, before in (("discount_offered", "Давайте за {} и по рукам", ()),
                                      ("quoted", "дорого, {} и по рукам", (act(turn_loop.OFFER_DISCOUNT, "дорого"),))):
            with self.subTest(words=words):
                self.quoted(status)
                said = words.format(self.price // 2)
                _, session = await self.run_turn(said, *before, act(turn_loop.REQUEST_PREPAYMENT, said, also_asked=""),
                                                 text_resp("Цена прежняя"), claims())
                self.assertEqual((session["status"], session["price"]), ("discount_offered", self.price))

    def test_other_amounts(self):
        for text, haggled, other in (
                ("давайте за 500", False, [500]), ("за 1000 беру, 500 перевожу", False, []), ("перевожу 500", False, []),
                ("500 и по рукам", True, [500]), ("дорого, но ладно, 1000", True, []), ("за 0,5 тыс", False, [500]),
                ("согласна", True, [])):
            with self.subTest(text=text, haggled=haggled):
                self.assertEqual(turn_loop.other_amounts(text, 1000, {500}, haggled), other)

    async def test_referral_amount_is_not_the_price(self):
        """1000 ₽ за друга называть можно, но «давайте за 1000» — не согласие."""
        self.quoted()
        _, session = await self.run_turn("давайте за 1000", act(turn_loop.REQUEST_PREPAYMENT, "давайте за 1000", also_asked=""),
                                         text_resp("Цена прежняя"), claims())
        self.assertEqual(session["status"], "quoted")

    async def test_discount_then_agreement_to_the_new_price(self):
        self.quoted()
        reduced = agent.calculate_price(discount_type="decline_offer", **agent._price_kwargs(COURSE))["price"]
        words = f"дорого, за {reduced} беру"
        _, session = await self.run_turn(words, act(turn_loop.OFFER_DISCOUNT, "дорого"),
                                         act(turn_loop.REQUEST_PREPAYMENT, f"за {reduced} беру", also_asked=""),
                                         text_resp(f"Сделаем за {reduced} ₽"), claims(discount="applied"))
        self.assertEqual((session["status"], session["price"]), ("awaiting_prepayment", reduced))

    def test_client_amounts(self):
        for text, amounts in (
                ("Давайте за 500 и по рукам", {500}), ("за 4 500р", {4500}), ("4500 дорого, а за 4к?", {4500, 4000}),
                ("1,5 тыс и договорились", {1500}), ("давайте за 2000", {2000}), ("2025 ₽ перевела", {2025}),
                ("да,500.", {500}), ("500-600 максимум", {500, 600}), ("согласна, куда переводить?", set()),
                ("эссе 5 к 28 января", set()), ("к 30.01.2027, 120 страниц, 70%, 300 слов", set()),
                ("защита в 2027 году", set()), ("группа 305, ГОСТ 7.32, №412, @anna500", set()),
                ("мой номер 89990000000", set())):
            with self.subTest(text=text):
                self.assertEqual(set(turn_loop.client_amounts(text)), amounts)

    async def test_discount_comes_from_the_same_tool(self):
        self.quoted()
        reduced = agent.calculate_price(discount_type="decline_offer", **agent._price_kwargs(COURSE))["price"]
        event, session = await self.run_turn("дорого", act(turn_loop.OFFER_DISCOUNT, "дорого"),
                                             text_resp(f"Могу сделать за {reduced} ₽"), claims(discount="applied"))
        self.assertEqual((session["status"], session["price"], session["discount_type"]),
                         ("discount_offered", reduced, "decline_offer"))
        self.assertEqual(event.sent, [f"Могу сделать за {reduced} ₽"])

    async def test_no_second_discount(self):
        self.quoted("discount_offered")
        _, session = await self.run_turn("всё равно дорого", act(turn_loop.OFFER_DISCOUNT, "дорого"), person())
        self.assertEqual(session["price"], self.price)
        self.assertIn("недоступно", str(self.seen_messages[1]))

    async def test_change_is_saved_and_priced(self):
        self.quoted()
        event, session = await self.run_turn(
            "оригинальность 85 сделайте", act(turn_loop.CHANGE_DETAILS, "оригинальность 85", originality="85%"),
            text_resp("Записала оригинальность 85%"), claims(order_changed=True))
        self.assertEqual(session["collected"]["originality"], "85%")
        self.assertEqual(session["price"], agent.calculate_price(**agent._price_kwargs(session["collected"]))["price"])
        self.assertEqual((session["status"], event.sent), ("quoted", ["Записала оригинальность 85%"]))

    async def test_change_keeps_the_discount_until_the_prepayment(self):
        """save_order возвращает «цена названа», и предоплата считалась бы от полной цены."""
        self.quoted()
        session = db.get_session("irina", CHAT)
        agent._tool_offer_decline_discount("Ирина", CHAT, None, session)
        agent._persist("irina", CHAT, session)
        reduced = session["price"]
        self.assertLess(reduced, self.price)
        _, session = await self.run_turn(
            "добавьте в пожелания таблицы и давайте реквизиты",
            act(turn_loop.CHANGE_DETAILS, "добавьте в пожелания таблицы", wishes="таблицы"),
            act(turn_loop.REQUEST_PREPAYMENT, "давайте реквизиты", also_asked=""), text_resp("Пожелания учли"),
            claims(order_changed=True))
        self.assertEqual((session["price"], session["prepaid_amount"]), (reduced, round(reduced / 2)))

    async def test_bad_change_leaves_the_order_as_it_was(self):
        self.quoted()
        for fields in ({"deadline": "2020-01-01"}, {"topic": "Разработка веб-приложения на Django"}, {}):
            with self.subTest(fields=fields):
                session = db.get_session("irina", CHAT)
                result = agent._loop_change_details("Ирина", "irina", CHAT, None, session, fields)
                self.assertTrue(result.get("error"))
                self.assertEqual((session["collected"], session["price"], session["status"]), (COURSE, self.price, "quoted"))

    async def test_person(self):
        self.quoted()
        event, session = await self.run_turn("верните деньги", person("требует возврат"))
        self.assertPerson(event, session)
        self.assertIn("требует возврат", session["escalation_reason"])
        self.assertIn("верните деньги", session["escalation_reason"])

    async def test_other_matter_goes_the_old_way(self):
        self.quoted()
        event, _ = await self.run_turn(
            "и эссе ещё нужно", tool_resp(turn_loop.OTHER_MATTER, {}),
            tool_resp(reader.TOOL_NAME, {"kind": reader.NEW_WORK, "order_id": "", "fields": {"work_type": "Эссе"}, "question": ""}))
        self.assertEqual(self.kinds(), ["chat", "read"])
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2)
        self.assertEqual(len(event.sent), 1)


class LastCheck(LoopHarness):
    async def retry(self, bad, said=None, good="Стоимость прежняя", client="а подешевле?"):
        """Плохой ответ → подсказка → хороший. Возвращает подсказку."""
        self.quoted()
        script = [text_resp(bad)] + ([claims(**said)] if said else []) + [text_resp(good), claims()]
        event, session = await self.run_turn(client, *script)
        self.assertEqual(event.sent, [good])
        self.assertFalse(session["paused"])
        return self.last_input(2 if said else 1)

    async def test_unknown_amount(self):
        for bad in ("Хорошо, сделаем за 5000", "Цена 5 000 ₽", "Договорились на 5 тыс"):
            with self.subTest(bad=bad):
                self.assertIn("5000", turn_loop.facts_problem(bad, {7000}, lambda t: False))
        self.assertIn("5000", await self.retry("Хорошо, сделаем за 5000", client="давайте за 5000"))

    async def test_dates_and_pages_are_not_amounts(self):
        for fine in ("Срок — 14 января 2027 года", "Это 45 страниц", "Стоимость 7 000 ₽", "Скидка 700 ₽"):
            with self.subTest(fine=fine):
                self.assertEqual(turn_loop.facts_problem(fine, {7000, 700}, lambda t: False), "")

    async def test_requisites_written_by_the_model(self):
        self.assertIn("реквизиты", await self.retry(f"Переводите, получатель {REQUISITES['recipient']}"))

    async def test_stray_english(self):
        """Репетиция на живой модели: служебная фраза в конце верного ответа."""
        stray = "Стоимость прежняя. The file is too long and its contents have been truncated."
        self.assertIn("на английском", await self.retry(stray))

    def test_english_that_belongs_there(self):
        topic = "The Great Gatsby and the American Dream"
        ok = lambda text, source="": turn_loop.facts_problem(text, set(), lambda t: False, source)   # noqa: E731
        self.assertEqual(ok(f"Тема — «{topic}»", f"тема: {topic}"), "")
        self.assertEqual(ok("Можно в Word, PDF или Google Docs"), "")
        self.assertTrue(ok(f"Тема — «{topic}»", "тема: Реформы Петра I"))

    async def test_invisible_characters_are_removed(self):
        self.quoted()
        event, _ = await self.run_turn("вы тут?", text_resp("Да,\u00a0я здесь\u200c"), claims())
        self.assertEqual(event.sent, ["Да, я здесь"])

    async def test_admin_word(self):
        self.assertIn("администраторе", await self.retry("Спрошу у администратора"))

    async def test_claims_are_compared_with_what_happened(self):
        for said, hint in (({"discount": "applied"}, "скидк"), ({"discount": "offered"}, "offer_discount"),
                           ({"follow_up": True}, "call_person"), ({"order_changed": True}, "change_details"),
                           ({"money_received": True}, "предоплаты ещё не было"), ({"refund": True}, "call_person"),
                           ({"other_work": True}, "other_matter"), ({"new_condition": "три платежа"}, "три платежа")):
            with self.subTest(said=said):
                self.assertIn(hint, turn_loop.claims_problem({**CLEAN, **said}, [], False))
        self.assertEqual(turn_loop.claims_problem(CLEAN, [], False), "")
        self.assertEqual(turn_loop.claims_problem({**CLEAN, "discount": "applied"}, [], True), "")
        self.assertEqual(turn_loop.claims_problem({**CLEAN, "order_changed": True}, [turn_loop.CHANGE_DETAILS], False), "")

    async def test_false_promise_gets_one_more_try(self):
        self.assertIn("call_person", await self.retry("Уточню и вернусь к Вам", {"follow_up": True}))

    async def test_wrong_twice_goes_to_a_person(self):
        self.quoted()
        event, session = await self.run_turn("а вернёте?", text_resp("Вернём всё"), claims(refund=True),
                                             text_resp("Вернём половину"), claims(refund=True))
        self.assertPerson(event, session)
        self.assertIn("Вернём половину", session["escalation_reason"])

    async def test_check_failure_does_not_silence_the_bot(self):
        self.quoted()
        event, _ = await self.run_turn("вы тут?", text_resp("Да, я здесь"), text_resp("не то"))
        self.assertEqual(event.sent, ["Да, я здесь"])


class Failures(LoopHarness):
    async def test_model_down_before_any_action_falls_back(self):
        """Скрипт пуст — вызов падает; ход подхватывает прежний путь (его заглушка)."""
        self.quoted()
        event, session = await self.run_turn("вы тут?")
        self.assertEqual(len(event.sent), 1)
        self.assertFalse(session["paused"])
        self.assertTrue(self.loop_event()["handed_over"])

    async def test_model_down_after_prepayment_still_sends_requisites(self):
        self.quoted()
        event, session = await self.run_turn("беру, а план будет?", act(turn_loop.REQUEST_PREPAYMENT, "беру", also_asked="план"))
        self.assertPerson(event, session)
        self.assertIn(REQUISITES["phone"], event.sent[0])

    async def test_endless_actions_end_with_a_person(self):
        self.quoted()
        wrong = [act(turn_loop.REQUEST_PREPAYMENT, "этого клиент не писал", also_asked="") for _ in range(turn_loop.MAX_CALLS)]
        event, session = await self.run_turn("хм", *wrong)
        self.assertPerson(event, session)
        self.assertEqual(session["status"], "quoted")


class WhatTheModelSees(LoopHarness):
    async def test_facts_and_only_allowed_actions(self):
        self.order("B", ESSAY, "in_progress", price=2000, prepaid_amount=1000)
        self.quoted("discount_offered")
        await self.run_turn("подумаю", text_resp("Хорошо"), claims())
        text = self.last_input(0)
        for part in (f"{self.price} ₽", "отказали в скидке", "Другие заказы клиента", "[Сообщение клиента]\nподумаю"):
            self.assertIn(part, text)
        self.assertNotIn(turn_loop.OFFER_DISCOUNT, text)
        self.assertNotIn(turn_loop.OFFER_DISCOUNT, json.dumps(turn_loop.tools("discount_offered", {})))

    def test_quote_matching(self):
        said = turn_loop.said_by_client
        self.assertTrue(said("Ну ОК, годится!", "ну ок годится, че дальше"))
        for quote in ("", None, "...", "согласна", "год"):
            self.assertFalse(said(quote, "ну ок годится, че дальше"), quote)


if __name__ == "__main__":
    unittest.main()
