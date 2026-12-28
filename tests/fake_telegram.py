"""Подставной Telegram для ответов клиентам (issues.md #125): хранит чат и, как настоящий, отклоняет повтор с тем же номером отправки."""
from datetime import datetime, timezone
from types import SimpleNamespace

from telethon import errors, functions, types


class Telegram:
    def __init__(self, sent=None):
        self.sent = [] if sent is None else sent        # тексты, которые увидел клиент
        self.history: list = []                         # сообщения аккаунта: новые в конце
        self.send_ids: set[int] = set()
        self.fail_before = self.fail_after = None       # исключение до или после доставки
        self.remembers = True                           # False — повтор пришёл так поздно, что номер забыт

    async def get_input_entity(self, chat_id):
        return types.InputPeerUser(chat_id, 0)

    async def __call__(self, request):
        if not isinstance(request, functions.messages.SendMessageRequest):
            raise ConnectionError("в этом тесте «печатает» не проверяется")
        if self.fail_before:
            raise self.fail_before
        if self.remembers and request.random_id in self.send_ids:
            raise errors.RandomIdDuplicateError(request)
        self.send_ids.add(request.random_id)
        number = self.deliver(request.peer.user_id, request.message)
        if self.fail_after:
            raise self.fail_after
        return types.UpdateShortSentMessage(id=number, pts=0, pts_count=0, date=None, out=True)

    def deliver(self, chat_id, text):
        self.sent.append(text)
        number = 900 + len(self.sent)
        self.history.append(SimpleNamespace(chat_id=chat_id, id=number, raw_text=text, out=True, date=datetime.now(timezone.utc)))
        return number

    async def send_message(self, chat_id, text, **_):
        """Так пишет планировщик (bot/scheduler.py), мимо очереди ответов."""
        return SimpleNamespace(id=self.deliver(chat_id, text))

    async def iter_messages(self, chat_id, limit=None):
        for message in [m for m in reversed(self.history) if m.chat_id == chat_id][:limit]:
            yield message
