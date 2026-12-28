"""Имена заказов и «Что нужно» на карточках команды (issues.md #123)."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bot import agent, briefs, control_bot, db, one_loop

ADMIN, WRITER, CHAT = 900, 42, 7700112233
OID = f"irina-{CHAT}-1"
COLLECTED = {"work_type": "курсовая по педагогике", "topic": "Роль игры в воспитании дошкольников", "page_count": 40,
             "originality": "70%", "deadline": "2027-02-27", "methodics": "photo_1.jpg: не менее 25 источников, введение, две главы",
             "wishes": "нет; добавить анкету для родителей"}
GOOD = {"name": "игра и дошкольники", "todo": ["Не менее 25 источников", "Введение и две главы", "Анкета для родителей"]}


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, to, text, buttons=None, **_):
        self.sent.append((to, text, buttons))
        return SimpleNamespace(id=len(self.sent), chat_id=to)

    async def get_entity(self, _):
        return SimpleNamespace(username="writer", first_name="W")

    def text(self, to):
        return "\n".join(t for who, t, _ in self.sent if who == to)


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.replies, self.calls = [], []
        for patch in (mock.patch.object(db, "DB_PATH", Path(self.tmp.name) / "bot.db"),
                      mock.patch.dict(os.environ, {"ADMIN_TELEGRAM_IDS": str(ADMIN), "WORKER_TELEGRAM_IDS": str(WRITER)}),
                      mock.patch.object(agent, "_one_loop_enabled", return_value=True),
                      mock.patch.object(control_bot, "_uploaded_files", return_value=[]),
                      mock.patch.object(control_bot, "_reachable_subscribers", return_value=[ADMIN, WRITER]),
                      mock.patch.object(one_loop, "_chat", self.fake_chat)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def fake_chat(self, meta):
        async def chat(messages, tools, tool_choice, purpose):
            self.calls.append(messages[1]["content"])
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            call = SimpleNamespace(id="1", function=SimpleNamespace(name="write_brief", arguments=json.dumps(reply)))
            return SimpleNamespace(content="", tool_calls=[call])
        return chat

    def order(self, oid=OID, status="in_progress", collected=None, chat=CHAT, **extra):
        extra.setdefault("price", 5200), extra.setdefault("prepaid_amount", 2600)
        db.save_session("irina", chat, messages=extra.pop("messages", []), collected={**COLLECTED, **(collected or {})}, greeted=True,
                        done=False, order_id=oid, status=status, **extra)
        return db.get_order(oid)

    async def write(self, *replies):
        self.replies = list(replies)
        await briefs.write_due("irina")
        return db.get_order(OID)


class Names(Base):
    async def test_name_and_list_come_from_the_model(self):
        self.order()
        order = await self.write(GOOD)
        self.assertEqual(briefs.title(order), "Курсовая «Игра и дошкольники»")
        self.assertEqual(briefs.title(order, subject=True), "Курсовая по педагогике «Игра и дошкольники»")
        self.assertEqual(briefs.todo(order), GOOD["todo"])

    def test_before_payment_the_name_is_the_start_of_the_topic(self):
        self.assertEqual(briefs.title(self.order(status="quoted")), "Курсовая «Роль игры в воспитании дошкольников»")
        self.assertEqual(briefs.title(self.order(collected={"topic": "влияние рекламы на выбор молодых покупателей в крупных городах"})),
                         "Курсовая «Влияние рекламы на выбор…»")
        self.assertEqual(briefs.title(self.order(collected={"topic": None})), "Курсовая")
        self.assertEqual(briefs.title(self.order(collected={"work_type": "отчёт по практике", "topic": None})), "Отчёт по практике")

    async def test_unpaid_order_costs_no_model_call(self):
        self.order(status="awaiting_prepayment")
        await self.write()
        self.assertEqual(self.calls, [])

    def test_same_names_get_the_deadline(self):
        self.order(collected={"topic": "Инфляция", "deadline": "2026-12-25"})
        self.assertEqual(briefs.title(OID), "Курсовая «Инфляция»")
        self.order("irina-5-2", chat=5, collected={"topic": "Инфляция", "deadline": "2027-01-10"})
        self.assertEqual((briefs.title(OID), briefs.title("irina-5-2")), ("Курсовая «Инфляция», 25 дек", "Курсовая «Инфляция», 10 янв"))

    async def test_name_stays_when_only_details_change(self):
        self.order()
        order = await self.write(GOOD)
        order["collected"]["wishes"] = "добавить 3 таблицы"
        db.save_order_state(OID, collected=order["collected"])
        self.assertEqual(briefs.todo(db.get_order(OID)), [], "старый список к новым деталям не относится")
        order = await self.write({"name": "Другое имя", "todo": ["Не менее 25 источников", "3 таблицы"]})
        self.assertEqual(briefs.short_name(order), "Игра и дошкольники")
        self.assertEqual(briefs.todo(order)[1], "3 таблицы")
        order["collected"]["topic"] = "Сказка"
        db.save_order_state(OID, collected=order["collected"])
        self.assertEqual(briefs.short_name(db.get_order(OID)), "Сказка")

    async def test_nothing_changed_means_no_new_call(self):
        self.order()
        await self.write(GOOD)
        await self.write()
        self.assertEqual(len(self.calls), 1)


class Checks(Base):
    async def test_two_failures_then_the_clients_words(self):
        self.order()
        await self.write(RuntimeError("503"))
        await self.write(RuntimeError("503"))
        order = await self.write()
        self.assertEqual(len(self.calls), 2)
        card = control_bot._short_card(order, "worker")
        self.assertIn("📘 Методичка: не менее 25 источников", card)
        self.assertIn("💬 Пожелания: добавить анкету", card)

    async def test_invented_or_lost_number_is_not_shown(self):
        for todo in (["Не менее 25 источников", "12 таблиц"], ["Введение и две главы"]):
            with self.subTest(todo=todo):
                self.order(brief={})
                order = await self.write({**GOOD, "todo": todo})
                self.assertEqual(briefs.todo(order), [])
                self.assertEqual(briefs.short_name(order), "Игра и дошкольники")

    async def test_volume_unlike_the_order_is_pointed_out(self):
        self.order(collected={"page_count": 55, "methodics": "photo_1.jpg: объём 40 страниц, не менее 25 источников", "wishes": None})
        await self.write({"name": "Игра", "todo": ["Не менее 25 источников"]})
        order = await self.write({"name": "Игра", "todo": ["Не менее 25 источников", "В методичке 40 страниц, в заказе 55"]})
        self.assertNotIn("не хватило", self.calls[0])
        self.assertTrue(self.calls[1].endswith("не хватило требований с числами: 40."), self.calls[1])
        self.assertIn("• В методичке 40 страниц, в заказе 55", control_bot._short_card(order, "worker"))

    def test_dates_and_volumes_are_not_phone_numbers(self):
        for text in ("сдать до 2027-02-28", "объём 12 000 - 15 000 слов", "данные за 2019 2020 2021 годы", "ГОСТ Р 7.0.100-2018"):
            self.assertEqual(agent._for_writer(text, {}), text)
        for phone in ("+7 900 000-00-00", "89000000000", "900 000 00 00", "8 (900) 000 00 00", "2027-02-28 89000000000"):
            self.assertEqual(agent._for_writer(f"звоните {phone}", {}), "звоните [скрыто]")

    async def test_missing_name_is_asked_for_once_more_and_the_list_is_kept(self):
        self.order()
        await self.write({**GOOD, "name": "Очень длинное имя, которое на карточку совсем не помещается"})
        order = await self.write({"name": "Игра и дошкольники", "todo": []})
        self.assertEqual((briefs.short_name(order), briefs.todo(order)), ("Игра и дошкольники", GOOD["todo"]))
        await self.write()
        self.assertEqual(len(self.calls), 2)

    async def test_contacts_and_price_never_reach_the_list(self):
        self.order(collected={"wishes": "пишите @client_me, цена 5200"})
        order = await self.write({"name": "Игра", "todo": ["25 источников", "Писать @client_me", "Уложиться в 5200"]})
        card = control_bot._short_card(order, "worker")
        for secret in ("client_me", "5200"):
            self.assertNotIn(secret, card)

    async def test_client_file_is_read_but_a_receipt_is_not(self):
        files = [{"path": "/f/task.pdf", "text": "нужны 4 приложения"}, {"path": "/f/pay.jpg", "text": "чек 2600", "receipt": True}]
        self.order(messages=[{"role": "user", "content": "вот", "files": files}])
        with mock.patch.object(db, "file_order_tags", return_value={f["path"]: OID for f in files}):
            order = await self.write({**GOOD, "todo": [*GOOD["todo"], "4 приложения"]})
        self.assertIn("4 приложения", briefs.todo(order))
        self.assertNotIn("чек 2600", self.calls[0])


class Cards(Base):
    async def test_new_order_waits_for_the_list_but_not_forever(self):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self.order(payment_claim_at=now)
        bot = Bot()
        await control_bot._broadcast_new_orders(bot)
        self.assertEqual(bot.sent, [])
        await self.write(GOOD)
        await control_bot._broadcast_new_orders(bot)
        text = bot.text(WRITER)
        self.assertIn("• Анкета для родителей", text)
        self.assertIn("🆓 Свободен", text)
        self.assertNotIn("В работе", text)
        self.order("irina-5-2", chat=5, payment_claim_at="2026-01-01 10:00:00")
        await control_bot._broadcast_new_orders(bot)
        self.assertIn("📘 Методичка: не менее 25", bot.sent[-1][1], "модель не ответила за три минуты — без списка")

    async def test_no_staff_text_contains_the_order_number(self):
        self.order(claimed_by=WRITER, client_username="@client_me", correction_text="Выводы слабые", deliverable_paths=["/x/w.docx"],
                   deadline_reminder_stage=None)
        await self.write(GOOD)
        bot, seen = Bot(), []
        self.assertIsNone((await control_bot._apply_reassign(bot, OID, ADMIN, WRITER))[1])
        self.assertIsNone((await control_bot._apply_reassign(bot, OID, WRITER, ADMIN))[1])
        for status in ("in_progress", "revision_requested", "revision_in_progress", "awaiting_final_payment", "completed"):
            db.save_order_state(OID, status=status, correction_notified=False)
            order = db.get_order(OID)
            for role in ("admin", "worker"):
                seen += [control_bot._short_card(order, role), control_bot._full_card(order, role), control_bot._format_order(order, role)]
            await control_bot._notify_corrections(bot)
        seen += [t for _, t, _ in bot.sent]
        self.assertGreater(len(bot.sent), 1)
        for text in seen:
            self.assertNotIn(str(CHAT), text)
            self.assertIn("Игра и дошкольники", text)
        self.assertNotIn("client_me", bot.text(WRITER))

    def test_client_without_username_is_found_by_admins_only(self):
        order = self.order()
        self.assertIn(f"клиент без username (id {CHAT})", control_bot._short_card(order, "admin"))
        self.assertNotIn(str(CHAT), control_bot._full_card(order, "worker"))

    async def test_revision_cards_say_what_the_client_asked(self):
        self.order(status="revision_in_progress", claimed_by=WRITER, correction_text="Выводы слабые, минимум 3 пункта",
                   worker_reply_text="Исправил", worker_replied_at="2026-12-27 10:00:00")
        order = await self.write(GOOD)
        for text in (control_bot._short_card(order, "worker"), control_bot._full_card(order, "worker"), control_bot._reply_review_card(order)[0]):
            self.assertEqual(text.count("Выводы слабые, минимум 3 пункта"), 1, text)

    async def test_finished_work_is_checked_against_the_list(self):
        self.order(claimed_by=WRITER, delivered_at="2026-12-27 10:00:00", deliverable_paths=["/x/w.docx"])
        order = await self.write(GOOD)
        text = control_bot._deliverable_review_card(order)[0]
        self.assertIn("Что нужно:\n• Не менее 25 источников", text)

    def test_long_client_text_never_cuts_the_next_step(self):
        order = self.order(status="revision_in_progress", claimed_by=WRITER, correction_text="к" * 5000,
                           collected={"topic": "т" * 900, "methodics": "м" * 5000, "wishes": "п" * 5000})
        text = control_bot._short_card(order, "worker")
        self.assertLessEqual(len(text), control_bot.CARD_TEXT_LIMIT)
        self.assertIn("нужен ответ", text)

    def test_empty_answers_are_not_shown_as_requirements(self):
        order = self.order(collected={"methodics": "клиент не сообщил", "wishes": "Нет."})
        for text in (control_bot._short_card(order, "worker"), control_bot._full_card(order, "worker")):
            self.assertNotIn("Методичка", text)
            self.assertNotIn("Пожелания", text)


class LiveTest(Base):
    """Что оказалось нечитаемым в живом тесте 28.12.2026."""
    OLD = {"methodics": "Требования клиента: ГОСТ 7.32-2017, шрифт 14, интервал 1,5, не менее 20 источников, SWOT-анализ.", "wishes": "30 страниц"}

    def test_change_card_shows_only_what_changed(self):
        fields = {"methodics": self.OLD["methodics"].replace("20 источников", "25 источников"), "wishes": "30 страниц; анализ трёх конкурентов", "deadline": "2027-01-20"}
        self.assertEqual(one_loop._change_lines({**self.OLD, "deadline": "2027-01-25"}, fields, {}).split("\n"), [
            "• Методичка: не менее 25 источников (было: не менее 20 источников)", "• Пожелания: анализ трёх конкурентов",
            f"• Срок: {agent._human_date('2027-01-20')} (было: {agent._human_date('2027-01-25')})"])
        self.assertEqual(one_loop._change_lines(self.OLD, {"methodics": self.OLD["methodics"].replace(", SWOT-анализ", "")}, {}),
                         "• Методичка: больше не нужно: SWOT-анализ")
        self.assertEqual(one_loop._change_lines({"wishes": "нет"}, {"wishes": "анкета"}, {}), "• Пожелания: анкета")

    def test_requirements_joined_by_and_are_not_a_change(self):
        was = "Методички нет. Требования: ГОСТ 7.32-2017, интервал 1,5, не менее 20 источников; финансовый план на 3 года и SWOT-анализ."
        now = ("Методички нет. Требования: ГОСТ 7.32-2017, интервал 1,5, не менее 25 источников; финансовый план на 3 года, SWOT-анализ и "
               "таблица с ценами оборудования.")
        self.assertEqual(one_loop._change_lines({"methodics": was}, {"methodics": now}, {}),
                         "• Методичка: не менее 25 источников; таблица с ценами оборудования (было: не менее 20 источников)")
        self.assertEqual(one_loop._change_lines({"wishes": "таблица с ценами"}, {"wishes": "таблица с ценами и сроками"}, {}),
                         "• Пожелания: таблица с ценами и сроками")

    def test_change_card_hides_contacts_and_price_in_the_old_words_too(self):
        text = one_loop._change_lines({"wishes": "писать @client_name; уложиться в 5200"}, {"wishes": "анкета"}, {"price": 5200})
        self.assertNotIn("client_name", text)
        self.assertNotIn("5200", text)

    async def test_no_reminder_to_check_wishes_once_they_are_listed(self):
        self.assertIn("⚠️ Есть", control_bot._format_order(self.order(), "admin"))
        self.assertNotIn("⚠️ Есть", control_bot._format_order(await self.write(GOOD), "admin"))

    async def test_change_card_has_buttons(self):
        self.order(claimed_by=WRITER)
        db.add_question("irina", CHAT, OID, "change", "• Пожелания: анкета", audience="writer")
        bot = Bot()
        await control_bot._notify_questions(bot)
        self.assertEqual([b.text for b in bot.sent[0][2][0]], ["📖 Подробнее", "🏠 Меню"])

    def test_claimed_card_leads_to_handing_in(self):
        text, rows = control_bot._claimed_card(self.order(claimed_by=WRITER), WRITER)
        self.assertNotIn("Свободен", text)
        self.assertNotIn("5200", text)
        self.assertTrue(text.endswith("✅ Взято вами."))
        self.assertIn("📤 Сдать работу", [b.text for row in rows for b in row])

    async def test_google_error_page_is_not_shown(self):
        for _ in range(control_bot.SHEET_SYNC_ALERT_THRESHOLD):
            db.record_sheet_sync_result(False, "<!DOCTYPE html><html><title>Error 502 (Server Error)!!1</title><style>*{margin:0}</style></html>")
        bot = Bot()
        await control_bot._check_sheet_sync_health(bot)
        self.assertIn("Google временно не отвечает (ошибка 502)", bot.text(ADMIN))
        self.assertNotIn("<", bot.text(ADMIN))
        self.assertEqual(control_bot._plain_error("PERMISSION_DENIED"), "PERMISSION_DENIED")


if __name__ == "__main__":
    unittest.main()
