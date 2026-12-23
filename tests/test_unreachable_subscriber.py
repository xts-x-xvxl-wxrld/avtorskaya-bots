"""Офлайн-тесты: подписчик, которому бот не может писать (не нажал Start / заблокировал бота), больше
не ломает каждую рассылку (issues.md #57). Его пропускают, админам один раз уходит просьба попросить
его нажать Start, а любое его сообщение боту возвращает его в рассылки.

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
from pathlib import Path
from unittest import mock

from telethon.errors import PeerIdInvalidError, UserIsBlockedError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import control_bot, db  # noqa: E402
import test_submit_button as sb  # noqa: E402  (модулем — иначе unittest соберёт его тесты второй раз)
from test_card_buttons import ADMIN, ORDER, WRITER, CardButtonsBase, StrictClient  # noqa: E402

SILENT = 77    # исполнитель, который ни разу не нажал Start


class BlockingClient(StrictClient):
    def __init__(self, error=PeerIdInvalidError):
        super().__init__()
        self.error = error
        self.attempts = []   # кому пытались писать

    async def send_file(self, to, file, caption=None, buttons=None, **kwargs):
        self.attempts.append(to)
        if to == SILENT:
            raise self.error(request=None)
        await super().send_file(to, file, caption=caption, buttons=buttons, **kwargs)

    async def send_message(self, to, text, buttons=None, **kwargs):
        self.attempts.append(to)
        if to == SILENT:
            raise self.error(request=None)
        await super().send_message(to, text, buttons=buttons, **kwargs)

    async def get_entity(self, telegram_id):
        raise ValueError("bot cannot resolve this user")


class UnreachableSubscriber(CardButtonsBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"WORKER_TELEGRAM_IDS": f"{WRITER},{SILENT}"})
        env.start()
        self.addCleanup(env.stop)
        control_bot._unreachable.clear()
        self.addCleanup(control_bot._unreachable.clear)
        for telegram_id in (WRITER, SILENT):
            db.set_subscribed(telegram_id, True)

    def new_order(self, order_id=ORDER):
        db.save_session("irina", 1, messages=[], collected={"work_type": "Курсовая", "topic": "Тема"},
                        greeted=True, done=False, order_id=order_id, status="in_progress", claimed_by=None)

    def admin_notices(self, client):
        return [text for to, text, _ in client.messages if to == ADMIN and "нажать Start" in text]

    async def test_broadcast_skips_them_and_tells_the_admin_once(self):
        self.new_order()
        client = BlockingClient()
        with self.assertNoLogs("bot.control_bot", level="ERROR"):
            await control_bot._broadcast_new_orders(client)
        self.assertIn(SILENT, control_bot._unreachable)
        self.assertEqual([to for to, _t, b in client.messages if b], [WRITER], "остальные получили карточку")
        self.assertEqual(len(self.admin_notices(client)), 1)
        self.assertIn(f"id {SILENT}", self.admin_notices(client)[0])
        self.assertTrue(db.get_order(ORDER)["broadcast_sent"])
        self.assertTrue(db.get_subscribed(SILENT), "подписку не снимаем")

        self.new_order("irina-1-b")
        client.attempts.clear()
        await control_bot._broadcast_new_orders(client)
        self.assertNotIn(SILENT, client.attempts, "второй раз ему уже не пишем")
        self.assertEqual(len(self.admin_notices(client)), 1, "админу — только одно сообщение")

    async def test_a_blocked_bot_is_handled_the_same_way(self):
        self.new_order()
        client = BlockingClient(error=UserIsBlockedError)
        await control_bot._broadcast_new_orders(client)
        self.assertIn(SILENT, control_bot._unreachable)
        self.assertEqual(len(self.admin_notices(client)), 1)

    async def test_claim_notice_skips_them_too(self):
        self.new_order()
        client = BlockingClient()
        with self.assertNoLogs("bot.control_bot", level="ERROR"):
            self.assertTrue(await control_bot._apply_claim(client, ORDER, WRITER))
        self.assertIn(SILENT, control_bot._unreachable)
        self.assertEqual(len(self.admin_notices(client)), 1)

    async def test_other_errors_are_not_treated_as_unreachable(self):
        self.new_order()
        client = BlockingClient(error=lambda request=None: RuntimeError("network"))
        await control_bot._broadcast_new_orders(client)
        self.assertNotIn(SILENT, control_bot._unreachable)
        self.assertEqual(self.admin_notices(client), [])


class WritingToTheBotMakesThemReachable(sb.SubmitButtonBase):
    async def test_any_message_from_them_clears_the_mark(self):
        env = mock.patch.dict(os.environ, {"CONTROL_BOT_TOKEN": "t", "API_ID": "1", "API_HASH": "h"})
        env.start()
        self.addCleanup(env.stop)
        patch = mock.patch.object(control_bot, "TelegramClient", sb.FakeTelegramClient)
        patch.start()
        self.addCleanup(patch.stop)
        with self.assertRaises(sb._StopLoop):
            control_bot.run_control_bot()
        catch = sb.FakeTelegramClient.last.handler("_catch_pending_admin_input")[1]
        control_bot._unreachable.clear()
        self.addCleanup(control_bot._unreachable.clear)
        control_bot._unreachable.add(SILENT)
        await catch(sb.FakeNewMessageEvent(sb.FakeMessage(None), raw_text="/start", sender_id=SILENT))
        self.assertNotIn(SILENT, control_bot._unreachable)
