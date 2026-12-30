"""Старые открытые записи журнала, проверенные заново (issues.md #137): срок и тема из файла (#65), файл «передам» (#105),
оригинальность больше 100%, незаконченный ответ в боте команды, свой текст клиенту и ответ исполнителя (#112).

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db, methodics, one_loop  # noqa: E402
from test_client_files import Files, describe  # noqa: E402
from test_one_loop import COURSE, act, says  # noqa: E402
from test_team_settings import ADMIN, ORDER, WRITER, TeamBase  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402

CUSTOM = "Отчёт об антиплагиате во втором файле"


class TopicAndDeadlineFromTheFile(Files):
    async def test_she_sees_both(self):
        """«В задании не вижу срока», а он там был: чтец его не выписывал."""
        self.order("A", {"work_type": "реферат"}, "collecting", focus="A")
        await self.send("всё в файле", [self.docx()], describe(topic="Соцсети и подростки", deadline="14 февраля 2099 года"),
                        text_resp("Спасибо, посмотрела"), says())
        self.assertIn("тема: Соцсети и подростки; срок сдачи: 14 февраля 2099 года", self.now(1))

    def test_only_from_requirements(self):
        facts = methodics.parse("a.docx", {"kind": "other", "summary": "чужая работа", "topic": "Чужая тема", "deadline": "1 мая"})
        self.assertEqual((facts.topic, facts.deadline), ("", ""))


class Originality(unittest.TestCase):
    def test_more_than_a_hundred_is_refused(self):
        for value in ("150%", "150", "120 процентов", "150%, Антиплагиат.ВУЗ"):
            self.assertIn("100%", agent._value_problem("originality", value) or "", value)
        for value in ("100%", "70", "70%, Антиплагиат.ВУЗ", "без проверки", "от 60 до 70%", "80% по ГОСТ 7.32-2017"):
            self.assertIsNone(agent._value_problem("originality", value), value)


class FileNote(unittest.TestCase):
    def test_she_is_not_told_to_say_she_passes_it_on(self):
        """Подсказка велела обещать «передам», а проверка ответа такие слова не пускает (issues.md #127)."""
        for extra in ({"claimed_by": 5}, {}):
            note = one_loop.Turn._writer_note({"status": "in_progress", "collected": COURSE, **extra}, {})
            self.assertIn("учтёшь", note)
            self.assertNotIn("сполнител", note)
            self.assertIsNone(one_loop._HANDED_RE.search(note))


class UnfinishedAnswer(TeamBase):
    async def test_a_command_says_nothing_was_sent(self):
        """После /menu напечатанная причина доработки уходила в пустоту."""
        for kind in ("reject_delivery", "reject_reply", control_bot.CLIENT_TEXT_KIND, control_bot.ASK_TEXT_KIND, "add_writer"):
            db.set_pending_admin_input(ADMIN, kind, "1")
            event = await self.type_text("/menu")
            self.assertIsNone(db.get_pending_admin_input(ADMIN), kind)
            self.assertIn("ничего не отправлено", event.replies[0][0], kind)

    async def test_a_writer_too_but_not_a_stranger(self):
        db.set_pending_admin_input(WRITER, control_bot.RELEASE_REASON_KIND, ORDER)
        self.assertEqual(len((await self.type_text("/menu", WRITER)).replies), 1)
        db.set_pending_admin_input(999, "reject_delivery", ORDER)
        self.assertEqual((await self.type_text("/menu", 999)).replies, [])
        self.assertIsNone(db.get_pending_admin_input(999))

    async def test_a_command_without_a_question_is_quiet(self):
        self.assertEqual((await self.type_text("/menu")).replies, [])

    async def test_own_text_comes_back_after_a_rework(self):
        self.seed(claimed_by=WRITER, delivered_at="2026-11-27 10:00:00", client_delivery_text=CUSTOM)
        db.set_pending_admin_input(ADMIN, "reject_delivery", ORDER)
        event = await self.type_text("добавить выводы")
        self.assertIn(CUSTOM, event.replies[0][0])
        self.assertIsNone(db.get_order(ORDER)["client_delivery_text"])


class ReplyCard(unittest.TestCase):
    def warnings(self, text, paths=()):
        return control_bot._reply_warnings({"worker_reply_text": text, "worker_reply_paths": list(paths)})

    def test_contact(self):
        for text in ("Исправил, пишите @some_writer", "Готово, мой номер +7 900 000-00-00", "Скинул на a@b.ru"):
            self.assertIn("контакт", self.warnings(text), text)

    def test_missing_file(self):
        self.assertIn("файла нет", self.warnings("Исправленный вариант во вложении"))
        self.assertEqual(self.warnings("Исправленный вариант во вложении", ["/x/a.docx"]), "")

    def test_ordinary_answer(self):
        for text in (None, "", "Дополнил выводы, добавил 3 источника 2019-2023 годов"):
            self.assertEqual(self.warnings(text), "", text)


if __name__ == "__main__":
    unittest.main()
