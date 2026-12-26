"""Офлайн-тест обнаружения lost update в db.save_session (issues.md #20).

Три процесса пишут в одну строку сессии целиком по снимку, считанному в начале хода. Если
между чтением и записью строку изменил кто-то другой (здесь — db.claim_order, как это делает
control_bot), его изменения остаются (issues.md #118); то же самое поле изменили оба — это видно в логе
и в lost_updates.jsonl, а обычные последовательные сохранения — не шумят.

Запуск:  python -m unittest discover -s tests -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, db  # noqa: E402


class LostUpdateDetection(unittest.TestCase):
    def setUp(self):
        self._orig_path = db.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        self.log_path = db.DB_PATH.parent / db.LOST_UPDATE_LOG_NAME

    def tearDown(self):
        db.DB_PATH = self._orig_path
        self._tmp.cleanup()

    def _quoted_session(self) -> dict:
        session = db.get_session("irina", 1)
        session.update(status="quoted", order_id="o1")
        agent._persist("irina", 1, session)
        return session

    def _entries(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def test_changes_of_another_process_survive(self):
        self._quoted_session()
        stale = db.get_session("irina", 1)
        messages = stale["messages"]
        messages.append({"role": "user", "content": "привет"})
        self.assertTrue(db.claim_order("o1", 42))
        control = db.get_order("o1")                 # бот команды сохраняет заказ целиком, пока у персоны идёт ход
        control.update(deliverable_review_notified=True, escalation_notify_count=2)
        db.persist_session("irina", 1, control)
        stale["status"] = "awaiting_prepayment"

        with self.assertNoLogs("bot.db", "WARNING"):
            agent._persist("irina", 1, stale)
            self.assertEqual((stale["claimed_by"], stale["deliverable_review_notified"]), (42, True), "ход видит чужие изменения")
            stale["price"] = 500
            agent._persist("irina", 1, stale)        # и второе сохранение их не откатывает
        saved = db.get_session("irina", 1)
        self.assertEqual((saved["status"], saved["price"], saved["claimed_by"], saved["deliverable_review_notified"],
                          saved["escalation_notify_count"], len(saved["messages"])), ("awaiting_prepayment", 500, 42, True, 2, 1))
        self.assertEqual(self._entries(), [])

    def test_messages_of_another_save_survive_in_the_same_list(self):
        self._quoted_session()
        stale = db.get_session("irina", 1)
        kept = stale["messages"]
        other = db.get_session("irina", 1)
        other["messages"].append({"role": "assistant", "content": "готово"})
        agent._persist("irina", 1, other)
        db.persist_session("irina", 1, stale)
        self.assertIs(stale["messages"], kept)
        self.assertEqual(kept[-1]["content"], "готово")
        self.assertEqual(db.get_session("irina", 1)["messages"], kept)

    def test_same_field_changed_by_both_is_logged(self):
        self._quoted_session()
        stale = db.get_session("irina", 1)           # снимок, как в начале хода персоны
        self.assertTrue(db.claim_order("o1", 42))    # control_bot: /claim между чтением и записью
        stale.update(status="awaiting_prepayment", claimed_by=7)

        with self.assertLogs("bot.db", "WARNING") as logs:
            agent._persist("irina", 1, stale)

        self.assertIn("LOST_UPDATE_SUSPECTED", logs.output[0])
        (entry,) = self._entries()
        self.assertEqual((entry["persona"], entry["chat_id"], entry["order_id"]), ("irina", 1, "o1"))
        self.assertEqual((entry["loaded_version"], entry["db_version"]), (1, 2))
        self.assertEqual(entry["changed"], {"claimed_by": ["42", "7"]})   # чужая запись затёрта; status менял только ход
        self.assertTrue(entry["overwritten_writer"])

    def test_sequential_saves_do_not_log(self):
        with self.assertNoLogs("bot.db", "WARNING"):
            session = self._quoted_session()
            agent._persist("irina", 1, session)       # тот же dict дважды: версия писалась обратно
            reloaded = db.get_session("irina", 1)
            agent._persist("irina", 1, reloaded)
        self.assertEqual(db.get_session("irina", 1)["row_version"], 3)
        self.assertEqual(self._entries(), [])

    def test_save_without_loaded_version_is_not_checked(self):
        self._quoted_session()
        with self.assertNoLogs("bot.db", "WARNING"):
            new_version = db.save_session("irina", 1, messages=[], collected={}, greeted=True, done=False)
        self.assertEqual(new_version, 2)

    def test_log_failure_never_breaks_the_save(self):
        self._quoted_session()
        stale = db.get_session("irina", 1)
        db.claim_order("o1", 42)
        stale["claimed_by"] = 7
        self.log_path.mkdir()                          # открыть как файл нельзя — запись лога упадёт

        with self.assertLogs("bot.db", "ERROR"):
            agent._persist("irina", 1, stale)

        self.assertEqual(db.get_session("irina", 1)["row_version"], 3)   # сохранение всё равно прошло


if __name__ == "__main__":
    unittest.main()
