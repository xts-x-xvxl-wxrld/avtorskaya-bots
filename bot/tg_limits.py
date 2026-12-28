"""Лимиты длины текста Telegram и как в них укладываться (issues.md #26).

Telethon ничего не обрезает и не делит: подпись к файлу длиннее 1024 символов или
сообщение длиннее 4096 просто не уходит (MediaCaptionTooLongError /
MessageTooLongError). Telegram считает длину в UTF-16 code units — эмодзи вне BMP
занимают 2. Считаем по сырому тексту до разбора markdown: после разбора текст
только короче, так что оценка с запасом.
"""
import logging
import mimetypes

from telethon import TelegramClient

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 1024   # подпись к медиа (бот и обычный аккаунт без Premium)
MESSAGE_LIMIT = 4096   # обычное текстовое сообщение


def tg_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_text(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Режет текст на куски не длиннее limit (в UTF-16), по возможности по
    переводу строки, потом по пробелу, иначе посреди слова. Пустой текст — []."""
    chunks: list[str] = []
    rest = text
    while rest:
        if tg_len(rest) <= limit:
            chunks.append(rest)
            break
        # Самый длинный префикс, который влезает в limit.
        cut = 0
        units = 0
        for i, ch in enumerate(rest):
            units += 2 if ord(ch) > 0xFFFF else 1
            if units > limit:
                break
            cut = i + 1
        head = rest[:cut]
        for sep in ("\n", " "):
            pos = head.rfind(sep)
            if pos > cut // 2:  # не режем на совсем короткие куски
                head = rest[:pos + 1]
                break
        chunks.append(head.rstrip() or head)
        rest = rest[len(head):].lstrip("\n")
    return chunks


async def send_long_message(client: TelegramClient, to, text: str, buttons=None):
    """send_message, который не падает на длинном тексте: лишнее уходит
    предыдущими сообщениями, кнопки — на последнем куске (внизу). Возвращает последнее
    отправленное сообщение (его id нужен для привязки ответа клиента к заказу, issues.md #36)."""
    chunks = split_text(text) or [text]
    for chunk in chunks[:-1]:
        await client.send_message(to, chunk)
    return await client.send_message(to, chunks[-1], buttons=buttons)


def _album_kind(path) -> str:
    """Кого Telegram принимает в один альбом: фото и видео вместе, документы и аудио — только с такими же."""
    main = (mimetypes.guess_type(str(path))[0] or "").split("/")[0]
    if str(path).lower().endswith((".png", ".jpg", ".jpeg")) or main == "video":
        return "media"
    return "audio" if main == "audio" else "document"


async def send_files(client: TelegramClient, to, paths, caption: str | None = None, fatal: tuple = ()) -> list:
    """Файлы команде: фото и документы разными альбомами, а не ушёл альбом — по одному (issues.md #122: фото среди документов, и
    исполнитель не получил ничего). Возвращает то, что не ушло. fatal — ошибки, после которых пробовать дальше незачем."""
    groups: dict[str, list] = {}
    for path in paths:
        groups.setdefault(_album_kind(path), []).append(path)
    failed = []
    for group in groups.values():
        for start in range(0, len(group), 10):      # больше в альбом не входит; часть ушла бы дважды
            album = group[start:start + 10]
            try:
                await client.send_file(to, album, caption=caption)
                caption = None
                continue
            except fatal:
                raise
            except Exception:
                logger.exception("album of %s files was not sent to=%s", len(album), to)
            for path in album:
                try:
                    await client.send_file(to, path, caption=caption)
                    caption = None
                except fatal:
                    raise
                except Exception:
                    logger.exception("file was not sent to=%s path=%s", to, path)
                    failed.append(path)
    return failed


def as_one_kind(paths) -> dict:
    """Фото вместе с документом альбом не принимает (issues.md #122): тогда всё уходит документами, по-прежнему целиком или никак,
    чтобы повтор после сбоя не прислал клиенту часть работы второй раз."""
    return {"force_document": True} if len({_album_kind(p) for p in paths}) > 1 else {}


def goes_as_photo(path, paths) -> bool:
    """Уйдёт фотографией: у неё в Telegram нет имени файла."""
    return not as_one_kind(paths) and str(path).lower().endswith((".png", ".jpg", ".jpeg"))


async def send_files_with_text(client: TelegramClient, to, paths, text: str):
    """Файлы клиенту и текст к ним. Влезает в подпись — одним запросом, как
    раньше; не влезает — файлы без подписи, потом текст отдельным сообщением
    (иначе Telegram отклоняет отправку целиком). Без файлов — просто текст. Возвращает
    последнее отправленное сообщение (или то, что вернул Telethon)."""
    if not paths:
        return await send_long_message(client, to, text)
    as_documents = as_one_kind(paths)
    if tg_len(text) <= CAPTION_LIMIT:
        return await client.send_file(to, list(paths), caption=text, **as_documents)
    await client.send_file(to, list(paths), **as_documents)
    return await send_long_message(client, to, text)
