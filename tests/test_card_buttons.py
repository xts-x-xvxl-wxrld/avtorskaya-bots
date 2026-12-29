"""Кнопки карточек, к которым приложены файлы (issues.md #22).

Telethon 1.45 отправляет список файлов (даже из одного) альбомом — SendMultiMediaRequest без
reply_markup, и buttons= молча теряются. Поэтому карточка с кнопками должна уходить отдельным
send_message, а файлы — отдельным send_file без кнопок. StrictClient ниже ведёт себя как
настоящий Telethon: send_file со списком и кнопками — ошибка, а не тихая потеря.

Запуск:  python -m unittest discover -s tests -v
"""
import ast
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot import control_bot, db  # noqa: E402

WRITER = 42
ADMIN = 900
ORDER = "irina-1-a"


class StrictClient:
    def __init__(self, fail_files: bool = False):
        self.files = []     # (to, files, caption)
        self.messages = []  # (to, text, buttons)
        self.fail_files = fail_files

    async def send_file(self, to, file, caption=None, buttons=None, **kwargs):
        if isinstance(file, (list, tuple)) and buttons:
            raise AssertionError("send_file со списком файлов теряет buttons (альбом без reply_markup)")
        if self.fail_files:
            raise RuntimeError("upload failed")
        self.files.append((to, file, caption))

    async def send_message(self, to, text, buttons=None, **kwargs):
        self.messages.append((to, text, buttons))


def _button_data(buttons) -> list[bytes]:
    rows = buttons or []
    flat = [b for row in rows for b in (row if isinstance(row, list) else [row])]
    return [b.type.data for b in flat]


class CardButtonsBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        self._env = mock.patch.dict(os.environ, {
            "ADMIN_TELEGRAM_IDS": str(ADMIN), "WORKER_TELEGRAM_IDS": str(WRITER),
        })
        self._env.start()
        self.client_files = [str(Path(self._tmp.name) / "metodichka.pdf")]
        self._uploads = mock.patch.object(control_bot, "_uploaded_files", return_value=self.client_files)
        self._uploads.start()

    def tearDown(self):
        self._uploads.stop()
        self._env.stop()
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def seed(self, claimed_by=WRITER, **extra):
        db.save_session("irina", 1, messages=[], collected={"work_type": "Курсовая", "topic": "Тема"},
                        greeted=True, done=False, order_id=ORDER, claimed_by=claimed_by, **extra)
        return db.get_order(ORDER)

    def assert_card(self, client, to, expected_buttons: list[bytes], files):
        self.assertEqual([(t, list(f)) for t, f, _ in client.files], [(to, list(files))])
        self.assertEqual(len(client.messages), 1)
        msg_to, _text, buttons = client.messages[0]
        self.assertEqual(msg_to, to)
        self.assertEqual(_button_data(buttons), expected_buttons)


class CardsWithFiles(CardButtonsBase):
    async def test_deliverable_review_card_keeps_buttons(self):
        paths = [str(Path(self._tmp.name) / "work.docx"), str(Path(self._tmp.name) / "report.pdf")]
        order = self.seed(status="in_progress", delivered_at="2026-11-26 10:00:00", deliverable_paths=paths)
        client = StrictClient()
        await control_bot._send_deliverable_review(client, order)
        self.assert_card(client, ADMIN, [
            f"approve_delivery:{ORDER}".encode(), f"reject_delivery:{ORDER}".encode(),
            f"replace_delivery:{ORDER}".encode(), f"cdt:set:{ORDER}".encode(), f"sub:p:{ORDER}".encode(),
            f"m:file:d:{ORDER}".encode(), f"m:full:queue:0:d-{ORDER}".encode(), b"m:home",
        ], paths)

    async def test_single_file_deliverable_also_split(self):
        paths = [str(Path(self._tmp.name) / "work.docx")]
        order = self.seed(status="in_progress", delivered_at="2026-11-26 10:00:00", deliverable_paths=paths)
        client = StrictClient()
        await control_bot._send_deliverable_review(client, order)
        self.assertEqual(len(client.files), 1)
        self.assertIn(f"approve_delivery:{ORDER}".encode(), _button_data(client.messages[0][2]))

    async def test_reply_review_card_keeps_buttons(self):
        paths = [str(Path(self._tmp.name) / "fix.docx")]
        order = self.seed(status="revision_in_progress", worker_replied_at="2026-11-26 10:00:00",
                          worker_reply_text="Исправил", worker_reply_paths=paths)
        client = StrictClient()
        await control_bot._send_reply_review(client, order)
        self.assert_card(client, ADMIN, [
            f"approve_reply:{ORDER}".encode(), f"reject_reply:{ORDER}".encode(),
            f"replace_reply:{ORDER}".encode(), f"m:file:r:{ORDER}".encode(),
            f"m:full:queue:0:r-{ORDER}".encode(), b"m:home",
        ], paths)

    async def test_new_order_broadcast_keeps_claim_button(self):
        order = self.seed(status="in_progress", claimed_by=None)
        client = StrictClient()
        with mock.patch.object(db, "list_unbroadcast_orders", return_value=[order]), \
                mock.patch.object(db, "list_subscribers", return_value=[WRITER]):
            await control_bot._broadcast_new_orders(client)
        self.assert_card(client, WRITER, [f"claim:{ORDER}".encode(), f"m:full:orders:0:{ORDER}".encode()], self.client_files)

    async def test_correction_notice_keeps_reply_button(self):
        self.seed(status="revision_requested", correction_text="Поправьте введение", correction_notified=False)
        client = StrictClient()
        await control_bot._notify_corrections(client)
        self.assert_card(client, WRITER, [f"sub:r:{ORDER}".encode()], self.client_files)
        self.assertIn("Поправьте введение", client.messages[0][1])
        self.assertEqual(db.get_order(ORDER)["status"], "revision_in_progress")

    async def test_payment_review_card_keeps_buttons(self):
        proof = [str(Path(self._tmp.name) / "check.jpg")]
        order = self.seed(status="in_progress", payment_claim_note="клиент сообщил о предоплате",
                          payment_proof_paths=proof)
        client = StrictClient()
        with mock.patch.object(db, "list_pending_payment_reviews", return_value=[order]):
            await control_bot._notify_payment_reviews(client)
        self.assert_card(client, ADMIN, [
            f"pause_payment:{ORDER}".encode(), f"m:proof:{ORDER}".encode(), b"m:homenew",
        ], proof)

    async def test_card_still_sent_when_files_fail(self):
        paths = [str(Path(self._tmp.name) / "work.docx")]
        order = self.seed(status="in_progress", delivered_at="2026-11-26 10:00:00", deliverable_paths=paths)
        client = StrictClient(fail_files=True)
        await control_bot._send_deliverable_review(client, order)
        self.assertEqual(len(client.messages), 1)
        to, text, buttons = client.messages[0]
        self.assertIn("не удалось", text)
        self.assertIn(f"approve_delivery:{ORDER}".encode(), _button_data(buttons))

    async def test_no_files_sends_only_the_card(self):
        order = self.seed(status="in_progress", delivered_at="2026-11-26 10:00:00", deliverable_paths=[])
        client = StrictClient()
        await control_bot._send_deliverable_review(client, order)
        self.assertEqual(client.files, [])
        self.assertEqual(len(client.messages), 1)


class NoButtonsOnFileSends(unittest.TestCase):
    """Статическая проверка: нигде в bot/ нет вызова, который отправляет файлы и кнопки
    одним запросом — send_file(..., buttons=...) или respond/send_message(..., file=..., buttons=...).
    Такие вызовы теряют кнопки, как только файлов становится список."""

    def test_no_call_combines_files_and_buttons(self):
        offenders = []
        for path in sorted((ROOT / "bot").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                kwargs = {k.arg for k in node.keywords}
                name = node.func.attr
                sends_files = name == "send_file" or (name in ("respond", "send_message", "reply") and "file" in kwargs)
                if sends_files and "buttons" in kwargs:
                    offenders.append(f"{path.name}:{node.lineno} {name}")
        self.assertEqual(offenders, [], "используйте control_bot._send_card: файлы и кнопки — разными сообщениями")


if __name__ == "__main__":
    unittest.main()
