"""Чтение сообщения клиента в структуру (issues.md #60, шаг 1): bot/reader.py и agent._read_message.
Модель здесь — скриптовая; настоящую проверяет scripts/reader_check.py."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, reader  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402


def read_resp(**args):
    return tool_resp(reader.TOOL_NAME, args)


def calls_of(resp):
    return resp.choices[0].message.tool_calls


COURSE = {"order_id": "C", "status": "collecting",
          "collected": {"work_type": "курсовая", "topic": "Цифровой маркетинг", "deadline": "2099-12-25"}}
ESSAY = {"order_id": "S", "status": "quoted", "price": 1200,
         "collected": {"work_type": "эссе", "topic": "Соцсети и одиночество", "deadline": "2099-12-20",
                       "originality": "70%"}}
IDS = {"C", "S"}


class Parse(unittest.TestCase):

    def parse(self, **args):
        return reader.parse(calls_of(read_resp(**args)), IDS, agent._sanitize_extracted)

    def test_details_for_an_order(self):
        r = self.parse(kind="details", order_id="C", fields={"originality": "70%"}, question="")
        self.assertEqual((r.kind, r.order_id, r.fields, r.question), ("details", "C", {"originality": "70%"}, ""))

    def test_new_work_has_no_order_and_keeps_its_fields(self):
        r = self.parse(kind="new_work", order_id="C", fields={"work_type": "реферат", "topic": "История России"},
                       question="")
        self.assertIsNone(r.order_id)
        self.assertEqual(r.fields, {"work_type": "реферат", "topic": "История России"})

    def test_unknown_order_id_becomes_unclear(self):
        r = self.parse(kind="details", order_id="X", fields={}, question="")
        self.assertIsNone(r.order_id)

    def test_fields_are_cleaned_like_the_extractor(self):
        r = self.parse(kind="details", order_id="C", question="",
                       fields={"deadline": "2000-01-01", "originality": "да", "page_count": "15", "topic": " "})
        self.assertEqual(r.fields, {"page_count": 15}, "дата в прошлом, «да» и пустое отброшены")

    def test_question_can_come_with_details(self):
        r = self.parse(kind="details", order_id="C", fields={"page_count": 30}, question=" А сколько будет стоить? ")
        self.assertEqual(r.question, "А сколько будет стоить?")

    def test_cancel_keeps_only_known_orders(self):
        r = self.parse(kind="cancel", order_id="S", fields={}, question="", cancel_order_ids=["S", "Z"])
        self.assertEqual(r.cancel_order_ids, ["S"])

    def test_unknown_kind_wrong_tool_or_bad_json_gives_none(self):
        self.assertIsNone(self.parse(kind="smalltalk", order_id="", fields={}, question=""))
        self.assertIsNone(reader.parse(calls_of(tool_resp("update_order", {"topic": "x"})), IDS,
                                       agent._sanitize_extracted))
        bad = SimpleNamespace(function=SimpleNamespace(name=reader.TOOL_NAME, arguments="{oops"))
        self.assertIsNone(reader.parse([bad], IDS, agent._sanitize_extracted))
        self.assertIsNone(reader.parse(None, IDS, agent._sanitize_extracted))

    def test_fields_not_a_dict_are_ignored(self):
        r = self.parse(kind="other", order_id="", fields="нет", question="")
        self.assertEqual(r.fields, {})


class Request(unittest.TestCase):

    def session(self, n_pairs=12):
        msgs = []
        for i in range(n_pairs):
            msgs += [{"role": "user", "content": f"сообщение клиента {i}", "order": "S"},
                     {"role": "assistant", "content": f"ответ менеджера {i}", "order": "S"}]
        msgs.append({"role": "user", "content": "к 25 декабря"})
        return {"order_id": "C", "status": "collecting", "messages": msgs}

    def test_model_sees_the_whole_conversation_and_every_order(self):
        messages = agent._read_messages(self.session(), [COURSE, ESSAY])
        user = messages[1]["content"]
        self.assertIn("сообщение клиента 0", user, "вся переписка, а не последние 6 реплик")
        self.assertIn("Менеджер [эссе]: ответ менеджера 11", user)
        self.assertTrue(user.rstrip().endswith("Вызови read_message для последнего сообщения клиента."))
        self.assertIn("Клиент: к 25 декабря", user)
        self.assertRegex(user, r"id=C, «курсовая», стадия: сбор данных\..*Не хватает: требуемая оригинальность\."
                               r" ← сейчас разговор о нём")
        self.assertRegex(user, r"id=S, «эссе», стадия: названа цена, ждём решения\..*Цена: 1200 ₽\.")

    def test_instructions_are_static_for_caching(self):
        a = agent._read_messages(self.session(2), [COURSE])
        b = agent._read_messages(self.session(5), [COURSE, ESSAY])
        self.assertEqual(a[0], b[0])
        self.assertEqual(a[0]["content"], reader.SYSTEM)

    def test_declined_orders_are_not_listed(self):
        declined = {"order_id": "D", "status": "declined", "collected": {"work_type": "курсовая"}}
        user = agent._read_messages(self.session(1), [COURSE, declined])[1]["content"]
        self.assertNotIn("id=D", user)

    def test_tool_takes_the_same_fields_as_update_order(self):
        props = reader.tools(agent._read_field_properties())[0]["function"]["parameters"]["properties"]
        self.assertEqual(set(props["fields"]["properties"]), set(agent.FIELD_LABELS))
        self.assertEqual(props["kind"]["enum"], list(reader.KINDS))


class ReadCall(unittest.TestCase):

    def setUp(self):
        self.calls = []
        self._orig = agent._chat_with_rate_limit_retry

    def tearDown(self):
        agent._chat_with_rate_limit_retry = self._orig

    def fake(self, response):
        async def call(messages, tools, tool_choice, retries_left, meta=None, purpose="chat"):
            self.calls.append({"tools": tools, "tool_choice": tool_choice, "purpose": purpose, "messages": messages})
            if isinstance(response, Exception):
                raise response
            return response
        agent._chat_with_rate_limit_retry = call

    def run_read(self):
        session = {"order_id": "C", "status": "collecting",
                   "messages": [{"role": "user", "content": "Ещё нужен реферат по истории России"}]}
        return asyncio.run(agent._read_message("irina", 4242, session, [COURSE, ESSAY], "t1"))

    def test_one_required_call_with_its_own_purpose(self):
        self.fake(read_resp(kind="new_work", order_id="", question="",
                            fields={"work_type": "реферат", "topic": "История России"}))
        result = self.run_read()
        self.assertEqual(result.kind, reader.NEW_WORK)
        self.assertEqual(len(self.calls), 1)
        call = self.calls[0]
        self.assertEqual((call["tool_choice"], call["purpose"]), ("required", "read"))
        self.assertEqual([t["function"]["name"] for t in call["tools"]], [reader.TOOL_NAME])

    def test_failure_or_text_answer_gives_none(self):
        self.fake(RuntimeError("provider down"))
        with self.assertLogs("bot.agent", level="WARNING"):
            self.assertIsNone(self.run_read())
        self.fake(text_resp("Это новая работа"))
        with self.assertLogs("bot.agent", level="WARNING"):
            self.assertIsNone(self.run_read())


class FileOnly(ReadCall):
    """Реальная модель 2026-12-17 по голому файлу записывала methodics («нет», «прислан файл metod.pdf»)."""

    def run_with(self, text, fields):
        self.fake(read_resp(kind="details", order_id="C", question="", fields=fields))
        session = {"order_id": "C", "status": "collecting", "messages": [{"role": "user", "content": text}]}
        return asyncio.run(agent._read_message("irina", 4242, session, [COURSE], "t1"))

    def test_file_alone_never_fills_methodics(self):
        r = self.run_with("[Клиент прислал файл: metod.pdf]", {"methodics": "методичка в файле metod.pdf",
                                                                "page_count": 20})
        self.assertEqual(r.fields, {"page_count": 20})
        r = self.run_with("[Клиент прислал файл: a.pdf]\n[Клиент прислал файл: b.docx]", {"methodics": "нет"})
        self.assertEqual(r.fields, {})

    def test_file_with_words_still_can(self):
        r = self.run_with("вот методичка [Клиент прислал файл: metod.pdf]", {"methodics": "есть, в файле metod.pdf"})
        self.assertEqual(r.fields, {"methodics": "есть, в файле metod.pdf"})


class SubjectIsNotTopic(FileOnly):
    """Реальная модель 2026-12-17: «реферат по истории нужен» → topic «история», вопрос о теме пропускался."""

    def test_subject_alone_moves_to_work_type(self):
        r = self.run_with("реферат по истории нужен", {"work_type": "реферат", "topic": "история"})
        self.assertEqual(r.fields, {"work_type": "реферат по истории"})
        r = self.run_with("Ещё нужен реферат по истории России, отдельным заказом",
                          {"work_type": "реферат", "topic": "история России"})
        self.assertEqual(r.fields, {"work_type": "реферат по истории России"})
        r = self.run_with("курсовая по маркетингу", {"work_type": "курсовая по маркетингу", "topic": "Маркетинг"})
        self.assertEqual(r.fields, {"work_type": "курсовая по маркетингу"}, "предмет уже в виде работы — не дублируем")

    def test_real_topics_stay(self):
        cases = [
            ("курсовая по маркетингу, тема «Продвижение бренда в социальных сетях»",
             "Продвижение бренда в социальных сетях"),
            ("нужна курсовая по маркетингу в соцсетях", "Маркетинг в соцсетях"),
            ("реферат по истории, тема история России", "история России"),     # клиент сам назвал это темой
            ("реферат по Петру I", "Петр I"),
            ("история", "история"),                                          # ответ на вопрос о теме, без «по …»
            ("тема — реформы Петра I, по истории", "реформы Петра I"),
        ]
        for text, topic in cases:
            with self.subTest(text=text):
                r = self.run_with(text, {"topic": topic})
                self.assertEqual(r.fields.get("topic"), topic)


class OnlyBehindTheSwitch(unittest.TestCase):
    """Чтение встроено в ход только через сбор данных (#60, шаг 3), а он выключен по умолчанию;
    сами ходы с включённым — tests/test_collect_turn.py."""

    def test_process_message_reads_only_through_the_collect_turn(self):
        import inspect
        source = inspect.getsource(agent._process_message)
        self.assertNotIn("_read_message(", source)
        self.assertIn("if COLLECT_HANDLER and", source)

    def test_switch_is_off_unless_set(self):
        import os
        if "COLLECT_HANDLER" in os.environ:
            self.skipTest("COLLECT_HANDLER задан в окружении")
        self.assertFalse(agent.COLLECT_HANDLER)


if __name__ == "__main__":
    unittest.main()
