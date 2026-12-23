"""Офлайн-тесты админской «📝 Заменить файл» (issues.md #27).

Раньше первый же присланный файл затирал весь список файлов сдачи (работа +
антиплагиат → один файл), а альбом обрабатывался по сообщению: каждое затирало
предыдущее и заново рассылало карточку всем админам. Теперь файлы копятся в
черновике (db.pending_admin_input), и админ выбирает: заменить все, добавить к
текущим или заменить конкретный файл. Тесты гоняют настоящие хендлеры из
run_control_bot() на фейковом клиенте.

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import control_bot, db  # noqa: E402
import test_submit_button as sb  # noqa: E402  (модулем — иначе unittest соберёт его тесты второй раз)
from test_submit_button import (  # noqa: E402
    ADMIN, ORDER, WRITER, FakeAlbumEvent, FakeCallbackEvent, FakeMessage, FakeNewMessageEvent, _button_data,
)


class ReplaceFileDraft(sb.SubmitButtonBase):
    def setUp(self):
        super().setUp()
        # как sb.HandlerWiring: настоящие хендлеры run_control_bot() на фейковом клиенте
        env = mock.patch.dict(os.environ, {"CONTROL_BOT_TOKEN": "t", "API_ID": "1", "API_HASH": "h"})
        env.start()
        self.addCleanup(env.stop)
        patch = mock.patch.object(control_bot, "TelegramClient", sb.FakeTelegramClient)
        patch.start()
        self.addCleanup(patch.stop)
        with self.assertRaises(sb._StopLoop):
            control_bot.run_control_bot()
        self.client = sb.FakeTelegramClient.last
        self.catch = self.client.handler("_catch_pending_admin_input")[1]
        self.album = self.client.handler("_deliver_reply_album")[1]
        self.files_sent = []

        async def send_file(to, files, caption=None):  # файлы карточки проверки (см. _send_card)
            self.files_sent.append((to, list(files), caption))
        self.client.send_file = send_file
        self.start_d_builder, self.start_d = self.client.handler("_cb_replace_delivery")
        self.start_r_builder, self.start_r = self.client.handler("_cb_replace_reply")
        self.draft_builder, self.draft_cb = self.client.handler("_cb_replace_draft")

    # --- helpers -------------------------------------------------------------

    def existing_files(self, *names, sub=""):
        folder = control_bot.DELIVERABLES_DIR / "irina" / ORDER / sub
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for name in names:
            path = folder / name
            path.write_bytes(b"old")
            paths.append(str(path))
        return paths

    def seed_delivery(self, *names):
        paths = self.existing_files(*names)
        self.seed(delivered_at="2026-12-10 10:00:00", deliverable_paths=paths, deliverable_review_notified=True)
        return paths

    def seed_reply(self, *names):
        paths = self.existing_files(*names, sub="corrections")
        self.seed(status="revision_in_progress", worker_replied_at="2026-12-10 10:00:00",
                  worker_reply_paths=paths, worker_reply_text="старый текст", worker_reply_review_notified=True)
        return paths

    async def start(self, letter="d"):
        builder, handler = (self.start_d_builder, self.start_d) if letter == "d" else (self.start_r_builder, self.start_r)
        kind = "replace_delivery" if letter == "d" else "replace_reply"
        event = FakeCallbackEvent(builder, f"{kind}:{ORDER}", sender_id=ADMIN)
        await handler(event)
        return event

    async def send_album(self, names, caption=""):
        parts = [FakeMessage(n, grouped_id=7) for n in names]
        for part in parts:  # NewMessage на каждое сообщение альбома — перехватчик их пропускает
            event = FakeNewMessageEvent(part, sender_id=ADMIN)
            await self.catch(event)
            self.assertEqual(event.replies, [], "кусок альбома не должен получать свой ответ")
        album = FakeAlbumEvent(parts, raw_text=caption, sender_id=ADMIN)
        await self.album(album)
        return album

    async def choose(self, action, letter="d"):
        event = FakeCallbackEvent(self.draft_builder, f"rpl:{action}:{letter}:{ORDER}", sender_id=ADMIN)
        await self.draft_cb(event)
        return event

    def cards_sent(self):
        """Карточки проверки, ушедшие админу (у карточки есть кнопка «📝 Заменить файл»)."""
        marks = (f"replace_delivery:{ORDER}".encode(), f"replace_reply:{ORDER}".encode())
        return [m for m in self.client.sent if m[0] == ADMIN and any(d in marks for d in _button_data(m[2]))]

    def names(self, paths):
        return [Path(p).name for p in paths]

    # --- tests ---------------------------------------------------------------

    async def test_album_is_one_draft_step_and_does_not_touch_the_order(self):
        work, report = self.seed_delivery("work.docx", "report.pdf")
        start = await self.start()
        self.assertIn("Пришлите новый файл(ы)", start.responses[0][0])

        album = await self.send_album(["new1.docx", "new2.docx"])
        self.assertEqual(len(album.replies), 1, "один ответ на весь альбом")
        self.assertEqual(self.names(db.get_pending_admin_input(ADMIN)["payload"]["paths"]), ["new1.docx", "new2.docx"])
        self.assertEqual(self.order()["deliverable_paths"], [work, report], "до выбора действия заказ не меняется")
        self.assertEqual(self.cards_sent(), [], "карточку не рассылаем по каждому файлу")
        buttons = _button_data(album.replies[0][1])
        for action in ("all", "add", "0", "1", "no"):
            self.assertIn(f"rpl:{action}:d:{ORDER}".encode(), buttons)

    async def test_add_keeps_existing_files_and_sends_one_card(self):
        work, report = self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.send_album(["appendix.xlsx", "extra.pdf"])
        done = await self.choose("add")
        self.assertEqual(done.answers, [(None, False)])
        order = self.order()
        self.assertEqual(self.names(order["deliverable_paths"]), ["work.docx", "report.pdf", "appendix.xlsx", "extra.pdf"])
        self.assertFalse(order["deliverable_approved"])
        self.assertTrue(Path(work).exists() and Path(report).exists())
        self.assertEqual(len(self.cards_sent()), 1, "ровно одна новая карточка на админа")
        self.assertEqual([self.names(f) for _, f, _ in self.files_sent],
                         [["work.docx", "report.pdf", "appendix.xlsx", "extra.pdf"]], "все файлы — к одной карточке")
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        self.assertIsNone(done.edits[0][1], "кнопки с черновика сняты")

    async def test_replace_one_file_keeps_the_others_and_deletes_the_old_one(self):
        work, report = self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.catch(FakeNewMessageEvent(FakeMessage("report_v2.pdf"), sender_id=ADMIN))
        await self.choose("1")
        self.assertEqual(self.names(self.order()["deliverable_paths"]), ["work.docx", "report_v2.pdf"])
        self.assertTrue(Path(work).exists())
        self.assertFalse(Path(report).exists(), "заменённый файл удалён с диска (issues.md #28)")

    async def test_files_from_several_messages_are_collected(self):
        self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.catch(FakeNewMessageEvent(FakeMessage("a.docx"), sender_id=ADMIN))
        await self.catch(FakeNewMessageEvent(FakeMessage("b.pdf"), sender_id=ADMIN))
        await self.choose("all")
        self.assertEqual(self.names(self.order()["deliverable_paths"]), ["a.docx", "b.pdf"])

    async def test_replace_all_deletes_old_files(self):
        work, report = self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.send_album(["final.docx", "final_report.pdf"])
        await self.choose("all")
        self.assertEqual(self.names(self.order()["deliverable_paths"]), ["final.docx", "final_report.pdf"])
        self.assertFalse(Path(work).exists() or Path(report).exists())

    async def test_cancel_deletes_new_files_and_keeps_the_order(self):
        paths = self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.send_album(["x.docx", "y.docx"])
        new = [Path(p) for p in db.get_pending_admin_input(ADMIN)["payload"]["paths"]]
        done = await self.choose("no")
        self.assertIn("Замена отменена", done.edits[0][0])
        self.assertEqual(self.order()["deliverable_paths"], paths)
        self.assertFalse(any(p.exists() for p in new))
        self.assertEqual(self.cards_sent(), [])

    async def test_changed_file_list_is_shown_again_instead_of_replacing_the_wrong_file(self):
        work, report = self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.catch(FakeNewMessageEvent(FakeMessage("new.pdf"), sender_id=ADMIN))
        order = self.order()  # исполнитель досдал файл, пока админ выбирал
        order["deliverable_paths"] = self.existing_files("late.docx") + order["deliverable_paths"]
        control_bot._save(order)

        stale = await self.choose("1")
        self.assertTrue(stale.answers[0][1], "алерт вместо замены не того файла")
        self.assertIn("Сейчас в сдаче", stale.responses[0][0])
        self.assertEqual(self.names(self.order()["deliverable_paths"]), ["late.docx", "work.docx", "report.pdf"])

        await self.choose("2")  # по обновлённому списку
        self.assertEqual(self.names(self.order()["deliverable_paths"]), ["late.docx", "work.docx", "new.pdf"])

    async def test_single_file_has_no_per_file_buttons(self):
        self.seed_delivery("work.docx")
        await self.start()
        event = FakeNewMessageEvent(FakeMessage("new.docx"), sender_id=ADMIN)
        await self.catch(event)
        buttons = _button_data(event.replies[0][1])
        self.assertIn(f"rpl:all:d:{ORDER}".encode(), buttons)
        self.assertNotIn(f"rpl:0:d:{ORDER}".encode(), buttons)

    async def test_reply_caption_becomes_reply_text(self):
        old = self.seed_reply("fix.docx", "table.xlsx")
        await self.start("r")
        await self.send_album(["fix_v2.docx"], caption="Исправили таблицу")
        await self.choose("0", letter="r")
        order = self.order()
        self.assertEqual(self.names(order["worker_reply_paths"]), ["fix_v2.docx", "table.xlsx"])
        self.assertEqual(order["worker_reply_text"], "Исправили таблицу")
        self.assertFalse(order["worker_reply_approved"])
        self.assertFalse(Path(old[0]).exists())

    async def test_slash_command_cancels_the_draft(self):
        paths = self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.catch(FakeNewMessageEvent(FakeMessage("new.docx"), sender_id=ADMIN))
        new = Path(db.get_pending_admin_input(ADMIN)["payload"]["paths"][0])
        await self.catch(FakeNewMessageEvent(FakeMessage(None), raw_text="/orders", sender_id=ADMIN))
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        self.assertFalse(new.exists())
        self.assertEqual(self.order()["deliverable_paths"], paths)

    async def test_already_sent_to_client_is_refused(self):
        self.seed_delivery("work.docx", "report.pdf")
        await self.start()
        await self.catch(FakeNewMessageEvent(FakeMessage("new.docx"), sender_id=ADMIN))
        order = self.order()
        order["status"] = "completed"  # другой админ одобрил, работа ушла клиенту
        control_bot._save(order)
        done = await self.choose("all")
        self.assertTrue(done.answers[0][1])
        self.assertEqual(self.names(self.order()["deliverable_paths"]), ["work.docx", "report.pdf"])
        self.assertIsNone(db.get_pending_admin_input(ADMIN))

        refused = await self.start()
        self.assertTrue(refused.answers[0][1], "новую замену для уже отправленной работы не начать")

    async def test_writer_cannot_use_replace(self):
        self.seed_delivery("work.docx")
        event = FakeCallbackEvent(self.start_d_builder, f"replace_delivery:{ORDER}", sender_id=WRITER)
        await self.start_d(event)
        self.assertEqual(event.answers, [("Нет доступа.", True)])
        self.assertIsNone(db.get_pending_admin_input(WRITER))


if __name__ == "__main__":
    import unittest
    unittest.main()
