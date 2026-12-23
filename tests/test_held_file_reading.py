"""Офлайн-тесты: файлы без слов, присланные, пока в фокусе сданный заказ, придерживаются и читаются в ходе,
который открывает для них новый заказ (issues.md #64, живая проверка 2026-12-23).

Раньше вопрос «Это методичка для новой работы?» не узнавался (#55), файлы сразу уходили к сданной курсовой,
а прочитать их было уже некому: без слов к оплаченному заказу файл не читается (#45), а в следующем ходу
файлов нет. Новое эссе оставалось без файлов, Ирина спрашивала то, что в них написано.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db, methodics, reader  # noqa: E402
from test_collect_turn import CollectHarness, read  # noqa: E402
from test_methodics import make_docx  # noqa: E402
from test_multi_order_agent import CHAT, COURSE  # noqa: E402
from test_tool_skip_guards import FakeEvent, text_resp, tool_resp  # noqa: E402

ASK = "Вижу, что Вы прислали файлы. Это методичка для новой работы?"     # дословно из живой проверки
# Дословно из повторной живой проверки 2026-12-23 (21:06): «-то» ломало проверку, файл ушёл к курсовой.
ASK_RETEST = ("Подскажите, пожалуйста, это по какому-то новому заказу или Вы хотели что-то уточнить "
              "по уже сданным работам?")
SUMMARY = "Эссе по социологии, 6–7 стр., оригинальность от 70%"
ESSAY = {"work_type": "Эссе", "topic": "Влияние социальных сетей на идентичность подростков"}


def describe(kind="requirements"):
    if kind == "requirements":
        return tool_resp("describe_file", {"kind": kind, "summary": SUMMARY, "page_min": 6, "page_max": 7,
                                           "originality": 70})
    return tool_resp("describe_file", {"kind": kind, "summary": "Задание: тема и срок"})


class HeldFileReading(CollectHarness):
    def setUp(self):
        super().setUp()
        self.upload_dir = Path(self._tmp.name) / "uploads"
        self.chat_dir = self.upload_dir / "irina" / str(CHAT)
        self.chat_dir.mkdir(parents=True)
        self.order("C", COURSE, "completed", focus="C", price=8190, prepaid_amount=8190, claimed_by=11)
        self.metodichka = make_docx(self.chat_dir / "Методичка_эссе.docx",
                                    ["Объём 6–7 страниц", "Оригинальность не ниже 70%", "Не менее 8 источников"])
        self.zadanie = make_docx(self.chat_dir / "Задание_преподавателя.docx",
                                 ["Тема эссе: влияние социальных сетей", "Срок сдачи: 28 декабря"])

    async def turn(self, text, *responses, files=None):
        self.script = list(responses)
        self.seen_messages.clear()
        event = FakeEvent()
        if files:
            notes = "\n".join(f"[Клиент прислал файл: {Path(f).name}]" for f in files)
            text = f"{text}\n{notes}" if text else notes
        await agent._process_message("irina", "Ирина", event, text, files)
        return event, db.get_session("irina", CHAT)

    def files_of(self, order_id):
        from bot import control_bot
        with mock.patch.object(agent, "UPLOADS_DIR", self.upload_dir):
            return {Path(f).name for f in control_bot._uploaded_files("irina", CHAT, None, order_id)}

    def file_calls(self):
        return sum(1 for m in self.seen_messages if m[0]["content"] == methodics.SYSTEM)

    async def bare_album(self, ask=ASK):
        return await self.turn("", read(reader.OTHER), text_resp(ask), files=[self.metodichka, self.zadanie])

    def test_live_question_counts_as_which_order(self):
        self.assertTrue(agent._asks_which_order(ASK))
        self.assertTrue(agent._asks_which_order("Это задание к новой работе?"))
        self.assertTrue(agent._asks_which_order("Файлы для другого заказа?"))
        self.assertTrue(agent._asks_which_order(ASK_RETEST))
        self.assertTrue(agent._asks_which_order("Это по какому-нибудь из Ваших заказов?"))
        self.assertTrue(agent._asks_which_order("Это для нового заказа или по прошлой работе?"))

    async def test_retest_question_holds_the_file_and_the_new_essay_gets_it(self):
        event, _ = await self.bare_album(ASK_RETEST)
        self.assertEqual(event.sent, [ASK_RETEST])
        self.assertEqual(set(db.file_order_tags("irina", CHAT).values()), {agent.HELD_FILE_TAG})
        event, session = await self.turn("Это для нового эссе", describe(), describe("other"),
                                         read(reader.NEW_WORK, {"work_type": "Эссе"}))
        new_order = session["order_id"]
        self.assertNotEqual(new_order, "C")
        self.assertEqual(self.file_calls(), 2, "методичка прочитана — Ирина не спросит, что в ней написано")
        self.assertEqual(session["collected"]["methodics"], f"Методичка_эссе.docx: {SUMMARY}")
        self.assertEqual(self.files_of(new_order), {"Методичка_эссе.docx", "Задание_преподавателя.docx"},
                         "исполнитель нового эссе получает методичку")
        self.assertEqual(self.files_of("C"), set())

    async def test_bare_album_is_held_and_not_given_to_the_delivered_order(self):
        event, _ = await self.bare_album()
        self.assertEqual(event.sent, [ASK])
        self.assertEqual(self.file_calls(), 0, "без слов к сданному заказу не читаем — ещё неизвестно, к чему файлы")
        self.assertEqual(set(db.file_order_tags("irina", CHAT).values()), {agent.HELD_FILE_TAG})
        self.assertEqual(self.files_of("C"), set(), "исполнитель курсовой не получает методичку нового эссе")

    async def test_answer_new_essay_reads_the_held_files_into_the_new_order(self):
        await self.bare_album()
        event, session = await self.turn("Это для нового эссе", describe(), describe("other"),
                                         read(reader.NEW_WORK, {"work_type": "Эссе"}))
        new_order = session["order_id"]
        self.assertNotEqual(new_order, "C")
        self.assertEqual(session["status"], "collecting")
        self.assertEqual(self.file_calls(), 2, "придержанные файлы прочитаны в ходе, где открылся заказ")
        self.assertEqual(session["collected"]["methodics"], f"Методичка_эссе.docx: {SUMMARY}")
        self.assertEqual(self.files_of(new_order), {"Методичка_эссе.docx", "Задание_преподавателя.docx"})
        self.assertEqual(self.files_of("C"), set())

    async def test_held_files_are_offered_once_the_topic_is_known(self):
        await self.bare_album()
        await self.turn("Это для нового эссе", describe(), describe("other"),
                        read(reader.NEW_WORK, {"work_type": "Эссе"}))
        event, session = await self.turn(
            "Тема — влияние социальных сетей на идентичность подростков, срок 28 декабря",
            read(reader.DETAILS, {"topic": ESSAY["topic"], "deadline": "2030-12-28"}, session_order(self)))
        self.assertEqual(self.file_calls(), 0, "уже прочитанные файлы второй раз не читаем")
        self.assertTrue(event.sent[0].endswith(methodics.offer_question("originality", 70)),
                        "оригинальность из методички предложена, а не спрошена")

    async def test_answer_for_the_delivered_order_gives_it_the_files(self):
        await self.bare_album()
        event, _ = await self.turn("Это к курсовой", describe(), describe("other"), read(reader.OTHER),
                                   text_resp("Поняла, передам исполнителю."))
        self.assertEqual(self.files_of("C"), {"Методичка_эссе.docx", "Задание_преподавателя.docx"})


def session_order(test) -> str:
    return db.get_session("irina", CHAT)["order_id"]


if __name__ == "__main__":
    unittest.main()
