"""Офлайн-тесты: Ирина читает методичку из файла и сверяет её с клиентом (issues.md #45). Целые ходы
через настоящий _process_message. «Модель» — скрипт ответов: сначала чтение файла (describe_file), потом
разбор сообщения (#60) и, если нужно, ответ модели.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db, methodics, phrases, reader  # noqa: E402
from test_collect_turn import FAR, CollectHarness, read  # noqa: E402
from test_methodics import make_docx, make_empty_pdf  # noqa: E402
from test_multi_order_agent import CHAT, MultiHarness  # noqa: E402
from test_tool_skip_guards import FakeEvent, text_resp, tool_resp  # noqa: E402

ESSAY = {"work_type": "Эссе", "topic": "Социальные сети и одиночество", "deadline": FAR}
SECRET = "Требования кафедры социологии номер 4417"     # фраза из файла — проверяем, куда она уходит
SUMMARY = "Эссе по социологии, 6–7 стр., оригинальность от 70%, не менее 10 источников"
OFFER_ORIGINALITY = methodics.offer_question("originality", 70)
OFFER_PAGES = methodics.offer_question("page_count", [6, 7])


def describe(kind="requirements", **fields):
    return tool_resp("describe_file", {"kind": kind, "summary": SUMMARY if kind == "requirements" else "Пример эссе",
                                       **fields})


REQUIREMENTS = dict(page_min=6, page_max=7, originality=70)


class FileTurns(CollectHarness):
    def setUp(self):
        super().setUp()
        self.uploads = Path(self._tmp.name) / "uploads"
        self.uploads.mkdir()

    def seed(self, collected=None, asked="originality"):
        self.order("E", dict(collected or ESSAY), "collecting", focus="E", history=[
            {"role": "user", "content": "Нужно эссе", "order": "E"},
            {"role": "assistant", "content": phrases.ask(asked, "Эссе"), "order": "E", "asked": asked},
        ])

    def methodics_file(self, name="metodichka.docx"):
        return make_docx(self.uploads / name, [SECRET, "Объём работы 6–7 страниц", "Оригинальность не ниже 70%",
                                               "Не менее 10 источников"])

    def kinds(self):
        return ["file" if m[0]["content"] == methodics.SYSTEM else kind
                for m, kind in zip(self.seen_messages, super().kinds())]

    async def turn(self, text, *responses, files=None):
        self.script = list(responses)
        self.seen_messages.clear()
        event = FakeEvent()
        if files:
            notes = "\n".join(f"[Клиент прислал файл: {Path(f).name}]" for f in files)
            text = f"{text}\n{notes}" if text else notes
        await agent._process_message("irina", "Ирина", event, text, files)
        return event, db.get_session("irina", CHAT)

    async def test_methodics_is_summarised_and_its_originality_offered(self):
        self.seed()
        path = self.methodics_file()
        event, session = await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER),
                                         files=[path])
        self.assertEqual(self.kinds(), ["file", "read"])
        self.assertEqual(self.reply(event), f"Спасибо, методичку посмотрела. {OFFER_ORIGINALITY}")
        self.assertEqual(session["collected"]["methodics"], f"metodichka.docx: {SUMMARY}")
        self.assertNotIn("originality", session["collected"], "число из файла без согласия не записано")
        self.assertNotIn("page_count", session["collected"])
        last = session["messages"][-1]
        self.assertEqual(last["file_offer"], {"originality": "70%"})
        self.assertNotIn("asked", last, "предложение не идёт в счёт вопросов до передачи человеку")
        self.assertEqual(session["messages"][-2]["file_hints"], {"page_count": [6, 7], "originality": 70})

    async def test_yes_records_the_offered_numbers_one_by_one(self):
        self.seed()
        await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER), files=[self.methodics_file()])
        event, session = await self.turn("Да", read(reader.OTHER))
        self.assertEqual(session["collected"]["originality"], "70%")
        text = self.reply(event)
        self.assertIn(text.split("!")[0], phrases.ACKS)
        self.assertTrue(text.endswith(OFFER_PAGES))
        self.assertEqual(session["messages"][-1]["file_offer"], {"page_count": "7"})

        event, session = await self.turn("да, верно", read(reader.OTHER))
        self.assertEqual(session["collected"]["page_count"], "7", "из диапазона — верхняя граница")
        self.assertTrue(self.reply(event).endswith(phrases.ask("wishes", "Эссе", 0)),
                        "про методичку уже не спрашиваем — она прочитана")

    async def test_longer_yes_and_no_with_words(self):
        for answer, expected in (("да, всё верно", "70%"), ("Хорошо, давайте так", "70%"),
                                 ("нет, не уверена", None), ("да не, не надо", None)):
            with self.subTest(answer=answer):
                db.DB_PATH.unlink(missing_ok=True)
                self.seed()
                await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER),
                                files=[self.methodics_file()])
                _, session = await self.turn(answer, read(reader.OTHER), text_resp("Поняла"))
                self.assertEqual(session["collected"].get("originality"), expected)

    async def test_bare_file_name_from_the_reader_is_replaced_by_the_summary(self):
        self.seed()
        path = self.methodics_file("Методичка_эссе.docx")
        _, session = await self.turn("Вот методичка", describe(**REQUIREMENTS),
                                     read(reader.OTHER, {"methodics": "Методичка_эссе.docx"}), files=[path])
        self.assertEqual(session["collected"]["methodics"], f"Методичка_эссе.docx: {SUMMARY}")

    async def test_reader_retelling_of_the_file_note_is_not_kept(self):
        self.seed()
        _, session = await self.turn("Вот методичка", describe(**REQUIREMENTS),
                                     read(reader.OTHER, {"methodics": "Клиент прислал файл metodichka.docx"}),
                                     files=[self.methodics_file()])
        self.assertEqual(session["collected"]["methodics"], f"metodichka.docx: {SUMMARY}")

    async def test_own_number_instead_of_the_offer_is_recorded(self):
        self.seed()
        await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER), files=[self.methodics_file()])
        event, session = await self.turn("Нет, нужно 80%", read(reader.DETAILS, {"originality": "80%"}, "E"))
        self.assertEqual(session["collected"]["originality"], "80%")
        self.assertTrue(self.reply(event).endswith(OFFER_PAGES), "80% выше требования — не расхождение")

    async def test_client_number_that_differs_is_questioned_once_and_kept_on_yes(self):
        self.seed(dict(ESSAY, originality="70%", page_count="10"), asked="methodics")
        event, session = await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER),
                                         files=[self.methodics_file()])
        self.assertEqual(self.reply(event), "Спасибо, методичку посмотрела. "
                         + methodics.mismatch_question("page_count", "10", [6, 7]))
        self.assertEqual(session["messages"][-1]["file_mismatch"], "page_count")
        self.assertNotIn("asked", session["messages"][-1])

        event, session = await self.turn("Да, нужно 10", read(reader.OTHER))
        self.assertEqual(session["collected"]["page_count"], "10", "ответ клиента записан")
        self.assertTrue(self.reply(event).endswith(phrases.ask("wishes", "Эссе", 0)), "второй раз не переспрашиваем")

    async def test_no_to_the_mismatch_takes_the_methodics_number(self):
        self.seed(dict(ESSAY, originality="70%", page_count="10"), asked="methodics")
        await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER), files=[self.methodics_file()])
        event, session = await self.turn("Нет", read(reader.OTHER))
        self.assertEqual(session["collected"]["page_count"], "7")

    async def test_mismatch_is_asked_before_the_price(self):
        self.seed(dict(ESSAY, originality="50%", page_count="7", wishes="нет", referral="нет"), asked="methodics")
        event, session = await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER),
                                         files=[self.methodics_file()])
        self.assertEqual(self.kinds(), ["file", "read"], "цену не считаем, пока не уточнили")
        self.assertIn("оригинальность 50%", self.reply(event))
        self.assertEqual(session["status"], "collecting")

    async def test_reader_number_taken_from_the_summary_is_not_recorded(self):
        self.seed()
        await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER), files=[self.methodics_file()])
        event, session = await self.turn(
            "70% подойдёт", read(reader.DETAILS, {"originality": "70%", "page_count": "7"}, "E"))
        self.assertEqual(session["collected"]["originality"], "70%")
        self.assertNotIn("page_count", session["collected"], "7 клиент не называл — сначала спросить")
        self.assertTrue(self.reply(event).endswith(OFFER_PAGES))

    async def test_other_file_is_not_methodics(self):
        self.seed()
        path = make_docx(self.uploads / "primer.docx", ["Введение. Социальные сети стали частью жизни " * 3])
        event, session = await self.turn("Вот пример", describe("other", page_min=20), read(reader.OTHER),
                                         text_resp("Спасибо, пример получила"), files=[path])
        self.assertEqual(self.kinds(), ["file", "read", "write"])
        self.assertNotIn("methodics", session["collected"])
        self.assertNotIn("file_hints", session["messages"][-2])
        self.assertTrue(self.reply(event).endswith(phrases.ask("originality", "Эссе", 1)))

    async def test_scan_without_text_costs_no_call(self):
        self.seed()
        path = make_empty_pdf(self.uploads / "scan.pdf")
        await self.turn("", read(reader.OTHER), text_resp("Спасибо, файл получила"), files=[path])
        self.assertNotIn("file", self.kinds())

    async def test_file_text_goes_only_to_the_file_call(self):
        self.seed()
        event, session = await self.turn("Вот методичка", describe(**REQUIREMENTS), read(reader.OTHER),
                                         files=[self.methodics_file()])
        file_call, read_call = self.seen_messages
        self.assertIn(SECRET, file_call[1]["content"])
        self.assertNotIn(SECRET, str(read_call))
        self.assertNotIn(SECRET, str(session["messages"]))
        self.assertNotIn(SECRET, str(session["collected"]))

    async def test_switched_off_reads_nothing(self):
        agent.FILE_READING = False
        self.addCleanup(setattr, agent, "FILE_READING", True)
        self.seed()
        event, session = await self.turn("Вот методичка", read(reader.OTHER), text_resp("Спасибо, получила"),
                                         files=[self.methodics_file()])
        self.assertNotIn("file", self.kinds())
        self.assertNotIn("methodics", session["collected"])

    async def test_failed_file_call_leaves_the_turn_as_before(self):
        self.seed()
        event, session = await self.turn("Вот методичка", text_resp("не инструмент"), read(reader.OTHER),
                                         text_resp("Спасибо, получила"), files=[self.methodics_file()])
        self.assertNotIn("methodics", session["collected"])
        self.assertTrue(self.reply(event).endswith(phrases.ask("originality", "Эссе", 1)))

    async def test_file_for_a_paid_order_without_words_is_not_read(self):
        self.order("P", dict(ESSAY, originality="70%", page_count="7"), "in_progress", focus="P",
                   price=1400, prepaid_amount=700, claimed_by=11)
        event, _ = await self.turn("", read(reader.OTHER), text_resp("Спасибо, передам исполнителю"),
                                   files=[self.methodics_file()])
        self.assertNotIn("file", self.kinds())
        self.assertEqual(event.sent, ["Спасибо, передам исполнителю"])


class OldLoop(MultiHarness):
    """COLLECT_HANDLER выключен: краткое содержание всё равно в methodics, модель видит его в состоянии."""

    async def test_summary_reaches_the_order_and_the_state_block(self):
        self.order("E", dict(ESSAY), "collecting", focus="E")
        uploads = Path(self._tmp.name) / "uploads"
        uploads.mkdir()
        path = make_docx(uploads / "metodichka.docx", [SECRET, "Объём работы 6–7 страниц", "Оригинальность от 70%"])
        self.script = [describe(**REQUIREMENTS), text_resp(OFFER_ORIGINALITY)]
        event = FakeEvent()
        await agent._process_message("irina", "Ирина", event, "Вот методичка\n[Клиент прислал файл: metodichka.docx]",
                                     [path])
        session = db.get_session("irina", CHAT)
        self.assertEqual(session["collected"]["methodics"], f"metodichka.docx: {SUMMARY}")
        self.assertNotIn("originality", session["collected"])
        self.assertIn(SUMMARY, self.seen_messages[-1][-1]["content"])
        self.assertNotIn(SECRET, str(self.seen_messages[-1]))
        self.assertIn("Методичку или задание из файла система читает сама", self.seen_messages[-1][0]["content"])


if __name__ == "__main__":
    unittest.main()
