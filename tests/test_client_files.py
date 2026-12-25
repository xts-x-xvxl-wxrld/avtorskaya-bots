"""Файлы клиента в одном пути (issues.md #99): методичка, чек, чей это файл. «Модель» — скрипт ответов.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, client_files, control_bot, db  # noqa: E402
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
                                     tool_resp("call_person", {"why": "paid_work", "reason": "новый файл"}),
                                     text_resp("Уточню и вернусь к Вам"), says(comes_back=True))
        self.assertTrue(session["paused"])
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


class Receipts(Files):
    def waiting(self):
        self.course("awaiting_prepayment", prepaid_amount=3500)

    async def test_receipt_without_words(self):
        self.waiting()
        event, session = await self.send("", [self.photo()], act("payment_sent", "прислан чек"),
                                         text_resp("Спасибо, оплату отметила"), says(payment_noted=True))
        self.assertEqual(session["status"], "in_progress")
        self.assertEqual(self.vision.call_count, 1)
        self.assertEqual(self.of("A"), [], "чек исполнителю не виден")
        self.assertEqual(len(session["payment_proof_paths"]), 1)

    async def test_receipt_for_another_sum_is_not_a_payment(self):
        self.waiting()
        self.vision.return_value = seen(2000, valid=False)
        _, session = await self.send("оплатила", [self.photo()], act("payment_sent", "оплатила"),
                                     tool_resp("call_person", {"why": "payment", "reason": "2000 вместо 3500"}),
                                     text_resp("Уточню и вернусь к Вам"), says(comes_back=True))
        self.assertEqual((session["status"], session["paused"]), ("awaiting_prepayment", True))
        self.assertIn("на чеке 2000", self.results(session)[0][1]["error"])

    async def test_unclear_picture_asks_for_a_receipt_once(self):
        self.waiting()
        self.vision.return_value = seen(None, valid=True)
        _, session = await self.send("оплатила", [self.photo()], act("payment_sent", "оплатила"), paid("all"),
                                     text_resp("Пришлите, пожалуйста, чек, где видна сумма"), says())
        self.assertEqual(session["status"], "awaiting_prepayment")
        _, session = await self.send("точно оплатила", [self.photo("b.jpg")], act("payment_sent", "точно оплатила"), paid("all"),
                                     text_resp("Спасибо, оплату отметила"), says(payment_noted=True))
        self.assertEqual(session["status"], "in_progress")
        self.assertIn(agent.SUSPICIOUS_RECEIPT_MARK, session["payment_claim_note"])

    async def test_picture_alone_that_cannot_be_checked(self):
        self.waiting()
        self.vision.return_value = {"error": "сбой"}
        _, session = await self.send("", [self.photo()], act("payment_sent", "photo.jpg"), text_resp("Это чек об оплате?"), says())
        self.assertEqual(session["status"], "awaiting_prepayment")

    async def test_guidelines_photo_while_waiting_for_payment(self):
        """Не чек: возвращается к материалам, и заказ снова можно менять."""
        self.waiting()
        self.vision.return_value = seen(None, valid=False)
        _, session = await self.send("вот методичка", [self.photo()], act("file_for_order", order=1, file="photo.jpg"),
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
                _, session = await self.send("вот методичка, там 50 страниц", [self.photo()], act("save_details", "50 страниц", page_count="50"),
                                             *([paid("not_yet")] if status == "quoted" else []),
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
        _, session = await self.send("", [self.photo()], act("payment_sent", "photo.jpg", order=1), act("payment_sent", "photo.jpg", order=2),
                                     text_resp("Спасибо, обе оплаты отметила"), says(payment_noted=True))
        self.assertEqual(self.status(), {"A": "in_progress", "B": "in_progress"})
        for order_id in "AB":
            order = db.get_order(order_id)
            self.assertEqual(len(order["payment_proof_paths"]), 1)
            self.assertIn("одним переводом 4000 ₽", order["payment_claim_note"])
            self.assertNotIn(agent.SUSPICIOUS_RECEIPT_MARK, order["payment_claim_note"])

    async def test_receipt_goes_to_the_order_it_paid(self):
        self.order("B", ESSAY, "awaiting_prepayment", price=1000, prepaid_amount=500)
        self.course("awaiting_prepayment", prepaid_amount=3500)
        self.vision.return_value = seen(500)
        orders = [o["order_id"] for o in db.list_chat_orders("irina", CHAT)]
        _, session = await self.send("", [self.photo()], act("payment_sent", "photo.jpg", order=orders.index("B") + 1),
                                     text_resp("Спасибо, оплату эссе отметила"), says(payment_noted=True))
        self.assertEqual(self.status(), {"A": "awaiting_prepayment", "B": "in_progress"})
        self.assertEqual((db.get_order("A")["payment_proof_paths"] or [], len(db.get_order("B")["payment_proof_paths"])), ([], 1))

    async def test_number_in_a_file_name_is_not_a_sum(self):
        self.waiting()
        _, session = await self.send("оплатила", [self.photo("check 1200 руб.jpg")], act("payment_sent", "оплатила"), paid("all"),
                                     text_resp("Спасибо, оплату отметила"), says(payment_noted=True))
        self.assertEqual(session["status"], "in_progress")


if __name__ == "__main__":
    unittest.main()
