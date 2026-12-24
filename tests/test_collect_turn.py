"""Офлайн-тесты сбора данных через код (issues.md #60, шаг 3): целые ходы через настоящий
_process_message с COLLECT_HANDLER=on. «Модель» — скрипт ответов: первым идёт разбор (read_message),
дальше, если нужно, короткий ответ модели (_write_reply) или прежний цикл (цена, оплата).

Запуск:  python -m unittest discover -s tests -v
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, collect, db, phrases, reader  # noqa: E402
from test_multi_order_agent import CHAT, MultiHarness  # noqa: E402
from test_tool_skip_guards import FakeEvent, text_resp, tool_resp  # noqa: E402

FAR = "2030-05-20"   # срок в будущем при любой дате прогона
COURSE_DRAFT = {"work_type": "Курсовая", "topic": "Маркетинг в соцсетях"}
SOCIOLOGY = {"work_type": "Эссе", "topic": "Социальные сети и одиночество", "deadline": "2030-01-12",
             "originality": "60%", "page_count": 4, "wishes": "нет"}
INTERNAL = ("завож", "заведу", "заведён", "открываю", "записал", "оформля", "переключ", "систем")


def read(kind, fields=None, order_id="", question="", cancel=None):
    return tool_resp(reader.TOOL_NAME, {"kind": kind, "order_id": order_id, "fields": fields or {},
                                        "question": question, "cancel_order_ids": cancel or []})


class CollectHarness(MultiHarness):
    def setUp(self):
        super().setUp()
        self._collect = agent.COLLECT_HANDLER
        agent.COLLECT_HANDLER = True
        agent.MESSAGE_INTENT = True        # если прежний разбор позовут — тест увидит лишний вызов
        self._router = agent.ROUTER_NEW_ORDERS
        agent.ROUTER_NEW_ORDERS = True

    def tearDown(self):
        agent.COLLECT_HANDLER = self._collect
        agent.ROUTER_NEW_ORDERS = self._router
        super().tearDown()

    def reply(self, event) -> str:
        self.assertEqual(len(event.sent), 1)
        text = event.sent[0]
        for word in INTERNAL:
            self.assertNotIn(word, text.lower(), "клиенту не рассказываем о внутренних шагах")
        return text

    def kinds(self):
        """Какие вызовы получила «модель»: read, write или chat (прежний цикл)."""
        out = []
        for m in self.seen_messages:
            if m[0]["content"] == reader.SYSTEM:
                out.append("read")
            elif m[0]["content"] == agent._INTENT_SYSTEM:
                out.append("intent")
            elif "[Задача]" in m[-1]["content"]:
                out.append("write")
            else:
                out.append("chat")
        return out

    def plans(self):
        return [(e["kind"], e["step"]) for e in self.events() if e["event"] == "collect_plan"]


class SwitchedOff(MultiHarness):
    async def test_off_by_default_turn_goes_the_old_way(self):
        self.assertFalse(agent.COLLECT_HANDLER, "по умолчанию выключено")
        event, _ = await self.run_turn("Здравствуйте, нужна курсовая", text_resp("Добрый день! Подскажите тему"))
        self.assertEqual(event.sent, ["Добрый день! Подскажите тему"])
        self.assertTrue(all(m[0]["content"] != reader.SYSTEM for m in self.seen_messages))


class FirstContact(CollectHarness):
    async def test_new_client_with_work_and_topic_is_greeted_and_asked_the_deadline(self):
        event, session = await self.run_turn(
            "Здравствуйте, нужна курсовая по маркетингу в соцсетях",
            read(reader.NEW_WORK, COURSE_DRAFT))
        self.assertEqual(self.kinds(), ["read"], "обычный вопрос — без второго вызова модели")
        text = self.reply(event)
        self.assertEqual(text, "Добрый день, меня зовут Ирина. " + phrases.ask("deadline", "Курсовая", 0))
        self.assertEqual(session["collected"], COURSE_DRAFT)
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1, "одна заявка — один заказ")
        last = session["messages"][-1]
        self.assertEqual((last["asked"], last["order"]), ("deadline", session["order_id"]))
        self.assertEqual(session["messages"][-2]["order"], session["order_id"])

    async def test_subject_alone_is_not_a_topic_so_the_topic_is_asked(self):
        event, session = await self.run_turn("Здравствуйте, нужен реферат по истории",
                                             read(reader.NEW_WORK, {"work_type": "реферат", "topic": "история"}))
        self.assertEqual(self.reply(event), "Добрый день, меня зовут Ирина. " + phrases.ask("topic", "реферат", 0))
        self.assertEqual(session["collected"], {"work_type": "реферат по истории"})
        self.assertEqual(session["messages"][-1]["asked"], "topic")

    async def test_hello_only_gets_greeting_and_work_type_question(self):
        event, session = await self.run_turn("Здравствуйте", read(reader.OTHER))
        self.assertEqual(self.kinds(), ["read"])
        self.assertEqual(self.reply(event), "Добрый день, меня зовут Ирина. " + phrases.ask("work_type", None, 0))
        self.assertEqual(session["messages"][-1]["asked"], "work_type")


class Details(CollectHarness):
    def seed_course(self, collected=None, history=None):
        self.order("C", collected or dict(COURSE_DRAFT), "collecting", focus="C", history=history or [
            {"role": "user", "content": "Нужна курсовая по маркетингу в соцсетях", "order": "C"},
            {"role": "assistant", "content": "Подскажите, к какому числу нужно сдать курсовую?", "order": "C",
             "asked": "deadline"},
        ])

    async def test_exact_date_is_saved_and_next_question_asked(self):
        self.seed_course()
        event, session = await self.run_turn("к 20 мая", read(reader.DETAILS, {"deadline": FAR}, "C"))
        text = self.reply(event)
        self.assertIn(text.split("!")[0], phrases.ACKS)
        self.assertTrue(text.endswith(phrases.ask("originality", "Курсовая", 0)))
        self.assertEqual(session["collected"]["deadline"], FAR)
        self.assertEqual(session["messages"][-1]["asked"], "originality")
        self.assertEqual(self.kinds(), ["read"])

    async def test_relative_deadline_is_confirmed_as_a_date(self):
        self.seed_course()
        event, session = await self.run_turn("через пару недель", read(reader.DETAILS, {"deadline": FAR}, "C"))
        self.assertEqual(self.reply(event), phrases.confirm_deadline(agent._human_date(FAR)))
        self.assertEqual(session["collected"]["deadline"], FAR)
        self.assertNotIn("asked", session["messages"][-1])

    async def test_question_is_answered_by_the_model_then_the_code_asks(self):
        self.seed_course()
        event, session = await self.run_turn(
            "А сколько примерно стоит?",
            read(reader.QUESTION, order_id="C", question="сколько стоит"),
            text_resp("Стоимость скажу сразу, как будут известны все детали"))
        self.assertEqual(self.kinds(), ["read", "write"])
        self.assertEqual(self.reply(event), "Стоимость скажу сразу, как будут известны все детали\n\n"
                         + phrases.ask("deadline", "Курсовая", 1))
        writer = self.seen_messages[1]
        self.assertLessEqual(len(writer), 1 + agent.WRITER_CONTEXT_MESSAGES, "пишущий видит только последние реплики")
        self.assertIn("Маркетинг в соцсетях", writer[-1]["content"], "и всё состояние заказа")
        self.assertEqual(session["messages"][-1]["asked"], "deadline")

    async def test_a_one_word_model_reply_is_replaced_by_the_codes_ack(self):
        """issues.md #70, живой тест 2026-12-23: «Отличио! Подскажите, какая тема у эссе?» — опечатка модели."""
        self.seed_course()
        event, session = await self.run_turn("Тема написана в файле", read(reader.OTHER, order_id="C"),
                                             text_resp("Отличио!"))
        reply = self.reply(event)
        self.assertNotIn("Отличио", reply)
        self.assertRegex(reply, r"^(Хорошо|Отлично|Принято)!\n\n")

    async def test_a_one_word_answer_to_a_question_is_kept(self):
        self.seed_course()
        event, _ = await self.run_turn("А презентацию тоже можно?",
                                       read(reader.QUESTION, order_id="C", question="презентацию можно"),
                                       text_resp("Да!"))
        self.assertTrue(self.reply(event).startswith("Да!"))

    async def test_models_own_trailing_question_is_replaced_by_the_codes(self):
        """Живая модель (проверка шага 3): «…пару деталей. Подскажите, к какому числу нужен реферат?» —
        вопрос задаёт код, с пометкой, иначе счёт вопросов сбивается."""
        self.seed_course()
        event, session = await self.run_turn(
            "А сколько примерно стоит?",
            read(reader.QUESTION, order_id="C", question="сколько стоит"),
            text_resp("Чтобы назвать стоимость, нужно узнать ещё пару деталей. Подскажите, к какому числу нужна работа?"))
        self.assertEqual(self.reply(event), "Чтобы назвать стоимость, нужно узнать ещё пару деталей\n\n"
                         + phrases.ask("deadline", "Курсовая", 1))
        self.assertEqual(session["messages"][-1]["asked"], "deadline")

    def test_drop_trailing_question(self):
        self.assertEqual(agent._drop_trailing_question("Ответ. Вопрос?"), "Ответ")
        self.assertEqual(agent._drop_trailing_question("Ответ! Да? Вопрос?"), "Ответ!")
        self.assertEqual(agent._drop_trailing_question("Строка\nВопрос?"), "Строка")
        self.assertEqual(agent._drop_trailing_question("Только вопрос?"), "")
        self.assertEqual(agent._drop_trailing_question("Без вопроса."), "Без вопроса")

    async def test_model_narration_is_not_sent_turn_goes_the_old_way(self):
        self.seed_course()
        event, _ = await self.run_turn(
            "А сколько стоит?",
            read(reader.QUESTION, order_id="C", question="сколько стоит"),
            text_resp("Записала, оформляю заказ"),
            text_resp("Стоимость назову, когда узнаю срок. Подскажите, к какому числу нужна работа?"))
        self.assertEqual(self.kinds(), ["read", "write", "chat"])
        self.assertEqual(event.sent, ["Стоимость назову, когда узнаю срок. Подскажите, к какому числу нужна работа?"])
        self.assertIn("write_reply_rejected", [e["event"] for e in self.events()])

    async def test_ask_once_fields_are_not_asked_again(self):
        collected = dict(COURSE_DRAFT, deadline=FAR, originality="70%")
        self.seed_course(collected, history=[
            {"role": "assistant", "content": phrases.ask("methodics", "Курсовая"), "order": "C", "asked": "methodics"},
        ])
        event, session = await self.run_turn("Не знаю пока", read(reader.DETAILS, {}, "C"))
        self.assertEqual(self.reply(event), phrases.ask("wishes", "Курсовая", 0))

    async def test_required_field_asked_twice_without_answer_goes_to_a_person(self):
        asked = {"role": "assistant", "content": phrases.ask("deadline", "Курсовая"), "order": "C", "asked": "deadline"}
        self.seed_course(history=[asked, {"role": "user", "content": "хм", "order": "C"}, dict(asked)])
        event, session = await self.run_turn("ну не знаю", read(reader.OTHER, order_id="C"))
        self.assertIn(self.reply(event), agent._ESCALATION_REPLY_VARIANTS)
        self.assertTrue(session["paused"])

    async def test_technical_topic_is_declined_at_once(self):
        event, session = await self.run_turn(
            "Нужна курсовая по сопромату, расчёт балки",
            read(reader.NEW_WORK, {"work_type": "Курсовая", "topic": "Сопротивление материалов: расчёт балки"}))
        self.assertIn(self.reply(event), agent._DECLINE_REPLY_VARIANTS)
        self.assertEqual(session["status"], "declined")

    async def test_asked_tag_never_reaches_the_model(self):
        self.seed_course()
        await self.run_turn("А сколько стоит?", read(reader.QUESTION, order_id="C", question="сколько стоит"),
                            text_resp("Стоимость скажу, как будут известны детали"))
        for call in self.seen_messages:
            for m in call:
                self.assertNotIn("asked", m)


class Price(CollectHarness):
    async def last_field(self, *model, text="70%"):
        collected = dict(COURSE_DRAFT, deadline=FAR, methodics="нет", wishes="нет")
        self.order("C", collected, "collecting", focus="C", history=[
            {"role": "assistant", "content": phrases.ask("referral", "Курсовая"), "order": "C", "asked": "referral"},
            {"role": "user", "content": "нет", "order": "C"},
            {"role": "assistant", "content": phrases.ask("originality", "Курсовая"), "order": "C", "asked": "originality"},
        ])
        return await self.run_turn(text, read(reader.DETAILS, {"originality": "70%"}, "C"), *model)

    def names(self):
        return [e["event"] for e in self.events()]

    async def test_code_saves_the_price_and_the_model_only_tells_it(self):
        """issues.md #88: calculate_price и save_order вызывает код, у модели — один вызов без принуждения."""
        event, session = await self.last_field(text_resp("Стоимость курсовой — 7000 ₽ из расчёта 40 страниц"))
        self.assertEqual(self.kinds(), ["read", "chat"], "ни прежнего разбора, ни экстрактора, ни вызовов ради цены")
        self.assertIsNone(self.calls[1]["tool_choice"], "цена сохранена — заставлять вызывать инструмент незачем")
        tools = [m["name"] for m in self.seen_messages[1] if m.get("role") == "tool"]
        self.assertEqual(tools, ["calculate_price", "save_order"], "модель видит результаты обоих инструментов")
        self.assertEqual(session["collected"]["originality"], "70%")
        self.assertEqual((session["status"], session["price"], session["saved"]), ("quoted", 7000, True))
        self.assertEqual(event.sent, ["Стоимость курсовой — 7000 ₽ из расчёта 40 страниц"])
        self.assertIn("price_by_code", self.names())
        self.assertNotIn("price_told_by_code", self.names())

    async def check_told_by_code(self, reply):
        event, session = await self.last_field(text_resp(reply))
        self.assertEqual(session["status"], "quoted")
        self.assertIn("Стоимость курсовой — 7000 ₽", event.sent[0])
        self.assertIn("40 страниц", event.sent[0])
        self.assertTrue(event.sent[0].startswith(reply))
        self.assertIn("price_told_by_code", self.names())

    async def test_code_tells_the_price_the_model_left_out(self):
        await self.check_told_by_code("Подскажите, 40 страниц соответствуют требованиям к работе?")

    async def test_code_tells_the_price_after_an_empty_reply(self):
        await self.check_told_by_code("")

    async def test_model_failure_still_tells_the_saved_price(self):
        """Заказ уже на «Названа цена»: клиент должен её услышать, даже если модель не ответила."""
        original = agent._chat_with_rate_limit_retry

        async def reply_call_fails(messages, tools, *args, **kwargs):
            if tools is agent.TOOLS:       # разбор сообщения прошёл, не ответила модель, которая пишет клиенту
                raise RuntimeError("модель недоступна")
            return await original(messages, tools, *args, **kwargs)

        with mock.patch.object(agent, "_chat_with_rate_limit_retry", reply_call_fails):
            event, session = await self.last_field()
        self.assertEqual(session["status"], "quoted")
        self.assertTrue(event.sent[0].startswith("Стоимость курсовой — 7000 ₽"), event.sent[0])
        self.assertNotIn("заминка", event.sent[0])

    async def test_doubt_words_in_the_last_answer_do_not_discount_an_unheard_price(self):
        event, session = await self.last_field(text_resp("Стоимость курсовой — 7000 ₽ из расчёта 40 страниц"),
                                               text="70%, только чтобы не дорого")
        self.assertEqual((session["status"], session["price"]), ("quoted", 7000))
        self.assertNotIn("discount_tool_by_code", self.names())

    async def test_manual_price_is_left_to_the_model(self):
        manual = {"price": None, "manual_reason": "нужна оценка", "assumed": [], "comments": []}
        with mock.patch.object(agent, "calculate_price", return_value=manual):
            _, session = await self.last_field(tool_resp("escalate_to_admin", {"reason": "цена вручную"}),
                                               text_resp("Разберусь и вернусь к Вам"))
        self.assertEqual(self.calls[1]["tool_choice"], "required", "как раньше")
        self.assertFalse(session.get("saved"))
        self.assertIsNone(session["price"])
        self.assertTrue(session["paused"])


class NewWork(CollectHarness):
    async def test_live_17_evening_new_work_next_to_quote_and_collecting_order(self):
        """Живой тест 2026-12-17, 20:01 и 20:44: модель писала «Завожу новый заказ» и не открывала его."""
        self.order("S", SOCIOLOGY, "quoted", price=1200)
        self.order("C", dict(COURSE_DRAFT), "collecting", focus="C")
        event, session = await self.run_turn(
            "Ещё нужен реферат по истории России, отдельным заказом",
            read(reader.NEW_WORK, {"work_type": "Реферат", "topic": "История России"}))
        self.assertEqual(self.kinds(), ["read"])
        text = self.reply(event)
        first, _, quote = text.partition("\n\n")
        self.assertTrue(first.endswith(phrases.ask("topic", "Реферат", 0)), "предмет — не тема: спросить тему")
        self.assertIn("«эссе»", quote)
        orders = db.list_chat_orders("irina", CHAT)
        self.assertEqual(len(orders), 3)
        self.assertNotIn(session["order_id"], ("S", "C"))
        self.assertEqual(session["collected"], {"work_type": "Реферат по истории России"})
        self.assertEqual(db.get_order("C")["collected"], COURSE_DRAFT, "курсовая не тронута")

    async def test_same_work_again_stays_on_the_existing_order(self):
        self.order("C", dict(COURSE_DRAFT), "collecting", focus="C")
        event, session = await self.run_turn(
            "нужна курсовая по маркетингу в соцсетях, отдельным заказом",
            read(reader.NEW_WORK, COURSE_DRAFT))
        self.assertTrue(self.reply(event).startswith(phrases.same_work_note("Курсовая") + ". "))
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)
        self.assertEqual(session["order_id"], "C")

    async def test_other_work_instead_of_a_quote_asks_replace_or_separate(self):
        self.order("S", SOCIOLOGY, "quoted", focus="S", price=1200)
        event, session = await self.run_turn(
            "давайте вместо эссе курсовую",
            read(reader.REPLACE_WORK, {"work_type": "Курсовая"}, "S"))
        self.assertEqual(self.reply(event), phrases.replace_or_separate("Эссе", "Курсовая"))
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)
        self.assertEqual(db.get_order("S")["status"], "quoted")


class HandOver(CollectHarness):
    async def test_payment_goes_to_the_old_loop_without_its_own_classifier(self):
        self.order("S", SOCIOLOGY, "awaiting_prepayment", focus="S", price=1200, prepaid_amount=600)
        event, _ = await self.run_turn(
            "Перевела предоплату", read(reader.PAYMENT, order_id="S"),
            tool_resp("confirm_payment_sent"), text_resp("Большое спасибо! Приступаем"))
        self.assertEqual(self.kinds(), ["read", "chat", "chat"])
        self.assertEqual(event.sent, ["Большое спасибо! Приступаем"])

    async def test_reader_failure_means_the_old_way(self):
        self.order("C", dict(COURSE_DRAFT), "collecting", focus="C")
        event, _ = await self.run_turn(
            "к 20 мая", text_resp("не понимаю"), tool_resp("classify_message", {"intent": "existing_order"}),
            text_resp("Подскажите, какая нужна оригинальность?"))
        self.assertEqual(self.kinds(), ["read", "intent", "chat"])
        self.assertEqual(event.sent, ["Подскажите, какая нужна оригинальность?"])

    async def test_new_work_with_every_detail_only_asks_about_referral(self):
        # клиент ещё ничего не оплачивал — «новый», про рекомендацию спрашиваем (#73)
        self.order("S", SOCIOLOGY, "awaiting_prepayment", focus="S", price=1200, prepaid_amount=600)
        full = {"work_type": "Реферат", "topic": "История России", "deadline": FAR, "originality": "60%",
                "page_count": 10, "methodics": "нет", "wishes": "нет"}
        event, session = await self.run_turn(
            "ещё реферат, история России, 10 страниц, 60%, к 20 мая, методички и пожеланий нет",
            read(reader.NEW_WORK, full))
        self.assertEqual(self.kinds(), ["read"])
        self.assertTrue(self.reply(event).endswith(phrases.ask("referral", "Реферат", 0)))
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2)
        self.assertEqual(session["collected"], full)

    async def test_model_start_new_order_after_collect_opened_one_is_not_repeated(self):
        """Разбор решил, что новой работы нет, ход дальше у прежнего цикла (цена) — модель заказ сама не откроет."""
        self.order("S", SOCIOLOGY, "in_progress", focus="S", price=1200, prepaid_amount=600)
        self.order("C", dict(COURSE_DRAFT, deadline=FAR, originality="70%", methodics="нет", wishes="нет"),
                   "collecting", history=[
                       {"role": "assistant", "content": phrases.ask("referral", "Курсовая"), "order": "C",
                        "asked": "referral"}])
        event, session = await self.run_turn(
            "по курсовой всё, сколько выйдет?",
            read(reader.QUESTION, order_id="C", question="сколько выйдет"),
            tool_resp("start_new_order"),
            text_resp("Подскажите, по какой работе вопрос?"))
        self.assertEqual(session["order_id"], "C", "фокус перешёл на заказ, о котором вопрос")
        self.assertIn("error", self.calls[2]["last_tool"], "модель сама заказ не открывает")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2)



REFERAT_FULL = {"work_type": "Реферат", "topic": "История России", "deadline": FAR, "originality": "60%",
                "page_count": 10, "methodics": "нет", "wishes": "нет"}
REFERAT_ASK = "ещё реферат, история России, 10 страниц, 60%, к 20 мая, методички и пожеланий нет"


class ReferralOncePerClient(CollectHarness):
    """Повторная живая проверка 2026-12-23 (21:14, 22:07): клиент с оплаченными заказами на каждом новом заказе
    слышал «Вас к нам кто-то порекомендовал?» (issues.md #73)."""

    async def price_turn(self):
        return await self.run_turn(REFERAT_ASK, read(reader.NEW_WORK, REFERAT_FULL),
                                   text_resp("Стоимость реферата — 4500 ₽"))

    async def test_client_with_a_paid_order_is_not_asked(self):
        self.order("S", SOCIOLOGY, "completed", focus="S", price=1200, prepaid_amount=1200)
        event, session = await self.price_turn()
        self.assertEqual(event.sent, ["Стоимость реферата — 4500 ₽"], "сразу цена, без вопроса о рекомендации")
        self.assertEqual(self.plans(), [(reader.NEW_WORK, "price")])
        self.assertNotIn("referral", session["collected"])

    async def test_asked_on_an_earlier_order_is_not_asked_again(self):
        history = [{"role": "assistant", "content": phrases.ask("referral", "Эссе"), "order": "S",
                    "asked": "referral"},
                   {"role": "user", "content": "нет", "order": "S"}]
        self.order("S", SOCIOLOGY, "awaiting_prepayment", focus="S", price=1200, prepaid_amount=600,
                   history=history)
        event, _ = await self.price_turn()
        self.assertEqual(event.sent, ["Стоимость реферата — 4500 ₽"])

    def test_returning_client_check(self):
        self.assertFalse(agent._returning_client(CHAT))
        self.order("S", SOCIOLOGY, "in_progress", price=1200, prepaid_amount=600)
        self.assertTrue(agent._returning_client(CHAT))


class QuoteQuestionOnce(CollectHarness):
    """Повторная живая проверка 2026-12-23: на каждый новый заказ — «Уточните, пожалуйста: заказ «реферат»…
    Вам ещё актуален?», хотя клиент уже ответил «Реферат пока не нужен» (issues.md #74)."""

    QUOTED = {"work_type": "Реферат", "topic": "История развития социологии в России", "deadline": FAR,
              "originality": "60%", "page_count": 20, "methodics": "нет", "wishes": "нет"}

    async def test_first_new_order_asks_and_marks_the_reply(self):
        self.order("R", self.QUOTED, "quoted", focus="R", price=4500)
        event, session = await self.run_turn("Нужно эссе", read(reader.NEW_WORK, {"work_type": "Эссе"}))
        self.assertTrue(self.reply(event).endswith("Вам ещё актуален?"))
        self.assertEqual(session["messages"][-1]["quote_asked"], ["R"])

    async def test_already_asked_quote_is_not_asked_again(self):
        history = [{"role": "assistant", "content": "…Вам ещё актуален?", "order": "E", "quote_asked": ["R"]}]
        self.order("R", self.QUOTED, "quoted", focus="R", price=4500, history=history)
        event, _ = await self.run_turn("Нужно эссе", read(reader.NEW_WORK, {"work_type": "Эссе"}))
        self.assertNotIn("актуален", self.reply(event))

    async def test_client_cancel_counts_as_answered(self):
        self.order("R", self.QUOTED, "quoted", price=4500)
        self.order("E", {"work_type": "Эссе"}, "collecting", focus="E")
        event, session = await self.run_turn(
            "Тема: влияние удалённой работы на семью. Реферат пока не нужен",
            read(reader.DETAILS, {"topic": "Влияние удалённой работы на семью"}, "E", cancel=["R"]))
        client_msg = [m for m in session["messages"] if m.get("role") == "user"][-1]
        self.assertEqual(client_msg["quote_asked"], ["R"])
        self.assertEqual(agent._unasked_quotes(session["messages"], ["R"]), [])
        self.assertEqual(db.get_order("R")["status"], "quoted", "отмены пока нет — только не переспрашиваем (#75)")

    def test_internal_mark_never_reaches_the_model(self):
        self.assertNotIn("quote_asked", agent._api_message({"role": "assistant", "content": "x", "quote_asked": ["R"]}))



class ClientCancelsQuote(CollectHarness):
    """issues.md #75, решение владельца 2026-12-23: отмену расчёта клиентом сначала переспрашиваем,
    заказ закрываем только по ясному согласию."""

    QUOTED = QuoteQuestionOnce.QUOTED
    ASK = "Отменяем расчёт по заказу «реферат»?"
    LEAD = "Хорошо, расчёт по заказу «реферат» отменила"

    def setup_chat(self, focus="E", history=None):
        self.order("R", self.QUOTED, "quoted", focus="R" if focus == "R" else None, price=4500,
                   history=history if focus == "R" else None)
        if focus != "R":
            self.order("E", {"work_type": "Эссе"}, "collecting", focus="E", history=history)

    def asked_history(self):
        return [{"role": "user", "content": "Реферат пока не нужен", "order": "E"},
                {"role": "assistant", "content": f"Подскажите тему\n\n{self.ASK}", "order": "E",
                 "cancel_confirm": ["R"]}]

    async def test_first_cancel_is_asked_and_nothing_closes(self):
        self.setup_chat()
        event, session = await self.run_turn(
            "Тема: влияние удалённой работы на семью. Реферат пока не нужен",
            read(reader.DETAILS, {"topic": "Влияние удалённой работы на семью"}, "E", cancel=["R"]))
        reply = self.reply(event)
        self.assertTrue(reply.endswith(self.ASK))
        self.assertEqual(session["messages"][-1]["cancel_confirm"], ["R"])
        self.assertEqual(db.get_order("R")["status"], "quoted", "без подтверждения не закрываем")

    async def test_yes_closes_the_quote_and_says_so(self):
        self.setup_chat(history=self.asked_history())
        event, session = await self.run_turn("Да, тема — влияние удалённой работы на семью",
                                             read(reader.DETAILS, {"topic": "Влияние удалённой работы на семью"},
                                                  "E"))
        reply = self.reply(event)
        self.assertTrue(reply.startswith(self.LEAD), reply)
        self.assertNotIn("Отменяем", reply, "второй раз не спрашиваем")
        self.assertEqual(db.get_order("R")["status"], "cancelled")
        self.assertEqual(session["order_id"], "E")
        self.assertEqual(session["collected"]["topic"], "Влияние удалённой работы на семью")
        self.assertIn("client_cancelled", [e["event"] for e in self.events()])

    async def test_bare_yes_with_the_quote_in_focus_is_answered_by_code(self):
        self.setup_chat(focus="R", history=self.asked_history())
        event, session = await self.run_turn("Да", read(reader.OTHER))
        self.assertEqual(self.kinds(), ["read"], "модель не видит «да» — не примет его за согласие с ценой")
        self.assertEqual(event.sent, [f"{self.LEAD}. Если понадобится помощь — пишите"])
        self.assertEqual(session["status"], "cancelled")

    async def test_no_keeps_the_quote(self):
        self.setup_chat(history=self.asked_history())
        await self.run_turn("Нет, пока оставьте", read(reader.OTHER, order_id="E"),
                            text_resp("Хорошо"))
        self.assertEqual(db.get_order("R")["status"], "quoted")

    async def test_cancelled_quote_is_out_of_reminders_and_open_orders(self):
        self.setup_chat(history=self.asked_history())
        await self.run_turn("Да, отменяйте", read(reader.OTHER, order_id="E"), text_resp("Хорошо"))
        from bot import scheduler
        self.assertNotIn("cancelled", scheduler._SILENCE_NUDGE_TEXT_BY_STATUS, "без напоминания о тишине")
        self.assertNotIn("R", [o["order_id"] for o in db.list_stalled_quotes_and_invoices()])
        orders = db.list_chat_orders("irina", CHAT)
        self.assertNotIn("R", [o["order_id"] for o in agent._live_orders(orders)])
        self.assertTrue(agent._order_is_finished(db.get_order("R")), "уходит в историю при новом заказе")

    def test_what_counts_as_yes(self):
        for text in ["Да", "да, отменяйте", "Отменяйте", "Нет, не нужен", "ок", "Не актуален уже"]:
            with self.subTest(text):
                self.assertTrue(agent._confirms_cancel(text))
        for text in ["Нет", "Нет, пока оставьте", "Не отменяйте", "Ещё подумаю", "Всё-таки нужен", ""]:
            with self.subTest(text):
                self.assertFalse(agent._confirms_cancel(text))

    def test_mark_never_reaches_the_model(self):
        self.assertNotIn("cancel_confirm",
                         agent._api_message({"role": "assistant", "content": "x", "cancel_confirm": ["R"]}))



class CancelKeepsFocus(CollectHarness):
    """issues.md #76, живая проверка 2026-12-23: «Реферат пока не нужен» при эссе с ценой в фокусе
    переводило фокус на реферат, и модель отвечала «Поняла! Тогда по какому заказу вопрос?»."""

    QUOTED = QuoteQuestionOnce.QUOTED
    ESSAY = dict(QuoteQuestionOnce.QUOTED, work_type="Эссе", topic="Влияние удалённой работы на семью",
                 page_count=7)
    ASK = ClientCancelsQuote.ASK

    def setup_chat(self, focus="Z", history=None):
        # Переписка хранится на чат: последним сохраняем заказ в фокусе, иначе она затрётся
        orders = {"R": (self.QUOTED, 4500), "Z": (self.ESSAY, 1400)}
        for oid in sorted(orders, key=lambda o: o == focus):
            collected, price = orders[oid]
            self.order(oid, collected, "quoted", focus=focus if oid == focus else None, price=price,
                       history=history if oid == focus else None)

    async def test_cancel_only_is_asked_by_code_and_focus_stays(self):
        self.setup_chat()
        event, session = await self.run_turn("Реферат пока не нужен", read(reader.CANCEL, {}, "R", cancel=["R"]),
                                             text_resp("Поняла! Тогда по какому заказу вопрос?"))
        self.assertEqual(self.kinds(), ["read"], "переспрашивает код, модель не зовём")
        self.assertEqual(event.sent, [f"Поняла. {self.ASK}"])
        self.assertEqual(session["order_id"], "Z", "фокус не уходит на отменяемый заказ")
        self.assertEqual(session["messages"][-1]["cancel_confirm"], ["R"])
        self.assertEqual(db.get_order("R")["status"], "quoted")

    async def test_cancel_with_a_question_goes_to_the_model_without_moving_focus(self):
        self.setup_chat()
        event, session = await self.run_turn("Реферат не нужен. А эссе когда будет готово?",
                                             read(reader.CANCEL, {}, "R", cancel=["R"]),
                                             text_resp("Эссе будет готово к 12 января"))
        self.assertIn("chat", self.kinds())
        self.assertEqual(session["order_id"], "Z")
        self.assertTrue(self.reply(event).endswith(self.ASK))

    async def test_cancelling_the_focused_quote_moves_focus_to_the_other(self):
        history = [{"role": "user", "content": "Реферат пока не нужен", "order": "R"},
                   {"role": "assistant", "content": f"Поняла. {self.ASK}", "order": "R", "cancel_confirm": ["R"]}]
        self.setup_chat(focus="R", history=history)
        event, session = await self.run_turn("Да", read(reader.OTHER))
        self.assertEqual(db.get_order("R")["status"], "cancelled")
        self.assertEqual(session["order_id"], "Z", "следующее «цена подходит» уйдёт к эссе, не к реферату")
        cancelled = [e for e in self.events() if e["event"] == "client_cancelled"]
        self.assertTrue(cancelled and cancelled[0].get("turn"), "в журнале событие с номером хода")



class CancelKeepsAsking(CollectHarness):
    """issues.md #78, живая проверка 2026-12-24: после «Да» на «Отменяем расчёт…?» Ирина прощалась
    («Если понадобится помощь — пишите»), хотя второе эссе ещё в сборе данных и вопрос о сроке висел."""

    QUOTED = dict(QuoteQuestionOnce.QUOTED, work_type="Эссе", topic="Роль социальных сетей в жизни студентов",
                  page_count=5)

    def history(self):
        return [{"role": "user", "content": "И ещё нужно другое эссе, на тему «Экология города»", "order": "E"},
                {"role": "assistant", "content": "Хорошо! Подскажите, к какому числу нужно сдать эссе?",
                 "order": "E", "asked": "deadline"},
                {"role": "user", "content": "Эссе про соцсети пока не нужно", "order": "E"},
                {"role": "assistant", "content": "Поняла. Отменяем расчёт по заказу «эссе: Роль социальных сетей…»?",
                 "order": "E", "cancel_confirm": ["R"]}]

    async def test_bare_yes_cancels_and_repeats_the_open_question(self):
        self.order("R", self.QUOTED, "quoted", price=1000)
        self.order("E", {"work_type": "Эссе", "topic": "Экология города"}, "collecting", focus="E",
                   history=self.history())
        event, session = await self.run_turn("Да", read(reader.CANCEL, {}, "R", cancel=["R"]))
        self.assertEqual(self.kinds(), ["read"])
        reply = self.reply(event)
        self.assertTrue(reply.startswith("Хорошо, расчёт по заказу «эссе: Роль социальных сетей…» отменила.\n\n"),
                        reply)
        self.assertNotIn("Если понадобится помощь", reply, "второй заказ не закончен — не прощаемся")
        self.assertTrue(reply.endswith(phrases.ask("deadline", "Эссе", 1)), "второй раз — другой вариант вопроса о сроке")
        self.assertEqual(db.get_order("R")["status"], "cancelled")
        self.assertEqual(session["order_id"], "E")
        self.assertEqual(session["messages"][-1].get("asked"), "deadline", "повтор вопроса считается спросом")

    async def test_without_another_open_order_it_still_says_goodbye(self):
        history = [{"role": "user", "content": "Эссе про соцсети пока не нужно", "order": "R"},
                   {"role": "assistant", "content": "Поняла. Отменяем расчёт по заказу «эссе»?", "order": "R",
                    "cancel_confirm": ["R"]}]
        self.order("R", self.QUOTED, "quoted", focus="R", price=1000, history=history)
        event, session = await self.run_turn("Да", read(reader.OTHER))
        self.assertTrue(self.reply(event).endswith("Если понадобится помощь — пишите"))


if __name__ == "__main__":
    unittest.main()


class CancelledOrderLater(CollectHarness):
    """issues.md #79, живой тест 2026-12-24: админ отменил эссе с ценой, клиент ответил «Да, цена подходит.
    Как оплатить?». Разбор не видел отменённый заказ, отнёс сообщение к сданному эссе, и Ирина написала
    «Этот заказ уже полностью оплачен и сдан»."""

    ECOLOGY = {"work_type": "Эссе", "topic": "Экология города", "originality": "60%", "page_count": 5,
               "methodics": "нет", "wishes": "нет"}
    PRICE = "Цена эссе — 1000 ₽. Подходит ли Вам эта цена?"

    def setup_chat(self):
        self.order("D", SOCIOLOGY, "completed", price=1200, prepaid_amount=1200)
        self.order("T", {"work_type": "Курсовая"}, "declined")
        self.order("X", dict(self.ECOLOGY, deadline="2030-01-15"), "cancelled", focus="X", price=1000, history=[
            {"role": "user", "content": "5 страниц, пожеланий нет", "order": "X"},
            {"role": "assistant", "content": self.PRICE, "order": "X"},
        ])

    async def test_live_24_price_accepted_after_cancel_stays_on_the_cancelled_order(self):
        self.setup_chat()
        event, session = await self.run_turn(
            "Да, цена подходит. Как оплатить?",
            read(reader.QUESTION, order_id="X", question="как оплатить"),
            text_resp("Расчёт по этому эссе был отменён. Оформить его заново?"))
        reader_input = self.seen_messages[0][-1]["content"]
        self.assertIn("id=X", reader_input, "разбор видит отменённый заказ")
        self.assertIn("стадия: отменён", reader_input)
        self.assertNotIn("id=T", reader_input, "отказы по технической теме разбор по-прежнему не видит")
        self.assertEqual(self.kinds(), ["read", "chat"])
        self.assertEqual(session["order_id"], "X", "сообщение не ушло к сданному заказу")
        self.assertEqual(db.get_session("irina", CHAT)["focus_order_id"], "X")
        self.assertIn("Этот заказ отменён", self.state_text(1))
        self.assertEqual(db.get_order("X")["status"], "cancelled", "сам заказ не оживает")

    async def test_wanting_it_again_opens_a_new_order_with_the_old_details(self):
        self.setup_chat()
        no_deadline = dict(self.ECOLOGY)
        db.save_order_state("X", collected=no_deadline)   # срока нет — код спросит его, без модели
        event, session = await self.run_turn("Да, оформите заново", read(reader.NEW_WORK, order_id="X"))
        self.assertEqual(self.kinds(), ["read"])
        self.assertNotEqual(session["order_id"], "X")
        self.assertEqual(session["status"], "collecting")
        self.assertEqual(session["collected"], no_deadline)
        self.assertEqual(session["messages"][-1]["asked"], "deadline")
        self.assertTrue(self.reply(event).endswith(phrases.ask("deadline", "Эссе", 0)))
        self.assertIsNone(db.get_order("X"), "отменённый заказ ушёл в историю")

    def test_parse_keeps_only_a_cancelled_order_for_new_work(self):
        call = read(reader.NEW_WORK, order_id="X").choices[0].message.tool_calls
        self.assertEqual(reader.parse(call, {"X", "C"}, dict, {"X"}).order_id, "X")
        self.assertIsNone(reader.parse(call, {"X", "C"}, dict).order_id, "без reopen_ids — как раньше")
        live = read(reader.NEW_WORK, order_id="C").choices[0].message.tool_calls
        self.assertIsNone(reader.parse(live, {"X", "C"}, dict, {"X"}).order_id)

    def test_new_work_on_a_live_order_does_not_copy_its_details(self):
        orders = [{"order_id": "C", "status": "quoted", "collected": dict(COURSE_DRAFT)}]
        plan = collect.decide(reader.ReadResult(reader.NEW_WORK, "C", {"work_type": "Реферат"}), orders, "C", "ещё реферат")
        self.assertEqual(plan.open_new, {"work_type": "Реферат"})
