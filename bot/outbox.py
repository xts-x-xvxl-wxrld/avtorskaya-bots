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
        # Повтор Telegram может принять молча: вернёт номер прежнего сообщения, а нового события не будет. Метка осталась бы и
        # досталась админу, поэтому повтор узнаёт ours()
        marks = 0 if again else 1
        if marks:
            agent.mark_bot_send(persona_key, chat_id)
        try:
            tg_id = await _send(client, row)
        except errors.RandomIdDuplicateError:
            if marks:
                agent.consume_bot_send(persona_key, chat_id)       # нового сообщения не будет: метка досталась бы админу
            logger.info("outbox persona=%s chat=%s reply=%s was already sent", persona_key, chat_id, row["id"])
            tg_id = await _find(client, row)
        except BaseException:
            if marks:
                agent.consume_bot_send(persona_key, chat_id)       # всё-таки ушло — его узнает ours()
            raise
    db.outgoing_sent(row, tg_id)


def ours(persona_key: str, event) -> bool:
    """Исходящее сообщение — наш ответ, а не слова админа из этого же аккаунта."""
    text = (event.raw_text or "").strip()
    if any(_as_sent(row["text"]) == text for row in db.recent_outgoing(persona_key, event.chat_id)):
        return True
    name = getattr(getattr(event, "file", None), "name", None)
    return any(name in {Path(p).name for p in s["paths"]} if name else text and _as_sent(s["text"]) == text
               for o in db.list_chat_orders(persona_key, event.chat_id) if (s := o["client_sending"]))      # работа по заказу (issues.md #126)
