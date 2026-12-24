"""issues.md #82: цену Ирина называет утвердительно («Стоимость реферата — 4500 ₽»), без «Подходит?».
Вопрос шёл из инструкций модели — проверяем, что ни одна из них его больше не требует."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent  # noqa: E402

FIRM = "Цену называй утвердительно"


def save_order_description() -> str:
    return next(t["function"]["description"] for t in agent.TOOLS if t["function"]["name"] == "save_order")


class FirmPrice(unittest.TestCase):
    def test_quoted_stage_says_state_the_price(self):
        block = agent._state_block("Ирина", True, {}, "quoted", "irina", 4242)
        self.assertIn(FIRM, block)
        self.assertNotIn("подходит ли клиенту", block)

    def test_save_order_does_not_ask(self):
        desc = save_order_description()
        self.assertNotIn("спроси клиента, подходит ли", desc)
        self.assertIn("утвердительно", desc)

    def test_system_prompt_has_the_tone_rule(self):
        self.assertIn(FIRM, agent._static_system_prompt())

    def test_tone_guide_matches(self):
        guide = (Path(__file__).resolve().parent.parent / "config" / "tone_guide.md").read_text(encoding="utf-8")
        self.assertIn(FIRM, guide)
        self.assertNotIn("₽. Подходит?»", guide)


if __name__ == "__main__":
    unittest.main()
