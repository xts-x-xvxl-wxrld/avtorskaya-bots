"""Офлайн-тест правила «не копируй свои прежние сообщения» (issues.md #54).

Модель дословно повторяла свои старые ответы из истории, в том числе ошибочные
(«…оформить второй параллельно нельзя» через две недели). Правило стоит в статическом
системном промпте: он один для всех чатов, кеш провайдера не ломается.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent  # noqa: E402


class NoCopyRuleTest(unittest.TestCase):
    def test_rule_in_static_prompt(self):
        prompt = agent._static_system_prompt()
        self.assertIn("Не копируй свои прежние сообщения из переписки", prompt)
        self.assertIn("исходя из текущего состояния заказа", prompt)

    def test_prompt_stays_static(self):
        # Правило не должно тянуть в промпт ничего меняющегося от хода к ходу.
        self.assertEqual(agent._static_system_prompt(), agent._static_system_prompt())


if __name__ == "__main__":
    unittest.main()
