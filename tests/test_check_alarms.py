"""Проверка тревог после деплоя (scripts/check_alarms.py, issues.md #131): сама ловит сломанную тревогу и ничего не шлёт в учениях."""
import json
import os
import re
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import check_alarms  # noqa: E402
from bot import db, health, watchdog  # noqa: E402


def failed(results):
    return {name for name, problem in results.items() if problem}


class Drills(unittest.TestCase):
    def test_all_pass_without_network_or_the_real_database(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(db, "DB_PATH", Path(temp) / "real.db"), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")) as network:
            self.assertEqual(failed(check_alarms.run_drills()), set())
            self.assertEqual(os.listdir(temp), [])
        network.assert_not_called()

    def test_every_alarm_of_the_watchdog_has_a_drill(self):
        source = (ROOT / "bot" / "watchdog.py").read_text(encoding="utf-8")
        alarms = set(re.findall(r"""(?:return \{|problems\[)f?"(\w+)""", source))
        self.assertLessEqual({"unit", "money", "backup", "watchdog"}, alarms)
        self.assertEqual({key for _, key, *_ in check_alarms.DRILLS}, alarms)

    def test_broken_alarm_is_caught(self):
        def silent(*_):
            return {}
        with mock.patch.multiple(watchdog, check_disk=silent, check_backups=silent, check_database=silent,
                                 SILENT_SECONDS=10 ** 9, DOWNTIME_SECONDS=10 ** 9):
            results = check_alarms.run_drills()
        self.assertEqual(failed(results), {f"тревога «{name}»" for name in (
            "мало места на диске", "не делаются копии базы", "не делаются ночные копии", "клиент ждёт ответа",
            "ответ клиенту не отправляется", "база не читается", "бот завис", "сервер был выключен")})

    def test_missing_all_clear_is_caught(self):
        def never_solved(problems, state, now, real=watchdog.report):
            return real({**{k: v["text"] for k, v in state.get("open", {}).items()}, **problems}, state, now)
        with mock.patch.object(watchdog, "report", never_solved):
            self.assertIn("тревога «мало места на диске»", failed(check_alarms.run_drills()))


class Server(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.sent, self.blocked = [], set()
        for patch in (mock.patch.object(db, "DB_PATH", Path(temp.name) / "bot.db"),
                      mock.patch.dict(os.environ, {**check_alarms.FAKE_ENV, "ADMIN_TELEGRAM_IDS": "11,12"}),
                      mock.patch.object(watchdog, "_get", self.get)):
            patch.start()
            self.addCleanup(patch.stop)

    def get(self, url, headers=None, data=None):
        message = json.loads(data)
        if message["chat_id"] in self.blocked:
            raise urllib.error.URLError("blocked")
        self.sent.append(message)
        return {"ok": True}

    def test_good_news_is_quiet_and_bad_news_is_not(self):
        self.assertEqual(check_alarms.tell_admins({"a": ""}), "")
        self.assertEqual([(m["chat_id"], m["disable_notification"]) for m in self.sent], [(11, True), (12, True)])
        self.assertIn("✅ Обновление установлено", self.sent[0]["text"])
        check_alarms.tell_admins({"a": "", "внешний сигнал": "сломан"})
        self.assertFalse(self.sent[-1]["disable_notification"])
        self.assertIn("• внешний сигнал: сломан", self.sent[-1]["text"])

    def test_one_admin_who_got_nothing_is_a_failure(self):
        self.blocked = {12}
        with self.assertLogs(watchdog.logger, "WARNING"):
            self.assertEqual(check_alarms.tell_admins({"a": ""}), "не дошло до 1 из 2")

    def test_watchdog_must_run_by_itself_after_the_check_started(self):
        with mock.patch.object(check_alarms, "WAIT_FOR_WATCHDOG", 0.2), mock.patch.object(check_alarms.time, "sleep"):
            health._write("watchdog", {"ran": time.time() - 5})
            self.assertIn("не запускается", check_alarms._watchdog_running())
            health._write("watchdog", {"ran": time.time() + 5, "open": {}})
            self.assertEqual(check_alarms._watchdog_running(), "")
            health._write("watchdog", {"ran": time.time() + 5, "open": {"watchdog": {}}})
            self.assertIn("часть системы", check_alarms._watchdog_running())

    def test_outside_ping(self):
        def answer(body):
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = body
            return mock.patch("urllib.request.urlopen", return_value=response)
        with answer(b"OK"):
            self.assertEqual(check_alarms._outside_ping(), "")
        with answer(b"OK (not found)"):
            self.assertTrue(check_alarms._outside_ping())
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("x")):
            self.assertNotIn("ping.invalid", check_alarms._outside_ping())
        with mock.patch.dict(os.environ, {"WATCHDOG_PING_URL": ""}):
            self.assertIn("не задан", check_alarms._outside_ping())

    def test_developer_computer_sends_nothing(self):
        with mock.patch.object(check_alarms.shutil, "which", return_value=None), mock.patch("dotenv.load_dotenv"), mock.patch("builtins.print"), \
                mock.patch.object(check_alarms, "run_drills", return_value={"a": ""}):
            self.assertEqual(check_alarms.main(), 0)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
