"""Файлы клиента в одном пути (issues.md #99): методичка, чек, чей это файл. «Модель» — скрипт ответов.

Запуск:  python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, client_files, control_bot, db, methodics, scheduler  # noqa: E402
from test_methodics import make_docx  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, ESSAY  # noqa: E402
from test_one_loop import PAY, Harness, act, paid, says  # noqa: E402
from test_tool_skip_guards import FakeEvent, text_resp, tool_resp  # noqa: E402

SUMMARY = "Курсовая, 50 страниц, 20 источников"


def describe(kind="requirements", **fields):
    return tool_resp("describe_file", {"kind": kind, "summary": SUMMARY, **fields})


def seen(amount, valid=True):
    return {"amount_seen": amount, "recipient_seen": "Тест Т.", "looks_valid": valid, "note": ""}


class Files(Harness):
    def setUp(self):
        super().setUp()
        root = Path(self._tmp.name)
        self.vision = mock.Mock(return_value=seen(3500))
        for patcher in (mock.patch.object(agent, "UPLOADS_DIR", root / "uploads"), mock.patch.object(agent, "PAYMENT_PROOFS_DIR", root / "proofs"),
                        mock.patch.object(ai_client, "analyze_payment_screenshot", self.vision)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.uploads = root / "uploads" / "irina" / str(CHAT)
        self.uploads.mkdir(parents=True)

    def docx(self, name="metod.docx"):
        return make_docx(self.uploads / name, ["Методические указания к курсовой работе", "Объём 50 страниц", "Не менее 20 источников"])

    def photo(self, name="photo.jpg"):
        (self.uploads / name).write_bytes(b"jpg")
        return str(self.uploads / name)

    async def send(self, text, files, *responses):
        self.script = list(responses)
        event = FakeEvent()
        marks = "\n".join(f"[Клиент прислал файл: {Path(f).name}]" for f in files)
        await agent._process_message("irina", "Ирина", event, f"{text}\n{marks}".strip(), files)
        return event, db.get_session("irina", CHAT)

    def of(self, order_id):
        """Что по этому заказу увидит исполнитель."""
        return [Path(p).name for p in control_bot._uploaded_files("irina", CHAT, None, order_id)]

    def now(self, call):
        """Блок «[Сейчас]», который видела модель."""
        return next(m["content"] for m in self.seen_messages[call] if str(m["content"]).startswith("[Сейчас]"))

    def status(self):
        return {o["order_id"]: o["status"] for o in db.list_chat_orders("irina", CHAT)}


class Guidelines(Files):
    async def test_volume_from_the_file_sets_the_price(self):
        self.order("A", {k: v for k, v in COURSE.items() if k != "page_count"}, "collecting", focus="A")
        event, session = await self.send("вот методичка", [self.docx()], describe(page_min=50, page_max=50),
                                         act("save_details", "вот методичка", page_count="50"), act("count_price"),
                                         text_resp("Курсовая, 50 страниц — 8000 ₽"), says())
        self.assertEqual((session["price"], str(session["collected"]["page_count"])), (8000, "50"))
        self.assertIn(SUMMARY, session["collected"]["methodics"])
        self.assertEqual(self.of("A"), ["metod.docx"])
        self.assertIn("объём: 50 страниц", self.now(1))

    async def test_file_against_the_clients_words_is_asked_about(self):
        """Клиент назвал 30 страниц, в методичке 45: она записала 45 сама (сравнение 2026-12-26)."""
        self.order("A", {**COURSE, "page_count": "30"}, "quoted", focus="A", price=7000)
        save = act("save_details", "вот методичка", page_count="45")
        _, session = await self.send("вот методичка", [self.docx()], describe(page_min=45, page_max=45), save,
                                     text_resp("Вы называли 30 страниц, а в методичке 45. Какой объём верный?"), says())
        self.assertEqual(str(session["collected"]["page_count"]), "30")
        self.assertIn("клиент называл 30", self.results(session)[0][1]["error"])
        _, session = await self.run_turn("как в методичке", act("save_details", "как в методичке", page_count="45"), text_resp("Учла"), says())
        self.assertEqual(str(session["collected"]["page_count"]), "45")

    async def test_client_who_already_chose_the_file_is_not_asked(self):
        for words in ("ориентируйтесь как в методичке", "там 45 страниц"):
            with self.subTest(words):
                self.order("A", {**COURSE, "page_count": "30"}, "quoted", focus="A", price=7000)
                _, session = await self.send(words, [self.docx()], describe(page_min=45, page_max=45),
                                             act("save_details", words, page_count="45"), text_resp("Учла"), says())
                self.assertEqual(str(session["collected"]["page_count"]), "45")

    async def test_description_stays_in_the_conversation(self):
        self.order("A", COURSE, "collecting", focus="A")
        await self.send("вот", [self.docx()], describe(page_min=50, page_max=50), text_resp("Спасибо, посмотрела"), says())
        self.seen_messages.clear()
        await self.run_turn("ну что?", text_resp("Всё учла"), says())
        self.assertIn(SUMMARY, self.seen_messages[0][1]["content"])
        self.assertNotIn("files", agent._api_message(db.get_session("irina", CHAT)["messages"][0]))

    async def test_unreadable_file_does_not_break_the_turn(self):
        self.order("A", COURSE, "collecting", focus="A")
        (self.uploads / "old.doc").write_bytes(b"x")
        event, _ = await self.send("", [str(self.uploads / "old.doc")], text_resp("Сколько страниц указано в методичке?"), says())
        self.assertEqual(len(event.sent), 1)
        self.assertEqual(self.of("A"), ["old.doc"])

    async def test_failed_reading_is_tried_once_more(self):
        self.order("A", {k: v for k, v in COURSE.items() if k != "page_count"}, "collecting", focus="A")
        await self.send("вот", [self.docx()], RuntimeError("503"), describe(page_min=50, page_max=50), text_resp("Спасибо, посмотрела"), says())
        self.assertIn("объём: 50 страниц", self.now(2))

    async def test_writer_already_working_is_said_to_the_model(self):
        self.course("in_progress", claimed_by=11, prepaid_amount=3500)
        _, session = await self.send("вот ещё требования", [self.docx()], describe(),
                                     text_resp("Спасибо, передам"), says(passed_to_writer=True))
        self.assertIn("Исполнителю он уйдёт сам", self.now(1))
        self.assertFalse(session["paused"])
        self.assertEqual(self.of("A"), ["metod.docx"])


class Whose(Files):
    def two(self):
        self.course("in_progress", claimed_by=11, prepaid_amount=3500)
        self.order("B", ESSAY, "quoted", focus="B", price=1000)

    async def test_unclear_file_reaches_no_writer(self):
        self.two()
        _, session = await self.send("вот", [self.docx()], describe(), text_resp("Это к курсовой или к эссе?"), says())
        self.assertEqual((self.of("A"), self.of("B")), ([], []))
        self.seen_messages.clear()
        await self.run_turn("к эссе", act("file_for_order", order=2, file="metod.docx"), text_resp("Спасибо, учла"), says())
        self.assertIn("не решено", self.now(0))
        self.assertEqual((self.of("A"), self.of("B")), ([], ["metod.docx"]))

    async def test_file_with_a_new_work_leaves_the_first_order(self):
        self.order("A", COURSE, "quoted", focus="A", price=7000)
        _, session = await self.send("и ещё эссе по философии, вот требования", [self.docx()], describe(),
                                     tool_resp("open_order", {"client_words": "ещё эссе по философии", "work_type": "эссе"}),
                                     act("file_for_order", order=2, file="metod.docx"), text_resp("К какому сроку эссе?"), says())
        self.assertEqual(self.of("A"), [])
        self.assertEqual(self.of(session["order_id"]), ["metod.docx"])
        self.assertNotIn(SUMMARY, str(db.get_order("A")["collected"].get("methodics")))
        self.assertIn(SUMMARY, session["collected"]["methodics"])

    async def test_file_in_a_paused_chat_with_two_orders_is_held(self):
        self.two()
        session = db.get_session("irina", CHAT)
        session["paused"] = True
        agent._persist("irina", CHAT, session)
        await self.send("вот", [self.docx()])
        self.assertEqual((self.of("A"), self.of("B")), ([], []))
        self.assertEqual(len(client_files.held("irina", CHAT)), 1)


class ReceiptReader(unittest.TestCase):
    """Ответ модели о чеке (issues.md #100)."""

    def look(self, content):
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=None)
        client = mock.Mock()
        client.chat.completions.create.return_value = response
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(ai_client, "get_client", return_value=client), \
                mock.patch.object(ai_client.usage, "record"):
            path = Path(folder) / "a.png"
            path.write_bytes(b"png")
            result = ai_client.analyze_payment_screenshot(str(path), 3500, "Тест Т.")
        return result, client.chat.completions.create.call_args.kwargs["messages"][0]["content"][1]["text"]

    def test_json_in_a_code_block(self):
        for content in ('{"amount_seen": 2000}', '```json\n{"amount_seen": 2000}\n```', 'Вот: {"amount_seen": 2000}'):
            with self.subTest(content):
                self.assertEqual(self.look(content)[0], {"amount_seen": 2000})
        self.assertIn("error", self.look("не вижу чека")[0])

    def test_model_knows_todays_date(self):
        self.assertIn(time.strftime("%d.%m.%Y"), self.look("{}")[1])


class Photos(Files):
    def collecting(self):
        self.order("A", {k: v for k, v in COURSE.items() if k != "page_count"}, "collecting", focus="A")

    async def test_photo_of_guidelines_is_read(self):
        self.collecting()
        _, session = await self.send("вот методичка", [self.photo()], describe(page_min=50, page_max=50, clear="yes", volume_words="Объём 50 страниц"),
                                     act("save_details", "вот методичка", page_count="50"), act("count_price"),
                                     text_resp("Курсовая, 50 страниц — 8000 ₽"), says())
        self.assertEqual(session["price"], 8000)
        self.assertIn(SUMMARY, session["collected"]["methodics"])
        self.assertIn("объём: 50 страниц", self.now(1))
        self.assertTrue(self.seen_messages[0][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertNotIn("base64", str(session["messages"]), "картинка в переписку не пишется")

    def test_number_from_a_photo_needs_its_words(self):
        """«Не менее 25 источников» модель приняла за оригинальность 25% (проверка 2026-12-26)."""
        for words, kept in (("не менее 25 источников", False), ("", False), ("оригинальность не ниже 75%", False), ("Оригинальность от 25%", True)):
            with self.subTest(words):
                fact = methodics.FileFacts("a.jpg", methodics.REQUIREMENTS, "", {"originality": 25, "page_count": [40, 40]})
                methodics.drop_unproven(fact, {"originality_words": words, "volume_words": "Объём работы 40 страниц"})
                self.assertEqual(fact.hints, {"page_count": [40, 40], **({"originality": 25} if kept else {})})

    def test_empty_value_does_not_lose_the_whole_answer(self):
        raw = '{"kind": "requirements", "page_min": 45, "page_max": 45, "originality": , "summary": "Объём: 45, шрифт 14"}'
        self.assertEqual(methodics.parse("a.docx", methodics.load_args(raw)).hints, {"page_count": [45, 45]})

    async def test_blurry_photo(self):
        self.collecting()
        _, session = await self.send("вот", [self.photo()], describe(page_min=50, clear="no"), text_resp("Пришлите фото почётче"), says())
        self.assertIn("не разобрать", self.now(1))
        self.assertNotIn("50", self.now(1), "догадки по размытому фото в ход не идут")

    async def test_failed_photo_reading_does_not_break_the_turn(self):
        self.collecting()
        event, _ = await self.send("вот", [self.photo()], RuntimeError("1"), RuntimeError("2"), text_resp("Сколько там страниц?"), says())
        self.assertEqual(len(event.sent), 1)
        self.assertIn("прочитать не удалось", self.now(2))

    async def test_guidelines_photo_instead_of_a_receipt_goes_to_the_order_itself(self):
        self.course("awaiting_prepayment", prepaid_amount=3500)
        self.vision.return_value = seen(None, valid=False)
        _, session = await self.send("", [self.photo()], describe(page_min=40, page_max=40, clear="yes"), text_resp("Спасибо, учла"), says())
        self.assertEqual((self.of("A"), session["payment_proof_paths"]), (["photo.jpg"], []))

    async def test_a_receipt_is_never_sent_to_the_photo_reader(self):
        self.course("awaiting_prepayment", prepaid_amount=3500)
        await self.send("", [self.photo()], act("payment_sent"), text_resp("Проверяем поступление"), says())
        self.assertFalse(any("image_url" in str(m) for m in self.seen_messages))

    def test_what_to_ask_for_when_a_file_cannot_be_read(self):
        for name, words in (("a.doc", ".docx или PDF"), ("a.pdf", "фото страниц"), ("a.heic", "обычным фото")):
            self.assertIn(words, client_files._unread_text(name))


class ToTheWriter(Files):
    WRITER = 11

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(control_bot, "_is_authorized", side_effect=lambda i: i == self.WRITER),
                        mock.patch.object(control_bot, "_alert_admins", new_callable=mock.AsyncMock),
                        mock.patch.object(control_bot, "_send_card", new_callable=mock.AsyncMock),
                        mock.patch.dict(control_bot._new_file_failures, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def working(self, **extra):
        self.course("in_progress", **{"claimed_by": self.WRITER, "prepaid_amount": 3500, "broadcast_sent": True, **extra})

    async def file(self, *responses, **fields):
        return await self.send("вот ещё материалы", [self.docx()], describe(**fields),
                               *(responses or (text_resp("Спасибо, передам исполнителю"), says(passed_to_writer=True))))

    async def test_new_file_is_sent_once_and_the_chat_goes_on(self):
        self.working()
        event, session = await self.file()
        self.assertEqual((len(event.sent), session["paused"]), (1, False))
        await control_bot._notify_new_files(None)
        await control_bot._notify_new_files(None)
        control_bot._send_card.assert_awaited_once()
        _, to, text, _, files, caption = control_bot._send_card.call_args.args
        self.assertEqual((to, [Path(f).name for f in files]), (self.WRITER, ["metod.docx"]))
        for hidden in ("7000", "3500", "client", "Клиент ", str(CHAT)):
            self.assertNotIn(hidden, text + caption)

    async def test_more_than_was_paid_for_waits_for_the_clients_yes(self):
        """Файл требует больше оплаченного: доплату называет она сама, исполнитель получает файл, когда клиент согласился."""
        self.working()
        change = lambda **more: act("save_details", "metod.docx" if not more else "согласна", page_count=90, **more)    # noqa: E731
        event, session = await self.file(change(), text_resp("Выходит 90 страниц, это плюс 9000 ₽ к доплате. Согласны?"), says(), page_min=90, page_max=90)
        offer = self.results(session)[0][1]
        self.assertEqual((offer["extra"], offer["not_changed"], len(event.sent), self.asked()), (9000, True, 1, []))
        self.assertEqual(db.files_for_writers(), {})
        await self.run_turn("согласна", change(agreed=True), text_resp("Записала"), says(order_changed=True))
        self.assertEqual(list(db.files_for_writers()), ["A"])
        self.assertEqual(db.get_order("A")["price"], 16000)

    def test_only_a_dearer_work_is_for_a_person(self):
        order = {"status": "in_progress", "collected": {k: v for k, v in COURSE.items() if k != "page_count"}}
        for hints, dearer in (({"page_count": [45, 45]}, False), ({"page_count": [50, 50]}, True), ({"page_count": [20, 30]}, False),
                              ({"originality": 60}, False), ({}, False)):
            with self.subTest(hints):
                self.assertEqual(bool(client_files.changes_paid_work({"hints": hints}, order)), dearer)
        self.assertEqual(client_files.changes_paid_work({"hints": {"page_count": [90, 90]}}, {**order, "status": "quoted"}), "")

    async def test_waits_until_somebody_takes_the_order(self):
        self.working(claimed_by=None)
        await self.file()
        await control_bot._notify_new_files(None)
        control_bot._send_card.assert_not_awaited()
        db.save_order_state("A", claimed_by=self.WRITER)
        await control_bot._notify_new_files(None)
        control_bot._send_card.assert_awaited_once()

    async def test_order_not_announced_yet_takes_the_file_with_it(self):
        self.working(claimed_by=None, broadcast_sent=False)
        await self.file(text_resp("Спасибо, учту"), says())
        self.assertEqual((db.files_for_writers(), self.of("A")), ({}, ["metod.docx"]))

    async def test_unclear_order_sends_nothing_until_it_is_known(self):
        self.working()
        self.order("B", ESSAY, "in_progress", focus="B", price=1000, claimed_by=self.WRITER, broadcast_sent=True)
        await self.file(text_resp("Это к курсовой или к эссе?"), says())
        self.assertEqual(db.files_for_writers(), {})
        await self.run_turn("к эссе", act("file_for_order", order=2, file="metod.docx"), text_resp("Спасибо, передам"), says())
        self.assertEqual(list(db.files_for_writers()), ["B"])

    async def test_failed_sending_is_repeated_and_reported(self):
        self.working()
        await self.file()
        control_bot._send_card.side_effect = RuntimeError("blocked")
        for _ in range(control_bot.CORRECTION_NOTIFY_ALERT_AFTER + 1):
            await control_bot._notify_new_files(None)
        control_bot._alert_admins.assert_awaited_once()
        self.assertEqual(list(db.files_for_writers()), ["A"])

    async def test_receipt_after_payment_never_reaches_the_writer(self):
        self.working(payment_claim_at="2026-12-26 12:00:00")
        await self.send("вот чек", [self.photo()], text_resp("Спасибо, чек получила"), says())
        self.assertEqual((db.files_for_writers(), self.of("A")), ({}, []))

    def test_files_from_before_the_update_are_not_sent(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(db, "DB_PATH", Path(folder) / "old.db"):
            conn = sqlite3.connect(db.DB_PATH)
            conn.execute("CREATE TABLE order_files (path TEXT PRIMARY KEY, order_id TEXT NOT NULL, persona TEXT NOT NULL, chat_id INTEGER NOT NULL, added_at TEXT)")
            conn.execute("INSERT INTO order_files VALUES ('a.docx', 'A', 'irina', 1, '2026-12-01')")
            conn.commit()
            conn.close()
            self.assertEqual(db.files_for_writers(), {})
            self.assertEqual(db.file_order_tags("irina", 1), {"a.docx": "A"})
            db.queue_files_for_writer(["a.docx"])
            self.assertEqual(db.files_for_writers(), {"A": ["a.docx"]})



class SeveralUnpaid(Files):
    """Три неоплаченных заказа, клиент берёт два (живая проверка 2026-12-26, issues.md #103, #104)."""

    def setUp(self):
        super().setUp()
        self.order("B", ESSAY, "awaiting_prepayment", price=1000, prepaid_amount=500)
        self.order("C", {**ESSAY, "work_type": "реферат"}, "awaiting_prepayment", price=4500, prepaid_amount=2250)
        self.order("A", COURSE, "awaiting_prepayment", focus="A", price=7000, prepaid_amount=3500)
        orders = [o["order_id"] for o in db.list_chat_orders("irina", CHAT)]
        self.n = {o: orders.index(o) + 1 for o in "ABC"}

    def pay(self, words, *orders):
        return tool_resp("payment_sent", {"orders": [self.n[o] for o in orders], "client_words": words})

    async def test_total_of_the_chosen_orders(self):
        event, _ = await self.run_turn("сколько за эссе и реферат?", text_resp("Вместе 5500 ₽, предоплата 2750 ₽"), says())
        self.assertEqual(event.sent, ["Вместе 5500 ₽, предоплата 2750 ₽"])
        event, _ = await self.run_turn("сколько?", text_resp("Вместе 5600 ₽"), text_resp("Вместе 5500 ₽"), says())
        self.assertEqual(event.sent, ["Вместе 5500 ₽"], "неверная сумма по-прежнему не проходит")

    async def test_one_sum_for_one_transfer(self):
        both = [tool_resp("send_requisites", {"order": self.n[o]}) for o in "BC"]
        event, _ = await self.run_turn("куда платить за оба?", *both, text_resp(PAY.replace("3500", "2750")), says())
        self.assertEqual(event.sent, [PAY.replace("3500", "2750")])

    async def test_wrong_receipt_then_the_right_one_then_the_third_is_cancelled(self):
        self.vision.return_value = seen(2000)
        await self.send("менеджмент не надо, остальное оплатила", [self.photo()], self.pay("остальное оплатила", "B", "C"),
                        act("cancel_order", "менеджмент не надо", order=self.n["A"]), text_resp("Проверяем поступление. Курсовую отменяем?"), says())
        self.assertEqual(set(self.status().values()), {"awaiting_prepayment"})
        self.assertIn("на чеке 2000 ₽, а ждём 2750 ₽", self.claims()[0]["hint"])
        self.vision.return_value = seen(2750)
        await self.send("вот верный. а менеджмент отмените", [self.photo("b.jpg")], self.pay("вот верный", "B", "C"),
                        act("cancel_order", "менеджмент отмените", order=self.n["A"]),
                        text_resp("Проверяем поступление, курсовую отменила"), says(cancelled=True))
        self.assertEqual(db.get_order("A")["status"], "cancelled")
        self.assertEqual(db.get_order("A")["payment_proof_paths"] or [], [])
        claim, = self.claims()
        self.assertEqual((claim["hint"], len(claim["receipts"]), claim["notify_count"]), ("на чеке 2750 ₽", 2, 0), "оба чека админ видит")
        self.assertEqual(claim["words"], "менеджмент не надо, остальное оплатила / вот верный. а менеджмент отмените")
        await self.decide("yes")
        self.assertEqual((self.status()["B"], self.status()["C"]), ("in_progress", "in_progress"))

    async def test_cancelled_order_leaves_the_receipt_to_the_others(self):
        """«Да, отменяйте, всё оплатила» и чек не на ту сумму: отказ проходит, чек не пропадает."""
        ask = act("cancel_order", "менеджмент не надо", order=self.n["A"])
        await self.run_turn("менеджмент не надо", ask, text_resp("Точно отменяем?"), says())
        self.vision.return_value = seen(2000)
        await self.send("да отменяйте. всё оплатила", [self.photo()], *[act("cancel_order", "да отменяйте", order=self.n["A"])] * 2,
                        text_resp("Отменила. Перевод на 2000 ₽ вижу, а нужно 2750 ₽"), says(cancelled=True))
        self.assertEqual(db.get_order("A")["status"], "cancelled")
        self.assertEqual(sum(len(db.get_order(o)["payment_proof_paths"] or []) for o in "ABC"), 1)
        self.assertEqual(db.get_order("A")["payment_proof_paths"] or [], [])

    async def test_code_says_which_orders_the_receipt_fits(self):
        self.vision.return_value = seen(2750)
        _, session = await self.send("", [self.photo()], self.pay("photo.jpg", "A", "B", "C"), self.pay("photo.jpg", "B", "C"),
                                     text_resp("Проверяем поступление"), says())
        self.assertIn(" и ".join(map(str, sorted((self.n["B"], self.n["C"])))), self.results(session)[0][1]["error"])
        self.assertEqual({o["order_id"] for o in self.claims()[0]["orders"]}, {"B", "C"})
        await self.decide("yes")
        self.assertEqual(self.status(), {"A": "awaiting_prepayment", "B": "in_progress", "C": "in_progress"})

    async def test_receipt_that_came_during_a_pause(self):
        control_bot._apply_pause_chat("irina", CHAT, "нужна помощь")
        self.vision.return_value = seen(2750)
        await self.send("", [self.photo()])
        client = SimpleNamespace(send_message=mock.AsyncMock(return_value=SimpleNamespace(id=1)))
        await control_bot._apply_resume_generic(client, "irina", CHAT)
        self.script[:] = [self.pay("photo.jpg", "B", "C"), text_resp("Проверяем поступление"), says()]
        await scheduler.check_resumed_chats(client, "irina", "Ирина")
        self.assertEqual({o["order_id"] for o in self.claims()[0]["orders"]}, {"B", "C"})

    async def test_sum_must_match_the_named_orders(self):
        for amount, words, orders in ((2750, "", "BA"), (2000, "", "BC"), (2750, "перевела 500", "BC")):
            with self.subTest(amount=amount, words=words):
                self.vision.return_value = seen(amount)
                await self.send(words, [self.photo()], self.pay(words or "photo.jpg", *orders), text_resp("Минуту"), says())
                self.assertEqual(set(self.status().values()), {"awaiting_prepayment"})

    async def test_amounts_named_for_each_order(self):
        await self.run_turn("перевела 500 за эссе и 2250 за реферат", self.pay("перевела 500", "B", "C"), text_resp("Проверяем"), says())
        self.assertEqual({o["order_id"]: o["due"] for o in self.claims()[0]["orders"]}, {"B": 500, "C": 2250})

    async def test_card_and_resume_do_not_take_the_order_in_focus(self):
        self.vision.return_value = seen(2000)
        _, session = await self.send("всё оплатила", [self.photo()], self.pay("всё оплатила", "B", "C"),
                                     text_resp("Проверяем поступление"), says(comes_back=True))
        card = control_bot._money_card(self.claims()[0])[0]
        for part in ("Эссе «Философия Канта»: предоплата 500 ₽", "Реферат «Философия Канта»: предоплата 2250 ₽", "на чеке 2000 ₽, а ждём 2750 ₽".capitalize()):
            self.assertIn(part, card)
        session.update(paused=True, escalation_reason="нужна помощь")      # пауза, начатая до #114
        session["messages"][-1]["promised"] = True
        agent._persist("irina", CHAT, session)
        sent = []

        async def send(chat_id, text, **_):
            sent.append(text)
            return SimpleNamespace(id=700)
        client = SimpleNamespace(send_message=send)
        await control_bot._apply_resume_generic(client, "irina", CHAT)
        sent.clear()
        self.script[:] = [text_resp("Чек на 2000 ₽ вижу, а нужно 2750 ₽ за эссе и реферат"), says()]
        await scheduler.check_resumed_chats(client, "irina", "Ирина")
        self.assertEqual(sent, ["Чек на 2000 ₽ вижу, а нужно 2750 ₽ за эссе и реферат"])
        self.assertFalse(db.get_session("irina", CHAT)["paused"])

class Receipts(Files):
    def waiting(self):
        self.course("awaiting_prepayment", prepaid_amount=3500)

    async def test_receipt_without_words(self):
        self.waiting()
        _, session = await self.send("", [self.photo()], act("payment_sent", "прислан чек"), text_resp("Спасибо, проверяем поступление"), says())
        self.assertEqual((session["status"], self.claims()[0]["hint"]), ("awaiting_prepayment", "на чеке 3500 ₽"))
        self.assertEqual(self.vision.call_count, 1)
        self.assertEqual(self.of("A"), [], "чек исполнителю не виден")
        self.assertEqual(self.claims()[0]["receipts"], session["payment_proof_paths"])
        await self.decide("yes")
        self.assertEqual((db.get_order("A")["status"], self.of("A")), ("in_progress", []))

    async def test_receipt_for_another_sum_goes_to_the_admin_as_a_hint(self):
        self.waiting()
        self.vision.return_value = seen(2000, valid=False)
        _, session = await self.send("оплатила", [self.photo()], act("payment_sent", "оплатила"), text_resp("Проверяем поступление"), says())
        self.assertEqual((session["status"], session["paused"]), ("awaiting_prepayment", 0))
        self.assertIn("на чеке 2000 ₽, а ждём 3500 ₽", self.claims()[0]["hint"])

    async def test_unreadable_receipt_goes_to_the_admin_too(self):
        self.waiting()
        self.vision.return_value = seen(None, valid=True)
        _, session = await self.send("оплатила", [self.photo()], act("payment_sent", "оплатила"), text_resp("Проверяем поступление"), says())
        self.assertEqual(session["status"], "awaiting_prepayment")
        self.assertIn("прочитать не удалось", self.claims()[0]["hint"])

    async def test_refused_receipt_does_not_lock_the_order(self):
        self.waiting()
        await self.send("оплатила", [self.photo()], act("payment_sent", "оплатила"), text_resp("Проверяем"), says())
        await self.decide("no")
        self.assertEqual(db.get_order("A")["payment_proof_paths"], [])
        self.assertEqual(len(self.claims()[0]["receipts"]), 1)

    async def test_picture_alone_that_cannot_be_checked(self):
        self.waiting()
        self.vision.return_value = {"error": "сбой"}
        _, session = await self.send("", [self.photo()], act("payment_sent", "photo.jpg"), text_resp("Это чек об оплате?"), says())
        self.assertEqual(session["status"], "awaiting_prepayment")

    async def test_guidelines_photo_while_waiting_for_payment(self):
        """Не чек: возвращается к материалам, и заказ снова можно менять."""
        self.waiting()
        self.vision.return_value = seen(None, valid=False)
        _, session = await self.send("вот методичка", [self.photo()], describe("other", clear="yes"), act("file_for_order", order=1, file="photo.jpg"),
                                     text_resp("Спасибо, передам вместе с заказом"), says())
        self.assertEqual(self.of("A"), ["photo.jpg"])
        self.assertEqual(session["payment_proof_paths"], [])

    async def test_only_a_possible_receipt_locks_the_order(self):
        for picture, status in ((seen(None, valid=False), "quoted"), (seen(3500), "awaiting_prepayment"), ({"error": "сбой"}, "awaiting_prepayment")):
            with self.subTest(picture):
                self.waiting()
                session = db.get_session("irina", CHAT)
                session["payment_proof_paths"], session["messages"] = [], []
                agent._persist("irina", CHAT, session)
                self.vision.return_value = picture
                _, session = await self.send("вот методичка, там 50 страниц", [self.photo()], *([describe("other", clear="yes")] if status == "quoted" else []),
                                             act("save_details", "50 страниц", page_count="50"),
                                             text_resp("Теперь 8000 ₽" if status == "quoted" else "Спасибо"), says())
                self.assertEqual(session["status"], status)

    async def test_a_receipt_never_becomes_material(self):
        self.waiting()
        _, session = await self.send("вот", [self.photo()], act("file_for_order", order=1, file="photo.jpg"), text_resp("Спасибо"), says())
        self.assertEqual(self.of("A"), [])
        self.assertIn("чек", self.results(session)[0][1]["error"])

    async def test_one_transfer_for_both_orders(self):
        self.waiting()
        self.order("B", ESSAY, "awaiting_prepayment", focus="B", price=1000, prepaid_amount=500)
        self.vision.return_value = seen(4000)
        await self.send("", [self.photo()], act("payment_sent", "photo.jpg", order=1), act("payment_sent", "photo.jpg", order=1),
                        act("payment_sent", "photo.jpg", order=2), text_resp("Проверяем поступление"), says())
        claim, = self.claims()
        self.assertEqual({o["order_id"] for o in claim["orders"]}, {"A", "B"}, "одно сообщение — одна карточка")
        await self.decide("yes")
        self.assertEqual(self.status(), {"A": "in_progress", "B": "in_progress"})

    async def test_receipt_goes_to_the_order_it_paid(self):
        self.order("B", ESSAY, "awaiting_prepayment", price=1000, prepaid_amount=500)
        self.course("awaiting_prepayment", prepaid_amount=3500)
        self.vision.return_value = seen(500)
        orders = [o["order_id"] for o in db.list_chat_orders("irina", CHAT)]
        await self.send("", [self.photo()], act("payment_sent", "photo.jpg", order=orders.index("B") + 1), text_resp("Проверяем поступление"), says())
        self.assertEqual((db.get_order("A")["payment_proof_paths"] or [], len(db.get_order("B")["payment_proof_paths"])), ([], 1))
        await self.decide("yes")
        self.assertEqual(self.status(), {"A": "awaiting_prepayment", "B": "in_progress"})

    async def test_receipt_is_counted_once(self):
        """Два заказа по 3500 и один чек на 3500: на карточке только один из них."""
        self.waiting()
        self.order("B", {**ESSAY, "work_type": "курсовая"}, "awaiting_prepayment", price=7000, prepaid_amount=3500)
        _, session = await self.send("", [self.photo()], act("payment_sent", "photo.jpg", order=1), act("payment_sent", "photo.jpg", order=2),
                                     text_resp("Проверяем поступление"), says())
        self.assertIn("уже проверяют", self.results(session)[1][1]["error"])
        self.assertEqual(len(self.claims()[0]["orders"]), 1)
        await self.decide("yes")
        self.assertEqual(sorted(self.status().values()), ["awaiting_prepayment", "in_progress"])

    async def test_number_in_a_file_name_is_not_the_clients_words(self):
        self.waiting()
        await self.send("оплатила", [self.photo("check 1200 руб.jpg")], act("payment_sent", "оплатила"), text_resp("Проверяем поступление"), says())
        self.assertEqual((self.claims()[0]["words"], self.claims()[0]["hint"]), ("оплатила", "на чеке 3500 ₽"))


if __name__ == "__main__":
    unittest.main()
