"""Исходящие ответы клиентам (issues.md #125): сначала в базу, потом в Telegram.

Ход записывает всё одной транзакцией: изменения заказа, «на эти сообщения ответили» и сам ответ (таблица outgoing). Процесс убит
раньше — ничего не записано, и ход повторится; позже — ответ уже в базе и уйдёт после запуска. Второго экземпляра клиент не увидит:
номер отправки (send_id) у ответа один, повтор с ним Telegram отклоняет, а перед повтором ещё и смотрим, нет ли ответа в чате.
"""
import logging
from pathlib import Path

from telethon import errors, functions, types
from telethon.extensions import markdown

from . import agent, db
from .tg_limits import goes_as_photo, split_text

logger = logging.getLogger(__name__)

LOOK_BACK = 30          # сообщений чата, среди которых ищем уже отправленный ответ
CLOCK_SLACK = 60        # секунд: часы сервера и Telegram расходятся


def _as_sent(text: str) -> str:
    """Каким текст становится в Telegram: без разметки и пробелов по краям."""
    return markdown.parse(text)[0].strip()


async def _find(client, row: dict) -> int | None:
    """Номер этого ответа в чате, если он уже там."""
    text = _as_sent(row["text"])
    async for message in client.iter_messages(row["chat_id"], limit=LOOK_BACK):
        if message.date.timestamp() < row["created_at"] - CLOCK_SLACK:
            return None
        if message.out and (message.raw_text or "").strip() == text:
            return message.id
    return None


async def _send(client, row: dict) -> int | None:
    """client.send_message не принимает номер отправки, поэтому запрос собираем сами; в остальном он тот же."""
    text, entities = markdown.parse(row["text"])
    result = await client(functions.messages.SendMessageRequest(
        peer=await client.get_input_entity(row["chat_id"]), message=text, entities=entities, random_id=row["send_id"]))
    if isinstance(result, types.UpdateShortSentMessage):
        return result.id
    return next((u.id for u in getattr(result, "updates", []) if isinstance(u, types.UpdateMessageID) and u.random_id == row["send_id"]), None)


async def send(client, row: dict, again: bool = False) -> None:
    """Отправить записанный ответ. again — прошлая попытка не закончилась, и он мог уже уйти. Сбой — исключение, ответ остаётся в базе."""
    persona_key, chat_id = row["persona"], row["chat_id"]
    tg_id = await _find(client, row) if again else None
    if tg_id is None:
        try:
            tg_id = await _send(client, row)
        except errors.RandomIdDuplicateError:
            logger.info("outbox persona=%s chat=%s reply=%s was already sent", persona_key, chat_id, row["id"])
            tg_id = await _find(client, row)
    db.outgoing_sent(row, tg_id)


def ours(persona_key: str, event) -> bool:
    """Исходящее сообщение — наше, а не слова человека из этого же аккаунта. Обычно свои отправки событием не приходят, только если
    связь оборвалась посреди отправки (issues.md #56). Ушедший ответ узнаём ещё и по номеру: те же слова может написать человек."""
    chat_id, text = event.chat_id, (event.raw_text or "").strip()
    texts = [row["text"] for row in db.recent_outgoing(persona_key, chat_id) if row["tg_id"] in (None, event.id)] + agent.own_sends(persona_key, chat_id)
    name = event.file.name if event.file else None
    for sending in (o["client_sending"] for o in db.list_chat_orders(persona_key, chat_id) if o["client_sending"]):      # работа по заказу (issues.md #126)
        texts += split_text(sending["text"])
        if name in {Path(p).name for p in sending["paths"]} or event.photo and any(goes_as_photo(p, sending["paths"]) for p in sending["paths"]):
            return True
    return bool(text) and any(_as_sent(t) == text for t in texts)
