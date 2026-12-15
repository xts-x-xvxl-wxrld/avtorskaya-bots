"""issues.md #31: служебные уведомления Telegram (777000) и боты не доходят до модели.

Раньше userbot передавал в agent.handle_message любое входящее личное сообщение:
уведомление «Незавершенная попытка входа» получило полноценный ответ Ирины, а коды
входа приходят с того же аккаунта — их текст уходил провайдеру модели."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from bot import agent
from tests.test_tool_skip_guards import FakeEvent


class SenderEvent(FakeEvent):
    def __init__(self, chat_id, sender=None, sender_error=False):
        super().__init__()
        self.chat_id = chat_id
        self.raw_text = "Код для входа в Telegram: 12345"
        self._sender = sender
        self._sender_error = sender_error

    async def get_sender(self):
        if self._sender_error:
            raise ValueError("entity not found")
        return self._sender


class ServiceSenderIgnored(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.extracted = []
        self.processed = []

        async def fake_extract(persona_key, chat_id, event):
            self.extracted.append(chat_id)
            return event.raw_text, None

        async def fake_process(persona_key, persona_name, event, text, paths=None):
            self.processed.append((event.chat_id, text))

        self._patches = [
            mock.patch.object(agent, "_extract_text_and_file", fake_extract),
            mock.patch.object(agent, "_process_message", fake_process),
            mock.patch.object(agent, "DEBOUNCE_SECONDS", 0),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        for key in list(agent._pending_tasks):
            if key[0] == "irina":
                agent._pending_tasks.pop(key).cancel()
        for store in (agent._pending_texts, agent._pending_events):
            for key in [k for k in store if k[0] == "irina"]:
                store.pop(key, None)

    async def _deliver(self, event):
        await agent.handle_message("irina", "Ирина", event)
        task = agent._pending_tasks.get(("irina", event.chat_id))
        if task:
            await task
        await asyncio.sleep(0)

    async def test_telegram_service_account_is_ignored(self):
        await self._deliver(SenderEvent(777000, SimpleNamespace(id=777000, bot=False, username=None)))
        self.assertEqual(self.extracted, [], "файл/текст не извлекается")
        self.assertEqual(self.processed, [], "в модель ничего не уходит")
        self.assertNotIn(("irina", 777000), agent._pending_texts)

    async def test_bot_sender_is_ignored(self):
        await self._deliver(SenderEvent(5555, SimpleNamespace(id=5555, bot=True, username="somebot")))
        self.assertEqual(self.processed, [])

    async def test_real_client_is_still_processed(self):
        await self._deliver(SenderEvent(4242, SimpleNamespace(id=4242, bot=False, username="client")))
        self.assertEqual([c for c, _ in self.processed], [4242])

    async def test_unresolvable_sender_is_treated_as_client(self):
        # Не теряем сообщение живого клиента из-за сбоя get_sender.
        await self._deliver(SenderEvent(4343, sender_error=True))
        self.assertEqual([c for c, _ in self.processed], [4343])


if __name__ == "__main__":
    unittest.main()
