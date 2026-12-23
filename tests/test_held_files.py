"""Офлайн-тесты: файл клиента не привязывается к заказу, пока Ирина спрашивает, к какому заказу он
(issues.md #55). Стенд — MultiHarness из test_multi_order_agent (модель подменена скриптом, БД временная).

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, MultiHarness  # noqa: E402
from test_tool_skip_guards import FakeEvent, text_resp, tool_resp  # noqa: E402

ASK = "Спасибо! Это презентация для текущего диплома или отдельная работа?"


class HeldFiles(MultiHarness):
    def setUp(self):
        super().setUp()
        self.upload_dir = Path(self._tmp.name) / "uploads"
        self.chat_dir = self.upload_dir / "irina" / str(CHAT)
        self.chat_dir.mkdir(parents=True)
        self.order("A", COURSE, "in_progress", focus="A", price=10000, prepaid_amount=5000, claimed_by=11)

    def upload(self, name="prezentaciya.pptx") -> str:
        path = self.chat_dir / name
        path.write_bytes(b"x")
        return str(path)

    async def turn(self, text, *responses, files=None):
        self.script = list(responses)
        await agent._process_message("irina", "Ирина", FakeEvent(), text, files)
        return db.get_session("irina", CHAT)

    def files_of(self, order_id):
        from bot import control_bot
        with mock.patch.object(agent, "UPLOADS_DIR", self.upload_dir):
            return {Path(f).name for f in control_bot._uploaded_files("irina", CHAT, None, order_id)}

    async def test_file_is_held_while_irina_asks_which_order(self):
        path = self.upload()
        await self.turn("Вот ещё файл", text_resp(ASK), files=[path])
        self.assertEqual(db.file_order_tags("irina", CHAT), {path: agent.HELD_FILE_TAG})
        self.assertEqual(self.files_of("A"), set(), "исполнитель диплома не получает файл, пока клиент не ответил")

    async def test_separate_work_answer_moves_the_file_to_the_new_order(self):
        path = self.upload()
        await self.turn("Вот ещё файл", text_resp(ASK), files=[path])
        session = await self.turn("Отдельная работа", tool_resp("start_new_order"),
                                  text_resp("Поняла! Какая это работа и на какую тему?"))
        new_order = session["order_id"]
        self.assertNotEqual(new_order, "A")
        self.assertEqual(db.file_order_tags("irina", CHAT), {path: new_order})
        self.assertEqual(self.files_of("A"), set())
        self.assertEqual(self.files_of(new_order), {"prezentaciya.pptx"})

    async def test_answer_for_the_current_order_gives_it_the_file(self):
        path = self.upload()
        await self.turn("Вот ещё файл", text_resp(ASK), files=[path])
        await self.turn("Это к диплому", text_resp("Поняла, передам исполнителю."))
        self.assertEqual(db.file_order_tags("irina", CHAT), {path: "A"})
        self.assertEqual(self.files_of("A"), {"prezentaciya.pptx"})

    async def test_file_stays_held_while_the_question_is_repeated(self):
        path = self.upload()
        await self.turn("Вот ещё файл", text_resp(ASK), files=[path])
        await self.turn("Не знаю", text_resp("Подскажите, пожалуйста: к какому заказу относится файл?"))
        self.assertEqual(db.file_order_tags("irina", CHAT), {path: agent.HELD_FILE_TAG})

    async def test_files_are_tagged_at_once_when_nobody_asks(self):
        path = self.upload("metodichka.pdf")
        await self.turn("Вот методичка к диплому", text_resp("Спасибо, передам исполнителю."), files=[path])
        self.assertEqual(db.file_order_tags("irina", CHAT), {path: "A"})

    async def test_a_held_file_and_a_new_file_both_go_to_the_answered_order(self):
        first = self.upload()
        await self.turn("Вот файл", text_resp(ASK), files=[first])
        second = self.upload("zadanie.docx")
        await self.turn("К диплому, и вот ещё задание", text_resp("Спасибо, передам."), files=[second])
        self.assertEqual(db.file_order_tags("irina", CHAT), {first: "A", second: "A"})


class WhichOrderQuestion(unittest.TestCase):
    def test_questions_about_which_order(self):
        for text in (
            ASK,
            "К какому заказу относится этот файл?",
            "Подскажите, это для какой работы?",
            "Это для курсовой или для нового заказа?",
            "Файл к текущему заказу или это другая работа?",
            "Это задание по прошлой работе или по новой?",
        ):
            with self.subTest(text=text):
                self.assertTrue(agent._asks_which_order(text))

    def test_other_replies(self):
        for text in (
            None,
            "",
            "Спасибо, передам исполнителю.",
            "Какой срок сдачи?",
            "Отдельная работа будет стоить дороже.",    # не вопрос
            "Работу уже передали исполнителю. Есть ещё вопросы?",
        ):
            with self.subTest(text=text):
                self.assertFalse(agent._asks_which_order(text))


if __name__ == "__main__":
    unittest.main()
