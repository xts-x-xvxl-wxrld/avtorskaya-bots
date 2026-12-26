"""Офлайн-тесты модели данных для нескольких открытых заказов одного клиента (issues.md #36):
миграция старой БД (одна строка sessions = чат и его заказ) в active_orders, раскладка
сохранения по строкам чата и заказа, разовая скидка на два открытых заказа и учёт
lost update по строке заказа.

Запуск:  python -m unittest discover -s tests -v
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import db  # noqa: E402

# Схема sessions до #36 — ровно то, что лежит в data/bot.db на сервере (колонки из
# старого _SESSION_EXTRA_COLUMNS, которые нужны тесту; остальные добавит _ensure_columns).
OLD_SCHEMA = """
CREATE TABLE sessions (
    persona TEXT NOT NULL, chat_id INTEGER NOT NULL,
    messages TEXT NOT NULL DEFAULT '[]', collected TEXT NOT NULL DEFAULT '{}',
    greeted INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'collecting', order_id TEXT, last_activity_at TEXT,
    claimed_by INTEGER, price INTEGER, prepaid_amount INTEGER, client_username TEXT,
    paused INTEGER NOT NULL DEFAULT 0, discount_type TEXT, order_started_at TEXT,
    deliverable_paths TEXT NOT NULL DEFAULT '[]',
    row_version INTEGER NOT NULL DEFAULT 0, row_written_by TEXT, row_written_at TEXT,
    PRIMARY KEY (persona, chat_id)
);
CREATE TABLE orders (
    order_id TEXT PRIMARY KEY, persona TEXT NOT NULL, chat_id INTEGER NOT NULL,
    client_username TEXT, work_type TEXT, topic TEXT, deadline TEXT, originality TEXT,
    methodics TEXT, wishes TEXT, referral TEXT, price INTEGER, discount_type TEXT,
    status TEXT, archived_at TEXT
);
"""


class Base(unittest.TestCase):
    def setUp(self):
        self._orig_path = db.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        db.DB_PATH = Path(self._tmp.name) / "bot.db"

    def tearDown(self):
        db.DB_PATH = self._orig_path
        self._tmp.cleanup()


class Migration(Base):
    def seed_old_db(self):
        conn = sqlite3.connect(db.DB_PATH)
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO sessions (persona, chat_id, messages, collected, greeted, status, order_id, "
            "last_activity_at, claimed_by, price, prepaid_amount, client_username, paused, deliverable_paths, row_version) "
            "VALUES ('irina', 1, ?, ?, 1, 'in_progress', 'irina-1-100', '2026-11-30 10:00:00', 42, 12000, 6000, "
            "'client1', 1, '[\"a.docx\"]', 7)",
            (json.dumps([{"role": "user", "content": "привет"}]), json.dumps({"work_type": "Курсовая", "topic": "Маркетинг"})),
        )
        # Недооформленный заказ — сбор данных, order_id ещё нет
        conn.execute(
            "INSERT INTO sessions (persona, chat_id, collected, greeted, status) VALUES ('albert', 2, ?, 1, 'collecting')",
            (json.dumps({"work_type": "Эссе"}),),
        )
        # Только поздоровались — заказа нет
        conn.execute("INSERT INTO sessions (persona, chat_id, greeted) VALUES ('irina', 3, 1)")
        conn.commit()
        conn.close()

    def test_existing_orders_move_to_active_orders_and_get_focus(self):
        self.seed_old_db()
        s = db.get_session("irina", 1)
        self.assertEqual(s["order_id"], "irina-1-100")
        self.assertEqual(s["focus_order_id"], "irina-1-100")
        self.assertTrue(s["saved"])
        self.assertEqual((s["status"], s["claimed_by"], s["price"], s["prepaid_amount"]), ("in_progress", 42, 12000, 6000))
        self.assertEqual(s["collected"], {"work_type": "Курсовая", "topic": "Маркетинг"})
        self.assertEqual(s["deliverable_paths"], ["a.docx"])
        self.assertEqual(s["row_version"], 7, "версия строки переезжает вместе с заказом")
        # поля чата остались в sessions
        self.assertEqual(s["messages"], [{"role": "user", "content": "привет"}])
        self.assertTrue(s["paused"])
        self.assertEqual(s["client_username"], "client1")
        self.assertEqual(db.get_order("irina-1-100")["chat_id"], 1)

        draft = db.get_session("albert", 2)
        self.assertTrue(draft["order_id"].startswith("albert-2-"))
        self.assertFalse(draft["saved"])
        self.assertEqual(draft["collected"], {"work_type": "Эссе"})

        empty = db.get_session("irina", 3)
        self.assertIsNone(empty["order_id"])
        self.assertTrue(empty["greeted"])
        self.assertEqual(db.list_chat_orders("irina", 3), [])

        backups = list(db.DB_PATH.parent.glob("bot.db.pre-multiorder-*.bak"))
        self.assertEqual(len(backups), 1, "перед миграцией делается копия БД")

    def test_migration_is_idempotent(self):
        self.seed_old_db()
        db.get_session("irina", 1)
        draft_id = db.get_session("albert", 2)["order_id"]
        # Повторный прогон (рестарт сервиса, второй процесс) — ничего не дублирует
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute("PRAGMA user_version=0")
        conn.commit()
        conn.close()
        db.get_session("irina", 1)
        conn = sqlite3.connect(db.DB_PATH)
        count = conn.execute("SELECT COUNT(*) FROM active_orders").fetchone()[0]
        conn.close()
        self.assertEqual(count, 2)
        self.assertEqual(db.get_session("albert", 2)["order_id"], draft_id)

    def test_archived_history_and_claims_still_work_after_migration(self):
        self.seed_old_db()
        order = db.get_order("irina-1-100")
        self.assertFalse(db.claim_order("irina-1-100", 99), "уже взят исполнителем 42")
        db.archive_order("irina", 1, order)
        self.assertIsNone(db.get_order("irina-1-100"))
        self.assertIsNone(db.get_session("irina", 1)["focus_order_id"])
        self.assertEqual([o["order_id"] for o in db.list_past_orders("irina", 1)], ["irina-1-100"])


class TwoOrdersInOneChat(Base):
    def seed_two(self):
        db.save_session("irina", 5, messages=[], collected={"work_type": "Курсовая"}, greeted=True, done=False,
                        order_id="A", status="in_progress", price=10000)
        db.save_session("irina", 5, messages=[], collected={"work_type": "Эссе"}, greeted=True, done=False,
                        order_id="B", status="quoted", price=3000)

    def test_focus_stays_on_first_order_and_both_are_listed(self):
        self.seed_two()
        self.assertEqual(db.get_session("irina", 5)["order_id"], "A", "второй заказ фокус сам не забирает")
        self.assertEqual(db.get_session("irina", 5, "B")["collected"], {"work_type": "Эссе"})
        self.assertEqual([o["order_id"] for o in db.list_chat_orders("irina", 5)], ["A", "B"])
        self.assertEqual({o["order_id"] for o in db.list_sessions_by_status("irina", ["in_progress", "quoted"])}, {"A", "B"})

    def test_saving_one_order_does_not_touch_the_other_and_chat_fields_are_shared(self):
        self.seed_two()
        b = db.get_order("B")
        b["status"] = "awaiting_prepayment"
        b["paused"] = True
        b["messages"].append({"role": "assistant", "content": "реквизиты"})
        db.persist_session("irina", 5, b)
        a = db.get_order("A")
        self.assertEqual((a["status"], a["price"]), ("in_progress", 10000))
        self.assertTrue(a["paused"], "пауза — на весь чат")
        self.assertEqual(len(a["messages"]), 1, "переписка — общая для чата")

    def test_persist_keeps_versions_so_resaving_is_not_a_lost_update(self):
        self.seed_two()
        s = db.get_order("A")
        with self.assertNoLogs("bot.db", "WARNING"):
            db.persist_session("irina", 5, s)
            db.persist_session("irina", 5, s)

    def test_lost_update_is_detected_per_order_row(self):
        self.seed_two()
        stale_a = db.get_order("A")
        self.assertTrue(db.claim_order("B", 42))     # чужая запись в ДРУГОЙ заказ — не конфликт
        with self.assertNoLogs("bot.db", "WARNING"):
            db.persist_session("irina", 5, stale_a)

        stale_b = db.get_order("B")
        db.save_session("irina", 5, messages=[], collected={}, greeted=True, done=False, order_id="B",
                        status="quoted", claimed_by=7, row_version=stale_b["row_version"],
                        chat_row_version=stale_b["chat_row_version"])
        stale_b["claimed_by"] = 8
        with self.assertLogs("bot.db", "WARNING") as logs:
            db.persist_session("irina", 5, stale_b)
        self.assertEqual(db.get_order("B")["status"], "quoted", "этого мы не меняли")
        self.assertIn("row=order", logs.output[0])
        self.assertIn("order=B", logs.output[0])

    def test_archiving_the_focused_order_moves_focus_on_next_save(self):
        self.seed_two()
        db.archive_order("irina", 5, db.get_order("A"))
        self.assertIsNone(db.get_session("irina", 5)["focus_order_id"])
        self.assertEqual([o["order_id"] for o in db.list_chat_orders("irina", 5)], ["B"])


class OneDiscountAcrossLiveOrders(Base):
    """Скидка, которая положена клиенту один раз, не достаётся двум открытым заказам сразу —
    ни у одной персоны, ни через другую (issues.md #13, #36). С #63 это скидка за сомнение
    (только первый заказ); прежняя реферальная скидка новому клиенту отменена."""

    def test_only_one_of_two_live_orders_gets_the_hesitation_discount(self):
        db.save_session("irina", 9, messages=[], collected={"work_type": "Эссе"}, greeted=True, done=False,
                        order_id="A", status="discount_offered")
        db.save_session("irina", 9, messages=[], collected={"work_type": "Эссе"}, greeted=True, done=False,
                        order_id="B", status="discount_offered")
        self.assertTrue(db.reserve_decline_discount(9, "A"))
        self.assertTrue(db.reserve_decline_discount(9, "A"), "повторно за тот же заказ — можно")
        self.assertFalse(db.reserve_decline_discount(9, "B"))
        # и через другую персону (тот же клиент) — тоже нельзя (issues.md #13)
        db.save_session("albert", 9, messages=[], collected={}, greeted=True, done=False, order_id="C")
        self.assertFalse(db.reserve_decline_discount(9, "C"))

    def test_archived_paid_order_means_not_the_first_order(self):
        db.save_session("irina", 9, messages=[], collected={"work_type": "Курсовая"}, greeted=True, done=False,
                        order_id="old", status="completed")
        db.archive_order("irina", 9, db.get_order("old"))
        self.assertFalse(db.reserve_decline_discount(9, "new"))


if __name__ == "__main__":
    unittest.main()
