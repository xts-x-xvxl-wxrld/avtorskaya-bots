"""
Одноразовый скрипт: проверяет доступ к Google Таблице и создаёт вкладки
«Заказы» и «Касса» с заголовками, если их ещё нет. Запустить после того как
заполнен .env (GOOGLE_SERVICE_ACCOUNT_FILE, GOOGLE_SPREADSHEET_ID) и таблица
расшарена на email сервисного аккаунта.
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(PROJECT_ROOT / ".env")

from bot import sheets  # noqa: E402

if __name__ == "__main__":
    sheets.ensure_headers()
    print("Готово: таблица доступна, вкладки «Заказы» и «Касса» с заголовками на месте.")
