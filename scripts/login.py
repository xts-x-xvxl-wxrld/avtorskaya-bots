"""
Первичный логин рабочего аккаунта в Telegram без интерактивного консольного
ввода (чтобы можно было запускать из автоматизированной среды).

Использование:
    python scripts/login.py irina IRINA_PHONE

Скрипт отправляет код на телефон, затем ждёт появления файла
data/login_<persona>_code.txt с кодом (и, если нужно, data/login_<persona>_password.txt
с паролем 2FA). Статус пишется в data/login_<persona>.log.
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from telethon import TelegramClient  # noqa: E402
from telethon.errors import SessionPasswordNeededError  # noqa: E402

POLL_INTERVAL = 2
MAX_WAIT_SECONDS = 600


async def wait_for_file(path: Path, log) -> str | None:
    waited = 0
    while waited < MAX_WAIT_SECONDS:
        if path.exists():
            value = path.read_text(encoding="utf-8").strip()
            path.unlink()
            return value
        await asyncio.sleep(POLL_INTERVAL)
        waited += POLL_INTERVAL
    return None


async def main(persona_key: str, phone_env: str) -> None:
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    log_path = data_dir / f"login_{persona_key}.log"
    code_path = data_dir / f"login_{persona_key}_code.txt"
    password_path = data_dir / f"login_{persona_key}_password.txt"
    log_path.write_text("", encoding="utf-8")

    def log(msg: str) -> None:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
        print(msg, flush=True)

    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
    phone = os.environ[phone_env]
    session_path = data_dir / f"session_{persona_key}"

    client = TelegramClient(str(session_path), api_id, api_hash)
    await client.connect()

    if await client.is_user_authorized():
        me = await client.get_me()
        log(f"ALREADY_AUTHORIZED user_id={me.id} username={me.username}")
        await client.disconnect()
        return

    sent = await client.send_code_request(phone)
    log("CODE_SENT")
    log("WAITING_FOR_CODE")

    code = await wait_for_file(code_path, log)
    if code is None:
        log("TIMEOUT_WAITING_CODE")
        await client.disconnect()
        return

    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
    except SessionPasswordNeededError:
        log("WAITING_FOR_PASSWORD")
        password = await wait_for_file(password_path, log)
        if password is None:
            log("TIMEOUT_WAITING_PASSWORD")
            await client.disconnect()
            return
        await client.sign_in(password=password)
    except Exception as e:
        log(f"SIGN_IN_ERROR {type(e).__name__}: {e}")
        await client.disconnect()
        return

    me = await client.get_me()
    log(f"LOGIN_SUCCESS user_id={me.id} username={me.username}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
