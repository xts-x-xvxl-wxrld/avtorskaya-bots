import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, events

from . import agent, scheduler

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

SESSIONS_DIR = Path(__file__).resolve().parent.parent / "data"

RECONNECT_BACKOFF_SECONDS = 5

# Код выхода "сессия не залогинена" (EX_CONFIG) — systemd-юнит в deploy/ указывает его
# в RestartPreventExitStatus, чтобы не перезапускать процесс в бесконечном цикле.
EXIT_NOT_LOGGED_IN = 78

# Служебный аккаунт Telegram: уведомления о входе, коды подтверждения (issues.md #31).
TELEGRAM_SERVICE_USER_ID = 777000


async def is_not_a_client(event) -> bool:
    """True для чатов, которые не являются клиентами: служебный аккаунт Telegram (777000)
    и боты. Такие сообщения не должны попадать в agent — иначе бот отвечает уведомлению,
    создаёт пустую сессию, тратит вызов модели и отправляет текст кода входа провайдеру LLM."""
    if event.chat_id == TELEGRAM_SERVICE_USER_ID or event.sender_id == TELEGRAM_SERVICE_USER_ID:
        return True
    try:
        chat = await event.get_chat()
    except Exception:
        return False
    return bool(getattr(chat, "bot", False))


def run_persona(persona_key: str, phone_env: str, name_env: str) -> None:
    """persona_key: short id used in DB / session file, e.g. 'irina' or 'albert'."""
    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
    phone = os.environ[phone_env]
    persona_name = os.environ.get(name_env, persona_key.capitalize())

    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    session_path = SESSIONS_DIR / f"session_{persona_key}"

    # connection_retries=None — Telethon пробует переподключиться бесконечно вместо
    # дефолтных 5 попыток, после исчерпания которых run_until_disconnected() падает
    # с ConnectionError и роняет весь процесс без внешнего супервизора (issues.md #17,
    # реальный крэш зафиксирован в control_bot.log от 2026-09-24).
    client = TelegramClient(str(session_path), api_id, api_hash, connection_retries=None)

    @client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private))
    async def _handler(event: events.NewMessage.Event) -> None:
        if await is_not_a_client(event):
            # Текст не логируем: в служебных сообщениях бывают коды входа.
            logging.getLogger(__name__).info(
                "Ignoring message from non-client chat=%s (persona=%s)", event.chat_id, persona_key
            )
            return
        try:
            await agent.handle_message(persona_key, persona_name, event)
        except Exception:
            logging.getLogger(__name__).exception(
                "Error handling message for persona=%s chat=%s", persona_key, event.chat_id
            )

    @client.on(events.NewMessage(outgoing=True, func=lambda e: e.is_private))
    async def _outgoing_handler(event: events.NewMessage.Event) -> None:
        # Наши же отправки (agent.py/scheduler.py) тоже приходят сюда как исходящие
        # события — consume_bot_send() отфильтровывает их по метке, оставленной
        # mark_bot_send() непосредственно перед отправкой. Всё, что осталось —
        # админ напечатал это вручную прямо в Telegram, зайдя в аккаунт персоны.
        if agent.consume_bot_send(persona_key, event.chat_id):
            return
        if await is_not_a_client(event):
            return
        try:
            await agent.handle_manual_admin_message(persona_key, persona_name, event)
        except Exception:
            logging.getLogger(__name__).exception(
                "Error handling manual admin message for persona=%s chat=%s", persona_key, event.chat_id
            )

    logger = logging.getLogger(__name__)
    scheduler_started = False
    login_checked = False
    while True:
        try:
            # Без терминала (systemd) client.start() на не залогиненной сессии просит
            # код через input(), получает EOFError, а наш цикл ниже повторяет попытку
            # каждые 5 с — и каждый круг заказывает у Telegram новый код входа, что
            # быстро кончается FloodWait на номере. Поэтому без tty сначала проверяем
            # сессию и выходим с понятной ошибкой, если её нужно логинить руками.
            if not login_checked and not sys.stdin.isatty():
                # connect() и is_user_authorized() — обычные корутины: sync-обёртка Telethon
                # есть только у start()/run_until_disconnected(), без явного прогона через
                # loop проверка молча не работает (корутина всегда «истинна»).
                client.loop.run_until_complete(client.connect())
                if not client.loop.run_until_complete(client.is_user_authorized()):
                    logger.error(
                        "%s: сессия data/session_%s.session не залогинена. Войдите один раз "
                        "вручную в терминале (python run_%s.py), затем запускайте как сервис.",
                        persona_name, persona_key, persona_key,
                    )
                    sys.exit(EXIT_NOT_LOGGED_IN)
                login_checked = True
            client.start(phone=phone)
            if not scheduler_started:
                client.loop.create_task(scheduler.run_loop(client, persona_key, persona_name))
                scheduler_started = True
            logger.info("%s userbot started, listening for messages...", persona_name)
            client.run_until_disconnected()
            # Штатное завершение — только внешний сигнал (Ctrl+C/SIGTERM), который
            # прерывает процесс на уровне ОС и сюда не возвращается. Если мы всё же
            # оказались здесь, связь оборвалась не так, как это обычно перехватывает
            # connection_retries — переподключаемся сами, а не даём процессу умереть.
            logger.warning("%s userbot run_until_disconnected() returned, reconnecting...", persona_name)
        except Exception:
            logger.exception("%s userbot crashed, reconnecting in %ss...", persona_name, RECONNECT_BACKOFF_SECONDS)
        time.sleep(RECONNECT_BACKOFF_SECONDS)
