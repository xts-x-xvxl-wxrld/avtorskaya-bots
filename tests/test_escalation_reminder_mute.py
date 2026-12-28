"""Кнопки «🔕 Не напоминать мне» и «🔕 Не напоминать всем админам» на карточке эскалации.

До этого у эскалации от ИИ была только «Включить обратно», и единственный способ остановить
напоминания раз в 30 минут был снять паузу (12-02: 14 напоминаний за ночь по одному чату).
Теперь: «мне» — глушит только нажавшего, «всем» — всех; чат в обоих случаях остаётся на паузе.

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot import control_bot, db  # noqa: E402

ADMIN_A, ADMIN_B = 900, 901
PERSONA, CHAT = "irina", 1


class FakeClient:
    def __init__(self):
        self.messages = []  # (to, text, buttons)

    async def send_message(self, to, text, buttons=None, **kwargs):
        self.messages.append((to, text, buttons))


def _button_data(buttons) -> list[bytes]:
    flat = [b for row in buttons or [] for b in (row if isinstance(row, list) else [row])]
    return [b.type.data for b in flat]


class EscalationMuteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        self._patches = [
            mock.patch.dict(os.environ, {"ADMIN_TELEGRAM_IDS": f"{ADMIN_A},{ADMIN_B}", "WORKER_TELEGRAM_IDS": ""}),
            # каждый тик — «пора напоминать», чтобы не ждать расписание 5/15/30 минут
            mock.patch.object(control_bot, "_escalation_reminder_interval_minutes", return_value=0),
            mock.patch.object(control_bot, "_mention_markdown", new=mock.AsyncMock(return_value="@admin")),
        ]
        for p in self._patches:
            p.start()
        self.escalate()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def escalate(self, at="2026-12-01 22:39:57", source=None):
        db.save_session(PERSONA, CHAT, messages=[], collected={}, greeted=True, done=False,
                        paused=True, escalated_at=at, escalation_reason="Автоэскалация",
                        escalation_notified=False, escalation_source=source)

    async def tick(self) -> list[int]:
        client = FakeClient()
        await control_bot._notify_escalations(client)
        return sorted(to for to, _, _ in client.messages)

    def session(self) -> dict:
        return db.get_session(PERSONA, CHAT)

    async def test_ai_card_has_both_mute_buttons(self):
        _, buttons = control_bot._escalation_card(self.session() | {"persona": PERSONA, "chat_id": CHAT})
        self.assertEqual(_button_data(buttons), [
            f"resume_esc:{PERSONA}:{CHAT}".encode(),
            f"mute_me_esc:{PERSONA}:{CHAT}".encode(),
            f"keep_off_esc:{PERSONA}:{CHAT}".encode(),
        ])

    async def test_manual_card_also_has_mute_me(self):
        self.escalate(source="manual")
        _, buttons = control_bot._escalation_card(self.session() | {"persona": PERSONA, "chat_id": CHAT})
        self.assertIn(f"mute_me_esc:{PERSONA}:{CHAT}".encode(), _button_data(buttons))
        self.assertIn(f"keep_off_esc:{PERSONA}:{CHAT}".encode(), _button_data(buttons))

    async def test_mute_me_stops_only_that_admin(self):
        self.assertEqual(await self.tick(), [ADMIN_A, ADMIN_B])
        self.assertTrue(control_bot._apply_mute_me(PERSONA, CHAT, ADMIN_A))
        self.assertEqual(await self.tick(), [ADMIN_B])
        self.assertEqual(await self.tick(), [ADMIN_B])
        self.assertTrue(self.session()["paused"])

    async def test_mute_me_by_every_admin_stops_reminders(self):
        await self.tick()
        control_bot._apply_mute_me(PERSONA, CHAT, ADMIN_A)
        control_bot._apply_mute_me(PERSONA, CHAT, ADMIN_B)
        self.assertEqual(await self.tick(), [])
        s = self.session()
        self.assertTrue(s["escalation_notified"])
        self.assertTrue(s["paused"])

    async def test_mute_all_stops_every_admin_and_keeps_pause(self):
        await self.tick()
        self.assertTrue(control_bot._apply_keep_off(PERSONA, CHAT))
        self.assertEqual(await self.tick(), [])
        self.assertTrue(self.session()["paused"])

    async def test_new_escalation_wakes_muted_admin_again(self):
        await self.tick()
        control_bot._apply_mute_me(PERSONA, CHAT, ADMIN_A)
        self.escalate(at="2026-12-03 10:00:00")
        self.assertEqual(await self.tick(), [ADMIN_A, ADMIN_B])

    async def cards(self) -> list[str]:
        """Первые строки карточек одного админа за три тика."""
        out = []
        for _ in range(3):
            client = FakeClient()
            await control_bot._notify_escalations(client)
            out.append(next(text for to, text, _ in client.messages if to == ADMIN_A))
        return out

    async def test_first_card_is_not_called_a_reminder(self):
        first, second, third = await self.cards()
        self.assertNotIn("напоминание", first.lower())
        self.assertTrue(first.startswith("@admin\n\n🚨 Нужна помощь админа — Ирина"), first)
        self.assertIn("НАПОМИНАНИЕ #1:", second)
        self.assertIn("НАПОМИНАНИЕ #2:", third)

    async def test_card_after_a_person_wrote_does_not_say_the_bot_waits(self):
        self.escalate(source="manual")
        first, second, _ = await self.cards()
        self.assertTrue(first.startswith("@admin\n\n⏸ Бот Ирина на паузе"), first)
        self.assertTrue(second.startswith("🔔 Напоминание #1\n"), second)
        self.assertNotIn("ЖДЁТ", first + second)

    async def test_buttons_refuse_when_chat_not_paused(self):
        db.save_session(PERSONA, CHAT, messages=[], collected={}, greeted=True, done=False,
                        paused=False, escalated_at=None)
        self.assertFalse(control_bot._apply_mute_me(PERSONA, CHAT, ADMIN_A))
        self.assertFalse(control_bot._apply_keep_off(PERSONA, CHAT))


if __name__ == "__main__":
    unittest.main()
