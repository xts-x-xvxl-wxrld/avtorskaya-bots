"""Сторож: срочные сообщения админам о сбоях (issues.md #129). Сети, systemd и настоящей базы нет."""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import ai_client, control_bot, db, health, scheduler, watchdog  # noqa: E402

NOW = 1_800_000_000.0
ENV = {"ADMIN_TELEGRAM_IDS": "11,12", "CONTROL_BOT_TOKEN": "TEST-TOKEN", "LLM_BASE_URL": "https://openrouter.ai/api/v1",
       "LLM_API_KEY": "TEST-KEY", "WATCHDOG_PING_URL": "https://ping.invalid/x", "BALANCE_ALERT_USD": ""}


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.units = {"irina": {"active": True, "restarts": 0}, "control": {"active": True, "restarts": 0}}
        self.left, self.online, self.sent, self.pings, self.alive = 10.0, True, [], 0, {"irina", "control"}
        for patch in (mock.patch.object(db, "DB_PATH", Path(temp.name) / "bot.db"), mock.patch.dict(os.environ, ENV),
                      mock.patch.dict(health._model, clear=True),
                      mock.patch.object(watchdog, "unit_states", lambda: {k: dict(v) for k, v in self.units.items()}),
                      mock.patch.object(watchdog, "_get", self.get),
                      mock.patch.object(watchdog.shutil, "disk_usage", lambda _: SimpleNamespace(free=self.free))):
            patch.start()
            self.addCleanup(patch.stop)
        self.free, self.now, self.copying = 10 * 1024 ** 3, NOW, True
        self.backups = Path(temp.name) / "backups"
        (self.backups / "db").mkdir(parents=True)
        os.environ["BACKUP_DIR"] = str(self.backups)
        db.list_staff()         # создаёт таблицы

    def get(self, url, headers=None, data=None):
        if "/credits" in url:
            return {"data": {"total_credits": 20, "total_usage": 20 - self.left}}
        if "ping.invalid" in url:
            self.pings += 1
            return {}
        self.assertIn("/botTEST-TOKEN/sendMessage", url)
        if not self.online:
            raise urllib.error.URLError("down")
        message = json.loads(data)
        self.sent.append((message["chat_id"], message["text"]))
        return {"ok": True}

    def minutes(self, count=1):
        """Проходит count минут, сторож проверяет каждую; возвращает, что получил первый админ."""
        before = len(self.sent)
        for _ in range(count):
            self.now += 60
            if self.copying:
                for name in ("db/bot-1.db.gz", "bots-1.tar.gz"):
                    (self.backups / name).touch()
                    os.utime(self.backups / name, (self.now, self.now))
            for name in self.alive:
                health._write(name, {"at": self.now})
            watchdog.run(self.now)
        return [text for who, text in self.sent[before:] if who == 11]


class Alarms(Base):
    def test_all_well_is_silent(self):
        self.assertEqual(self.minutes(60), [])

    def test_stopped_bot_is_reported_to_every_admin_and_then_its_return(self):
        self.minutes()
        self.units["irina"]["active"] = False
        self.assertEqual(self.minutes(), [])                    # обычный перезапуск не тревога
        text, = self.minutes()
        self.assertIn("🚨 СРОЧНО\nИрина: бот не запущен", text)
        self.assertEqual({who for who, _ in self.sent}, {11, 12})
        self.units["irina"]["active"] = True
        text, = self.minutes()
        self.assertIn("✅ Решено: Ирина", text)
        self.assertEqual(self.minutes(5), [])

    def test_reminders_get_rarer(self):
        self.units["control"]["active"] = False
        self.assertEqual(len(self.minutes(2)), 1)
        self.assertEqual(len(self.minutes(14)), 0)
        self.assertIn("напоминание #1", self.minutes()[0])
        self.assertEqual(len(self.minutes(59)), 0)
        self.assertEqual(len(self.minutes()), 1)
        self.assertEqual(len(self.minutes(179)), 0)

    def test_running_but_not_working_bot(self):
        self.minutes()
        self.alive.remove("control")
        self.assertEqual(self.minutes(9), [])
        text, = self.minutes(4)
        self.assertIn("Бот команды: бот запущен, но", text)

    def test_crash_that_restarted_itself(self):
        self.minutes()
        self.units["irina"]["restarts"] = 1
        text, = self.minutes(60)                                # одно сообщение, без «решено»
        self.assertIn("упал и перезапустился", text)

    def test_balance_low_then_empty_then_paid(self):
        self.left = 1.5
        text, = self.minutes(30)
        self.assertIn("осталось $1.50", text)
        self.left = 0
        text, = self.minutes(11)
        self.assertIn("🚨 СРОЧНО\nЗакончились деньги", text)
        self.left = 20
        self.assertIn("✅ Решено: Закончились деньги", self.minutes(11)[-1])

    def test_model_says_no_money_at_once(self):
        self.minutes()
        health._write("model", {"failures": 1, "since": self.now, "at": self.now, "code": 402, "error": "APIStatusError"})
        self.assertIn("Закончились деньги", self.minutes()[0])

    def test_paid_balance_closes_the_alarm_without_waiting_for_a_call(self):
        health._write("model", {"failures": 1, "since": NOW, "at": NOW, "code": 402, "error": "APIStatusError"})
        self.left = 20
        self.assertEqual(self.minutes(3), [])

    def test_model_down_needs_several_failures_over_minutes(self):
        health._write("model", {"failures": 3, "since": NOW, "at": NOW + 400, "code": 503, "error": "InternalServerError"})
        self.assertEqual(self.minutes(), [])
        health._write("model", {"failures": 6, "since": NOW, "at": NOW + 400, "code": 503, "error": "InternalServerError"})
        self.assertIn("6 ошибок подряд, последняя — 503", self.minutes()[0])
        health._write("model", {"failures": 0})
        self.assertIn("✅ Решено", self.minutes()[0])

    def test_client_waits_too_long_unless_a_person_leads_the_chat(self):
        with sqlite3.connect(db.DB_PATH) as conn:
            conn.execute("INSERT INTO events (persona, chat_id, kind, created_at) VALUES ('irina', 501, 'message', ?)", (NOW,))
        self.assertEqual(self.minutes(19), [])
        text, = self.minutes(3)
        self.assertIn("чатов: 1", text)
        self.assertNotIn("501", text)
        session = db.get_session("irina", 501)
        session["paused"] = True
        db.persist_session("irina", 501, session)
        self.assertIn("✅ Решено", self.minutes()[0])

    def test_disk_and_broken_database(self):
        self.free = 300 * 1024 ** 2
        self.assertIn("свободно 300 МБ", self.minutes()[0])
        with mock.patch.object(watchdog.sqlite3, "connect", side_effect=sqlite3.DatabaseError("malformed")):
            self.assertIn("База заказов не читается", self.minutes()[0])      # админы из .env

    def test_broken_check_does_not_hide_the_others(self):
        self.left = 0
        with mock.patch.object(watchdog, "unit_states", side_effect=OSError("no systemctl")), self.assertLogs(watchdog.logger, "ERROR"):
            texts = self.minutes()
        self.assertTrue(any("Закончились деньги" in t for t in texts))
        self.assertTrue(any("Сторож не смог" in t for t in texts))

    def test_undelivered_alarm_is_retried_and_token_stays_out_of_the_log(self):
        self.left, self.online = 0, False
        with self.assertLogs(watchdog.logger, "WARNING") as logs:
            self.assertEqual(self.minutes(3), [])
        self.assertNotIn("TEST-TOKEN", "".join(logs.output))
        self.online = True
        self.assertEqual(len(self.minutes(3)), 1)

    def test_backups_stopped(self):
        self.minutes()
        self.copying = False
        self.assertEqual(self.minutes(60), [])
        text, = self.minutes(5)
        self.assertIn("⚠️ ВНИМАНИЕ\nНе делаются резервные копии: базы заказов.", text)
        self.copying = True
        self.assertIn("✅ Решено", self.minutes()[0])

    def test_no_backup_alarm_right_after_the_server_was_off(self):
        self.minutes()
        self.now, self.copying = self.now + 3 * 86400, False
        texts = self.minutes(30)
        self.assertEqual(len(texts), 1)
        self.assertIn("Сервер не работал", texts[0])

    def test_server_was_off(self):
        self.minutes(3)
        self.now += 3600
        text, = self.minutes(5)
        self.assertIn("Сервер не работал с", text)


class OutsidePing(Base):
    def main(self):
        with mock.patch.object(sys, "argv", ["watchdog"]), mock.patch("dotenv.load_dotenv"):
            return watchdog.main()

    def test_ping_only_when_alarms_can_reach_admins(self):
        self.assertEqual((self.main(), self.pings), (0, 1))
        self.left, self.online = 0, False
        (health.folder() / "watchdog.json").unlink()
        with self.assertLogs(watchdog.logger, "WARNING"):
            self.assertEqual((self.main(), self.pings), (1, 1))


class Signs(Base):
    def test_model_calls_leave_a_sign(self):
        error = Exception("no money")
        error.status_code = 402
        with mock.patch.object(ai_client, "_chat", side_effect=error):
            for _ in range(2):
                with self.assertRaises(Exception):
                    ai_client.chat([], [])
        model = watchdog._read("model")
        self.assertEqual((model["failures"], model["code"]), (2, 402))
        with mock.patch.object(ai_client, "_chat", return_value="ok"):
            self.assertEqual(ai_client.chat([], []), "ok")
        self.assertEqual(watchdog._read("model"), {"failures": 0})

    def tick(self, module, loop, name, connected=True, fails=()):
        """Один круг цикла, в котором все проверки пустые, кроме падающих."""
        async def nothing(*_):
            pass

        async def boom(*_):
            raise RuntimeError("tick")

        async def stop(_):
            raise asyncio.CancelledError
        checks = [n for n in vars(module) if n.startswith(("check_", "_notify_", "_broadcast_", "_sync_", "_check_sheet"))
                  and asyncio.iscoroutinefunction(getattr(module, n))]
        patches = [mock.patch.object(module, n, boom if n in fails else nothing) for n in checks]
        patches.append(mock.patch.object(module.asyncio, "sleep", stop))
        for p in patches:
            p.start()
        try:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(loop(SimpleNamespace(is_connected=lambda: connected)))
        finally:
            for p in patches:
                p.stop()
        return bool(watchdog._read(name))

    def test_bots_beat_only_after_a_good_round_with_a_connection(self):
        for module, loop, name, check in ((scheduler, lambda c: scheduler.run_loop(c, "irina", "Ирина"), "irina", "check_silence"),
                                          (control_bot, control_bot.run_control_loop, "control", "_notify_escalations")):
            with self.subTest(name):
                self.assertFalse(self.tick(module, loop, name, connected=False))
                with self.assertLogs(module.logger, "ERROR"):
                    self.assertFalse(self.tick(module, loop, name, fails=(check,)))
                self.assertTrue(self.tick(module, loop, name))


if __name__ == "__main__":
    unittest.main()
