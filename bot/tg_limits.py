"""Лимиты длины текста Telegram и как в них укладываться (issues.md #26).

Telethon ничего не обрезает и не делит: подпись к файлу длиннее 1024 символов или
сообщение длиннее 4096 просто не уходит (MediaCaptionTooLongError /
MessageTooLongError). Telegram считает длину в UTF-16 code units — эмодзи вне BMP
занимают 2. Считаем по сырому тексту до разбора markdown: после разбора текст
только короче, так что оценка с запасом.
"""
from telethon import TelegramClient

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


async def send_files_with_text(client: TelegramClient, to, paths, text: str):
    """Файлы клиенту и текст к ним. Влезает в подпись — одним запросом, как
    раньше; не влезает — файлы без подписи, потом текст отдельным сообщением
    (иначе Telegram отклоняет отправку целиком). Без файлов — просто текст. Возвращает
    последнее отправленное сообщение (или то, что вернул Telethon)."""
    if not paths:
        return await send_long_message(client, to, text)
    if tg_len(text) <= CAPTION_LIMIT:
        return await client.send_file(to, list(paths), caption=text)
    await client.send_file(to, list(paths))
    return await send_long_message(client, to, text)
