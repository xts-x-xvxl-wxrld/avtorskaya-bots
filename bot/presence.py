"""Как аккаунт выглядит для клиента, пока готовится ответ (issues.md #117): зашла в сеть, прочитала, печатает, вышла.

Только вид: ничего не решает и ответ не задерживает дольше MAX_TYPING. Telegram отказал — отвечаем без этого.
Чат, который ведёт человек, сюда не попадает: сообщения в нём остаются непрочитанными, и человек их видит.
"""
import asyncio
import logging
import random
import time
from collections import Counter

from telethon import functions, types

logger = logging.getLogger(__name__)

OPEN_SECONDS = (1, 2.5)         # зашла в сеть — открыла чат
READ_SECONDS = (1, 2)           # прочитала — начала печатать
TYPING_EVERY = 4                # Telegram показывает «печатает» около пяти секунд
CHARS_PER_SECOND = 8
MAX_TYPING = 10
ONLINE_AFTER = (25, 70)         # ещё в сети после ответа
LIMIT = 5                       # дольше запрос к Telegram ответ не держит

_active: Counter = Counter()                    # сколько чатов аккаунт ведёт прямо сейчас
_leaving: dict[str, asyncio.Task] = {}


class Presence:
    """Один ход в одном чате. again — повтор после сбоя: «печатает» только когда ответ уже есть."""
    def __init__(self, client, persona_key: str, chat_id: int, read_to: int | None = None, again: bool = False,
                 voice: bool = False):
        self.client, self.key, self.chat_id = client, persona_key, chat_id
        self.read_to, self.read = read_to or 0, 0
        self.played: list[int] = []         # голосовые, которые прослушала, а Telegram ещё не знает
        self.typing_since: float | None = None
        self.broken = False
        self._may_type, self._typing, self._listened = asyncio.Event(), asyncio.Event(), asyncio.Event()
        if not voice:
            self._listened.set()
        if not again:
            self._may_type.set()

    def start(self) -> "Presence":
        _active[self.key] += 1
        if task := _leaving.pop(self.key, None):
            task.cancel()
        self._task = asyncio.create_task(self._run())
        return self

    def see(self, message_id: int | None) -> None:
        """Клиент дописал: прочитаем и это."""
        self.read_to = max(self.read_to, message_id or 0)

    def listened(self, message_ids: list[int]) -> None:
        """Голосовые прослушаны: точка «не прослушано» у клиента погаснет (issues.md #136). Пусто — слушать было нечего."""
        self.played += message_ids
        self._listened.set()

    async def _run(self) -> None:
        try:
            await self.client(functions.account.UpdateStatusRequest(offline=False))
            await asyncio.sleep(random.uniform(*OPEN_SECONDS))
            await self._read()
            await self._listened.wait()     # сначала дослушает, потом печатает
            await self._read()
            await asyncio.sleep(random.uniform(*READ_SECONDS))
            await self._may_type.wait()
            while True:
                await self._action(types.SendMessageTypingAction())
                if self.typing_since is None:
                    self.typing_since = time.monotonic()
                    self._typing.set()
                await asyncio.sleep(TYPING_EVERY)
                await self._read()
        except Exception as exc:   # noqa: BLE001 — вид не важнее ответа
            self.broken = True
            logger.warning("presence failed persona=%s chat=%s: %s: %s", self.key, self.chat_id, type(exc).__name__, exc)
        finally:
            self._typing.set()

    async def _action(self, action) -> None:
        await self.client(functions.messages.SetTypingRequest(await self.client.get_input_entity(self.chat_id), action))

    async def _read(self) -> None:
        if (upto := self.read_to) > self.read:
            await self.client.send_read_acknowledge(self.chat_id, max_id=upto)
            self.read = upto
        if played := list(self.played):
            await self.client(functions.messages.ReadMessageContentsRequest(id=played))
            self.played = self.played[len(played):]

    async def typed(self, text: str) -> None:
        """Дождаться, пока такой ответ можно было бы набрать. Время, пока думала модель, уже засчитано."""
        self._may_type.set()
        try:
            await asyncio.wait_for(self._typing.wait(), LIMIT)
        except asyncio.TimeoutError:
            return
        if self.broken or self.typing_since is None:
            return
        need = min(len(text) / CHARS_PER_SECOND * random.uniform(0.8, 1.2), MAX_TYPING)
        await asyncio.sleep(max(self.typing_since + need - time.monotonic(), 0))

    async def stop(self, answered: bool) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        _active[self.key] -= 1
        if self.broken:
            return
        try:
            await asyncio.wait_for(self._finish(answered), LIMIT)
        except Exception as exc:   # noqa: BLE001
            logger.warning("presence was not finished persona=%s chat=%s: %s", self.key, self.chat_id, type(exc).__name__)
        if _active[self.key] <= 0 and self.key not in _leaving:
            _leaving[self.key] = asyncio.create_task(_leave(self.client, self.key))

    async def _finish(self, answered: bool) -> None:
        await self._read()
        if not answered and self.typing_since is not None:      # ответ сам убирает «печатает»
            await self._action(types.SendMessageCancelAction())


async def _leave(client, persona_key: str) -> None:
    await asyncio.sleep(random.uniform(*ONLINE_AFTER))
    _leaving.pop(persona_key, None)
    try:
        await client(functions.account.UpdateStatusRequest(offline=True))
    except Exception as exc:   # noqa: BLE001 — Telegram и сам погасит статус через несколько минут
        logger.warning("presence: offline failed persona=%s: %s", persona_key, type(exc).__name__)
