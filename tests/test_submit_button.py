"""Офлайн-тесты кнопок сдачи работы исполнителем (bot/control_bot.py: «📤 Сдать работу»,
«📤 Ответить на правки») и общего с /deliver, /reply ядра.

Исполнитель нажимает кнопку → присылает файлы/текст (черновик в db.pending_admin_input) →
«✅ Отправить на проверку»: заказ получает те же поля, что и после /deliver//reply, и
дальше идёт по прежнему пути (карточка обоим админам, одобрение, планировщик).

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402

WRITER = 42
OTHER_WRITER = 43
ADMIN = 900
ORDER = "irina-1-a"


class FakeFile:
    def __init__(self, name: str, size: int = 1000):
        self.name = name
        self.ext = Path(name).suffix
        self.size = size


class FakeMessage:
    def __init__(self, name: str | None = "work.docx", size: int = 1000, grouped_id=None):
        self.file = FakeFile(name, size) if name else None
        self.grouped_id = grouped_id

    async def download_media(self, file: str) -> str:
        await asyncio.sleep(0.01)  # даём шанс другому хендлеру вклиниться — проверяет замок
        path = Path(file) / self.file.name
        path.write_bytes(b"data")
        return str(path)


class FakeEvent:
    def __init__(self, sender_id: int = WRITER):
        self.sender_id = sender_id
        self.replies = []

    async def respond(self, text, buttons=None):
        self.replies.append((text, buttons))


class FakeClient:
    def __init__(self):
        self.sent = []

    async def send_message(self, to, text, buttons=None):
        self.sent.append((to, text, buttons))


def _data(button) -> bytes:
    """callback_data кнопки Button.inline — в Telethon 1.45 лежит в button.type.data."""
    return button.type.data


def _button_data(buttons) -> list[bytes]:
    return [_data(b) for row in (buttons or []) for b in row]


class SubmitButtonBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        self._orig_dir = control_bot.DELIVERABLES_DIR
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        control_bot.DELIVERABLES_DIR = Path(self._tmp.name) / "deliverables"
        control_bot._submit_locks.clear()  # замки привязаны к event loop теста
        self._env = mock.patch.dict(os.environ, {
            "ADMIN_TELEGRAM_IDS": str(ADMIN), "WORKER_TELEGRAM_IDS": f"{WRITER},{OTHER_WRITER}",
        })
        self._env.start()

    def tearDown(self):
        self._env.stop()
        control_bot._submit_locks.clear()
        db.DB_PATH = self._orig_db
        control_bot.DELIVERABLES_DIR = self._orig_dir
        self._tmp.cleanup()

    def seed(self, order_id=ORDER, status="in_progress", claimed_by=WRITER, **extra):
        db.save_session("irina", 1, messages=[], collected={"work_type": "Курсовая", "topic": "Тема"},
                        greeted=True, done=False, order_id=order_id, status=status, claimed_by=claimed_by, **extra)

    def order(self, order_id=ORDER):
        return db.get_order(order_id)


class ButtonVisibility(SubmitButtonBase):
    def test_work_button_only_for_the_claimant_before_submission(self):
        self.seed()
        button = control_bot._submit_button(self.order(), WRITER)
        self.assertEqual(_data(button), f"sub:w:{ORDER}".encode())
        self.assertIsNone(control_bot._submit_button(self.order(), OTHER_WRITER))
        self.assertIsNone(control_bot._submit_button(self.order(), ADMIN), "админ не может сдавать чужой заказ")

    def test_no_button_once_submitted_or_in_other_states(self):
        self.seed(delivered_at="2026-11-18 10:00:00")
        self.assertIsNone(control_bot._submit_button(self.order(), WRITER), "уже на проверке у админа")
        self.seed(delivered_at="2026-11-18 10:00:00", deliverable_approved=True)
        self.assertIsNone(control_bot._submit_button(self.order(), WRITER), "одобрено")
        for status in ("awaiting_final_payment", "completed", "quoted"):
            self.seed(status=status)
            self.assertIsNone(control_bot._submit_button(self.order(), WRITER), status)

    def test_revision_button(self):
        self.seed(status="revision_in_progress")
        self.assertEqual(_data(control_bot._submit_button(self.order(), WRITER)), f"sub:r:{ORDER}".encode())
        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00")
        self.assertIsNone(control_bot._submit_button(self.order(), WRITER), "ответ уже на проверке")

    def test_my_order_buttons_combines_files_and_submit(self):
        self.seed()
        rows = control_bot._my_order_buttons(self.order(), WRITER)
        # файлов клиента нет; «🙅 Отказаться» — шаг 5 #40
        self.assertEqual(_button_data(rows), [f"sub:w:{ORDER}".encode(), f"rl:ask:{ORDER}".encode()])
        self.seed(delivered_at="2026-11-18 10:00:00")
        self.assertEqual(_button_data(control_bot._my_order_buttons(self.order(), WRITER)),
                         [f"rl:ask:{ORDER}".encode()], "сдачи нет — отказаться всё ещё можно")

    def test_card_explains_why_there_is_no_button(self):
        self.seed(delivered_at="2026-11-18 10:00:00")
        self.assertIn("ждёт проверки администратора", control_bot._format_order(self.order(), "worker"))
        self.seed(delivered_at="2026-11-18 10:00:00", deliverable_approved=True)
        self.assertIn("одобрено", control_bot._format_order(self.order(), "worker"))
        self.seed()
        self.assertNotIn("Сдано", control_bot._format_order(self.order(), "worker"))


class WorkSubmissionFlow(SubmitButtonBase):
    async def test_start_collect_confirm_hands_work_to_admin_review(self):
        self.seed()
        error, view = await control_bot._submit_start(WRITER, "w", ORDER)
        self.assertIsNone(error)
        self.assertEqual(_button_data(view[1]), [f"sub:ok:{ORDER}".encode(), f"sub:pre:{ORDER}".encode(), f"sub:no:{ORDER}".encode()])
        self.assertEqual(db.get_pending_admin_input(WRITER)["kind"], "submit_work")

        event = FakeEvent()
        await control_bot._submit_collect(event, [FakeMessage("a.docx")], "")
        await control_bot._submit_collect(event, [FakeMessage("report.pdf")], "Вот антиплагиат")
        self.assertIn("Принято файлов: 2", event.replies[-1][0])

        self.assertIsNone(await control_bot._submit_confirm(WRITER, ORDER))

        order = self.order()
        self.assertEqual([Path(p).name for p in order["deliverable_paths"]], ["a.docx", "report.pdf"])
        self.assertEqual(order["deliverable_note"], "Вот антиплагиат")
        self.assertTrue(order["delivered_at"])
        self.assertFalse(order["deliverable_approved"])
        self.assertFalse(order["deliverable_review_notified"])
        self.assertIsNone(db.get_pending_admin_input(WRITER), "черновик закрыт")
        # ровно то, что подхватывает карточка проверки админам
        self.assertEqual([s["order_id"] for s in db.list_pending_deliverable_reviews()], [ORDER])
        self.assertIsNone(control_bot._submit_button(order, WRITER), "после сдачи кнопки больше нет")

    async def test_album_gets_one_reply_and_all_files(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        event = FakeEvent()
        await control_bot._submit_collect(event, [FakeMessage("1.docx", grouped_id=7), FakeMessage("2.pdf", grouped_id=7)], "альбом")
        self.assertEqual(len(event.replies), 1)
        self.assertEqual(len(db.get_pending_admin_input(WRITER)["payload"]["paths"]), 2)

    async def test_concurrent_files_are_all_kept(self):
        """Telethon гонит хендлеры параллельно — без замка один файл затёр бы другой."""
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        await asyncio.gather(*[
            control_bot._submit_collect(FakeEvent(), [FakeMessage(f"f{i}.docx")], "") for i in range(5)
        ])
        paths = db.get_pending_admin_input(WRITER)["payload"]["paths"]
        self.assertEqual(sorted(Path(p).name for p in paths), [f"f{i}.docx" for i in range(5)])

    async def test_confirm_without_files_is_refused_and_keeps_the_draft(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        await control_bot._submit_collect(FakeEvent(), [], "только комментарий")
        error = await control_bot._submit_confirm(WRITER, ORDER)
        self.assertIn("пришлите файл", error)
        self.assertIsNone(self.order()["delivered_at"])
        self.assertEqual(db.get_pending_admin_input(WRITER)["payload"]["note"], "только комментарий")

    async def test_bad_file_is_rejected_and_draft_unchanged(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        event = FakeEvent()
        await control_bot._submit_collect(event, [FakeMessage("virus.exe")], "")
        self.assertIn("не принят", event.replies[-1][0])
        self.assertEqual(db.get_pending_admin_input(WRITER)["payload"]["paths"], [])
        await control_bot._submit_collect(event, [FakeMessage("huge.pdf", size=60 * 1024 * 1024)], "")
        self.assertIn("слишком большой", event.replies[-1][0])

    async def test_cancel_deletes_downloaded_files(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        await control_bot._submit_collect(FakeEvent(), [FakeMessage("a.docx")], "")
        path = Path(db.get_pending_admin_input(WRITER)["payload"]["paths"][0])
        self.assertTrue(path.exists())

        self.assertTrue(await control_bot._submit_cancel(WRITER, ORDER))
        self.assertFalse(path.exists())
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertIn("уже отправлена или отменена", await control_bot._submit_confirm(WRITER, ORDER))
        self.assertFalse(await control_bot._submit_cancel(WRITER, ORDER), "второй раз отменять нечего")

    async def test_slash_command_abandons_the_draft(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        await control_bot._submit_collect(FakeEvent(), [FakeMessage("a.docx")], "")
        path = Path(db.get_pending_admin_input(WRITER)["payload"]["paths"][0])
        await control_bot._submit_collect(FakeEvent(), [], "/menu")
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertFalse(path.exists())

    async def test_order_changed_while_drafting_discards_the_draft(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        await control_bot._submit_collect(FakeEvent(), [FakeMessage("a.docx")], "")
        path = Path(db.get_pending_admin_input(WRITER)["payload"]["paths"][0])
        self.seed(status="awaiting_final_payment")  # заказ ушёл дальше, пока исполнитель собирал файлы
        error = await control_bot._submit_confirm(WRITER, ORDER)
        self.assertIn("Черновик сдачи сброшен", error)
        self.assertIsNone(self.order()["delivered_at"])
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertFalse(path.exists())

    async def test_start_is_refused_for_wrong_person_or_state(self):
        self.seed()
        error, view = await control_bot._submit_start(OTHER_WRITER, "w", ORDER)
        self.assertIn("не за вами", error)
        self.assertIsNone(view)
        self.assertIsNone(db.get_pending_admin_input(OTHER_WRITER))
        self.seed(delivered_at="2026-11-18 10:00:00")
        error, _ = await control_bot._submit_start(WRITER, "w", ORDER)
        self.assertIn("ждёт проверки", error)
        error, _ = await control_bot._submit_start(WRITER, "w", "no-such-order")
        self.assertEqual(error, "Нет такого заказа.")

    async def test_tapping_again_resumes_and_other_order_replaces_the_draft(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        await control_bot._submit_collect(FakeEvent(), [FakeMessage("a.docx")], "")
        error, view = await control_bot._submit_start(WRITER, "w", ORDER)
        self.assertIsNone(error)
        self.assertIn("Принято файлов: 1", view[0], "повторное нажатие не стирает черновик")

        path = Path(db.get_pending_admin_input(WRITER)["payload"]["paths"][0])
        db.save_session("irina", 2, messages=[], collected={}, greeted=True, done=False,
                        order_id="irina-2-b", status="in_progress", claimed_by=WRITER)
        await control_bot._submit_start(WRITER, "w", "irina-2-b")
        self.assertEqual(db.get_pending_admin_input(WRITER)["order_id"], "irina-2-b")
        self.assertFalse(path.exists(), "файлы прежнего черновика убраны")

    async def test_removed_writer_loses_the_draft_mid_flow(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        with mock.patch.dict(os.environ, {"WORKER_TELEGRAM_IDS": str(OTHER_WRITER)}):
            event = FakeEvent()
            await control_bot._submit_collect(event, [FakeMessage("a.docx")], "")
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertEqual(event.replies, [])


class RevisionReplyFlow(SubmitButtonBase):
    async def test_comment_only_reply_is_enough(self):
        self.seed(status="revision_in_progress")
        error, _ = await control_bot._submit_start(WRITER, "r", ORDER)
        self.assertIsNone(error)
        await control_bot._submit_collect(FakeEvent(), [], "Исправил введение, см. стр. 5")
        self.assertIsNone(await control_bot._submit_confirm(WRITER, ORDER))
        order = self.order()
        self.assertEqual(order["worker_reply_text"], "Исправил введение, см. стр. 5")
        self.assertEqual(order["worker_reply_paths"], [])
        self.assertTrue(order["worker_replied_at"])
        self.assertFalse(order["worker_reply_approved"])
        self.assertEqual([s["order_id"] for s in db.list_pending_reply_reviews()], [ORDER])

    async def test_reply_files_go_to_corrections_folder(self):
        self.seed(status="revision_in_progress")
        await control_bot._submit_start(WRITER, "r", ORDER)
        await control_bot._submit_collect(FakeEvent(), [FakeMessage("fixed.docx")], "")
        self.assertIsNone(await control_bot._submit_confirm(WRITER, ORDER))
        # С #70 у каждого файла своя папка внутри corrections
        self.assertEqual(Path(self.order()["worker_reply_paths"][0]).parent.parent.name, "corrections")

    async def test_empty_reply_is_refused(self):
        self.seed(status="revision_in_progress")
        await control_bot._submit_start(WRITER, "r", ORDER)
        self.assertIn("текст ответа", await control_bot._submit_confirm(WRITER, ORDER))

    async def test_confirm_for_a_different_order_is_refused(self):
        self.seed()
        await control_bot._submit_start(WRITER, "w", ORDER)
        self.assertIn("уже отправлена или отменена", await control_bot._submit_confirm(WRITER, "other"))


class SlashCommandsStillWork(SubmitButtonBase):
    """/deliver и /reply остались запасным путём — идут через тот же рефакторенный код."""

    async def test_deliver_with_file_and_note(self):
        self.seed()
        reply = await control_bot._deliver_core(ORDER, WRITER, [FakeMessage("a.docx")], f"/deliver {ORDER} готово")
        self.assertIn("отправлено на проверку", reply)
        order = self.order()
        self.assertEqual(order["deliverable_note"], "готово")
        self.assertTrue(order["delivered_at"])

    async def test_deliver_keeps_old_rules(self):
        self.seed()
        self.assertEqual(await control_bot._deliver_core("nope", WRITER, [FakeMessage()], "/deliver nope"), "Нет такого заказа.")
        self.assertIn("не за вами", await control_bot._deliver_core(ORDER, OTHER_WRITER, [FakeMessage()], f"/deliver {ORDER}"))
        self.assertIn("Прикрепите файл", await control_bot._deliver_core(ORDER, WRITER, [], f"/deliver {ORDER}"))
        self.assertIn("не принят", await control_bot._deliver_core(ORDER, WRITER, [FakeMessage("x.exe")], f"/deliver {ORDER}"))
        self.assertIsNone(self.order()["delivered_at"])

    async def test_deliver_can_still_append_files_to_a_pending_submission(self):
        self.seed()
        await control_bot._deliver_core(ORDER, WRITER, [FakeMessage("a.docx")], f"/deliver {ORDER}")
        await control_bot._deliver_core(ORDER, WRITER, [FakeMessage("b.docx")], f"/deliver {ORDER}")
        self.assertEqual(len(self.order()["deliverable_paths"]), 2)

    async def test_reply_text_only_and_empty(self):
        self.seed(status="revision_in_progress")
        self.assertIn("Добавьте текст", await control_bot._reply_core(ORDER, WRITER, [], f"/reply {ORDER}"))
        self.assertIn("отправлено на проверку", await control_bot._reply_core(ORDER, WRITER, [], f"/reply {ORDER} сделано"))
        self.assertEqual(self.order()["worker_reply_text"], "сделано")


class NoticesCarryButtons(SubmitButtonBase):
    async def test_rejected_delivery_notice_has_resubmit_button(self):
        self.seed(delivered_at="2026-11-18 10:00:00")
        client = FakeClient()
        order, error = await control_bot._apply_reject_deliverable(client, ORDER, "Нет списка литературы", ADMIN)
        self.assertIsNone(error)
        to, text, buttons = client.sent[0]
        self.assertEqual(to, WRITER)
        self.assertIn("Нет списка литературы", text)
        self.assertNotIn("/deliver", text)
        self.assertEqual(_button_data(buttons), [f"sub:w:{ORDER}".encode()])
        # после отклонения кнопка действительно снова доступна
        self.assertIsNotNone(control_bot._submit_button(self.order(), WRITER))

    async def test_rejected_reply_notice_has_resubmit_button(self):
        self.seed(status="revision_in_progress", worker_replied_at="2026-11-18 10:00:00", worker_reply_text="x")
        client = FakeClient()
        order, error = await control_bot._apply_reject_reply(client, ORDER, "Не то", ADMIN)
        self.assertIsNone(error)
        to, text, buttons = client.sent[0]
        self.assertNotIn("/reply", text)
        self.assertEqual(_button_data(buttons), [f"sub:r:{ORDER}".encode()])

    async def test_correction_notice_has_reply_button(self):
        self.seed(status="revision_requested", correction_text="Поправьте введение", correction_notified=False)
        client = FakeClient()
        await control_bot._notify_corrections(client)
        to, text, buttons = client.sent[0]
        self.assertEqual(to, WRITER)
        self.assertIn("Поправьте введение", text)
        self.assertNotIn("/reply", text)
        self.assertEqual(_button_data(buttons), [f"sub:r:{ORDER}".encode()])
        self.assertEqual(self.order()["status"], "revision_in_progress")


class _StopLoop(BaseException):
    """BaseException — run_control_bot ловит только Exception, так что это выводит из его while True."""


class FakeTelegramClient:
    """Подставляется вместо TelegramClient, чтобы run_control_bot() зарегистрировал настоящие
    хендлеры, не подключаясь к Telegram; тест потом вызывает их напрямую."""
    last = None

    def __init__(self, *args, **kwargs):
        self.handlers = []
        self.sent = []
        FakeTelegramClient.last = self

    def on(self, builder):
        def register(fn):
            self.handlers.append((builder, fn))
            return fn
        return register

    def start(self, bot_token=None):
        raise _StopLoop()

    async def send_message(self, to, text, buttons=None):
        self.sent.append((to, text, buttons))

    def handler(self, name: str):
        return next((b, fn) for b, fn in self.handlers if fn.__name__ == name)


class FakeCallbackEvent:
    def __init__(self, builder, data: str, sender_id: int = WRITER):
        self.sender_id = sender_id
        self.pattern_match = builder.match(data.encode())
        self.answers, self.responses, self.edits = [], [], []

    async def answer(self, message=None, alert=False):
        self.answers.append((message, alert))

    async def respond(self, text, buttons=None):
        self.responses.append((text, buttons))

    async def get_message(self):
        return mock.Mock(text="PROMPT")

    async def edit(self, text, buttons=None):
        self.edits.append((text, buttons))


class FakeNewMessageEvent(FakeEvent):
    def __init__(self, message, raw_text="", sender_id=WRITER):
        super().__init__(sender_id)
        self.message = message
        self.raw_text = raw_text


class FakeAlbumEvent(FakeEvent):
    def __init__(self, messages, raw_text="", sender_id=WRITER):
        super().__init__(sender_id)
        self.messages = messages
        self.raw_text = raw_text


class HandlerWiring(SubmitButtonBase):
    """Настоящие хендлеры из run_control_bot(): регэксп колбэка, альбомы, общий перехватчик."""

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
        self.client = FakeTelegramClient.last
        self.cb_builder, self.cb = self.client.handler("_cb_submit")
        self.catch = self.client.handler("_catch_pending_admin_input")[1]
        self.album = self.client.handler("_deliver_reply_album")[1]

    async def tap(self, data: str, sender_id: int = WRITER) -> FakeCallbackEvent:
        event = FakeCallbackEvent(self.cb_builder, data, sender_id)
        await self.cb(event)
        return event

    def test_callback_pattern_matches_only_submit_buttons(self):
        for data in (f"sub:w:{ORDER}", f"sub:r:{ORDER}", f"sub:ok:{ORDER}", f"sub:no:{ORDER}"):
            self.assertTrue(self.cb_builder.match(data.encode()), data)
        for data in (f"claim:{ORDER}", f"files:{ORDER}", "m:cat:my:0", f"sub:zz:{ORDER}", f"approve_delivery:{ORDER}"):
            self.assertFalse(self.cb_builder.match(data.encode()), data)

    async def test_button_to_admin_review_through_real_handlers(self):
        self.seed()
        start = await self.tap(f"sub:w:{ORDER}")
        self.assertEqual(start.answers, [(None, False)])
        self.assertIn("пришлите файл", start.responses[0][0].lower())
        self.assertEqual(_button_data(start.responses[0][1]),
                         [f"sub:ok:{ORDER}".encode(), f"sub:pre:{ORDER}".encode(), f"sub:no:{ORDER}".encode()])

        msg_event = FakeNewMessageEvent(FakeMessage("work.docx"), raw_text="Готово")
        await self.catch(msg_event)
        self.assertIn("Принято файлов: 1", msg_event.replies[0][0])

        done = await self.tap(f"sub:ok:{ORDER}")
        self.assertEqual(done.answers, [("Отправлено на проверку.", False)])
        self.assertIn("✅ Отправлено на проверку администратору.", done.edits[0][0])
        self.assertIsNone(done.edits[0][1], "кнопки с сообщения убраны")
        self.assertEqual([s["order_id"] for s in db.list_pending_deliverable_reviews()], [ORDER])

        again = await self.tap(f"sub:ok:{ORDER}")
        self.assertTrue(again.answers[0][1], "повторное «Отправить» — алерт, а не вторая сдача")
        self.assertEqual(again.edits, [])

    async def test_preview_is_kept_apart_from_the_work(self):
        """Отрывок для клиента (issues.md #114): файл после кнопки «👀», остальные — сама работа."""
        self.seed()
        await self.tap(f"sub:w:{ORDER}")
        await self.catch(FakeNewMessageEvent(FakeMessage("work.docx")))
        await self.tap(f"sub:pre:{ORDER}")
        await self.catch(FakeNewMessageEvent(FakeMessage("part.pdf")))
        await self.catch(FakeNewMessageEvent(FakeMessage("report.pdf")))
        await self.tap(f"sub:ok:{ORDER}")
        order = db.get_order(ORDER)
        self.assertEqual([Path(p).name for p in order["deliverable_paths"]], ["work.docx", "report.pdf"])
        self.assertEqual([Path(p).name for p in order["preview_paths"]], ["part.pdf"])
        text, _, files = control_bot._deliverable_review_card(order)
        self.assertIn("Отрывок до доплаты: есть", text)
        self.assertEqual(len(files), 3, "админ видит и отрывок")

    async def test_stale_or_foreign_taps_get_an_alert(self):
        self.seed()
        stranger = await self.tap(f"sub:w:{ORDER}", sender_id=777)
        self.assertEqual(stranger.answers, [("Нет доступа.", True)])
        other = await self.tap(f"sub:w:{ORDER}", sender_id=OTHER_WRITER)
        self.assertIn("не за вами", other.answers[0][0])
        self.assertTrue(other.answers[0][1])
        self.assertIsNone(db.get_pending_admin_input(OTHER_WRITER))
        cancelled = await self.tap(f"sub:no:{ORDER}")
        self.assertEqual(cancelled.answers, [("Эта сдача уже закрыта.", True)])

    async def test_cancel_button_through_handler_removes_files(self):
        self.seed()
        await self.tap(f"sub:w:{ORDER}")
        await self.catch(FakeNewMessageEvent(FakeMessage("a.docx")))
        path = Path(db.get_pending_admin_input(WRITER)["payload"]["paths"][0])
        cancelled = await self.tap(f"sub:no:{ORDER}")
        self.assertEqual(cancelled.answers, [("Отменено, файлы удалены.", False)])
        self.assertIn("✖ Сдача отменена.", cancelled.edits[0][0])
        self.assertFalse(path.exists())

    async def test_album_is_left_to_the_album_handler(self):
        self.seed()
        await self.tap(f"sub:w:{ORDER}")
        parts = [FakeMessage("1.docx", grouped_id=9), FakeMessage("2.pdf", grouped_id=9)]
        for part in parts:  # NewMessage приходит на каждое сообщение альбома — перехватчик их пропускает
            event = FakeNewMessageEvent(part)
            await self.catch(event)
            self.assertEqual(event.replies, [])
        self.assertEqual(db.get_pending_admin_input(WRITER)["payload"]["paths"], [])

        album = FakeAlbumEvent(parts, raw_text="подпись")
        await self.album(album)
        self.assertEqual(len(album.replies), 1)
        payload = db.get_pending_admin_input(WRITER)["payload"]
        self.assertEqual((len(payload["paths"]), payload["note"]), (2, "подпись"))

    async def test_album_with_deliver_caption_abandons_draft_and_uses_the_command(self):
        self.seed()
        await self.tap(f"sub:w:{ORDER}")
        await self.catch(FakeNewMessageEvent(FakeMessage("draft.docx")))
        draft_path = Path(db.get_pending_admin_input(WRITER)["payload"]["paths"][0])

        album = FakeAlbumEvent([FakeMessage("1.docx", grouped_id=9), FakeMessage("2.docx", grouped_id=9)],
                               raw_text=f"/deliver {ORDER} сразу")
        await self.album(album)
        self.assertIn("отправлено на проверку", album.replies[0][0])
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertFalse(draft_path.exists())
        self.assertEqual(len(self.order()["deliverable_paths"]), 2)

    async def test_album_without_draft_still_serves_slash_commands(self):
        self.seed(status="revision_in_progress")
        album = FakeAlbumEvent([FakeMessage("1.docx", grouped_id=9), FakeMessage("2.docx", grouped_id=9)],
                               raw_text=f"/reply {ORDER} готово")
        await self.album(album)
        self.assertEqual(len(self.order()["worker_reply_paths"]), 2)

    async def test_admin_reject_flow_is_unaffected_and_notifies_with_button(self):
        self.seed(delivered_at="2026-11-18 10:00:00")
        db.set_pending_admin_input(ADMIN, "reject_delivery", ORDER)
        await self.catch(FakeNewMessageEvent(FakeMessage(name=None), raw_text="Добавьте выводы", sender_id=ADMIN))
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        self.assertIsNone(self.order()["delivered_at"])
        to, text, buttons = self.client.sent[0]
        self.assertEqual((to, _button_data(buttons)), (WRITER, [f"sub:w:{ORDER}".encode()]))

    async def test_menu_card_shows_the_button(self):
        self.seed()
        text, buttons = control_bot._card_view("my", 0, "worker", WRITER)
        self.assertIn(f"sub:w:{ORDER}".encode(), _button_data(buttons))


class PendingInputPayload(SubmitButtonBase):
    def test_payload_roundtrip_and_overwrite(self):
        db.set_pending_admin_input(1, "submit_work", "o", {"paths": ["a"], "note": "n"})
        self.assertEqual(db.get_pending_admin_input(1), {"kind": "submit_work", "order_id": "o",
                                                         "payload": {"paths": ["a"], "note": "n"}})
        self.assertTrue(db.update_pending_admin_payload(1, {"paths": ["a", "b"], "note": None}))
        self.assertEqual(db.get_pending_admin_input(1)["payload"]["paths"], ["a", "b"])
        db.set_pending_admin_input(1, "add_writer")  # старые вызовы без payload по-прежнему работают
        self.assertEqual(db.get_pending_admin_input(1), {"kind": "add_writer", "order_id": None, "payload": None})
        db.clear_pending_admin_input(1)
        self.assertFalse(db.update_pending_admin_payload(1, {"paths": []}), "обновлять нечего")

    def test_existing_database_without_payload_column_is_migrated(self):
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute("CREATE TABLE pending_admin_input (telegram_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, "
                     "order_id TEXT, created_at TEXT)")
        conn.execute("INSERT INTO pending_admin_input VALUES (5, 'reject_delivery', 'o1', '2026-11-18 10:00:00')")
        conn.commit()
        conn.close()
        self.assertEqual(db.get_pending_admin_input(5), {"kind": "reject_delivery", "order_id": "o1", "payload": None})



class SameFileNameTwice(SubmitButtonBase):
    """issues.md #70, живой тест 2026-12-23: клиенту ушёл «Работа_v1 (1).docx». В общей папке заказа Telethon
    дописывает « (1)» к повторному имени; у каждого файла теперь своя папка, и имя остаётся как у исполнителя."""

    async def test_second_upload_keeps_its_name_and_does_not_overwrite(self):
        order = {"persona": "irina", "order_id": ORDER}
        first, _ = await control_bot._store_files(order, [FakeMessage("Работа_v1.docx")])
        second, _ = await control_bot._store_files(order, [FakeMessage("Работа_v1.docx")], corrections=True)
        third, _ = await control_bot._store_files(order, [FakeMessage("Работа_v1.docx")])
        paths = first + second + third
        self.assertEqual([Path(p).name for p in paths], ["Работа_v1.docx"] * 3)
        self.assertEqual(len(set(paths)), 3, "файлы не затирают друг друга")
        root = control_bot.DELIVERABLES_DIR.resolve()
        self.assertTrue(all(root in Path(p).resolve().parents for p in paths), "всё внутри папки сдачи")

    def test_discarded_file_takes_its_empty_folder_with_it(self):
        own = control_bot.DELIVERABLES_DIR / "irina" / ORDER / "0a1b2c3d"
        own.mkdir(parents=True)
        (own / "Работа_v1.docx").write_bytes(b"x")
        control_bot._discard_draft_files([str(own / "Работа_v1.docx")])
        self.assertFalse(own.exists())
        self.assertTrue(own.parent.exists(), "папка заказа остаётся")


if __name__ == "__main__":
    unittest.main()
