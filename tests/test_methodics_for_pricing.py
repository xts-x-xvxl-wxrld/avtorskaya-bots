"""Офлайн-тесты issues.md #34: поле methodics нужно только расчёту цены (правила 23-28 в bot/pricing.py).
Присланный файл сам по себе — не методичка: голое имя файла в methodics не записывается ни чат-моделью
(update_order), ни экстрактором, а ручная сверка цены по методичке/пожеланиям видна админу на карточке.

Исходный провал: клиент прислал пример, чужую презентацию и бизнес-план, а methodics стал списком
всех имён файлов — calculate_price потребовал «сверить методичку», которой не было.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db  # noqa: E402
from test_multi_order_scheduler import COURSE, Base  # noqa: E402

BARE_NAMES = (
    "metod.pdf",
    " ВКР.docx ",
    "пример_одногруппника.pdf, бизнес-план.docx, презентация история.pptx",
    "a.pdf и b.pptx",
    "скан.jpg; правки.docx.",
)
CLIENT_ANSWERS = (
    "есть, в файле metod.pdf",
    "Методичка ВКР 2026.pdf",
    "задание в файле task.docx",
    "объём 60 страниц, не меньше 25 источников",
    "нет",
    "Нет.",
)


class BareFileNamesAreNotMethodics(unittest.TestCase):
    def test_extractor_drops_bare_file_names(self):
        for value in BARE_NAMES:
            self.assertEqual(agent._sanitize_extracted({"methodics": value}), {}, value)

    def test_extractor_keeps_what_the_client_said(self):
        for value in CLIENT_ANSWERS:
            self.assertEqual(agent._sanitize_extracted({"methodics": value}), {"methodics": value.strip()}, value)

    def test_chat_model_update_order_is_refused_and_told_to_ask(self):
        collected = {"work_type": "курсовая"}
        result = agent._tool_update_order(collected, {"methodics": "пример.pdf, бизнес-план.docx", "topic": "Маркетинг"})
        self.assertEqual(collected, {"work_type": "курсовая", "topic": "Маркетинг"})
        self.assertEqual(list(result["not_saved"]), ["methodics"])
        self.assertIn("есть ли среди них методичка", result["note"])

    def test_chat_model_update_order_keeps_a_real_answer(self):
        collected = {}
        agent._tool_update_order(collected, {"methodics": "есть, в файле metod.pdf"})
        self.assertEqual(collected, {"methodics": "есть, в файле metod.pdf"})

    def test_file_names_only_mean_no_manual_price_check(self):
        # связка с bot/pricing.py: комментарий «сверьте методичку» появляется только с настоящим ответом
        def comments(methodics):
            collected = {**COURSE, "originality": "70%", "deadline": "2099-01-01", "wishes": "нет"}
            agent._tool_update_order(collected, {"methodics": methodics})
            return " ".join(agent.calculate_price(**agent._price_kwargs(collected))["comments"])
        self.assertNotIn("методическ", comments("пример.pdf, бизнес-план.docx"))
        self.assertIn("методическ", comments("есть, в файле metod.pdf"))


class PromptRules(unittest.TestCase):
    def test_chat_prompt_no_longer_files_every_file_as_methodics(self):
        prompt = agent._static_system_prompt()
        self.assertNotIn("зафиксируй это через update_order в поле methodics", prompt)
        self.assertIn("имя файла в methodics не записывай", prompt)
        self.assertIn("есть ли\n  среди них методичка или задание", prompt)
        self.assertIn("Если там указан объём или\n   оригинальность — подскажите", prompt)

    def test_extractor_prompt_needs_the_clients_word(self):
        self.assertIn("голое имя файла не записывай", agent._EXTRACTOR_SYSTEM)
        self.assertNotIn("если из переписки ясно, что это методичка", agent._EXTRACTOR_SYSTEM)


class PriceCheckLineOnAdminCard(Base):
    def card(self, collected, role):
        self.order("A", {**COURSE, **collected}, "awaiting_prepayment", price=7000)
        return control_bot._format_order(db.get_order("A"), role)

    def test_admin_sees_methodics_and_wishes_checks(self):
        admin = self.card({"methodics": "есть, в файле metod.pdf", "wishes": "больше практики"}, "admin")
        self.assertIn("⚠️ Есть методичка — сверьте её требования", admin)
        self.assertIn("⚠️ Есть пожелания — проверьте, не влияют ли они на цену", admin)

    def test_writer_never_sees_price_checks(self):
        worker = self.card({"methodics": "есть, в файле metod.pdf", "wishes": "больше практики"}, "worker")
        self.assertNotIn("⚠️ Есть", worker)
        self.assertNotIn("цен", worker)

    def test_volume_is_on_both_cards(self):
        """#118: исполнитель не видел, сколько страниц писать."""
        for role in ("admin", "worker"):
            self.assertIn("объём (страниц): 25", self.card({"page_count": "25"}, role))
        self.assertIn("объём (слайдов): 12", self.card({"slide_count": "12"}, "worker"))

    def test_no_check_when_client_said_no(self):
        for no in ("нет", "Нет.", "без методички", ""):
            admin = self.card({"methodics": no, "wishes": no}, "admin")
            self.assertNotIn("⚠️ Есть", admin, repr(no))

    def test_check_shows_even_before_a_price_exists(self):
        self.order("A", {**COURSE, "methodics": "есть, в файле metod.pdf"}, "collecting")
        admin = control_bot._format_order(db.get_order("A"), "admin")
        self.assertIn("⚠️ Есть методичка", admin)
        self.assertNotIn("💰", admin)


if __name__ == "__main__":
    unittest.main()
