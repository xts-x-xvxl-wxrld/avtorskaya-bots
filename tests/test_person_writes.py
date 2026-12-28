"""Человек пишет клиенту из аккаунта персоны: бот замолкает с первого же сообщения, сколько бы раз он сам до этого ни написал
(issues.md #56).

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import datetime
import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from telethon._updates.messagebox import MessageBox  # noqa: E402
from telethon._updates.session import SessionState  # noqa: E402
from telethon.tl import types  # noqa: E402

from bot import agent, db, inbox, outbox, scheduler, userbot  # noqa: E402
from test_inbox import Queue, says  # noqa: E402
from test_multi_order_agent import CHAT  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402


def outgoing(text, number=5000, file=None, photo=False):
    """Исходящее событие, каким его отдаёт Telethon."""
    file = SimpleNamespace(name=file) if file or photo else None
    return SimpleNamespace(chat_id=CHAT, raw_text=text, id=number, file=file, photo=photo, message=SimpleNamespace(id=number, file=file),
                           get_chat=mock.AsyncMock(return_value=SimpleNamespace(username="client")))


class Telethon(unittest.TestCase):
    def test_own_messages_do_not_come_back_as_events(self):
        """На этом всё держится. Перестало так быть после обновления Telethon — бот начнёт сам себя ставить на паузу."""
        now = datetime.datetime.now(datetime.timezone.utc)
        message = types.Message(id=5, peer_id=types.PeerUser(1), message="x", date=now, out=True)
        for own, events in ((False, 1), (True, 0)):
            for update in (types.UpdateShortMessage(id=5, user_id=1, message="x", pts=2, pts_count=1, date=now, out=True),
                           types.Updates(updates=[types.UpdateNewMessage(message, pts=2, pts_count=1)], users=[], chats=[], date=now, seq=0)):
                with self.subTest(own=own, update=type(update).__name__):
                    box = MessageBox(logging.getLogger("test"))
                    box.load(SessionState(0, 0, False, 1, 0, int(now.timestamp()), 1, None), [])
                    update._self_outgoing = own
                    got = []
                    box.process_updates(update, SimpleNamespace(get=lambda *a: None, extend=lambda *a: None), got)
                    self.assertEqual(len(got), events)


class Person(Queue):
    def setUp(self):
        super().setUp()
        agent._own_sends.clear()
        self.course(history=[])

    def handler(self):
        """Настоящий обработчик исходящих из run_persona."""
        found = []

        class Client:
            loop = None

            def __init__(self, *args, **kwargs):
                pass

            def on(self, event):
                return lambda function: found.append(function) or function

            def start(self, phone):
                raise SystemExit
        with mock.patch.object(userbot, "TelegramClient", Client), mock.patch.object(userbot.sys, "stdin", SimpleNamespace(isatty=lambda: True)), \
                mock.patch.object(userbot, "SESSIONS_DIR", Path(self.tmp_dir())), \
                mock.patch.dict(os.environ, {"API_ID": "1", "API_HASH": "x", "PHONE": "x"}), self.assertRaises(SystemExit):
            userbot.run_persona("irina", "PHONE", "NAME")
        return next(f for f in found if f.__name__ == "_outgoing_handler")

    def tmp_dir(self):
        return Path(db.DB_PATH).parent

    def session(self):
        return db.get_session("irina", CHAT)

    async def test_first_word_of_a_person_pauses_the_bot(self):
        for n in range(3):
            await self.write(f"вопрос {n}")
            await self.tick(text_resp(f"Ответ {n}"), says())
        self.assertEqual(len(self.sent), 3)
        await self.handler()(outgoing("Здравствуйте, это менеджер"))
        session = self.session()
        self.assertEqual((session["paused"], session["escalation_source"]), (True, "manual"))
        self.assertEqual(session["messages"][-1]["content"], "Здравствуйте, это менеджер")
        await self.write("ой, а кто это?")
        await self.tick()
        self.assertEqual(len(self.sent), 3)

    async def test_the_same_words_from_a_person(self):
        await self.write("сколько стоит?")
        await self.tick(text_resp("Сейчас посмотрю"), says())
        await self.handler()(outgoing("Сейчас посмотрю", number=7000))
        self.assertTrue(self.session()["paused"])

    async def test_a_file_and_a_photo_from_a_person(self):
        for event in (outgoing("", file="test_esse.txt"), outgoing("", photo=True)):
            db.persist_session("irina", CHAT, {**self.session(), "paused": False})
            await self.handler()(event)
            self.assertTrue(self.session()["paused"])

    async def test_several_messages_at_once_are_all_kept(self):
        handler = self.handler()
        await asyncio.gather(*(handler(outgoing(f"файл {n}", number=7000 + n)) for n in range(3)))
        self.assertEqual({m["content"] for m in self.session()["messages"]}, {"файл 0", "файл 1", "файл 2"})

    async def test_person_writes_while_the_answer_is_being_prepared(self):
        """Ответ этого хода не уходит поверх слов человека, вопрос клиента остаётся в переписке и ответа больше не ждёт."""
        await self.write("сколько стоит?")
        handler, inner, writing = self.handler(), inbox.Taken.typed, []

        async def typed(taken, text):
            writing.append(asyncio.create_task(handler(outgoing("Здравствуйте, это менеджер"))))
            await asyncio.sleep(0)
            await inner(taken, text)
        with mock.patch.object(inbox.Taken, "typed", typed):
            await self.tick(text_resp("Стоимость 7000 ₽"), says())
        await asyncio.gather(*writing)
        self.assertEqual((self.sent, self.open(), db.waiting_outgoing("irina")), ([], [], []))
        self.assertEqual([m["content"] for m in self.session()["messages"]], ["сколько стоит?", "Здравствуйте, это менеджер"])
        self.assertTrue(self.session()["paused"])
        self.assertEqual((dict(inbox._failed), inbox._taking_over[("irina", CHAT)]), ({}, 0))

    async def test_own_reminder_that_lost_its_connection(self):
        """Напоминание дошло, а связь оборвалась: Telegram пришлёт его событием, и это не человек."""
        with self.assertRaises(ConnectionError):
            with agent.own_send("irina", CHAT, "Вы ещё думаете?"):
                raise ConnectionError
        self.assertTrue(outbox.ours("irina", outgoing("Вы ещё думаете?")))
        self.assertFalse(outbox.ours("irina", outgoing("Другое")))
        with mock.patch.object(agent.time, "time", return_value=agent.time.time() + 3700):
            self.assertFalse(outbox.ours("irina", outgoing("Вы ещё думаете?")))
        with agent.own_send("irina", CHAT, "Пришло как обычно"):
            pass
        self.assertFalse(outbox.ours("irina", outgoing("Пришло как обычно")), "дошло — дальше так пишет только человек")

    async def test_every_reminder_is_remembered_while_it_is_sent(self):
        self.course("quoted", history=[])
        db._execute("UPDATE sessions SET last_activity_at='2026-01-01 00:00:00'", ())
        seen = []

        async def send_message(chat_id, text):
            seen.append(outbox.ours("irina", outgoing(text)))
            return SimpleNamespace(id=1)
        await scheduler.check_silence(SimpleNamespace(send_message=send_message), "irina", "Ирина")
        self.assertEqual(seen, [True])

    async def test_own_photo_of_an_interrupted_delivery(self):
        self.course("in_progress", history=[], client_sending={"what": "work", "paths": ["/x/a.png"], "text": "Готово", "at": 0, "after": 0})
        self.assertTrue(outbox.ours("irina", outgoing("", photo=True)))
        self.assertTrue(outbox.ours("irina", outgoing("Готово")))
        self.assertFalse(outbox.ours("irina", outgoing("Не то")))


if __name__ == "__main__":
    unittest.main()
