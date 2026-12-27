"""Файлы команде и клиенту: фото и документы Telegram в один альбом не принимает (issues.md #122).

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, tg_limits  # noqa: E402


class Telegram:
    """Как настоящий: смешанный альбом и испорченный файл — ошибка, альбом уходит целиком или никак."""
    def __init__(self, broken=()):
        self.broken, self.files, self.texts, self.captions = broken, [], [], []

    async def send_file(self, to, file, caption=None, force_document=False):
        names = [Path(p).name for p in file] if isinstance(file, list) else [Path(file).name]
        if not force_document and len({n.endswith((".jpg", ".png")) for n in names}) > 1 or set(names) & set(self.broken):
            raise ValueError("MediaInvalidError")
        self.files.append(names)
        self.captions.append(caption)

    async def send_message(self, to, text, buttons=None):
        self.texts.append(text)
        return SimpleNamespace(id=1)


class Files(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = mock.patch.object(tg_limits.logger, "exception")
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_photo_among_documents(self):
        client = Telegram()
        await control_bot._send_card(client, 1, "Правки", None, ["a.docx", "photo.jpg", "b.pdf"], "Файлы")
        self.assertEqual((client.files, client.captions, client.texts), ([["a.docx", "b.pdf"], ["photo.jpg"]], ["Файлы", None], ["Правки"]))

    async def test_one_broken_file_does_not_take_the_rest_with_it(self):
        client = Telegram(broken=["b.pdf"])
        await control_bot._send_card(client, 1, "Правки", None, ["a.docx", "b.pdf", "c.docx"])
        self.assertEqual(client.files, [["a.docx"], ["c.docx"]])
        self.assertIn("Не отправились файлы: b.pdf", client.texts[0])

    async def test_nothing_was_sent(self):
        client = Telegram(broken=["b.pdf"])
        await control_bot._send_card(client, 1, "Правки", None, ["b.pdf"])
        self.assertIn("Файлы к этой карточке отправить не удалось", client.texts[0])

    async def test_more_than_an_album(self):
        client = Telegram(broken=["11.pdf"])
        self.assertEqual(await tg_limits.send_files(client, 1, [f"{n}.pdf" for n in range(12)]), ["11.pdf"])
        self.assertEqual(sorted(n for sent in client.files for n in sent), sorted(f"{n}.pdf" for n in range(11)), "дважды ничего не ушло")

    async def test_client_gets_a_mixed_work_in_one_piece(self):
        client = Telegram()
        await tg_limits.send_files_with_text(client, 1, ["work.docx", "scheme.png"], "Готово")
        self.assertEqual(client.files, [["work.docx", "scheme.png"]])

    def test_nothing_said_is_nothing_to_check(self):
        for value in ("не сообщила", "Не сообщил", "клиент не сообщил", "не указаны", "неизвестно", "нет"):
            self.assertEqual(control_bot._price_check_lines({"methodics": value, "wishes": value}), [], value)
        for value in ("не указывать источники старше 2020", "есть, в файле"):
            self.assertEqual(len(control_bot._price_check_lines({"methodics": value})), 1, value)


if __name__ == "__main__":
    unittest.main()
