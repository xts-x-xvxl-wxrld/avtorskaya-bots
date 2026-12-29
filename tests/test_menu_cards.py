"""Офлайн-тесты карточек и пейджера /start-меню (bot/control_bot.py, issues.md #40, шаг 1).

Каждый раздел меню — одна карточка на экран: короткая версия влезает в экран телефона,
полная открывается «📖 Подробнее». Под карточкой всегда: её кнопки, пейджер `◀️ n / N ▶️`
(если карточек больше одной) и «🏠 Меню». Исполнитель не видит клиента, цену и оплату.

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
from tests.test_submit_button import (FakeCallbackEvent, FakeTelegramClient, _StopLoop,  # noqa: E402
                                      _button_data)

WRITER = 42
ADMIN = 900
CLIENT_NAME = "@secret_client"
# Как в db.new_order_id: персона, chat_id (10 цифр у новых аккаунтов) и time_ns().
LONG_ORDER_ID = "albert-7012345678-1765800000123456789"


def _texts(buttons) -> list[str]:
    return [b.text for row in (buttons or []) for b in row]


class CardsBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        self._env = mock.patch.dict(os.environ, {"ADMIN_TELEGRAM_IDS": str(ADMIN),
                                                 "WORKER_TELEGRAM_IDS": str(WRITER)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def seed(self, order_id="irina-1-a", chat_id=1, status="in_progress", claimed_by=None, collected=None, **extra):
        fields = {"work_type": "курсовая", "topic": "Влияние цифровизации на малый бизнес",
                  "deadline": (date.today() + timedelta(days=5)).isoformat(), "originality": "70%",
                  "page_count": 30}
        fields.update(collected or {})
        extra.setdefault("client_username", CLIENT_NAME)
        db.save_session("irina", chat_id, messages=[], collected=fields, greeted=True, done=False,
                        order_id=order_id, status=status, claimed_by=claimed_by, **extra)
        return db.get_order(order_id)


class ShortAndFullCards(CardsBase):
    def test_short_card_is_a_few_readable_lines(self):
        order = self.seed(collected={"topic": "Очень длинная тема " * 20, "wishes": "Без воды"})
        text = control_bot._short_card(order, "worker")
        lines = text.split("\n")
        self.assertEqual(lines[0], "📚 Курсовая «Очень длинная тема Очень…» · 30 стр.")
        self.assertEqual(lines[1], "🆓 Свободен")
        self.assertIn("⏰ " + control_bot._human_day(date.today() + timedelta(days=5)) + " (через 5 дн.)", lines)
        self.assertIn("🎓 Оригинальность: 70%", lines)
        topic = next(line for line in lines if line.startswith("📝"))
        self.assertTrue(topic.endswith("…"))
        self.assertLessEqual(len(topic), control_bot.SHORT_TOPIC_CHARS + 3)
        self.assertLessEqual(len(lines), 15, "карточка — один экран телефона")
        self.assertIn("💬 Пожелания: Без воды", lines, "что нужно сделать, видно сразу (issues.md #123)")
        self.assertNotRegex(text, r"\d{4}-\d{2}-\d{2}", "даты — по-человечески, не ГГГГ-ММ-ДД")

    def test_empty_fields_are_hidden(self):
        order = self.seed(collected={"originality": None, "page_count": None, "topic": None})
        short = control_bot._short_card(order, "worker")
        full = control_bot._full_card(order, "worker")
        self.assertEqual(short.split("\n")[0], "📚 Курсовая")
        for text in (short, full):
            self.assertNotIn("None", text)
            self.assertNotIn("🎓", text)
            self.assertNotIn("📝", text)
        self.assertNotIn("💬 Пожелания", full)

    def test_full_card_has_sections_and_the_whole_topic(self):
        topic = "Влияние цифровизации на малый бизнес в регионах России: опыт 2020–2025 годов и прогноз"
        order = self.seed(collected={"topic": topic, "wishes": "Без воды", "methodics": "приложена"},
                          claimed_by=WRITER, claimed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        full = control_bot._full_card(order, "worker")
        for block in ("📝 Тема\n" + topic, "🎓 Оригинальность: 70%", "📘 Методичка: приложена\n💬 Пожелания: Без воды",
                      "🕒 Взят в работу: сегодня в ", "\n🛠 В работе\n"):
            self.assertIn(block, full)
        self.assertNotIn("irina-1-a", full, "в номере заказа — id клиента (issues.md #123)")

    def test_full_card_never_exceeds_a_telegram_message(self):
        order = self.seed(collected={"topic": "т" * 5000, "wishes": "п" * 5000, "methodics": "м" * 5000})
        self.assertLessEqual(len(control_bot._full_card(order, "admin")), 4096)
        text, _ = control_bot._card_view("orders", 0, "admin", ADMIN, full=True)
        self.assertLessEqual(len(text), 4096)

    def test_writer_cards_never_show_client_or_money(self):
        order = self.seed(claimed_by=WRITER, price=12000, prepaid_amount=6000)
        for text in (control_bot._short_card(order, "worker"), control_bot._full_card(order, "worker")):
            self.assertNotIn(CLIENT_NAME, text)
            self.assertNotIn("₽", text)
            self.assertNotIn("12000", text)
            self.assertNotIn("👤", text)
        for key in ("orders", "my"):
            for full in (False, True):
                text, _ = control_bot._card_view(key, 0, "worker", WRITER, full=full)
                self.assertNotIn(CLIENT_NAME, text, (key, full))
                self.assertNotIn("₽", text, (key, full))

    def test_admin_short_card_shows_client_money_and_writer(self):
        order = self.seed(claimed_by=WRITER, price=12000, prepaid_amount=6000)
        lines = control_bot._short_card(order, "admin", {WRITER: "@writer"}).split("\n")
        self.assertIn(f"👤 {CLIENT_NAME} · Ирина", lines)
        self.assertIn("💰 12000 ₽ · оплачено 6000 ₽", lines)
        self.assertIn("✍️ @writer", lines)
        self.assertIn("➡️ Ждёт сдачи", lines)

    def test_next_step_lines(self):
        self.seed(claimed_by=WRITER, delivered_at="2026-12-15 10:00:00")
        self.assertIn("🔎 Сдано, ждёт проверки администратора",
                      control_bot._short_card(db.get_order("irina-1-a"), "worker"))
        self.seed(claimed_by=WRITER, status="revision_in_progress", correction_urgent=True)
        lines = control_bot._short_card(db.get_order("irina-1-a"), "worker").split("\n")
        self.assertEqual(lines[-2:], ["✏️ Есть правки — нужен ответ", "🚨 Правки срочные"])

    def test_removed_writer_is_flagged_on_admin_cards(self):
        order = self.seed(claimed_by=12345)  # не в команде
        self.assertIn("⚠️ Исполнитель больше не в команде", control_bot._short_card(order, "admin"))
        full = control_bot._full_card(order, "admin")
        self.assertIn("передайте заказ кнопкой «👉 Передать»", full)
        self.assertNotIn("/reassign", full, "typed-команд в карточках больше нет (issues.md #40)")

    def test_human_dates(self):
        now = datetime.now()
        self.assertEqual(control_bot._human_time(now.strftime("%Y-%m-%d %H:%M:%S")), f"сегодня в {now:%H:%M}")
        yesterday = now - timedelta(days=1)
        self.assertEqual(control_bot._human_time(yesterday.strftime("%Y-%m-%d %H:%M:%S")),
                         f"вчера в {yesterday:%H:%M}")
        self.assertEqual(control_bot._human_time("2026-03-08 09:05:00"), "8 мар в 09:05")
        self.assertEqual(control_bot._human_deadline("к концу семестра"), "к концу семестра")
        self.assertEqual(control_bot._human_deadline(date.today().isoformat()), f"{control_bot._human_day(date.today())} (сегодня)")


class Pager(CardsBase):
    def seed_three(self):
        for i in range(3):
            self.seed(order_id=f"irina-{i + 1}-a", chat_id=i + 1, collected={"topic": f"Тема {i + 1}"})

    def test_one_card_per_screen_with_wrapping_pager(self):
        self.seed_three()
        text, rows = control_bot._card_view("orders", 0, "worker", WRITER)
        self.assertIn("Тема 1", text)
        self.assertNotIn("Тема 2", text)
        self.assertEqual([b.text for b in rows[0]], ["📖 Подробнее", "✅ Взять заказ"])
        self.assertEqual([b.text for b in rows[-2]], ["◀️", "1 / 3", "▶️"])
        self.assertEqual(_button_data([rows[-2]]), [b"m:cat:orders:2", b"m:noop", b"m:cat:orders:1"])
        self.assertEqual([b.text for b in rows[-1]], ["🏠 Меню"])

        text, rows = control_bot._card_view("orders", 2, "worker", WRITER)
        self.assertIn("Тема 3", text)
        self.assertEqual(_button_data([rows[-2]])[2], b"m:cat:orders:0", "с последней — на первую")

    def test_single_card_has_no_pager(self):
        self.seed()
        _, rows = control_bot._card_view("orders", 0, "worker", WRITER)
        self.assertNotIn("◀️", _texts(rows))
        self.assertEqual(_texts(rows), ["📖 Подробнее", "✅ Взять заказ", "🏠 Меню"])

    def test_index_past_the_end_shows_the_last_card(self):
        self.seed_three()
        text, _ = control_bot._card_view("orders", 9, "worker", WRITER)
        self.assertIn("Тема 3", text)

    def test_empty_section(self):
        text, rows = control_bot._card_view("orders", 0, "worker", WRITER)
        self.assertIn("Сейчас пусто", text)
        self.assertEqual(_texts(rows), ["🏠 Меню"])

    def test_details_toggle_follows_the_order_even_if_the_list_moved(self):
        self.seed_three()
        _, rows = control_bot._card_view("orders", 1, "worker", WRITER)
        self.assertEqual(_button_data([rows[0]])[0], b"m:full:orders:1:irina-2-a")
        db.claim_order("irina-1-a", WRITER)  # список сдвинулся: заказ 2 теперь первый
        text, rows = control_bot._card_view("orders", 1, "worker", WRITER, full=True, order_id="irina-2-a")
        self.assertIn("📝 Тема\nТема 2", text)
        self.assertEqual(rows[0][0].text, "🔼 Свернуть")
        self.assertEqual(_button_data([rows[0]])[0], b"m:cat:orders:0:irina-2-a")

    def test_review_queues_have_one_card_and_no_details_button(self):
        self.seed(claimed_by=WRITER, delivered_at="2026-12-15 10:00:00", deliverable_paths=[])
        text, rows = control_bot._card_view("rev", 0, "admin", ADMIN)
        self.assertIn("Работа на проверку", text)
        self.assertNotIn("📖 Подробнее", _texts(rows))
        self.assertEqual(_texts(rows)[-1], "🏠 Меню")

    def test_every_button_fits_telegram_callback_limit(self):
        for i in range(12):
            self.seed(order_id=f"{LONG_ORDER_ID[:-2]}{i:02d}", chat_id=7012345678 + i,
                      claimed_by=WRITER if i % 2 else None, status="in_progress")
        self.seed(order_id="albert-7012345699-1765800000000000001", chat_id=7012345699, status="quoted")
        for key, cat in control_bot._MENU_CATEGORIES.items():
            sender = WRITER if key == "my" else ADMIN
            for index in (0, 5, 11):
                for full in (False, True):
                    _, rows = control_bot._card_view(key, index, "admin", sender, full=full)
                    for data in _button_data(rows):
                        self.assertLessEqual(len(data), 64, (key, data))


class MenuHandler(CardsBase):
    """Настоящий хендлер _cb_menu из run_control_bot()."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"CONTROL_BOT_TOKEN": "t", "API_ID": "1", "API_HASH": "h"})
        env.start()
        self.addCleanup(env.stop)
        patch = mock.patch.object(control_bot, "TelegramClient", FakeTelegramClient)
        patch.start()
        self.addCleanup(patch.stop)
        with self.assertRaises(_StopLoop):
            control_bot.run_control_bot()
        self.builder, self.cb = FakeTelegramClient.last.handler("_cb_menu")

    async def tap(self, data: str, sender_id: int = WRITER) -> FakeCallbackEvent:
        event = FakeCallbackEvent(self.builder, data, sender_id)
        await self.cb(event)
        return event

    async def test_old_list_buttons_still_open_the_same_order(self):
        for i in range(8):
            self.seed(order_id=f"irina-{i + 1}-a", chat_id=i + 1, collected={"topic": f"Тема {i + 1}"})
        event = await self.tap("m:it:orders:1:0")  # старая кнопка: 2-я страница по 6, первый элемент
        text, _ = event.edits[0]
        self.assertIn("Тема 7", text)

    async def test_broken_or_unknown_buttons_say_the_card_is_stale(self):
        for data in ("m:cat:orders:x", "m:cat:nosuch:0", "m:cat", "m:whatever"):
            event = await self.tap(data)
            self.assertEqual(event.answers, [(control_bot.STALE_CARD_TEXT, True)], data)
            self.assertEqual(event.edits, [], data)

    async def test_writer_cannot_open_admin_sections(self):
        event = await self.tap("m:full:active:0")
        self.assertEqual(event.answers, [("Нет доступа.", True)])

    async def test_admin_full_card_names_the_writer(self):
        self.seed(claimed_by=WRITER)

        async def display_name(client, telegram_id):
            return "@writer" if telegram_id == WRITER else f"id {telegram_id}"

        with mock.patch.object(control_bot, "_display_name", display_name):
            event = await self.tap("m:full:active:0:irina-1-a", sender_id=ADMIN)
        text, rows = event.edits[0]
        self.assertIn("✍️ @writer", text)
        self.assertIn(f"👤 {CLIENT_NAME} · Ирина", text)
        self.assertEqual(_texts(rows), ["🔼 Свернуть", "👉 Передать", "↩️ В свободные", "👀 Показать часть", "⏸ Пауза бота",
                                        "◀️ Назад", "🏠 Меню"])


if __name__ == "__main__":
    unittest.main()
