"""Голосовые клиента (issues.md #132): запись сохраняется сразу, в текст переводится, когда до сообщения дошёл ход.

Расшифровка хранится в событии чата: после сбоя или перезапуска запись не пропадает и второй раз не оплачивается. Дальше это
обычные слова клиента с пометкой MARK: деньги по ним подтверждает только админ, цену считает код. Сама запись лежит в data/voice
и исполнителям не уходит: в ней клиент мог назвать имя или цену (issues.md #2).
"""
import asyncio
import logging
import re
import uuid
from pathlib import Path

from . import agent, ai_client, db

logger = logging.getLogger(__name__)

MARK = "[Голосовое сообщение]"
FORMATS = {".oga": "ogg", ".ogg": "ogg", ".opus": "ogg", ".mp3": "mp3", ".m4a": "m4a", ".wav": "wav", ".aac": "aac"}
MAX_SECONDS = 600
MAX_BYTES = 25 * 1024 * 1024        # больше не принимает сервис
TRIES = 2
UNCLEAR = "[Клиент прислал голосовое, но слов в нём не разобрать. Попроси записать ещё раз или написать текстом]"
FAILED = "[Клиент прислал голосовое, прослушать его сейчас не получилось. Попроси написать текстом]"
LONG = "[Клиент прислал голосовое длиннее 10 минут, такие не слушаем. Попроси коротко написать главное]"
VIDEO = "[Клиент прислал видео, посмотреть его не можешь. Попроси написать словами, что в нём]"
NOTES_RE = re.compile(r"\[Голосовое сообщение\]|\[Клиент прислал (?:голосовое|видео|стикер)[^\]]*\]")


def _is_voice(message) -> bool:
    return bool(getattr(message, "voice", None)) or (message.file.ext or "").lower() in FORMATS


def _too_long(message) -> bool:
    return (getattr(message.file, "duration", None) or 0) > MAX_SECONDS or (message.file.size or 0) > MAX_BYTES


def note(message) -> str:
    """Что сказать модели о стикере, видео и записи, которую не слушаем; "" — обычное вложение."""
    if not message.file:
        return ""
    if getattr(message, "sticker", None):
        return f"[Клиент прислал стикер {getattr(message.file, 'emoji', None) or ''}".rstrip() + "]"
    if _is_voice(message):
        return LONG if _too_long(message) else FAILED
    if getattr(message, "video", None) or getattr(message, "video_note", None) or getattr(message, "gif", None):
        return VIDEO
    return ""


async def save(persona_key: str, chat_id: int, message) -> str | None:
    """Скачать запись, которую будем слушать; None — это не она."""
    if not message.file or getattr(message, "sticker", None) or not _is_voice(message) or _too_long(message) or not ai_client.voice_model():
        return None
    folder = agent.UPLOADS_DIR.parent / "voice" / persona_key / str(chat_id)
    folder.mkdir(parents=True, exist_ok=True)
    suffix = (message.file.ext or "").lower()
    path = folder / f"{message.id}-{uuid.uuid4().hex[:6]}{suffix if suffix in FORMATS else '.ogg'}"
    return str(await message.download_media(file=str(path)) or path)


async def listen(persona_key: str, chat_id: int, events: list[dict]) -> list[int]:
    """Записи без расшифровки — в слова, до ответа. Не вышло — клиента попросят написать. Возвращает сообщения, которые
    прослушаны, в том числе раньше: до сбоя или пока чат вёл человек."""
    played = []
    for e in sorted(events, key=lambda e: e["id"]):
        path = e["payload"].get("voice")
        if not path:
            continue
        if e["payload"].get("heard"):
            played += [e["tg_id"]] if FAILED not in e["payload"]["text"] else []
            continue
        heard = await _transcribe(persona_key, chat_id, path)
        words = f"{MARK} {heard}" if heard else FAILED if heard is None else UNCLEAR
        e["payload"] = {**e["payload"], "heard": True, "text": "\n".join(t for t in (e["payload"].get("raw"), words) if t)}
        db.set_event_payload(e["id"], e["payload"])
        played += [e["tg_id"]] if heard is not None else []
    return played


async def _transcribe(persona_key: str, chat_id: int, path: str) -> str | None:
    """Слова клиента; "" — слов нет, None — сбой."""
    for _ in range(TRIES):
        try:
            text = await asyncio.to_thread(ai_client.transcribe, path, FORMATS[Path(path).suffix.lower()], {"persona": persona_key, "chat_id": chat_id})
        except Exception:   # noqa: BLE001
            logger.warning("voice persona=%s chat=%s file=%s failed", persona_key, chat_id, Path(path).name, exc_info=True)
            continue
        # «[шум]» — не слова; скобки в словах клиента не должны выглядеть пометкой кода
        text = " ".join(re.sub(r"\[[^\]]*\]", " ", text or "").replace("[", " ").replace("]", " ").split())
        return text if re.search(r"\w", text) else ""
    return None
