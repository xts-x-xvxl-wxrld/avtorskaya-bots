"""Офлайн-тесты шага 5 редизайна бота команды (bot/control_bot.py, issues.md #40):
«🙅 Отказаться» — исполнитель просит снять с него заказ, решает админ.

- новые поля заказа release_requested_at / release_reason добавляются к старой базе сами;
- кнопка только у исполнителя, на своём заказе, пока заказ можно передать; после запроса —
  «↩️ Отозвать запрос на отказ»;
- причина — следующим сообщением, с «✖ Отмена»; админам приходит карточка очереди;
- в «📥 Ждут решения» запрос стоит после проверок; кнопки — «↩️ В свободные» (только пока
  работа не сдана), «👉 Передать», «✋ Оставить у …»;
- любое решение или отзыв снимает запрос, старые кнопки отвечают «запроса уже нет».

Запуск:  python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
from tests.test_home_queue import Base, _data  # noqa: E402
from tests.test_menu_cards import ADMIN, CLIENT_NAME, WRITER, _texts  # noqa: E402
from tests.test_submit_button import FakeMessage, FakeNewMessageEvent, FakeTelegramClient  # noqa: E402

ORDER = "irina-1-a"
OTHER_ADMIN = 303
REASON = "Заболела, до срока не успею"


class ReleaseBase(Base):
    def setUp(self):
        super().setUp()
        db.add_staff(OTHER_ADMIN, "second_admin", "admin", ADMIN)
        self.client = FakeTelegramClient.last

    async def tap_release(self, data: str, sender_id: int = WRITER):
        return await self.tap(data, sender_id=sender_id, handler="_cb_release")

    async def tap_order(self, data: str, sender_id: int = ADMIN):
        return await self.tap(data, sender_id=sender_id, handler="_cb_order")

    async def type_text(self, text: str, sender_id: int = WRITER, file: str | None = None):
        event = FakeNewMessageEvent(FakeMessage(file), raw_text=text, sender_id=sender_id)
        await self.client.handler("_catch_pending_admin_input")[1](event)
        return event

    def request(self, order_id=ORDER, chat_id=1, at="2026-12-15 11:00:00", **extra):
        extra.setdefault("claimed_by", WRITER)
        return self.seed(order_id=order_id, chat_id=chat_id, release_requested_at=at,
                         release_reason=REASON, **extra)

    def sent_to(self, telegram_id: int) -> list[tuple[str, list]]:
        return [(text, buttons) for to, text, buttons in self.client.sent if to == telegram_id]


class Migration(unittest.TestCase):
    def test_old_database_gets_the_new_columns(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            orig = db.DB_PATH
            db.DB_PATH = Path(tmp) / "bot.db"
            try:
                conn = sqlite3.connect(db.DB_PATH)
                conn.execute("CREATE TABLE active_orders (order_id TEXT PRIMARY KEY, persona TEXT NOT NULL, "
                             "chat_id INTEGER NOT NULL, collected TEXT NOT NULL DEFAULT '{}', status TEXT, "
                             "claimed_by INTEGER)")
                conn.execute("INSERT INTO active_orders (order_id, persona, chat_id, status, claimed_by) "
                             "VALUES ('irina-1-a', 'irina', 1, 'in_progress', 42)")
                conn.commit()
                conn.close()
                order = db.get_order("irina-1-a")
                self.assertIsNone(order["release_requested_at"])
                self.assertIsNone(order["release_reason"])
                self.assertEqual(order["claimed_by"], 42, "старые данные на месте")
                self.assertEqual(db.list_release_requests(), [])
            finally:
                db.DB_PATH = orig


class WriterButton(ReleaseBase):
    def buttons(self, sender_id=WRITER):
        return _data(control_bot._my_order_buttons(db.get_order(ORDER), sender_id) or [])

    def test_only_writer_on_own_open_order(self):
        for status in ("in_progress", "revision_requested", "revision_in_progress"):
            self.seed(claimed_by=WRITER, status=status)
            self.assertIn(f"rl:ask:{ORDER}", self.buttons(), status)
        for status in ("awaiting_final_payment", "completed"):
            self.seed(claimed_by=WRITER, status=status)
            self.assertNotIn(f"rl:ask:{ORDER}", self.buttons(), status)
        self.seed(claimed_by=ADMIN)
        self.assertFalse([d for d in self.buttons(ADMIN) if d.startswith("rl:")],
                         "админ передаёт свой заказ кнопками заказа, без запроса")
        self.seed(claimed_by=WRITER)
        self.assertEqual(self.buttons(ADMIN), [], "чужой заказ")

    def test_pending_request_turns_into_withdraw(self):
        self.request()
        self.assertIn(f"rl:undo:{ORDER}", self.buttons())
        self.assertNotIn(f"rl:ask:{ORDER}", self.buttons())
        text, _ = control_bot._card_view("my", 0, "worker", WRITER)
        self.assertIn(control_bot.RELEASE_PENDING_NOTE, text)

    def test_callback_data_fits_with_real_long_ids(self):
        long_order = f"albert-{10 ** 12}-{1765800000000000000}"
        self.request(order_id=long_order, chat_id=10 ** 12)
        session = db.get_order(long_order)
        _, rows = control_bot._release_card(session, {WRITER: "@a_rather_long_username_here"}, ctx="q999")
        rows += [control_bot._alert_nav_row(control_bot._queue_card_id(session, "rl"))]
        rows += control_bot._my_order_buttons(session, WRITER)
        for data in _data(rows):
            self.assertLessEqual(len(data.encode()), control_bot.CALLBACK_DATA_LIMIT, data)


class AskFlow(ReleaseBase):
    async def test_reason_goes_to_admins_and_order_stays_with_writer(self):
        self.seed(claimed_by=WRITER)
        event = await self.tap_release(f"rl:ask:{ORDER}")
        text, rows = event.edits[0]
        self.assertIn("почему отказываетесь", text)
        self.assertIn("увидят только админы", text)
        self.assertNotIn(CLIENT_NAME, text)
        self.assertEqual(_data(rows), [f"m:cancel:{control_bot.RELEASE_REASON_KIND}"])
        self.assertIsNone(db.get_order(ORDER)["release_requested_at"], "до причины ничего не меняется")

        reply = await self.type_text(REASON)
        order = db.get_order(ORDER)
        self.assertEqual(order["claimed_by"], WRITER, "заказ остаётся за исполнителем")
        self.assertEqual(order["release_reason"], REASON)
        self.assertIsNotNone(order["release_requested_at"])
        self.assertIsNone(db.get_pending_admin_input(WRITER))

        text, rows = reply.replies[0]
        self.assertIn("Запрос на отказ отправлен", text)
        self.assertNotIn(CLIENT_NAME, text)
        self.assertIn(f"rl:undo:{ORDER}", _data(rows))

        for admin in (ADMIN, OTHER_ADMIN):
            (text, rows), = self.sent_to(admin)
            self.assertIn("хочет отказаться от заказа", text)
            self.assertIn(REASON, text)
            self.assertIn("в работе, ещё не сдана", text)
            self.assertNotIn("/", text, "без набираемых команд")
            self.assertEqual(_data(rows), [f"o:fr:-:{ORDER}", f"o:pk:-:{ORDER}", f"rl:keep:{ORDER}",
                                           f"m:full:queue:0:rl-{ORDER}", "m:home"])
            self.assertEqual(_texts(rows)[2], "✋ Оставить у @boss")

    async def test_cancel_and_empty_text(self):
        self.seed(claimed_by=WRITER)
        await self.tap_release(f"rl:ask:{ORDER}")
        reply = await self.type_text("", file="screenshot.png")
        self.assertIn("Нужна причина", reply.replies[0][0])
        self.assertIsNotNone(db.get_pending_admin_input(WRITER), "вопрос остаётся открытым")
        event = await self.tap(f"m:cancel:{control_bot.RELEASE_REASON_KIND}", sender_id=WRITER)
        self.assertIn("✖ Отменено", event.edits[0][0])
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertIsNone(db.get_order(ORDER)["release_requested_at"])
        self.assertEqual(self.client.sent, [], "админам ничего не ушло")

    async def test_cannot_ask_twice_or_for_someone_elses_order(self):
        self.request()
        event = await self.tap_release(f"rl:ask:{ORDER}")
        self.assertEqual(event.answers, [("Запрос на отказ уже отправлен — ждите ответа админа.", True)])
        self.seed(claimed_by=ADMIN)
        event = await self.tap_release(f"rl:ask:{ORDER}")
        self.assertEqual(event.answers, [("Этот заказ закреплён не за вами.", True)])
        self.assertIsNone(db.get_pending_admin_input(WRITER))

    async def test_order_taken_away_while_typing(self):
        self.seed(claimed_by=WRITER)
        await self.tap_release(f"rl:ask:{ORDER}")
        self.seed(claimed_by=ADMIN)  # админ успел передать заказ
        reply = await self.type_text(REASON)
        self.assertIn("закреплён не за вами", reply.replies[0][0])
        self.assertIsNone(db.get_order(ORDER)["release_requested_at"])

    async def test_withdraw(self):
        self.request()
        event = await self.tap_release(f"rl:undo:{ORDER}")
        self.assertEqual(event.answers, [(None, False)])
        self.assertIn("↩️ Запрос на отказ отозван", event.edits[0][0])
        order = db.get_order(ORDER)
        self.assertIsNone(order["release_requested_at"])
        self.assertIsNone(order["release_reason"])
        self.assertEqual(order["claimed_by"], WRITER)
        self.assertIn("отозвал(а) запрос", self.sent_to(ADMIN)[0][0])

        event = await self.tap_release(f"rl:keep:{ORDER}", sender_id=ADMIN)
        self.assertEqual(event.answers, [(control_bot.RELEASE_GONE_TEXT, True)], "старая кнопка админа")
        event = await self.tap_release(f"rl:undo:{ORDER}")
        self.assertEqual(event.answers, [(control_bot.RELEASE_GONE_TEXT, True)])


class AdminDecision(ReleaseBase):
    def test_queue_order_and_buttons(self):
        self.seed(order_id="irina-1-a", chat_id=1, claimed_by=WRITER, delivered_at="2026-12-15 12:00:00")
        self.request(order_id="irina-2-a", chat_id=2, at="2026-12-15 08:00:00")
        self.escalate(order_id="irina-3-a", chat_id=3)
        self.request(order_id="irina-4-a", chat_id=4, status="revision_in_progress", at="2026-12-15 07:00:00")
        self.request(order_id="irina-5-a", chat_id=5, status="awaiting_final_payment")  # запрос потерял смысл
        ids = [s["_card_id"] for s in control_bot._cat_queue_fetch(ADMIN)]
        self.assertEqual(ids, ["e-irina-3", "d-irina-1-a", "rl-irina-4-a", "rl-irina-2-a"])

        text, rows = control_bot._card_view("queue", 2, "admin", ADMIN)
        self.assertIn("правки у исполнителя", text)
        self.assertEqual([d for d in _data(rows) if d.startswith(("o:", "rl:"))],
                         ["o:pk:q2:irina-4-a", "rl:keep:irina-4-a"], "правки в свободные не вернуть")
        self.assertEqual(text.count(control_bot.RELEASE_PENDING_NOTE), 0, "в карточке запроса — без повтора")

        text, rows = control_bot._card_view("queue", 3, "admin", ADMIN, full=True)
        self.assertIn(REASON, text)
        self.assertIn("o:fr:q3:irina-2-a", _data(rows))
        self.assertIn("m:cat:queue:3:rl-irina-2-a", _data(rows), "«Свернуть» — к той же карточке")

    def test_delivered_work_cannot_go_back_to_free(self):
        self.request(delivered_at="2026-12-15 10:00:00")
        _, rows = control_bot._release_card(db.get_order(ORDER), ctx=None)
        self.assertEqual(_data(rows), [f"o:pk:-:{ORDER}", f"rl:keep:{ORDER}"])

    def test_admin_order_card_shows_the_request(self):
        self.request()
        text, _ = control_bot._card_view("active", 0, "admin", ADMIN)
        self.assertIn(control_bot.RELEASE_PENDING_NOTE, text)

    async def test_back_to_free_grants_the_request(self):
        self.request(broadcast_sent=True)
        event = await self.tap_order(f"o:yfr:q0:{ORDER}")
        order = db.get_order(ORDER)
        self.assertIsNone(order["claimed_by"])
        self.assertIsNone(order["release_requested_at"])
        self.assertIsNone(order["release_reason"])
        self.assertFalse(order["broadcast_sent"], "команде снова придёт оповещение")
        self.assertIn("↩️ Возвращён в свободные", event.edits[0][0])
        self.assertEqual(_data(event.edits[0][1]), ["m:cat:queue:0", "m:home"])
        self.assertIn("Ваш запрос на отказ принят", self.sent_to(WRITER)[0][0])
        self.assertEqual(control_bot._cat_queue_fetch(ADMIN), [])

    async def test_hand_over_grants_the_request(self):
        self.request()
        await self.tap_order(f"o:yto:q0:{ORDER}:{OTHER_ADMIN}")
        order = db.get_order(ORDER)
        self.assertEqual(order["claimed_by"], OTHER_ADMIN)
        self.assertIsNone(order["release_requested_at"])
        self.assertIn("Ваш запрос на отказ принят", self.sent_to(WRITER)[0][0])

    async def test_keep_without_comment(self):
        self.request()
        event = await self.tap_release(f"rl:keep:{ORDER}", sender_id=ADMIN)
        text, rows = event.edits[0]
        self.assertIn("Оставить заказ у @boss?", text)
        self.assertEqual(_data(rows), [f"rl:kp:{ORDER}", f"m:cancel:{control_bot.RELEASE_KEEP_KIND}"])
        self.assertIsNotNone(db.get_order(ORDER)["release_requested_at"], "до ответа ничего не меняется")

        event = await self.tap_release(f"rl:kp:{ORDER}", sender_id=ADMIN)
        self.assertIn("✋ Заказ оставлен у исполнителя · @boss", event.edits[0][0])
        self.assertEqual(_data(event.edits[0][1]), ["m:cat:queue:0", "m:home"])
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        order = db.get_order(ORDER)
        self.assertEqual(order["claimed_by"], WRITER)
        self.assertIsNone(order["release_requested_at"])
        (text, rows), = self.sent_to(WRITER)
        self.assertIn("Админ оставил заказ за вами", text)
        self.assertNotIn("Комментарий", text)
        self.assertNotIn(CLIENT_NAME, text)
        self.assertIn(f"rl:ask:{ORDER}", _data(rows), "можно попросить снова")

        event = await self.tap_release(f"rl:kp:{ORDER}", sender_id=OTHER_ADMIN)
        self.assertEqual(event.answers, [(control_bot.RELEASE_GONE_TEXT, True)], "второй админ опоздал")

    async def test_keep_with_comment(self):
        self.request()
        await self.tap_release(f"rl:keep:{ORDER}", sender_id=ADMIN)
        reply = await self.type_text("Срок продлим на два дня", sender_id=ADMIN)
        self.assertIn("✋ Заказ оставлен у исполнителя", reply.replies[0][0])
        (text, _), = self.sent_to(WRITER)
        self.assertIn("Комментарий админа:\nСрок продлим на два дня", text)
        self.assertIsNone(db.get_order(ORDER)["release_requested_at"])

    async def test_writer_cannot_decide(self):
        self.request()
        for data in (f"rl:keep:{ORDER}", f"rl:kp:{ORDER}"):
            event = await self.tap_release(data)
            self.assertEqual(event.answers, [("Нет доступа.", True)], data)
        self.assertIsNotNone(db.get_order(ORDER)["release_requested_at"])


if __name__ == "__main__":
    unittest.main()
