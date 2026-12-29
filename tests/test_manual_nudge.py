"""Офлайн-тесты шага 6 редизайна бота команды (issues.md #40): «📨 Напомнить клиенту» на
карточках «⏳ Ждём клиента».

- новые поля заказа manual_nudge_requested_at / manual_nudge_by / manual_nudge_at
  добавляются к старой базе сами;
- кнопка только после автонапоминания и через 24 ч после него, один раз на заказ, не на
  паузе и не сразу после ручного напоминания по другому заказу того же клиента;
- экран подтверждения показывает точный текст; бот команды только ставит запрос;
- отправляет планировщик персоны тем же текстом, что и автонапоминание, и заново проверяет
  всё перед отправкой: клиент написал / пауза — запрос снимается, ничего не уходит.

Запуск:  python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db, scheduler  # noqa: E402
from tests.test_home_queue import Base, _data  # noqa: E402
from tests.test_menu_cards import ADMIN, CLIENT_NAME, WRITER, _texts  # noqa: E402
from tests.test_multi_order_scheduler import Client, hours_ago  # noqa: E402

ORDER = "irina-1-a"
NUDGE_BUTTON = "📨 Напомнить клиенту"


class Migration(unittest.TestCase):
    def test_old_database_gets_the_new_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            orig = db.DB_PATH
            db.DB_PATH = Path(tmp) / "bot.db"
            try:
                conn = sqlite3.connect(db.DB_PATH)
                conn.execute("CREATE TABLE active_orders (order_id TEXT PRIMARY KEY, persona TEXT NOT NULL, "
                             "chat_id INTEGER NOT NULL, collected TEXT NOT NULL DEFAULT '{}', status TEXT, "
                             "nudged_at TEXT)")
                conn.execute("INSERT INTO active_orders (order_id, persona, chat_id, status, nudged_at) "
                             "VALUES ('irina-1-a', 'irina', 1, 'quoted', '2026-12-14 10:00:00')")
                conn.commit()
                conn.close()
                order = db.get_order("irina-1-a")
                for field in ("manual_nudge_requested_at", "manual_nudge_by", "manual_nudge_at"):
                    self.assertIsNone(order[field], field)
                self.assertEqual(order["nudged_at"], "2026-12-14 10:00:00", "старые данные на месте")
                self.assertEqual(db.list_pending_manual_nudges("irina"), [])
            finally:
                db.DB_PATH = orig


class NudgeBase(Base):
    def stalled(self, order_id=ORDER, chat_id=1, status="quoted", nudged=30, **extra):
        extra.setdefault("last_activity_at", hours_ago(nudged + 20 if nudged is not None else 30))
        return self.seed(order_id=order_id, chat_id=chat_id, status=status,
                         nudged_at=hours_ago(nudged) if nudged is not None else None, **extra)

    def card(self, index=0):
        return control_bot._card_view("stalled", index, "admin", ADMIN, names={ADMIN: "@boss"})

    async def tap_order(self, data: str, sender_id: int = ADMIN):
        return await self.tap(data, sender_id=sender_id, handler="_cb_order")


class Blocker(NudgeBase):
    def blocker(self, order_id=ORDER):
        return scheduler.manual_nudge_blocker(db.get_order(order_id))

    def test_allowed_only_24h_after_the_automatic_reminder(self):
        self.stalled(nudged=None)
        self.assertIn("Автонапоминания", self.blocker())
        self.stalled(nudged=5)
        self.assertIn("24 ч", self.blocker())
        self.stalled(nudged=25)
        self.assertIsNone(self.blocker())

    def test_every_waiting_status_is_allowed_and_nothing_else(self):
        for status in ("quoted", "discount_offered", "awaiting_prepayment", "awaiting_final_payment"):
            self.stalled(status=status)
            self.assertIsNone(self.blocker(), status)
        for status in ("collecting", "in_progress", "completed"):
            self.stalled(status=status)
            self.assertEqual(self.blocker(), "Заказ уже не ждёт клиента.", status)

    def test_once_per_order_and_not_while_paused_or_queued(self):
        self.stalled(paused=True)
        self.assertIn("пауз", self.blocker())
        self.stalled(manual_nudge_requested_at=hours_ago(0.1), manual_nudge_by=ADMIN)
        self.assertIn("в очередь", self.blocker())
        self.assertIsNone(scheduler.manual_nudge_blocker(db.get_order(ORDER), sending=True),
                          "сам планировщик свой запрос не считает помехой")
        self.stalled(manual_nudge_at=hours_ago(100))
        self.assertIn("только один раз", self.blocker())

    def test_one_manual_reminder_per_client_at_a_time(self):
        self.stalled(order_id="irina-1-a", manual_nudge_at=hours_ago(2), manual_nudge_by=ADMIN)
        self.stalled(order_id="irina-1-b")
        self.assertIn("по другому заказу", self.blocker("irina-1-b"))
        self.stalled(order_id="irina-1-a", manual_nudge_at=hours_ago(30), manual_nudge_by=ADMIN)
        self.assertIsNone(self.blocker("irina-1-b"), "через сутки — можно и по второму заказу")


class StalledCard(NudgeBase):
    def test_button_and_lines(self):
        self.stalled(nudged=None)
        text, rows = self.card()
        self.assertIn("🔔 Автонапоминание после последнего сообщения клиента ещё не отправлялось", text)
        self.assertNotIn(NUDGE_BUTTON, _texts(rows))

        self.stalled(nudged=5)
        text, rows = self.card()
        self.assertIn("🔔 Автонапоминание: отправлено", text)
        self.assertIn("📨 Напомнить вручную можно будет через 19 ч", text)
        self.assertNotIn(NUDGE_BUTTON, _texts(rows))

        self.stalled(nudged=30)
        text, rows = self.card()
        self.assertNotIn("можно будет", text)
        self.assertIn(NUDGE_BUTTON, _texts(rows))
        self.assertIn(f"o:nd:s0:{ORDER}", _data(rows))

    def test_after_the_reminder_shows_who_and_when(self):
        self.stalled(manual_nudge_requested_at=hours_ago(0.01), manual_nudge_by=ADMIN)
        text, rows = self.card()
        self.assertIn("📨 Ручное напоминание отправляется · @boss", text)
        self.assertNotIn(NUDGE_BUTTON, _texts(rows))
        # Полночь сегодняшнего дня: всегда «сегодня» и никогда не в будущем. С hours_ago(0.5) тест
        # падал с 00:00 до 00:30 — полчаса назад было вчера, и карточка верно писала «вчера в …».
        today_midnight = f"{date.today():%Y-%m-%d} 00:00:00"
        self.stalled(manual_nudge_at=today_midnight, manual_nudge_by=ADMIN)
        text, rows = self.card()
        self.assertIn("📨 Напомнено вручную · @boss, сегодня в", text)
        self.assertNotIn(NUDGE_BUTTON, _texts(rows))

    def test_no_button_while_paused(self):
        self.stalled(paused=True)
        _, rows = self.card()
        self.assertNotIn(NUDGE_BUTTON, _texts(rows))

    def test_callback_data_fits_with_real_long_ids(self):
        long_order = f"albert-{10 ** 12}-{1765800000000000000}"
        self.stalled(order_id=long_order, chat_id=10 ** 12)
        session = db.get_order(long_order)
        session["_ctx"] = "s999"
        _, rows = control_bot._cat_stalled_card(session, "admin", {})
        self.assertIn(NUDGE_BUTTON, _texts(rows))
        for data in _data(rows):
            self.assertLessEqual(len(data.encode()), control_bot.CALLBACK_DATA_LIMIT, data)


class ConfirmAndQueue(NudgeBase):
    async def test_confirm_screen_shows_the_exact_text_then_queues(self):
        self.stalled(status="awaiting_prepayment")
        event = await self.tap_order(f"o:nd:s0:{ORDER}")
        text, rows = event.edits[0]
        self.assertIn("от имени «Ирина»", text)
        self.assertIn(f"«{scheduler.PAYMENT_SILENCE_NUDGE_TEXT}»", text)
        self.assertIn("только один раз", text)
        self.assertEqual(_data(rows), [f"o:ynd:s0:{ORDER}", f"m:cat:stalled:0:{ORDER}"])
        self.assertIsNone(db.get_order(ORDER)["manual_nudge_requested_at"], "до подтверждения ничего")

        event = await self.tap_order(f"o:ynd:s0:{ORDER}")
        order = db.get_order(ORDER)
        self.assertIsNotNone(order["manual_nudge_requested_at"])
        self.assertEqual(order["manual_nudge_by"], ADMIN)
        self.assertIsNone(order["manual_nudge_at"], "отправляет планировщик персоны, не бот команды")
        text, rows = event.edits[0]
        self.assertIn("📨 Напоминание клиенту поставлено в очередь · @boss", text)
        self.assertIn("📨 Ручное напоминание отправляется", text)
        self.assertNotIn(NUDGE_BUTTON, _texts(rows))

        again = await self.tap_order(f"o:ynd:s0:{ORDER}")
        self.assertEqual(again.answers, [("Напоминание уже поставлено в очередь на отправку.", True)])

    async def test_too_early_or_writer_is_refused(self):
        self.stalled(nudged=5)
        event = await self.tap_order(f"o:nd:-:{ORDER}")
        self.assertEqual(event.edits, [])
        self.assertIn("24 ч", event.answers[0][0])
        self.stalled()
        event = await self.tap_order(f"o:ynd:-:{ORDER}", sender_id=WRITER)
        self.assertEqual(event.answers, [("Нет доступа.", True)])
        self.assertIsNone(db.get_order(ORDER)["manual_nudge_requested_at"])

    def test_queueing_is_atomic(self):
        self.stalled()
        self.assertTrue(db.request_manual_nudge(ORDER, ADMIN))
        self.assertFalse(db.request_manual_nudge(ORDER, 999), "второй админ одновременно — не попадёт")
        self.assertEqual(db.get_order(ORDER)["manual_nudge_by"], ADMIN)


class SchedulerSends(NudgeBase):
    def queue(self, **extra):
        self.stalled(**extra)
        db.request_manual_nudge(ORDER, ADMIN)

    async def test_sends_the_automatic_text_once(self):
        self.queue()
        client = Client()
        await scheduler.check_manual_nudges(client, "irina", "Ирина")
        self.assertEqual(client.messages, [(1, scheduler.NUDGE_TEXT)])
        order = db.get_order(ORDER)
        self.assertIsNotNone(order["manual_nudge_at"])
        self.assertIsNone(order["manual_nudge_requested_at"])
        self.assertEqual(order["manual_nudge_by"], ADMIN)
        last = db.get_session("irina", 1)["messages"][-1]
        self.assertEqual((last["role"], last["content"], last["order"]), ("assistant", scheduler.NUDGE_TEXT, ORDER),
                         "в переписке — чтобы модель знала, что ей напомнили")
        self.assertEqual(db.list_pending_manual_nudges("irina"), [])

        await scheduler.check_manual_nudges(client, "irina", "Ирина")
        self.assertEqual(len(client.messages), 1, "второй тик ничего не шлёт")
        self.assertIn("только один раз", scheduler.manual_nudge_blocker(db.get_order(ORDER)))

    async def test_other_persona_does_not_send_it(self):
        self.queue()
        client = Client()
        await scheduler.check_manual_nudges(client, "albert", "Альберт")
        self.assertEqual(client.messages, [])
        self.assertIsNotNone(db.get_order(ORDER)["manual_nudge_requested_at"])

    async def test_client_wrote_or_chat_paused_meanwhile_drops_the_request(self):
        for change in ({"nudged_at": None}, {"paused": True}, {"status": "in_progress"}):
            self.queue()
            if "paused" in change:
                self.assertTrue(control_bot._apply_pause_chat("irina", 1))
            else:
                db.save_order_state(ORDER, **change)
            client = Client()
            await scheduler.check_manual_nudges(client, "irina", "Ирина")
            self.assertEqual(client.messages, [], change)
            order = db.get_order(ORDER)
            self.assertIsNone(order["manual_nudge_requested_at"], change)
            self.assertIsNone(order["manual_nudge_at"], change)

    async def test_busy_chat_waits_for_the_next_tick(self):
        self.queue()
        client = Client()
        with mock.patch.object(agent, "chat_is_busy", return_value=True):
            await scheduler.check_manual_nudges(client, "irina", "Ирина")
        self.assertEqual(client.messages, [])
        self.assertIsNotNone(db.get_order(ORDER)["manual_nudge_requested_at"])
        await scheduler.check_manual_nudges(client, "irina", "Ирина")
        self.assertEqual(len(client.messages), 1)

    async def test_send_failure_keeps_the_request_and_counts_it(self):
        self.queue()
        client = Client()
        client.send_message = mock.AsyncMock(side_effect=ConnectionError("нет сети"))
        await scheduler.check_manual_nudges(client, "irina", "Ирина")
        order = db.get_order(ORDER)
        self.assertIsNotNone(order["manual_nudge_requested_at"], "повторим на следующем тике")
        self.assertIsNone(order["manual_nudge_at"])
        self.assertEqual(order["client_send_failures"], 1, "после нескольких неудач админам придёт алерт")

    async def test_names_the_work_when_the_client_has_two_orders(self):
        self.stalled(order_id="irina-1-b", collected={"work_type": "эссе"}, nudged=30)
        self.queue(collected={"work_type": "курсовая"})
        client = Client()
        await scheduler.check_manual_nudges(client, "irina", "Ирина")
        (_, text), = client.messages
        self.assertEqual(text, "Добрый день! Я по курсовой. Что решили по заказу?")
        self.assertNotIn(CLIENT_NAME, text)

    def test_scheduler_loop_runs_it(self):
        import inspect
        self.assertIn("check_manual_nudges", inspect.getsource(scheduler.run_loop))


if __name__ == "__main__":
    unittest.main()
