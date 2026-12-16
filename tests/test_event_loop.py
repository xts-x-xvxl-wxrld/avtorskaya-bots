"""Офлайн-тесты выноса блокирующих вызовов из event loop (bot/agent.py, bot/scheduler.py).

Раньше синхронный вызов модели (при reasoning_effort=max — до ~20 с) замораживал loop целиком:
остальные чаты, приём сообщений Telegram и планировщик персоны. Теперь модель и инструменты идут
в потоках, а планировщик пропускает чат, в котором идёт ход.

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx
from openai import RateLimitError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, db, scheduler  # noqa: E402
from test_tool_skip_guards import FULL, FakeEvent, text_resp, tool_resp  # noqa: E402


def rate_limit_error():
    request = httpx.Request("POST", "http://example.invalid/v1/chat/completions")
    return RateLimitError("rpm", response=httpx.Response(429, request=request), body=None)


class Ticker:
    """Считает «тики» event loop: если loop заморожен, тиков почти нет."""

    def __init__(self, interval=0.02):
        self.ticks = 0
        self._interval = interval
        self._task = None

    async def _run(self):
        while True:
            await asyncio.sleep(self._interval)
            self.ticks += 1

    def __enter__(self):
        self._task = asyncio.get_running_loop().create_task(self._run())
        return self

    def __exit__(self, *exc):
        self._task.cancel()


class EventLoopStaysFree(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = (ai_client.chat, agent._RATE_LIMIT_BACKOFF_SECONDS, agent._run_tool, db.DB_PATH, agent.sync_order_to_sheet)
        self._tmp = tempfile.TemporaryDirectory()
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        agent.sync_order_to_sheet = lambda *a, **k: None
        self._extraction = agent.FIELD_EXTRACTION
        agent.FIELD_EXTRACTION = False      # тесты скриптуют ровно те вызовы модели, что идут в ответ клиенту
        self._intent = agent.MESSAGE_INTENT
        agent.MESSAGE_INTENT = False

    def tearDown(self):
        (ai_client.chat, agent._RATE_LIMIT_BACKOFF_SECONDS, agent._run_tool, db.DB_PATH, agent.sync_order_to_sheet) = self._orig
        agent.FIELD_EXTRACTION = self._extraction
        agent.MESSAGE_INTENT = self._intent
        self._tmp.cleanup()

    async def test_slow_model_call_does_not_block_the_loop(self):
        def slow_chat(messages, tools, tool_choice=None, meta=None):
            time.sleep(0.4)
            return "готово"

        ai_client.chat = slow_chat
        with Ticker() as ticker:
            result = await agent._chat_with_rate_limit_retry([], [], None, [0])
        self.assertEqual(result, "готово")
        self.assertGreaterEqual(ticker.ticks, 8, "loop должен крутиться, пока модель думает (заморожен — было бы 0–1)")

    async def test_model_calls_are_serialized(self):
        lock, state = threading.Lock(), {"now": 0, "max": 0}

        def chat(messages, tools, tool_choice=None, meta=None):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.15)
            with lock:
                state["now"] -= 1
            return "ok"

        ai_client.chat = chat
        started = time.monotonic()
        await asyncio.gather(*(agent._chat_with_rate_limit_retry([], [], None, [0]) for _ in range(3)))
        self.assertEqual(state["max"], 1, "лимит аккаунта 3 RPM: вызовы модели идут по одному, как и раньше")
        self.assertGreaterEqual(time.monotonic() - started, 0.4)

    async def test_rate_limit_backoff_does_not_hold_the_model_slot(self):
        agent._RATE_LIMIT_BACKOFF_SECONDS = 0.5
        finished, failed_once = [], []

        def chat(messages, tools, tool_choice=None, meta=None):
            if messages == ["A"] and not failed_once:
                failed_once.append(True)
                raise rate_limit_error()       # первый вызов A упирается в лимит и уходит в бэкофф
            return messages[0]

        ai_client.chat = chat

        started = time.monotonic()

        async def call(tag):
            await agent._chat_with_rate_limit_retry([tag], [], None, [1])
            finished.append((tag, time.monotonic() - started))

        await asyncio.gather(call("A"), call("B"))
        done = dict(finished)
        # B обязан закончить, пока A ещё в бэкоффе (0.5 с): порядок завершения тут ничего не доказывает,
        # потому что очередь за слот FIFO и B вышел бы раньше A, даже стоя за слотом бэкоффа
        self.assertLess(done["B"], 0.3, "пока A ждёт бэкофф, слот модели должен быть свободен")
        self.assertGreaterEqual(done["A"], 0.5)

    async def test_tools_run_in_a_worker_thread_and_do_not_block_the_loop(self):
        main_thread = threading.get_ident()
        seen = {}

        def slow_tool(name, args, persona_name, persona_key, chat_id, username, session):
            seen["thread"] = threading.get_ident()
            time.sleep(0.3)
            return {"ok": True}

        agent._run_tool = slow_tool
        script = [tool_resp("update_order", {"work_type": "курсовая"}), text_resp("Хорошо")]
        ai_client.chat = lambda *a, **k: script.pop(0)
        db.save_session("irina", FakeEvent.chat_id, messages=[], collected={}, greeted=True, done=False, status="collecting")
        event = FakeEvent()
        with Ticker() as ticker:
            await agent._process_message("irina", "Ирина", event, "Нужна курсовая")
        self.assertNotEqual(seen["thread"], main_thread, "инструмент должен выполняться не в потоке loop")
        self.assertGreaterEqual(ticker.ticks, 6)
        self.assertEqual(event.sent, ["Хорошо"])


class SchedulerSkipsBusyChats(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig_path = db.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        two_days_ago = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 48 * 3600))
        db.save_session("irina", 777, messages=[], collected=FULL, greeted=True, done=False,
                        status="quoted", last_activity_at=two_days_ago)
        self.sent = []

        class Client:
            async def send_message(inner, chat_id, text):
                self.sent.append((chat_id, text))

        self.client = Client()

    def tearDown(self):
        db.DB_PATH = self._orig_path
        self._tmp.cleanup()

    async def test_chat_in_the_middle_of_a_turn_is_skipped_then_served(self):
        async with agent._chat_locks[("irina", 777)]:      # как во время _process_message
            self.assertTrue(agent.chat_is_busy("irina", 777))
            await scheduler.check_silence(self.client, "irina", "Ирина")
            self.assertEqual(self.sent, [], "нудж не должен уходить в чат, где сейчас идёт ход")
        self.assertFalse(agent.chat_is_busy("irina", 777))
        await scheduler.check_silence(self.client, "irina", "Ирина")
        self.assertEqual(len(self.sent), 1, "после хода тот же чат получает нудж на следующем тике")
        self.assertEqual(self.sent[0][1], scheduler.NUDGE_TEXT)

    def test_chat_is_busy_does_not_create_locks(self):
        before = len(agent._chat_locks)
        self.assertFalse(agent.chat_is_busy("irina", 999999))
        self.assertEqual(len(agent._chat_locks), before)


if __name__ == "__main__":
    unittest.main()
