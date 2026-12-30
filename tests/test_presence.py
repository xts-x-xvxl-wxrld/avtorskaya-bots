"""В сети, прочитано, печатает (issues.md #117).

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from telethon import functions, types

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import control_bot, inbox, presence  # noqa: E402
from test_inbox import Queue  # noqa: E402
from test_multi_order_agent import CHAT  # noqa: E402
from test_one_loop import says  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402


class Client:
    """Записывает, что увидел бы клиент, по порядку."""
    def __init__(self, fail=None):
        self.log, self.fail, self.on_typing = [], fail, None

    async def __call__(self, request):
        if self.fail and not isinstance(request, functions.messages.SendMessageRequest):
            raise self.fail
        if isinstance(request, functions.account.UpdateStatusRequest):
            self.log.append("offline" if request.offline else "online")
        elif isinstance(request, functions.messages.SetTypingRequest):
            stop = isinstance(request.action, types.SendMessageCancelAction)
            self.log.append("stopped typing" if stop else "typing")
            if self.on_typing and not stop:
                hook, self.on_typing = self.on_typing, None
                await hook()
        elif isinstance(request, functions.messages.ReadMessageContentsRequest):
            self.log.append(f"listened {request.id}")
        elif isinstance(request, functions.messages.SendMessageRequest):
            self.log.append(request.message)
            return types.UpdateShortSentMessage(id=900, pts=0, pts_count=0, date=None, out=True)

    async def get_input_entity(self, chat_id):
        return types.InputPeerUser(chat_id, 0)

    async def send_read_acknowledge(self, chat_id, *, max_id):
        self.log.append(f"read {max_id}")

    async def send_message(self, chat_id, text, **_):
        self.log.append(text)
        return SimpleNamespace(id=900)

    def seen(self):
        """Без повторов «печатает»."""
        return [x for i, x in enumerate(self.log) if x != "typing" or self.log[i - 1] != "typing"]


class PresenceTest(Queue):
    def setUp(self):
        super().setUp()
        self.client = Client()
        presence._active.clear()
        presence._leaving.clear()
        for name, value in (("OPEN_SECONDS", (0, 0)), ("READ_SECONDS", (0, 0)), ("ONLINE_AFTER", (0, 0)), ("TYPING_EVERY", 0.01),
                            ("CHARS_PER_SECOND", 1000)):
            patcher = mock.patch.object(presence, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def left(self):
        await asyncio.gather(*presence._leaving.values())

    async def test_online_read_typing_answer_offline(self):
        self.course()
        await self.write("сколько", "стоит?")
        await self.tick(text_resp("7000 ₽"), says())
        await self.left()
        self.assertEqual(self.client.seen(), ["online", "read 102", "typing", "7000 ₽", "offline"])

    async def test_longer_answer_is_typed_longer(self):
        with mock.patch.object(presence, "CHARS_PER_SECOND", 100), mock.patch.object(presence, "MAX_TYPING", 0.4):
            spent = []
            for text in ("Да", "а" * 25, "а" * 5000):
                p = presence.Presence(self.client, "irina", CHAT).start()
                started = asyncio.get_running_loop().time()
                await p.typed(text)
                spent.append(asyncio.get_running_loop().time() - started)
                await p.stop(True)
        self.assertLess(spent[0], spent[1])
        self.assertLess(spent[1], spent[2])
        self.assertLess(spent[2], 1, "дольше предела ответ не ждёт")

    async def test_client_writes_while_she_types(self):
        self.course()
        await self.write("сколько стоит?")
        self.client.on_typing = lambda: self.write("и какой срок?")
        await self.tick(text_resp("7000 ₽"), says(), text_resp("7000 ₽, срок 20 января"), says())
        self.assertEqual([x for x in self.client.log if "₽" in x], ["7000 ₽, срок 20 января"])
        self.assertIn("read 102", self.client.log, "дописанное тоже прочитано")

    async def test_chat_led_by_a_person_stays_unread(self):
        self.course()
        control_bot._apply_pause_chat("irina", CHAT)
        await self.write("алло")
        await self.tick()
        self.assertEqual(self.client.log, [])

    async def test_refusal_of_telegram_does_not_stop_the_answer(self):
        self.course()
        self.client.fail = RuntimeError("flood")
        await self.write("сколько стоит?")
        with self.assertLogs("bot.presence", "WARNING"):
            await self.tick(text_resp("7000 ₽"), says())
        self.assertEqual((self.client.log, self.open()), (["7000 ₽"], []))

    async def test_no_typing_again_and_again_without_an_answer(self):
        self.course()
        await self.write("сколько стоит?")
        with self.assertLogs("bot.one_loop", "ERROR"):
            await self.tick()                       # модель не ответила
            self.assertIn("stopped typing", self.client.log)
            await self.left()
            self.client.log.clear()
            inbox._failed[("irina", CHAT)] = (3, 0, 0)
            await self.tick()
        self.assertNotIn("typing", self.client.log)
        inbox._failed[("irina", CHAT)] = (3, 0, 0)
        await self.tick(text_resp("7000 ₽"), says())
        self.assertLess(self.client.log.index("typing"), self.client.log.index("7000 ₽"))

    async def test_stays_online_while_another_chat_is_being_answered(self):
        first, second = (presence.Presence(self.client, "irina", chat).start() for chat in (1, 2))
        await first.typed("да")
        await first.stop(True)
        self.assertEqual(presence._leaving, {})
        await second.typed("да")
        await second.stop(True)
        await self.left()
        self.assertEqual(self.client.log.count("offline"), 1)


if __name__ == "__main__":
    unittest.main()
