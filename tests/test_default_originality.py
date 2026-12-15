"""Офлайн-тесты issues.md #32: клиент не знает, какая нужна оригинальность, а модель говорит, что выбрала
её сама («Хорошо, поставлю стандартный уровень оригинальности»). Теперь — правило в промпте и проверка
ответа кодом (bot/agent.py: _claims_default_originality, цикл _process_message): один повтор с подсказкой,
дальше только событие в лог.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent  # noqa: E402
from test_tool_skip_guards import FULL, GuardHarness, text_resp, tool_resp  # noqa: E402

LIVE_CLAIM = "Хорошо, поставлю стандартный уровень оригинальности. Есть ли методические указания?"
NO_ORIGINALITY = {k: v for k, v in FULL.items() if k != "originality"}


class ClaimDetection(unittest.TestCase):
    def test_claims(self):
        for text in (LIVE_CLAIM, "Тогда возьмём стандартную оригинальность.",
                     "Значит, ориентируемся на стандартный уровень", "Укажу стандартные 70%"):
            with self.subTest(text):
                self.assertTrue(agent._claims_default_originality(text))

    def test_not_claims(self):
        for text in ("Стандартный уровень — 70-80%, подойдёт?",
                     "Можем ориентироваться на стандартный уровень, подойдёт?",
                     "Обычно стандартная оригинальность указана в методичке. Уточните, пожалуйста?",
                     "Требуемый процент обычно называет научный руководитель — уточните, пожалуйста",
                     "Поставлю задачу исполнителю сегодня же"):
            with self.subTest(text):
                self.assertFalse(agent._claims_default_originality(text))

    def test_prompt_rule(self):
        prompt = agent._static_system_prompt()
        self.assertIn("не выбирай значение за него и не говори, что ставишь", prompt)
        self.assertIn("только после явного согласия клиента", prompt)


class OriginalityFlow(GuardHarness):
    async def test_claim_is_retried_once(self):
        self.seed("collecting", collected=NO_ORIGINALITY, price=None, prepaid_amount=None)
        fixed = "Обычно нужный процент указан в методичке или его называет руководитель — уточните, пожалуйста?"
        event, session = await self.run_turn("не знаю, наверное не проверяют", text_resp(LIVE_CLAIM), text_resp(fixed))
        self.assertEqual(len(self.calls), 2)
        self.assertIn("перепиши ответ", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [fixed])
        self.assertNotIn("originality", session["collected"])
        self.assertEqual([e["event"] for e in self.events()], ["originality_nudge"])

    async def test_repeated_claim_is_logged_and_sent(self):
        self.seed("collecting", collected=NO_ORIGINALITY, price=None, prepaid_amount=None)
        event, _ = await self.run_turn("не знаю", text_resp(LIVE_CLAIM), text_resp(LIVE_CLAIM))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(event.sent, [LIVE_CLAIM])
        self.assertEqual([e["event"] for e in self.events()], ["originality_nudge", "originality_nudge_ignored"])

    async def test_question_proposal_goes_through(self):
        self.seed("collecting", collected=NO_ORIGINALITY, price=None, prepaid_amount=None)
        text = "Можем ориентироваться на стандартный уровень, 70%, подойдёт?"
        event, _ = await self.run_turn("не знаю", text_resp(text))
        self.assertEqual(event.sent, [text])
        self.assertEqual(self.events(), [])

    async def test_no_check_once_the_client_named_it(self):
        self.seed("collecting", collected=NO_ORIGINALITY, price=None, prepaid_amount=None)
        text = "Хорошо, ставим стандартный уровень, 70%, как Вы сказали. Есть ли методичка?"
        event, session = await self.run_turn(
            "давайте 70%", tool_resp("update_order", {"originality": "70%"}), text_resp(text))
        self.assertEqual(event.sent, [text])
        self.assertEqual(session["collected"]["originality"], "70%")
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    unittest.main()
