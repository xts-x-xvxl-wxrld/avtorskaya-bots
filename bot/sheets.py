import os
from datetime import datetime
from typing import Optional

import gspread
from google.oauth2.service_account import Credentials

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

HEADERS = [
    "Дата/время", "ID заказа", "Аккаунт", "Клиент (username)", "Клиент (chat_id)",
    "Тип работы", "Тема", "Срок", "Оригинальность",
    "Метод. указания", "Пожелания", "Цена", "Скидка", "Статус цены",
    "Статус заказа", "Обновлено",
]

# Клиентский свободный текст (тема, пожелания и т.п.) уходит в таблицу как есть;
# USER_ENTERED заставляет Sheets интерпретировать ячейки, начинающиеся с =+-@, как
# формулы — ведущий апостроф отключает это, не меняя то, что видит человек в ячейке.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_cell(value: str) -> str:
    if value and value[0] in _FORMULA_PREFIXES:
        return "'" + value
    return value


_client_cache: Optional[gspread.Client] = None


def _get_client() -> gspread.Client:
    global _client_cache
    if _client_cache is not None:
        return _client_cache
    creds_file = os.environ["GOOGLE_SERVICE_ACCOUNT_FILE"]
    creds = Credentials.from_service_account_file(creds_file, scopes=_SCOPES)
    _client_cache = gspread.authorize(creds)
    return _client_cache


def _get_or_create_worksheet(tab_name: str, headers: list[str]):
    client = _get_client()
    spreadsheet_id = os.environ["GOOGLE_SPREADSHEET_ID"]
    sh = client.open_by_key(spreadsheet_id)
    try:
        ws = sh.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab_name, rows=1000, cols=len(headers))
        ws.append_row(headers)
    if ws.row_values(1) != headers:
        ws.update(values=[headers], range_name="A1", value_input_option="USER_ENTERED")
    return ws


def _get_worksheet():
    tab_name = os.environ.get("GOOGLE_SHEET_TAB", "Заказы")
    return _get_or_create_worksheet(tab_name, HEADERS)


def upsert_order(persona_name: str, order: dict, order_id: str) -> None:
    """Пишет заказ в Таблицу. Если строка с этим ID заказа уже есть — обновляет
    её на месте (следующая стадия того же заказа), иначе добавляет новую
    строку. Так один заказ, проходящий несколько стадий (котировка →
    предоплата → в работе → доплата → готово), остаётся одной строкой."""
    ws = _get_worksheet()
    price = order.get("price")
    price_str = str(price) if price is not None else ""
    price_status = "рассчитано автоматически" if price is not None else f"уточняется вручную ({order.get('manual_reason', '')})"
    discount_amount = order.get("discount_amount") or 0
    discount_str = f"{order.get('discount_type')}: -{discount_amount}" if discount_amount else ""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    row = [
        now_str,
        order_id,
        persona_name,
        _sanitize_cell(order.get("username") or ""),
        str(order.get("chat_id", "")),
        _sanitize_cell(order.get("work_type", "")),
        _sanitize_cell(order.get("topic", "")),
        _sanitize_cell(order.get("deadline", "")),
        _sanitize_cell(order.get("originality", "")),
        _sanitize_cell(order.get("methodics", "")),
        _sanitize_cell(order.get("wishes", "")),
        price_str,
        discount_str,
        price_status,
        order.get("order_status", ""),
        now_str,
    ]

    cell = ws.find(order_id)

    if cell is None:
        ws.append_row(row, value_input_option="USER_ENTERED")
    else:
        range_name = f"A{cell.row}:{chr(ord('A') + len(HEADERS) - 1)}{cell.row}"
        ws.update(values=[row], range_name=range_name, value_input_option="USER_ENTERED")


CASH_REGISTER_HEADERS = [
    "ID заказа", "Аккаунт", "Клиент", "Статус заказа", "Цена",
    "К доплате (клиент)", "Исполнитель", "К выплате (исполнителю)", "Обновлено",
]


def _get_cash_register_worksheet():
    tab_name = os.environ.get("GOOGLE_CASH_REGISTER_TAB", "Касса")
    return _get_or_create_worksheet(tab_name, CASH_REGISTER_HEADERS)


def sync_cash_register(rows: list[dict]) -> None:
    """Перезаписывает вкладку «Касса» целиком текущим снимком того, что сейчас
    не закрыто (см. control_bot._sync_cash_register) — не журнал, как «Заказы»
    (там каждый заказ — своя строка на все стадии), а живой список «что должны
    прямо сейчас»: погашенные строки просто не попадают в следующий снимок,
    отдельно ничего удалять не нужно. rows — уже посчитанные control_bot'ом
    словари (order_id, persona, client, status, price, client_due, writer,
    writer_due), здесь только форматирование и запись."""
    ws = _get_cash_register_worksheet()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    values = [CASH_REGISTER_HEADERS]
    for r in rows:
        values.append([
            r["order_id"],
            r["persona"],
            _sanitize_cell(r.get("client") or ""),
            r.get("status", ""),
            str(r.get("price") or ""),
            str(r["client_due"]) if r.get("client_due") else "",
            _sanitize_cell(r.get("writer") or ""),
            str(r["writer_due"]) if r.get("writer_due") else "",
            now_str,
        ])

    ws.clear()
    ws.update(values=values, range_name="A1", value_input_option="USER_ENTERED")


REFERRALS_HEADERS = [
    "Дата", "Новый клиент", "Новый клиент (chat_id)", "Заказ нового клиента", "Кто порекомендовал (со слов)",
    "Рекомендатель", "Рекомендатель (chat_id)", "Как найден", "Кредит", "Сумма", "Списан на заказ",
    "Примечание", "Обновлено",
]
_MATCHED_BY = {"username": "по нику", "contact": "по контакту"}


def _get_referrals_worksheet():
    tab_name = os.environ.get("GOOGLE_REFERRALS_TAB", "Рефералы")
    return _get_or_create_worksheet(tab_name, REFERRALS_HEADERS)


def sync_referrals(rows: list[dict]) -> None:
    """Перезаписывает вкладку «Рефералы» целиком журналом рекомендаций (db.list_referrals,
    issues.md #63): кто кого привёл, найден ли рекомендатель и что с его кредитом 1000 ₽ —
    для учёта. Текст клиента («кто порекомендовал») и ники — через _sanitize_cell."""
    ws = _get_referrals_worksheet()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    values = [REFERRALS_HEADERS]
    for r in rows:
        values.append([
            r.get("created_at") or "",
            _sanitize_cell(r.get("referred_name") or ""),
            str(r["referred_chat_id"]),
            r.get("referred_order_id") or "",
            _sanitize_cell(r.get("referral_text") or ""),
            _sanitize_cell(r.get("referrer_name") or ""),
            str(r["referrer_chat_id"]) if r.get("referrer_chat_id") else "",
            _MATCHED_BY.get(r.get("matched_by") or "", "не найден"),
            r.get("credit", ""),
            str(r.get("amount") or "") if r.get("credit") != "нет" else "",
            r.get("used_on_order_id") or "",
            _sanitize_cell(r.get("note") or ""),
            now_str,
        ])
    ws.clear()
    ws.update(values=values, range_name="A1", value_input_option="USER_ENTERED")


def ensure_headers() -> None:
    """Call once manually (see scripts/setup_sheet.py) to create the tab & headers."""
    _get_worksheet()
    _get_cash_register_worksheet()
    _get_referrals_worksheet()
