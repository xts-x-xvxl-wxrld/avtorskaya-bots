"""Офлайн-тест защиты run_persona от незалогиненной сессии под systemd (bot/userbot.py).

Без терминала client.start() на не залогиненной сессии падает на input(), а внешний
цикл повторяет попытку каждые 5 с и каждый раз заказывает новый код входа у Telegram.
Теперь без tty процесс проверяет сессию один раз и выходит с кодом EXIT_NOT_LOGGED_IN.

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import userbot  # noqa: E402


class _StopLoop(BaseException):
    """Выводит run_persona из бесконечного цикла: BaseException не ловится его `except Exception`."""


class FakeClient:
    """Повторяет форму настоящего TelegramClient: connect()/is_user_authorized() — корутины
    (их нужно прогнать через client.loop), а start() — синхронный. Фейк с синхронными
    connect/is_user_authorized раньше скрыл баг: в бою проверка не срабатывала вовсе."""
    authorized = False

    def __init__(self, *args, **kwargs):
        self.calls = []
        self.loop = asyncio.new_event_loop()

    def on(self, event):
        return lambda handler: handler

    async def connect(self):
        self.calls.append("connect")

    async def is_user_authorized(self):
        return self.authorized

    def start(self, **kwargs):
        self.calls.append("start")
        raise _StopLoop


class RunPersonaLoginGuard(unittest.TestCase):
    def _run(self, *, tty: bool, authorized: bool):
        created = []

        class Client(FakeClient):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.authorized = authorized
                created.append(self)
                self_test.addCleanup(self.loop.close)

        self_test = self

        env = {"API_ID": "1", "API_HASH": "x", "TEST_PHONE": "+70000000000"}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(userbot, "TelegramClient", Client), \
                mock.patch.object(userbot.sys.stdin, "isatty", return_value=tty), \
                mock.patch.object(userbot, "SESSIONS_DIR", Path(tmp.name)):
            try:
                userbot.run_persona("test", phone_env="TEST_PHONE", name_env="TEST_NAME")
            except (SystemExit, _StopLoop) as exc:
                return created[0], exc
        self.fail("run_persona вернулся без исключения")

    def test_no_tty_and_not_logged_in_exits_without_start(self):
        client, exc = self._run(tty=False, authorized=False)
        self.assertIsInstance(exc, SystemExit)
        self.assertEqual(exc.code, userbot.EXIT_NOT_LOGGED_IN)
        self.assertEqual(client.calls, ["connect"])  # start() не вызывался — код входа не заказан

    def test_no_tty_and_logged_in_proceeds_to_start(self):
        client, exc = self._run(tty=False, authorized=True)
        self.assertIsInstance(exc, _StopLoop)
        self.assertEqual(client.calls, ["connect", "start"])

    def test_interactive_terminal_keeps_normal_login_flow(self):
        client, exc = self._run(tty=True, authorized=False)
        self.assertIsInstance(exc, _StopLoop)
        self.assertEqual(client.calls, ["start"])  # проверка пропущена — можно ввести код руками


if __name__ == "__main__":
    unittest.main()
