"""Офлайн-тест фильтра не-клиентов в bot/userbot.py (issues.md #31).

Служебный аккаунт Telegram (777000) и боты не должны попадать в agent: иначе бот
отвечает уведомлению о входе, создаёт пустую сессию и отправляет код входа провайдеру LLM.

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import userbot  # noqa: E402


class FakeEvent:
    def __init__(self, chat_id, sender_id=None, chat=None, chat_error=False):
        self.chat_id = chat_id
        self.sender_id = chat_id if sender_id is None else sender_id
        self._chat = chat
        self._chat_error = chat_error

    async def get_chat(self):
        if self._chat_error:
            raise ConnectionError("offline")
        return self._chat


def _check(event) -> bool:
    return asyncio.run(userbot.is_not_a_client(event))


class NonClientFilter(unittest.TestCase):
    def test_telegram_service_account_is_skipped(self):
        self.assertTrue(_check(FakeEvent(777000, chat=SimpleNamespace(bot=False))))

    def test_service_account_skipped_without_fetching_chat(self):
        self.assertTrue(_check(FakeEvent(777000, chat_error=True)))

    def test_bot_is_skipped(self):
        self.assertTrue(_check(FakeEvent(123456, chat=SimpleNamespace(bot=True))))

    def test_regular_user_passes(self):
        self.assertFalse(_check(FakeEvent(100000001, chat=SimpleNamespace(bot=False))))

    def test_chat_without_bot_attribute_passes(self):
        self.assertFalse(_check(FakeEvent(100000001, chat=SimpleNamespace())))

    def test_get_chat_failure_does_not_drop_client(self):
        self.assertFalse(_check(FakeEvent(100000001, chat_error=True)))


if __name__ == "__main__":
    unittest.main()
