"""Подставной Telegram для ответов клиентам (issues.md #125): хранит чат и, как настоящий, не доставляет повтор с тем же номером отправки."""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from telethon import errors, functions, types


class Telegram:
    def __init__(self, sent=None):
        self.sent = [] if sent is None else sent        # тексты, которые увидел клиент
        self.history: list = []                         # сообщения аккаунта: новые в конце
        self.send_ids: dict[int, int] = {}              # номер отправки: номер сообщения
        self.refuses = True                             # False — повтор принят молча: возвращается номер прежнего сообщения (так было живьём 28.12.2026)
        self.fail_before = self.fail_after = None       # исключение до или после доставки
        self.fail_at_file = None                        # на каком по счёту файле оборвать отправку
        self.remembers = True                           # False — повтор пришёл так поздно, что номер забыт

    async def get_input_entity(self, chat_id):
        return types.InputPeerUser(chat_id, 0)

    async def __call__(self, request):
        if not isinstance(request, functions.messages.SendMessageRequest):
            raise ConnectionError("в этом тесте «печатает» не проверяется")
        if self.fail_before:
            raise self.fail_before
        if self.remembers and request.random_id in self.send_ids:
            if self.refuses:
                raise errors.RandomIdDuplicateError(request)
            return types.UpdateShortSentMessage(id=self.send_ids[request.random_id], pts=0, pts_count=0, date=None, out=True)
        number = self.send_ids[request.random_id] = self.deliver(request.peer.user_id, request.message)
        if self.fail_after:
            raise self.fail_after
        return types.UpdateShortSentMessage(id=number, pts=0, pts_count=0, date=None, out=True)

    def deliver(self, chat_id, text, name=None, photo=False):
        self.sent.append(text if not name else f"{name}: {text}" if text else name)
        number = 900 + len(self.sent)
        self.history.append(SimpleNamespace(chat_id=chat_id, id=number, raw_text=text, out=True, date=datetime.now(timezone.utc),
                                            photo=photo, file=SimpleNamespace(name=None if photo else name) if name else None))
        return number

    async def send_message(self, chat_id, text, **_):
        """Так пишет планировщик (bot/scheduler.py), мимо очереди ответов."""
        return SimpleNamespace(id=self.deliver(chat_id, text))

    async def send_file(self, chat_id, paths, caption=None, force_document=False):
        """Как Telethon: альбомами по десять, подпись у первого файла; у фотографии имени нет."""
        out = []
        for n, path in enumerate(paths):
            if self.fail_at_file == n:
                raise ConnectionError("связь оборвалась между альбомами")
            photo = not force_document and str(path).endswith((".png", ".jpg", ".jpeg"))
            out.append(SimpleNamespace(id=self.deliver(chat_id, (caption or "") if n == 0 else "", Path(path).name, photo)))
        return out

    async def iter_messages(self, chat_id, limit=None):
        for message in [m for m in reversed(self.history) if m.chat_id == chat_id][:limit]:
            yield message
