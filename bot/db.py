import json
import logging
import os
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "bot.db"
# Куда пишутся подозрения на lost update (см. save_session) — рядом с самой БД, чтобы
# тесты с подменой DB_PATH не трогали живой файл и чтобы он попадал в deploy/backup.sh.
LOST_UPDATE_LOG_NAME = "lost_updates.jsonl"
_lost_update_log_lock = threading.Lock()

# Модель данных (issues.md #36): у одного клиента в чате может быть несколько открытых
# заказов сразу. Строка sessions (persona, chat_id) — это разговор: переписка, приветствие,
# пауза/эскалация (они глушат весь чат) и какой заказ сейчас «в фокусе». Всё, что относится
# к конкретной работе, — в active_orders, по строке на заказ (order_id — ключ, присваивается
# при создании заказа, а не в save_order; «заказ уже оформлен» теперь — флаг saved).
#
# Наружу, как и раньше, отдаётся ОДИН dict: поля чата + поля одного заказа (get_session —
# заказа в фокусе, get_order — названного), и save_session раскладывает его обратно по двум
# строкам. Поэтому control_bot.py и scheduler.py почти не меняются.
#
# name -> (ddl, kind, default). kind in {"text", "int", "bool", "json"} controls
# how the value round-trips between sqlite and the session dict.
_CHAT_COLUMNS = {
    "last_activity_at": ("TEXT", "text", None),
    "client_username": ("TEXT", "text", None),
    # Настоящий @username клиента в Telegram — строчными, без «@», только из поля username
    # (client_username выше при отсутствии ника хранит имя, по нему сопоставлять нельзя).
    # По нему новый клиент называет того, кто его порекомендовал (issues.md #63).
    "tg_username": ("TEXT", "text", None),
    # эскалация на админа — на весь чат, а не на заказ (решение по #36)
    "paused": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "escalation_reason": ("TEXT", "text", None),
    "escalated_at": ("TEXT", "text", None),
    "escalation_notified": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # "manual", когда пауза вызвана тем, что админ написал клиенту напрямую из
    # аккаунта персоны (см. agent.handle_manual_admin_message) — отличает карточку
    # в control_bot._escalation_card от обычной эскалации ИИ/ручного /pause, чтобы
    # показать кнопку «оставить выключенным» рядом с «включить обратно»
    "escalation_source": ("TEXT", "text", None),
    # повторные напоминания об открытой эскалации (см. control_bot._notify_escalations):
    # сколько раз уже пушили и когда был последний раз — вместе с escalation_notified
    # (используется как флаг "самоинициированная пауза, не напоминать вообще") двигают
    # расписание 5 мин × 5 → 15 мин × 5 → 30 мин пока админ не нажмёт resume
    "escalation_notify_count": ("INTEGER NOT NULL DEFAULT 0", "int", 0),
    "escalation_last_notified_at": ("TEXT", "text", None),
    # Админы, нажавшие «🔕 Не напоминать мне» на карточке эскалации: им повторные
    # напоминания больше не идут, остальным — идут (control_bot._notify_escalations).
    # Список действует только для эскалации с escalated_at == escalation_muted_for —
    # новая эскалация того же чата снова будит всех без явного сброса.
    "escalation_muted_by": ("TEXT NOT NULL DEFAULT '[]'", "json", []),
    "escalation_muted_for": ("TEXT", "text", None),
    # О каком заказе сейчас идёт разговор (issues.md #36, «Which order a message is about»):
    # к нему относится сообщение клиента без явной подсказки. Двигается явной подсказкой
    # клиента, switch_order/start_new_order и исходящими сообщениями по заказу.
    "focus_order_id": ("TEXT", "text", None),
    "focus_set_at": ("TEXT", "text", None),
    # Версия строки чата — тот же учёт lost update, что и у строки заказа (см. ниже). В
    # таблице это колонки row_version/row_written_by/row_written_at, в dict — с префиксом
    # chat_, чтобы не путать с версией строки заказа.
    "chat_row_version": ("INTEGER NOT NULL DEFAULT 0", "int", 0),
    "chat_row_written_by": ("TEXT", "text", None),
    "chat_row_written_at": ("TEXT", "text", None),
}
_CHAT_DICT_TO_COLUMN = {
    "chat_row_version": "row_version",
    "chat_row_written_by": "row_written_by",
    "chat_row_written_at": "row_written_at",
}

_ORDER_COLUMNS = {
    "status": ("TEXT NOT NULL DEFAULT 'collecting'", "text", "collecting"),
    # Заказ оформлен через save_order (раньше признаком был непустой order_id, но теперь
    # id есть у каждого заказа с момента создания). Только оформленные уходят в Google
    # Таблицу и в кассу.
    "saved": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "created_at": ("TEXT", "text", None),
    "nudged_at": ("TEXT", "text", None),
    "delivered_at": ("TEXT", "text", None),
    "claimed_by": ("INTEGER", "int", None),
    "claimed_at": ("TEXT", "text", None),
    "broadcast_sent": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "deliverable_paths": ("TEXT NOT NULL DEFAULT '[]'", "json", []),
    "deliverable_note": ("TEXT", "text", None),
    # текст админа клиенту к готовой работе (кнопка «✏️ Текст клиенту» на карточке
    # проверки, issues.md #29). NULL — только стандартный DEFAULT_COMPLETION_TEXT.
    # Отдельно от deliverable_note: внутренний комментарий исполнителя сюда не попадает.
    "client_delivery_text": ("TEXT", "text", None),
    # админ должен одобрить сданную работу, прежде чем клиенту уйдёт запрос на
    # доплату/файлы (см. control_bot.py /deliver и check_deliveries в scheduler.py)
    "deliverable_approved": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "deliverable_review_notified": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "price": ("INTEGER", "int", None),
    "prepaid_amount": ("INTEGER", "int", None),
    # правки (post-delivery corrections)
    "correction_text": ("TEXT", "text", None),
    "correction_requested_at": ("TEXT", "text", None),
    "correction_notified": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # клиент дал понять, что правки срочные (например, так сказал научный руководитель) —
    # модель выставляет через request_correction(urgent=True), см. agent.py. Только
    # подсвечивает уведомление исполнителю/админам (🚨), очередь и процесс те же.
    "correction_urgent": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "worker_reply_text": ("TEXT", "text", None),
    "worker_reply_paths": ("TEXT NOT NULL DEFAULT '[]'", "json", []),
    "worker_replied_at": ("TEXT", "text", None),
    # тот же принцип, что и deliverable_approved выше, но для ответа на правки
    "worker_reply_approved": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "worker_reply_review_notified": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # клиент заявил об оплате (ручной перевод) — ждёт проверки админом постфактум
    "payment_claim_note": ("TEXT", "text", None),
    "payment_claim_at": ("TEXT", "text", None),
    "payment_claim_notified": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # карточки «💳 Проверьте оплату», разосланные админам: [[chat_id, message_id], ...]. Их обновляют, когда
    # заказ берёт или получает исполнитель, — иначе в них оставалось «🆓 Свободен» (issues.md #70)
    "payment_card_msgs": ("TEXT NOT NULL DEFAULT '[]'", "json", []),
    # /pause_payment и /resume_payment (см. control_bot.py) — персональный аккаунт
    # (не сам internal-бот) ещё должен сообщить об этом клиенту на своём тике
    "payment_pause_client_pending": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    "payment_resume_client_pending": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # цену назвал админ кнопкой (issues.md #114): код её не пересчитывает
    "admin_price": ("INTEGER", "int", None),
    # готовая работа уже у клиента, а вторая часть не оплачена (issues.md #115). Держится и пока идут правки
    "owes_balance": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # какая скидка (если есть) сейчас применена к заказу: decline_offer (за сомнение, только первый
    # заказ — reserve_decline_discount), referral_credit (кредит рекомендателю, issues.md #63) или
    # referral (прежняя скидка новому клиенту — остаётся только у заказов, рассчитанных до #63)
    "discount_type": ("TEXT", "text", None),
    # скриншот(ы) перевода, приложенные именно к последнему confirm_payment_sent —
    # отдельно от остальных файлов клиента (методичка и т.п.), см. agent.py и
    # control_bot.py _notify_payment_reviews
    "payment_proof_paths": ("TEXT NOT NULL DEFAULT '[]'", "json", []),
    # автопроверка сочла скриншот оплаты не похожим на перевод, и клиента уже один раз
    # попросили прислать нормальный чек — следующее заявление об оплате продвигает
    # заказ (с пометкой ⚠️ для админа), см. agent._tool_confirm_payment_sent (issues.md #30)
    "payment_receipt_rerequested": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # Выплата исполнителю за заказ (см. pricing.writer_payout, control_bot.py
    # /paid_writer и _writer_due) — отмечается вручную админом, т.к. переводы
    # исполнителям идут вне бота, так же как оплата клиентов.
    "writer_paid": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # Какое напоминание о сроке сдачи (collected['deadline'], формат ГГГГ-ММ-ДД)
    # уже отправлено — 0 ничего, 1 за 3 дня, 2 за 1 день, 3 просрочен (см.
    # control_bot._notify_deadline_reminders). Не даёт слать одно и то же
    # напоминание повторно на каждом тике планировщика.
    "deadline_reminder_stage": ("INTEGER NOT NULL DEFAULT 0", "int", 0),
    # Когда начался заказ. Остаётся как запасной отсев файлов для старых загрузок без
    # метки заказа (control_bot._uploaded_files, issues.md #12); новые файлы помечаются
    # заказом в фокусе при получении (uploaded_files ниже, issues.md #36).
    "order_started_at": ("TEXT", "text", None),
    # Учёт записей в строку заказа для обнаружения lost update между процессами
    # (run_irina/run_albert/run_control пишут в одну БД, а save_session переписывает
    # строку целиком по снимку, считанному в начале хода — см. issues.md #20).
    # row_version растёт на каждую запись (save_session и claim_order); заказ несёт
    # версию, с которой его считали, и если к моменту сохранения в БД уже другая —
    # кто-то записал строку в промежутке (см. _log_suspected_lost_update).
    "row_version": ("INTEGER NOT NULL DEFAULT 0", "int", 0),
    "row_written_by": ("TEXT", "text", None),
    "row_written_at": ("TEXT", "text", None),
    # Отказ клиенту по технической теме (agent._tool_decline_order, status='declined'): причина,
    # когда, и ушло ли уведомление админам (control_bot._notify_declines). Чат при этом не на паузе.
    "decline_reason": ("TEXT", "text", None),
    "declined_at": ("TEXT", "text", None),
    "decline_notified": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # Исполнитель, взявший заказ, больше не в команде (/remove_writer или убран из .env),
    # а по заказу пришли правки — админы уже получили об этом алерт, повторно не шлём
    # на каждом тике (control_bot._notify_corrections, issues.md #25). Сбрасывается при
    # /reassign.
    "orphan_alerted": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # Сколько тиков подряд не удалось отправить исполнителю уведомление о правках.
    # На CORRECTION_NOTIFY_ALERT_AFTER-й неудаче — алерт админам (issues.md #25).
    "correction_notify_failures": ("INTEGER NOT NULL DEFAULT 0", "int", 0),
    # Напоминания исполнителю (а потом и админам), что правки клиента висят без ответа
    # (control_bot._notify_unanswered_corrections, issues.md #28). Стадия относится к
    # кругу правок с correction_requested_at == correction_reminder_for: клиент дописал
    # правки — штамп другой, отсчёт начинается заново без явного сброса.
    "correction_reminder_stage": ("INTEGER NOT NULL DEFAULT 0", "int", 0),
    "correction_reminder_for": ("TEXT", "text", None),
    # Планировщик персоны не смог отправить клиенту работу / реквизиты доплаты / ответ
    # на правки (scheduler._send_failed): статус заказа не меняется, отправка повторяется
    # на каждом тике. Сколько неудач подряд, что именно и с какой ошибкой, и получили ли
    # админы алерт (control_bot._notify_client_send_failures — алертить может только
    # бот команды, а не аккаунт персоны). Всё сбрасывается при успешной отправке
    # (issues.md #26).
    "client_send_failures": ("INTEGER NOT NULL DEFAULT 0", "int", 0),
    "client_send_failure_info": ("TEXT", "text", None),
    "client_send_alerted": ("INTEGER NOT NULL DEFAULT 0", "bool", False),
    # Что сейчас отправляем клиенту по заказу (scheduler._send_work, issues.md #126): {what, paths, text, at, after}. Записано до
    # отправки, стёрто вместе с её итогом. Осталось после сбоя — прошлая попытка могла дойти, сначала смотрим в чат.
    "client_sending": ("TEXT NOT NULL DEFAULT '{}'", "json", {}),
    # Исполнитель попросил снять с него заказ («🙅 Отказаться» в боте команды, issues.md #40,
    # шаг 5): когда и почему. Решает админ (в свободные / передать / оставить) — до тех пор
    # заказ остаётся за исполнителем. NULL — запроса нет; решение или отзыв обнуляют оба поля.
    "release_requested_at": ("TEXT", "text", None),
    "release_reason": ("TEXT", "text", None),
    # «📨 Напомнить клиенту» в боте команды (issues.md #40, шаг 6): админ попросил одно ручное
    # напоминание клиенту (когда и кто), а отправляет его планировщик персоны — писать клиенту
    # может только её аккаунт. manual_nudge_at — когда оно ушло; не сбрасывается никогда:
    # ручное напоминание одно на заказ.
    "manual_nudge_requested_at": ("TEXT", "text", None),
    "manual_nudge_by": ("INTEGER", "int", None),
    "manual_nudge_at": ("TEXT", "text", None),
    # Имя заказа и список «Что нужно» для карточек команды (bot/briefs.py, issues.md #123): {name, todo, topic, of, files, tries}
    "brief": ("TEXT NOT NULL DEFAULT '{}'", "json", {}),
}

# Всё, что save_session принимает в **extra (плюс order_id). Имя осталось от прежней
# одной таблицы — на него ссылаются комментарии в control_bot.py.
_SESSION_EXTRA_COLUMNS = {**_CHAT_COLUMNS, **_ORDER_COLUMNS}
_ROW_BOOKKEEPING = {"row_version", "row_written_by", "row_written_at"}
_BOOKKEEPING_COLUMNS = _ROW_BOOKKEEPING | {"persona", "chat_id", "order_id"}

# PRAGMA user_version: 1 — заказы вынесены из sessions в active_orders (issues.md #36).
_SCHEMA_VERSION = 1
# Колонки sessions до #36, которые теперь живут в active_orders. Из sessions их не
# удаляем (откат на старый код увидит последнее состояние до миграции), но и не читаем.
_LEGACY_ORDER_COLUMNS_IN_SESSIONS = ["order_id", "collected"] + list(_ORDER_COLUMNS)


_shared = threading.local()          # соединение открытой transaction() этого потока


class _Nested:
    """Соединение внутри transaction(): commit и rollback функции касаются только её записей (SAVEPOINT), а в базу всё попадает
    разом, в конце."""
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        conn.execute("SAVEPOINT nested")

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, sql: str, *args):
        if sql.startswith("BEGIN"):          # блокировка записи уже наша
            return None
        return self._conn.execute(sql, *args)

    def commit(self) -> None:
        self._conn.execute("RELEASE nested")
        self._conn.execute("SAVEPOINT nested")

    def rollback(self) -> None:
        self._conn.execute("ROLLBACK TO nested")

    def close(self) -> None:
        self.rollback()
        self._conn.execute("RELEASE nested")


@contextmanager
def transaction():
    """Всё, что записано внутри любыми функциями этого модуля, сохраняется разом или, при ошибке и гибели процесса, никак
    (issues.md #125). Внутри нельзя ждать (await, сеть): другие процессы в это время не могут писать."""
    if getattr(_shared, "conn", None) is not None:
        yield
        return
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _shared.conn = conn
        try:
            yield
        finally:
            _shared.conn = None
        conn.commit()
    finally:
        conn.close()            # не сохранено — SQLite отменит


def _connect() -> sqlite3.Connection:
    if getattr(_shared, "conn", None) is not None:
        return _Nested(_shared.conn)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Три процесса (run_irina/run_albert/run_control) пишут в один файл: WAL не даёт
    # читателю блокировать писателя, а timeout=30 вместо дефолтных 5 с переживает
    # пик записи вместо "database is locked" (issues.md #15). WAL хранится в самом
    # файле БД; бэкапить его нужно через sqlite3 .backup, а не копированием файла.
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            messages TEXT NOT NULL DEFAULT '[]',
            collected TEXT NOT NULL DEFAULT '{}',
            greeted INTEGER NOT NULL DEFAULT 0,
            done INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (persona, chat_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS active_orders (
            order_id TEXT PRIMARY KEY,
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            collected TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS active_orders_chat ON active_orders (persona, chat_id)")
    # Файлы, присланные клиентом, с заказом, который был в фокусе в момент получения
    # (issues.md #36) — вместо отсечки по order_started_at из #12, которая при двух
    # параллельных заказах отдавала бы исполнителю файлы чужого заказа.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_files (
            path TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            added_at TEXT
        )
        """
    )
    # 1 — файл ждёт отправки исполнителю, который уже взял заказ (issues.md #101); у прежних строк 0
    _ensure_columns(conn, "order_files", {"send_to_writer": "INTEGER NOT NULL DEFAULT 0"})
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS subscribers (
            telegram_id INTEGER PRIMARY KEY,
            subscribed INTEGER NOT NULL DEFAULT 1,
            added_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff (
            telegram_id INTEGER PRIMARY KEY,
            username TEXT,
            role TEXT NOT NULL,
            added_by INTEGER,
            added_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            client_username TEXT,
            work_type TEXT,
            topic TEXT,
            deadline TEXT,
            originality TEXT,
            methodics TEXT,
            wishes TEXT,
            referral TEXT,
            price INTEGER,
            discount_type TEXT,
            status TEXT,
            archived_at TEXT
        )
        """
    )
    # Персистентное состояние двухшаговых диалогов с админом (/add_writer,
    # /remove_writer, причина «На доработку», файл-замена) — раньше жило только
    # в памяти процесса control_bot.py и терялось при рестарте (issues.md #6).
    # Теперь здесь же живёт и черновик сдачи работы исполнителем (kind
    # submit_work/submit_reply, payload — {"paths": [...], "note": ...}), хотя
    # название таблицы осталось «admin»: переименование — это миграция без выгоды.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_admin_input (
            telegram_id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            order_id TEXT,
            created_at TEXT
        )
        """
    )
    _ensure_columns(conn, "pending_admin_input", {"payload": "TEXT"})
    # Рекомендации (issues.md #63): кто кого привёл. Строка на нового клиента (одного
    # рекомендателя на клиента); referrer_chat_id — только при точном совпадении (ник или
    # пересланный контакт), иначе NULL и state='unmatched'. Кредит 1000 ₽ рекомендателю:
    # pending (ждёт оплаты приведённого клиента или уже заработан) → used (списан на заказ
    # used_on_order_id). Журнал для учёта: строки не удаляются.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            referred_chat_id INTEGER NOT NULL UNIQUE,
            referred_order_id TEXT,
            referral_text TEXT,
            referrer_chat_id INTEGER,
            matched_by TEXT,
            amount INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL,
            note TEXT,
            used_on_order_id TEXT,
            created_at TEXT,
            updated_at TEXT,
            used_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS referrals_referrer ON referrals (referrer_chat_id)")
    # Здоровье синхронизации с Google Таблицей — единственная строка (id=1).
    # sync_order_to_sheet (agent.py) молча глотал исключения; теперь неудачи
    # считаются здесь, и control_bot может забить тревогу админам, если их
    # накопилось подряд слишком много (issues.md #9).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sheet_sync_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_success_at TEXT,
            last_failure_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            admin_alerted INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    # Очередь чата (issues.md #113, bot/inbox.py): всё, на что надо ответить клиенту. closed_at пуст — ещё не ответили.
    # created_at — секунды (time.time()): по ним ждут, пока клиент допишет.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}',
            tg_id INTEGER,
            seen INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            closed_at REAL
        )
        """
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS events_message ON events (persona, chat_id, tg_id) WHERE kind='message'")
    conn.execute("CREATE INDEX IF NOT EXISTS events_open ON events (persona, chat_id) WHERE closed_at IS NULL")
    # Ответы клиентам (issues.md #125, bot/outbox.py). send_id — номер отправки для Telegram: повтор с ним клиент не увидит.
    # events — на какие события отвечает. Ждёт отправки, пока пусты sent_at и dropped_at.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS outgoing (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            send_id INTEGER NOT NULL UNIQUE,
            events TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL,
            tg_id INTEGER,
            sent_at REAL,
            dropped_at REAL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS outgoing_waiting ON outgoing (persona, chat_id) WHERE sent_at IS NULL AND dropped_at IS NULL")
    # Заявленные клиентом переводы (#113): решает админ кнопкой, стадии заказов меняет аккаунт персоны (inbox.apply_payment).
    # orders — [{"order_id", "due", "final"}]; decision — yes / no / part (amount — сколько пришло).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            orders TEXT NOT NULL,
            words TEXT NOT NULL DEFAULT '',
            receipts TEXT NOT NULL DEFAULT '[]',
            hint TEXT NOT NULL DEFAULT '',
            claimed_at TEXT NOT NULL,
            decision TEXT,
            amount INTEGER,
            decided_by INTEGER,
            decided_at TEXT,
            applied_at TEXT,
            notify_count INTEGER NOT NULL DEFAULT 0,
            last_notified_at TEXT,
            muted INTEGER NOT NULL DEFAULT 0,
            cards TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    # Вопросы команде и сообщения исполнителям (issues.md #114). audience: admin | writer. decision NULL — ждёт ответа.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            persona TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            order_id TEXT,
            audience TEXT NOT NULL,
            kind TEXT NOT NULL,
            text TEXT NOT NULL,
            words TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            decision TEXT,
            answer TEXT,
            amount INTEGER,
            decided_by INTEGER,
            decided_at TEXT,
            applied_at TEXT,
            notify_count INTEGER NOT NULL DEFAULT 0,
            last_notified_at TEXT,
            muted INTEGER NOT NULL DEFAULT 0,
            cards TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    # Правила, которые админы добавили из своих ответов: персона видит их в каждом чате (issues.md #114).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            removed_at TEXT
        )
        """
    )
    _ensure_columns(conn, "sessions", {_chat_col(name): spec[0] for name, spec in _CHAT_COLUMNS.items()})
    _ensure_columns(conn, "active_orders", {name: spec[0] for name, spec in _ORDER_COLUMNS.items()})
    _ensure_sheet_synced(conn)
    _migrate_to_active_orders(conn)
    return conn


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    conn.commit()


SHEET_UNKNOWN = "unknown"


def _ensure_sheet_synced(conn: sqlite3.Connection) -> None:
    """sheet_synced — каким заказ последний раз записан в Google Таблицу (agent.sheet_state, issues.md #126); NULL — ещё не записан.
    Не в _ORDER_COLUMNS: сохранение заказа её не трогает. О заказах, которые были до неё, известно только, что их строки уже
    есть: их не переписываем, пока заказ не изменится."""
    has = lambda: "sheet_synced" in {row[1] for row in conn.execute("PRAGMA table_info(active_orders)")}      # noqa: E731
    if has():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not has():       # другой процесс успел раньше
            conn.execute("ALTER TABLE active_orders ADD COLUMN sheet_synced TEXT")
            conn.execute("UPDATE active_orders SET sheet_synced=?", (SHEET_UNKNOWN,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _chat_col(name: str) -> str:
    return _CHAT_DICT_TO_COLUMN.get(name, name)


def _backup_before_migration(conn: sqlite3.Connection) -> None:
    """Копия БД через sqlite backup API (корректно для WAL, см. #15) рядом с самой БД —
    на случай, если миграцию придётся откатывать. Делается один раз, до первой миграции.
    Сбой бэкапа миграцию не останавливает: ручной бэкап перед деплоем — в issues.md #36."""
    try:
        target = DB_PATH.parent / f"{DB_PATH.name}.pre-multiorder-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.bak"
        dst = sqlite3.connect(target)
        try:
            conn.backup(dst)
        finally:
            dst.close()
        logger.warning("Перед миграцией на active_orders (issues.md #36) сделана копия БД: %s", target)
    except Exception:
        logger.exception("Не удалось сделать копию БД перед миграцией (issues.md #36)")


def _migrate_to_active_orders(conn: sqlite3.Connection) -> None:
    """Однократно переносит заказ из каждой старой строки sessions (одна строка = чат и его
    единственный заказ) в active_orders и ставит его в фокус чата (issues.md #36).

    Идемпотентно и безопасно при одновременном старте трёх процессов: признак выполненной
    миграции — PRAGMA user_version, перепроверяется под BEGIN IMMEDIATE; строки вставляются
    INSERT OR IGNORE, и переносятся только чаты, у которых фокуса ещё нет. Переносится и
    недооформленный заказ (сбор данных без order_id) — иначе клиент на середине сбора
    потерял бы уже названное; ему выдаётся новый order_id с saved=0."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    legacy = [c for c in _LEGACY_ORDER_COLUMNS_IN_SESSIONS if c in columns and c != "collected"]
    has_legacy = "order_id" in columns and "status" in columns
    if has_legacy and conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone():
        _backup_before_migration(conn)

    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
            conn.rollback()
            return
        moved = 0
        if has_legacy:
            select_cols = list(dict.fromkeys(
                ["persona", "chat_id", "collected"] + legacy + (["last_activity_at"] if "last_activity_at" in columns else [])
            ))
            rows = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM sessions WHERE focus_order_id IS NULL"
            ).fetchall()
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            for row in rows:
                values = dict(zip(select_cols, row))
                try:
                    collected = json.loads(values.get("collected") or "{}")
                except ValueError:
                    collected = {}
                status = values.get("status") or "collecting"
                order_id = values.get("order_id")
                if not order_id and not any(collected.values()) and status == "collecting":
                    continue  # чат без заказа (только приветствие) — заказа не заводим
                new_id = order_id or f"{values['persona']}-{values['chat_id']}-{time.time_ns()}"
                order_values = {c: values[c] for c in legacy if c in values and c in _ORDER_COLUMNS}
                order_values["saved"] = 1 if order_id else 0
                order_values["created_at"] = values.get("order_started_at") or values.get("last_activity_at") or now
                cols = ["order_id", "persona", "chat_id", "collected"] + list(order_values)
                conn.execute(
                    f"INSERT OR IGNORE INTO active_orders ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    [new_id, values["persona"], values["chat_id"], json.dumps(collected, ensure_ascii=False)]
                    + list(order_values.values()),
                )
                conn.execute(
                    "UPDATE sessions SET focus_order_id=?, focus_set_at=? WHERE persona=? AND chat_id=?",
                    (new_id, values.get("last_activity_at") or now, values["persona"], values["chat_id"]),
                )
                moved += 1
        conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        conn.commit()
        if moved:
            logger.warning("Миграция issues.md #36: %d заказ(ов) перенесено из sessions в active_orders", moved)
    except Exception:
        conn.rollback()
        raise


def _decode(spec: tuple, raw_value) -> object:
    ddl, kind, default = spec
    if raw_value is None:
        return list(default) if isinstance(default, list) else default
    if kind == "bool":
        return bool(raw_value)
    if kind == "json":
        return json.loads(raw_value or "[]")
    return raw_value


def _encode(spec: tuple, value) -> object:
    ddl, kind, default = spec
    if value is None:
        value = default
    if kind == "bool":
        return 1 if value else 0
    if kind == "json":
        return json.dumps(value or [], ensure_ascii=False)
    return value


def _default(spec: tuple):
    default = spec[2]
    return list(default) if isinstance(default, list) else default


def _chat_fields(conn: sqlite3.Connection, persona: str, chat_id: int) -> dict:
    names = list(_CHAT_COLUMNS)
    columns = ["messages", "greeted", "done"] + [_chat_col(n) for n in names]
    row = conn.execute(
        f"SELECT {', '.join(columns)} FROM sessions WHERE persona=? AND chat_id=?", (persona, chat_id)
    ).fetchone()
    if row is None:
        result = {"messages": [], "greeted": False, "done": False}
        result.update({n: _default(_CHAT_COLUMNS[n]) for n in names})
        return result
    result = {"messages": json.loads(row[0]), "greeted": bool(row[1]), "done": bool(row[2])}
    for n, raw in zip(names, row[3:]):
        result[n] = _decode(_CHAT_COLUMNS[n], raw)
    result[_BASE_CHAT] = _chat_values(result)
    return result


# Какими строки были при чтении: сохранение пишет только то, что этот процесс изменил, остальное берёт из базы (issues.md #118)
_BASE_CHAT, _BASE_ORDER = "_base_chat", "_base_order"


def _chat_values(session: dict) -> dict:
    """Поля чата так, как они лежат в базе: {колонка: значение}."""
    values = {_chat_col(n): _encode(spec, session.get(n)) for n, spec in _CHAT_COLUMNS.items()}
    return {**values, "messages": json.dumps(session["messages"], ensure_ascii=False),
            "greeted": 1 if session["greeted"] else 0, "done": 1 if session["done"] else 0}


def _order_values(order: dict) -> dict:
    values = {n: _encode(spec, order.get(n)) for n, spec in _ORDER_COLUMNS.items()}
    return {**values, "order_id": order["order_id"], "collected": json.dumps(order.get("collected") or {}, ensure_ascii=False)}


def _keep_theirs(base: dict | None, db_row: dict | None, columns: list[str], values: list) -> tuple[list[str], list[str]]:
    """Чего мы не меняли, а в базе с тех пор изменили, — оставить как в базе (правит values). Возвращает (оставлено, изменено обоими)."""
    kept, both = [], []
    if not base or db_row is None:
        return kept, both
    for i, column in enumerate(columns):
        if column in _BOOKKEEPING_COLUMNS or column not in base or db_row[column] in (base[column], values[i]):
            continue
        if values[i] == base[column]:
            values[i] = db_row[column]
            kept.append(column)
        else:
            both.append(column)
    return kept, both


def _default_order_fields() -> dict:
    result = {"order_id": None, "collected": {}, _BASE_ORDER: None}
    result.update({n: _default(spec) for n, spec in _ORDER_COLUMNS.items()})
    return result


def default_order_fields() -> dict:
    """Поля заказа по умолчанию (order_id=None) — новый, ещё не сохранённый заказ."""
    return _default_order_fields()


def _order_fields(conn: sqlite3.Connection, order_id: str | None) -> dict | None:
    """Поля одного заказа + persona/chat_id, или None, если такого заказа в active_orders нет."""
    if not order_id:
        return None
    names = list(_ORDER_COLUMNS)
    row = conn.execute(
        f"SELECT persona, chat_id, collected, {', '.join(names)} FROM active_orders WHERE order_id=?",
        (order_id,),
    ).fetchone()
    if row is None:
        return None
    result = {"order_id": order_id, "persona": row[0], "chat_id": row[1], "collected": json.loads(row[2] or "{}")}
    for n, raw in zip(names, row[3:]):
        result[n] = _decode(_ORDER_COLUMNS[n], raw)
    result[_BASE_ORDER] = _order_values(result)
    return result


def get_session(persona: str, chat_id: int, order_id: str | None = None) -> dict:
    """Чат + один его заказ одним dict'ом: order_id, если передан, иначе заказ в фокусе.
    Если заказа нет (новый клиент, или все заказы ушли в архив) — поля заказа по
    умолчанию и order_id=None; первое же сохранение с данными заказа его заведёт."""
    conn = _connect()
    try:
        result = _chat_fields(conn, persona, chat_id)
        order = _order_fields(conn, order_id or result["focus_order_id"])
        if order is None or (order["persona"], order["chat_id"]) != (persona, chat_id):
            order = _default_order_fields()
        order.pop("persona", None)
        order.pop("chat_id", None)
        result.update(order)
        return result
    finally:
        conn.close()


def get_order(order_id: str) -> dict | None:
    """Заказ по order_id вместе с полями его чата (переписка, пауза, фокус) — тот же dict,
    что get_session, плюс persona/chat_id. None, если такого открытого заказа нет."""
    conn = _connect()
    try:
        order = _order_fields(conn, order_id)
        if order is None:
            return None
        result = _chat_fields(conn, order["persona"], order["chat_id"])
        result.update(order)
        return result
    finally:
        conn.close()


def list_chat_orders(persona: str, chat_id: int) -> list[dict]:
    """Все открытые (не архивированные) заказы чата, от старых к новым — только поля
    заказа, без переписки. Для блока «открытые заказы клиента» в промпте и карточек команды."""
    conn = _connect()
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT order_id FROM active_orders WHERE persona=? AND chat_id=? "
            "ORDER BY COALESCE(created_at, ''), order_id",
            (persona, chat_id),
        ).fetchall()]
        return [o for o in (_order_fields(conn, i) for i in ids) if o is not None]
    finally:
        conn.close()


def new_order_id(persona: str, chat_id: int) -> str:
    # time_ns() (не int(time.time())) — иначе два заказа одного клиента, заведённые в одну
    # и ту же секунду, получили бы одинаковый order_id.
    return f"{persona}-{chat_id}-{time.time_ns()}"


def _writer_name() -> str:
    return f"{Path(sys.argv[0]).name or 'unknown'}:{os.getpid()}"


def _log_suspected_lost_update(persona: str, chat_id: int, loaded_version: int, db_row: dict,
                                columns: list[str], values: list, row_kind: str = "order", only: list[str] | None = None) -> None:
    """only — поля, которые изменили обе стороны: наши значения победили, чужие пропали. None — прежний снимок неизвестен.

    В БД к моменту сохранения уже другая версия строки, чем та, с которой сессию
    считали: между чтением и записью строку изменил кто-то ещё (другой процесс или
    другой поток), и это сохранение молча затрёт его изменения значениями из устаревшего
    снимка. Ничего не меняем и не блокируем — только пишем в лог и в
    data/lost_updates.jsonl, чтобы после деплоя проверить, случается ли это на живом
    трафике (issues.md #20). В changed попадают ВСЕ поля, чьё значение в БД отличается
    от записываемого, включая те, что этот ход менял намеренно, — разбираться надо с теми,
    которых ход не касался. row_kind — "order" (строка active_orders) или "chat" (строка
    sessions), см. issues.md #36. Никогда не роняет сохранение сессии."""
    try:
        changed: dict = {}
        for column, ours in zip(columns, values):
            if column in _BOOKKEEPING_COLUMNS or only is not None and column not in only:
                continue
            theirs = db_row[column]
            if theirs == ours:
                continue
            if column == "messages":
                changed[column] = f"{len(json.loads(theirs))} -> {len(json.loads(ours))} messages"
            elif column == "collected":
                before, after = json.loads(theirs), json.loads(ours)
                changed[column] = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
            else:
                changed[column] = [str(theirs)[:80], str(ours)[:80]]
        entry = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": "lost_update_suspected",
            "row": row_kind,
            "persona": persona,
            "chat_id": chat_id,
            "order_id": db_row.get("order_id") if row_kind == "order" else db_row.get("focus_order_id"),
            "loaded_version": loaded_version,
            "db_version": db_row["row_version"],
            "overwritten_writer": db_row.get("row_written_by"),
            "overwritten_at": db_row.get("row_written_at"),
            "this_writer": _writer_name(),
            "changed": changed,
        }
        logger.warning(
            "LOST_UPDATE_SUSPECTED row=%s persona=%s chat=%s order=%s loaded_version=%s db_version=%s "
            "overwritten_writer=%s this_writer=%s changed=%s",
            row_kind, persona, chat_id, entry["order_id"], loaded_version, db_row["row_version"],
            entry["overwritten_writer"], entry["this_writer"], list(changed),
        )
        log_path = DB_PATH.parent / LOST_UPDATE_LOG_NAME
        with _lost_update_log_lock, open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("Не удалось записать подозрение на lost update (на сохранение сессии это не влияет)")


def _has_order_data(collected: dict, extra: dict) -> bool:
    """Есть ли в сохраняемом dict'е что-то от заказа — тогда без заказа в фокусе его надо
    завести, а не молча выбросить (например, первое сообщение нового клиента)."""
    if collected and any(collected.values()):
        return True
    for name, spec in _ORDER_COLUMNS.items():
        if name in _ROW_BOOKKEEPING or name not in extra:
            continue
        if _encode(spec, extra[name]) != _encode(spec, None):
            return True
    return False


def _save(persona: str, chat_id: int, messages: list, collected: dict, greeted: bool, done: bool,
          extra: dict, base_chat: dict | None = None, base_order: dict | None = None) -> dict:
    unknown = set(extra) - set(_SESSION_EXTRA_COLUMNS) - {"order_id"}
    if unknown:
        raise TypeError(f"save_session() got unknown session field(s): {unknown}")

    conn = _connect()
    suspected: list = []
    theirs: dict = {}           # поля, которые мы не меняли, а в базе они уже другие
    written_order = None
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        # Чтение текущих версий и запись — в одной транзакции с блокировкой записи, иначе
        # между ними мог бы вклиниться другой процесс, и проверка ничего бы не стоила.
        conn.execute("BEGIN IMMEDIATE")
        chat_names = list(_CHAT_COLUMNS)
        chat_columns = ["persona", "chat_id", "messages", "greeted", "done"] + [_chat_col(n) for n in chat_names]
        current = conn.execute(
            f"SELECT {', '.join(chat_columns)} FROM sessions WHERE persona=? AND chat_id=?", (persona, chat_id)
        ).fetchone()
        chat_db = dict(zip(chat_columns, current)) if current is not None else None

        def order_exists(oid) -> bool:
            return bool(oid) and conn.execute(
                "SELECT 1 FROM active_orders WHERE order_id=? AND persona=? AND chat_id=?", (oid, persona, chat_id)
            ).fetchone() is not None

        db_focus = chat_db["focus_order_id"] if chat_db else None
        focus_moved = not base_chat or extra.get("focus_order_id") != base_chat["focus_order_id"]
        focus = extra["focus_order_id"] if "focus_order_id" in extra and focus_moved else db_focus

        # В какой заказ писать: явно названный order_id, иначе заказ в фокусе; если ни того,
        # ни другого, а данные заказа есть — новый заказ.
        explicit_id = extra.get("order_id")
        order_id = explicit_id or (focus if order_exists(focus) else None)
        if not order_id and _has_order_data(collected, extra):
            order_id = new_order_id(persona, chat_id)

        order_version = None
        if order_id:
            order_names = list(_ORDER_COLUMNS)
            order_columns = ["order_id", "persona", "chat_id", "collected"] + order_names
            current = conn.execute(
                f"SELECT {', '.join(order_columns)} FROM active_orders WHERE order_id=?", (order_id,)
            ).fetchone()
            order_db = dict(zip(order_columns, current)) if current is not None else None
            order_version = (order_db["row_version"] if order_db else 0) + 1
            values = [order_id, persona, chat_id, json.dumps(collected or {}, ensure_ascii=False)]
            for name in order_names:
                if name == "row_version":
                    values.append(order_version)
                elif name == "row_written_by":
                    values.append(_writer_name())
                elif name == "row_written_at":
                    values.append(now)
                elif name == "saved" and "saved" not in extra:
                    # Старый вызов без saved: явно названный order_id раньше и значил
                    # «заказ оформлен» (order_id появлялся только в save_order).
                    values.append(order_db["saved"] if order_db else (1 if explicit_id else 0))
                elif name in ("created_at", "order_started_at") and not extra.get(name):
                    values.append(order_db[name] if order_db and order_db[name] else now)
                else:
                    values.append(_encode(_ORDER_COLUMNS[name], extra.get(name)))
            loaded = extra.get("row_version")
            base = base_order if base_order and base_order["order_id"] == order_id else None
            kept, both = _keep_theirs(base, order_db, order_columns, values)
            theirs.update({n: json.loads(order_db[n]) if n == "collected" else _decode(_ORDER_COLUMNS[n], order_db[n]) for n in kept})
            written_order = dict(zip(order_columns, values))
            if order_db is not None and loaded is not None and order_db["row_version"] != loaded and (both or base is None):
                suspected.append((loaded, order_db, order_columns, values, "order", None if base is None else both))
            update_clause = ", ".join(f"{c}=excluded.{c}" for c in order_columns if c != "order_id")
            conn.execute(
                f"INSERT INTO active_orders ({', '.join(order_columns)}) VALUES ({', '.join('?' for _ in order_columns)}) "
                f"ON CONFLICT(order_id) DO UPDATE SET {update_clause}",
                values,
            )

        # Фокус: если его нет или он указывает на заказ, которого уже нет, — на этот заказ.
        focus_set = "focus_set_at" in extra and (not base_chat or extra["focus_set_at"] != base_chat["focus_set_at"])
        focus_set_at = extra["focus_set_at"] if focus_set else (chat_db["focus_set_at"] if chat_db else None)
        if order_id and (not focus or (focus != order_id and not order_exists(focus))):
            focus, focus_set_at = order_id, now
        elif focus and not order_exists(focus):
            focus, focus_set_at = None, None

        chat_version = (chat_db["row_version"] if chat_db else 0) + 1
        chat_values = [persona, chat_id, json.dumps(messages, ensure_ascii=False), 1 if greeted else 0, 1 if done else 0]
        for name in chat_names:
            if name == "chat_row_version":
                chat_values.append(chat_version)
            elif name == "chat_row_written_by":
                chat_values.append(_writer_name())
            elif name == "chat_row_written_at":
                chat_values.append(now)
            elif name == "focus_order_id":
                chat_values.append(focus)
            elif name == "focus_set_at":
                chat_values.append(focus_set_at)
            else:
                chat_values.append(_encode(_CHAT_COLUMNS[name], extra.get(name)))
        loaded = extra.get("chat_row_version")
        # фокус решён выше
        base = {k: v for k, v in (base_chat or {}).items() if k not in ("focus_order_id", "focus_set_at")}
        kept, both = _keep_theirs(base, chat_db, chat_columns, chat_values)
        by_column = {_chat_col(n): n for n in chat_names}
        for column in kept:
            theirs[by_column.get(column, column)] = (
                json.loads(chat_db[column]) if column == "messages" else bool(chat_db[column]) if column in ("greeted", "done")
                else _decode(_CHAT_COLUMNS[by_column[column]], chat_db[column]))
        written_chat = dict(zip(chat_columns, chat_values))
        if chat_db is not None and loaded is not None and chat_db["row_version"] != loaded and (both or not base_chat):
            suspected.append((loaded, chat_db, chat_columns, chat_values, "chat", both if base_chat else None))
        update_clause = ", ".join(f"{c}=excluded.{c}" for c in chat_columns if c not in ("persona", "chat_id"))
        conn.execute(
            f"INSERT INTO sessions ({', '.join(chat_columns)}) VALUES ({', '.join('?' for _ in chat_columns)}) "
            f"ON CONFLICT(persona, chat_id) DO UPDATE SET {update_clause}",
            chat_values,
        )
        conn.commit()
    finally:
        conn.close()

    # Логируем уже после commit: вывод в stderr/файл под блокировкой записи SQLite
    # остановил бы все три процесса, если запись в лог вдруг зависнет.
    for loaded, db_row, columns, values, kind, only in suspected:
        _log_suspected_lost_update(persona, chat_id, loaded, db_row, columns, values, kind, only)
    result = {**theirs, _BASE_CHAT: written_chat, _BASE_ORDER: written_order, "chat_row_version": chat_version, "focus_order_id": focus, "focus_set_at": focus_set_at,
              "order_id": order_id}
    if order_version is not None:
        result["row_version"] = order_version
    return result


def save_session(persona: str, chat_id: int, messages: list, collected: dict,
                  greeted: bool, done: bool, **extra) -> int:
    """extra accepts any subset of _SESSION_EXTRA_COLUMNS' keys plus order_id — anything not
    passed falls back to that field's default, same as the old fixed keyword-argument
    signature did. Поля чата пишутся в sessions, поля заказа — в active_orders: в заказ
    order_id, если он передан, иначе в заказ в фокусе (нет ни того, ни другого, а данные
    заказа есть — заводится новый заказ и встаёт в фокус).

    Строки переписываются целиком, поэтому передавайте row_version/chat_row_version из
    dict'а, считанного get_session/get_order: если к моменту записи версия в БД уже другая,
    это логируется как подозрение на lost update (_log_suspected_lost_update). Возвращает
    новую версию строки заказа (строки чата, если заказа нет). Вызывающему, который
    сохраняет dict повторно, удобнее persist_session — она кладёт версии обратно в dict."""
    result = _save(persona, chat_id, messages, collected, greeted, done, extra)
    return result.get("row_version", result["chat_row_version"])


_CORE_KEYS = {"messages", "collected", "greeted", "done", "persona", "chat_id", _BASE_CHAT, _BASE_ORDER}


def persist_session(persona: str, chat_id: int, session: dict, *, messages: list | None = None,
                    greeted: bool | None = None, done: bool | None = None) -> None:
    """Сохраняет dict от get_session/get_order: всё, что в нём изменили после чтения; остальное остаётся как в
    базе — его мог тем временем изменить другой процесс (issues.md #118). Кладёт в dict эти чужие изменения и новые версии строк, order_id (если заказ только что заведён) и фокус —
    чтобы повторное сохранение того же dict'а не выглядело как lost update."""
    extra = {k: v for k, v in session.items() if k not in _CORE_KEYS}
    result = _save(
        persona, chat_id,
        session["messages"] if messages is None else messages,
        session.get("collected") or {},
        session.get("greeted", False) if greeted is None else greeted,
        session.get("done", False) if done is None else done,
        extra, session.get(_BASE_CHAT), session.get(_BASE_ORDER),
    )
    if "messages" in result:        # список тот же: на него держит ссылку ход
        session["messages"][:] = result.pop("messages")
    session.update(result)


def save_order_state(order_id: str, **fields) -> bool:
    """Точечно меняет поля одного заказа, не трогая строку чата (переписку, фокус) и
    остальные поля заказа — для заказа, который не в фокусе хода (например, скриншот
    оплаты пришёл к другому заказу, или re-attribution). row_version растёт, как при любой
    записи строки. False — такого открытого заказа нет."""
    unknown = set(fields) - set(_ORDER_COLUMNS) - {"collected"} - _ROW_BOOKKEEPING
    unknown |= set(fields) & _ROW_BOOKKEEPING
    if unknown:
        raise TypeError(f"save_order_state() got unknown order field(s): {unknown}")
    if not fields:
        return False
    sets, values = [], []
    for name, value in fields.items():
        sets.append(f"{name}=?")
        values.append(json.dumps(value or {}, ensure_ascii=False) if name == "collected"
                      else _encode(_ORDER_COLUMNS[name], value))
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect()
    try:
        cur = conn.execute(
            f"UPDATE active_orders SET {', '.join(sets)}, row_version=row_version+1, row_written_by=?, "
            "row_written_at=? WHERE order_id=?",
            (*values, _writer_name(), now, order_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


CHAT_FIELDS = frozenset(_CHAT_COLUMNS) | {"messages", "greeted", "done", _BASE_CHAT}


def create_order(persona: str, chat_id: int) -> str:
    """Заводит новый пустой заказ в чате (стадия «сбор данных»), не трогая остальные. Фокус
    не двигает — это делает вызывающий в своём dict'е сессии (agent._tool_start_new_order)."""
    order_id = new_order_id(persona, chat_id)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO active_orders (order_id, persona, chat_id, created_at, order_started_at, row_version, "
            "row_written_by, row_written_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (order_id, persona, chat_id, now, now, _writer_name(), now),
        )
        conn.commit()
        return order_id
    finally:
        conn.close()


def archive_order(persona: str, chat_id: int, session: dict) -> None:
    """Переносит заказ session['order_id'] из active_orders в историю orders (insert-only:
    прошлые заказы клиента не теряются — по ним строится сводка истории в промпте и проверка
    реферальной скидки ниже) и снимает с него фокус чата. Пустой черновик (клиент не дошёл
    дальше приветствия) в историю не пишется, но из открытых убирается."""
    collected = session.get("collected") or {}
    order_id = session.get("order_id")
    meaningful = session.get("saved") or any(collected.values())
    if not order_id and not meaningful:
        return
    order_id = order_id or f"{persona}-{chat_id}-{time.time_ns()}-draft"
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if meaningful:
            conn.execute(
                """
                INSERT INTO orders
                    (order_id, persona, chat_id, client_username, work_type, topic, deadline,
                     originality, methodics, wishes, referral, price, discount_type, status, archived_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    work_type=excluded.work_type, topic=excluded.topic, deadline=excluded.deadline,
                    originality=excluded.originality, methodics=excluded.methodics, wishes=excluded.wishes,
                    referral=excluded.referral, price=excluded.price, discount_type=excluded.discount_type,
                    status=excluded.status, archived_at=excluded.archived_at
                """,
                (
                    order_id, persona, chat_id, session.get("client_username"),
                    collected.get("work_type"), collected.get("topic"), collected.get("deadline"),
                    collected.get("originality"), collected.get("methodics"), collected.get("wishes"),
                    collected.get("referral"), session.get("price"), session.get("discount_type"),
                    session.get("status"), time.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        conn.execute("DELETE FROM active_orders WHERE order_id=?", (order_id,))
        conn.execute(
            "UPDATE sessions SET focus_order_id=NULL, focus_set_at=NULL WHERE persona=? AND chat_id=? AND focus_order_id=?",
            (persona, chat_id, order_id),
        )
        conn.commit()
    finally:
        conn.close()


def move_focus(persona: str, chat_id: int, from_order_id: str, to_order_id: str) -> bool:
    """Фокус чата с заказа from_order_id на to_order_id — только если фокус всё ещё на from_order_id
    (бот команды отменил заказ в фокусе, issues.md #50). Точечная запись строки чата; row_version
    растёт, как при любой записи. False — фокус уже другой."""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE sessions SET focus_order_id=?, focus_set_at=?, row_version=row_version+1, row_written_by=?, "
            "row_written_at=? WHERE persona=? AND chat_id=? AND focus_order_id=?",
            (to_order_id, now, _writer_name(), now, persona, chat_id, from_order_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_past_orders(persona: str, chat_id: int, limit: int = 5) -> list[dict]:
    """Most recent archived orders for this client, newest first — used to give the
    model a short, factual memory of this client's order history (see agent.py)."""
    conn = _connect()
    try:
        cols = ["order_id", "work_type", "topic", "price", "discount_type", "status", "archived_at"]
        rows = conn.execute(
            f"SELECT {', '.join(cols)} FROM orders WHERE persona=? AND chat_id=? "
            "ORDER BY archived_at DESC LIMIT ?",
            (persona, chat_id, limit),
        ).fetchall()
        return [dict(zip(cols, row)) for row in rows]
    finally:
        conn.close()


# ---- Скидки, которые зависят от истории клиента (issues.md #63) ------------------------------
# Все проверки — по chat_id без персоны: chat_id — это Telegram id самого клиента, один и тот же
# у Ирины и Альберта, иначе скидку можно было бы получить по разу у каждой персоны (issues.md #13).

# Заказ считается оплаченным, когда клиент заявил о предоплате (confirm_payment_sent переводит
# заказ в работу сразу, проверка по банку — потом, см. README «Реквизиты для оплаты»).
PAID_STATUSES = ("in_progress", "revision_requested", "revision_in_progress",
                 "awaiting_final_payment", "awaiting_final_release", "completed")
# Начало причины паузы по кнопке «⏸ Оплаты нет» (control_bot._apply_pause_payment): пока оплата
# приведённого клиента не нашлась, кредит рекомендателю не заработан.
PAYMENT_NOT_FOUND_REASON = "Оплата клиента не найдена в банке"


def _has_paid_order(conn: sqlite3.Connection, chat_id: int, exclude_order_id: str | None = None) -> bool:
    marks = ", ".join("?" * len(PAID_STATUSES))
    for table in ("orders", "active_orders"):
        if conn.execute(
            f"SELECT 1 FROM {table} WHERE chat_id=? AND status IN ({marks}) AND order_id IS NOT ? LIMIT 1",
            (chat_id, *PAID_STATUSES, exclude_order_id),
        ).fetchone():
            return True
    return False


def has_paid_order(chat_id: int, exclude_order_id: str | None = None) -> bool:
    """Есть ли у клиента другой оплаченный заказ — открытый или в истории."""
    conn = _connect()
    try:
        return _has_paid_order(conn, chat_id, exclude_order_id)
    finally:
        conn.close()


def _payment_not_found(conn: sqlite3.Connection, chat_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM sessions WHERE chat_id=? AND paused=1 AND escalation_reason LIKE ? LIMIT 1",
        (chat_id, PAYMENT_NOT_FOUND_REASON + "%"),
    ).fetchone() is not None


def _decline_discount_blocked(conn: sqlite3.Connection, chat_id: int, order_id: str | None) -> bool:
    if _has_paid_order(conn, chat_id, order_id):
        return True   # не первый заказ
    # два открытых неоплаченных заказа — скидка за сомнение всё равно одна
    return conn.execute(
        "SELECT 1 FROM active_orders WHERE chat_id=? AND discount_type='decline_offer' AND order_id IS NOT ? "
        "AND status NOT IN ('declined', 'cancelled') LIMIT 1",
        (chat_id, order_id),
    ).fetchone() is not None


def decline_discount_allowed(chat_id: int, order_id: str | None) -> bool:
    """Скидка за сомнение (10 %) — только на первый заказ клиента (issues.md #63): нет другого
    оплаченного заказа и нет другого открытого заказа, который её уже получил. Неоплаченный
    брошенный заказ в истории её не расходует."""
    conn = _connect()
    try:
        return not _decline_discount_blocked(conn, chat_id, order_id)
    finally:
        conn.close()


def reserve_decline_discount(chat_id: int, order_id: str | None) -> bool:
    """Атомарно: проверка decline_discount_allowed и запись discount_type='decline_offer' в строку
    заказа под одной блокировкой записи — два открытых заказа (в том числе у разных персон, в
    разных процессах) не получат её оба. False — скидка не положена."""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if _decline_discount_blocked(conn, chat_id, order_id):
            conn.rollback()
            return False
        if order_id:
            conn.execute("UPDATE active_orders SET discount_type='decline_offer' WHERE order_id=?", (order_id,))
        conn.commit()
        return True
    finally:
        conn.close()


# ---- Рекомендации и кредиты рекомендателю (issues.md #63) -------------------------------------

def is_known_client(chat_id: int) -> bool:
    """Писал ли этот человек когда-нибудь Ирине или Альберту."""
    conn = _connect()
    try:
        return bool(conn.execute("SELECT 1 FROM sessions WHERE chat_id=? LIMIT 1", (chat_id,)).fetchone()
                    or conn.execute("SELECT 1 FROM orders WHERE chat_id=? LIMIT 1", (chat_id,)).fetchone())
    finally:
        conn.close()


def find_client_by_username(username: str) -> int | None:
    """chat_id клиента с этим Telegram-ником (без «@», регистр не важен) — только если такой
    клиент ровно один. Ник ищется по tg_username, а не по client_username (там бывает имя)."""
    name = (username or "").strip().lstrip("@").lower()
    if not name:
        return None
    conn = _connect()
    try:
        rows = conn.execute("SELECT DISTINCT chat_id FROM sessions WHERE tg_username=?", (name,)).fetchall()
        return rows[0][0] if len(rows) == 1 else None
    finally:
        conn.close()


def _referral_row(conn: sqlite3.Connection, where: str, params: tuple) -> dict | None:
    cur = conn.execute(f"SELECT * FROM referrals WHERE {where}", params)
    row = cur.fetchone()
    return dict(zip([c[0] for c in cur.description], row)) if row else None


def get_referral(referred_chat_id: int) -> dict | None:
    conn = _connect()
    try:
        return _referral_row(conn, "referred_chat_id=?", (referred_chat_id,))
    finally:
        conn.close()


def record_referral(referred_chat_id: int, order_id: str | None, text: str | None,
                    referrer_chat_id: int | None, matched_by: str | None, amount: int) -> dict:
    """Записывает, кто порекомендовал клиента referred_chat_id. Один рекомендатель на клиента:
    уже сопоставленную запись не меняет; несопоставленную (только имя) — дополняет, когда
    позже придут ник или контакт. Решает, положен ли рекомендателю кредит:
      unmatched  — точного совпадения нет, кредита нет (текст сохраняется для учёта);
      ineligible — сам себя, или клиент уже заказывал у нас раньше (он не «новый»);
      pending    — кредит будет заработан, когда приведённый клиент оплатит заказ.
    Возвращает итоговую строку."""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = _referral_row(conn, "referred_chat_id=?", (referred_chat_id,))
        if existing and existing["referrer_chat_id"] is not None:
            conn.rollback()
            return existing
        order_id = (existing or {}).get("referred_order_id") or order_id
        text = text or (existing or {}).get("referral_text")
        note = None
        if referrer_chat_id is None:
            state = "unmatched"
        elif referrer_chat_id == referred_chat_id:
            state, note = "ineligible", "клиент указал сам себя"
        elif _has_paid_order(conn, referred_chat_id, order_id):
            state, note = "ineligible", "клиент уже заказывал раньше — не новый"
        else:
            state = "pending"
        if existing:
            conn.execute(
                "UPDATE referrals SET referred_order_id=?, referral_text=?, referrer_chat_id=?, matched_by=?, "
                "amount=?, state=?, note=?, updated_at=? WHERE id=?",
                (order_id, text, referrer_chat_id, matched_by, amount, state, note, now, existing["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO referrals (referred_chat_id, referred_order_id, referral_text, referrer_chat_id, "
                "matched_by, amount, state, note, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (referred_chat_id, order_id, text, referrer_chat_id, matched_by, amount, state, note, now, now),
            )
        row = _referral_row(conn, "referred_chat_id=?", (referred_chat_id,))
        conn.commit()
        return row
    finally:
        conn.close()


def _earned_credit_ids(conn: sqlite3.Connection, referrer_chat_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT id, referred_chat_id FROM referrals WHERE referrer_chat_id=? AND state='pending' ORDER BY id",
        (referrer_chat_id,),
    ).fetchall()
    return [rid for rid, referred in rows
            if _has_paid_order(conn, referred) and not _payment_not_found(conn, referred)]


def available_referral_credits(referrer_chat_id: int) -> int:
    """Сколько заработанных и ещё не использованных кредитов у рекомендателя."""
    conn = _connect()
    try:
        return len(_earned_credit_ids(conn, referrer_chat_id))
    finally:
        conn.close()


def referral_credit_on_order(order_id: str | None) -> int:
    """Сумма кредита, уже списанного на этот заказ (0 — нет)."""
    if not order_id:
        return 0
    conn = _connect()
    try:
        row = conn.execute("SELECT amount FROM referrals WHERE used_on_order_id=? AND state='used' LIMIT 1",
                           (order_id,)).fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def reserve_referral_credit(referrer_chat_id: int, order_id: str | None) -> int:
    """Списывает один заработанный кредит на заказ order_id и возвращает его сумму (0 — нечего
    списать). Проверка и запись — под одной блокировкой: два заказа не получат один кредит.
    На один заказ — не больше одного кредита; повторный вызов для того же заказа вернёт тот же."""
    if not order_id:
        return 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT amount FROM referrals WHERE used_on_order_id=? AND state='used' LIMIT 1",
                           (order_id,)).fetchone()
        if row:
            conn.rollback()
            return row[0]
        ids = _earned_credit_ids(conn, referrer_chat_id)
        if not ids:
            conn.rollback()
            return 0
        conn.execute("UPDATE referrals SET state='used', used_on_order_id=?, used_at=?, updated_at=? WHERE id=?",
                     (order_id, now, now, ids[0]))
        amount = conn.execute("SELECT amount FROM referrals WHERE id=?", (ids[0],)).fetchone()[0]
        conn.commit()
        return amount
    finally:
        conn.close()


def release_referral_credit(order_id: str | None) -> bool:
    """Возвращает кредит, списанный на заказ, который не состоится (отказ по теме)."""
    if not order_id:
        return False
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE referrals SET state='pending', used_on_order_id=NULL, used_at=NULL, updated_at=? "
            "WHERE used_on_order_id=? AND state='used'",
            (time.strftime("%Y-%m-%d %H:%M:%S"), order_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_referrals() -> list[dict]:
    """Все рекомендации с вычисленным состоянием кредита — для вкладки «Рефералы» в Таблице.
    credit: 'ждёт оплаты' / 'заработан' / 'использован' / 'нет'."""
    conn = _connect()
    try:
        cur = conn.execute("SELECT * FROM referrals ORDER BY id")
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        names = {}
        for chat_id, name in conn.execute(
                "SELECT chat_id, COALESCE(tg_username, client_username) FROM sessions").fetchall():
            if name and chat_id not in names:
                names[chat_id] = name
        for r in rows:
            if r["state"] == "used":
                r["credit"] = "использован"
            elif r["state"] == "pending":
                paid = _has_paid_order(conn, r["referred_chat_id"]) and not _payment_not_found(conn, r["referred_chat_id"])
                r["credit"] = "заработан" if paid else "ждёт оплаты"
            else:
                r["credit"] = "нет"
            r["referred_name"] = names.get(r["referred_chat_id"])
            r["referrer_name"] = names.get(r["referrer_chat_id"]) if r["referrer_chat_id"] else None
        return rows
    finally:
        conn.close()


def tag_uploaded_file(path: str, order_id: str, persona: str, chat_id: int) -> None:
    """Файл клиента относится к заказу, который был в фокусе, когда файл пришёл (issues.md #36)."""
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO order_files (path, order_id, persona, chat_id, added_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET order_id=excluded.order_id",
            (str(path), order_id, persona, chat_id, time.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    finally:
        conn.close()


def queue_files_for_writer(paths: list[str], waiting: bool = True) -> None:
    """Поставить файлы в очередь исполнителю или снять с неё (issues.md #101)."""
    conn = _connect()
    try:
        conn.executemany("UPDATE order_files SET send_to_writer=? WHERE path=?", [(int(waiting), str(p)) for p in paths])
        conn.commit()
    finally:
        conn.close()


def files_for_writers() -> dict[str, list[str]]:
    """{order_id: [пути]} — файлы, о которых исполнитель ещё не знает."""
    conn = _connect()
    try:
        out: dict[str, list[str]] = {}
        for order_id, path in conn.execute("SELECT order_id, path FROM order_files WHERE send_to_writer=1 ORDER BY added_at, path"):
            out.setdefault(order_id, []).append(path)
        return out
    finally:
        conn.close()


def file_order_tags(persona: str, chat_id: int) -> dict[str, str]:
    """{путь файла: order_id} для всех помеченных файлов чата."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT path, order_id FROM order_files WHERE persona=? AND chat_id=?", (persona, chat_id)
        ).fetchall()
        return {p: o for p, o in rows}
    finally:
        conn.close()


def _orders_where(where: str, params: tuple = (), order_by: str = "persona, chat_id, COALESCE(created_at, ''), order_id") -> list[dict]:
    """Открытые заказы по условию на active_orders — каждый как get_order (с полями чата)."""
    conn = _connect()
    try:
        ids = [r[0] for r in conn.execute(
            f"SELECT order_id FROM active_orders WHERE {where} ORDER BY {order_by}", params
        ).fetchall()]
    finally:
        conn.close()
    return [o for o in (get_order(i) for i in ids) if o is not None]


def _chats_where(where: str, params: tuple = ()) -> list[dict]:
    """Чаты по условию на sessions — каждый как get_session (заказ в фокусе) + persona/chat_id."""
    conn = _connect()
    try:
        rows = conn.execute(
            f"SELECT persona, chat_id FROM sessions WHERE {where} ORDER BY persona, chat_id", params
        ).fetchall()
    finally:
        conn.close()
    return [get_session(p, c) | {"persona": p, "chat_id": c} for p, c in rows]


def list_sessions_by_status(persona: str, statuses: list[str]) -> list[dict]:
    """Заказы персоны в этих стадиях — по одному dict'у на заказ (у чата их может быть несколько)."""
    placeholders = ",".join("?" for _ in statuses)
    return _orders_where(f"persona=? AND status IN ({placeholders})", (persona, *statuses))


def list_orders_in_work(persona: str) -> list[dict]:
    """Оплаченные заказы персоны, по которым ещё идёт работа, взятые и свободные (briefs.write_due)."""
    return _orders_where("persona=? AND status IN ('in_progress','revision_requested','revision_in_progress')", (persona,))


def open_order_names() -> list[dict]:
    """Из чего складывается имя каждого открытого заказа (briefs.title): без переписки и чатов."""
    conn = _connect()
    try:
        rows = conn.execute("SELECT order_id, collected, brief FROM active_orders "
                            "WHERE status NOT IN ('completed', 'cancelled', 'declined')").fetchall()
        return [{"order_id": o, "collected": json.loads(c or "{}"), "brief": json.loads(b or "{}")} for o, c, b in rows]
    finally:
        conn.close()


def list_unbroadcast_orders() -> list[dict]:
    """Orders across all personas that just entered in_progress and haven't been
    announced to the control bot's subscribers yet."""
    return _orders_where("status='in_progress' AND broadcast_sent=0")


def list_pending_declines() -> list[dict]:
    """Персона отказала клиенту по технической теме (decline_order), а админы ещё не получили
    уведомление — см. control_bot._notify_declines."""
    return _orders_where("status='declined' AND decline_notified=0")


def list_in_progress_orders() -> list[dict]:
    """Все заказы в работе (оплачены, ещё не сданы), across всех персон — сканирует
    control_bot._notify_deadline_reminders на приближение/просрочку срока сдачи."""
    return _orders_where("status='in_progress'")


def list_stalled_quotes_and_invoices() -> list[dict]:
    """Клиенты, которым названа цена/предложена скидка, или которым уже
    отправлены реквизиты на (пред)оплату — но которые дальше молчат. Раньше
    единственной видимостью для админа была ручная проверка Google Таблицы
    (issues.md #14); scheduler.check_silence следит за тем же набором
    статусов для автонапоминания клиенту, здесь — та же выборка, но для
    админского дашборда (control_bot.py, категория 'stalled'), independent от
    того, ушло ли уже это напоминание."""
    return _orders_where("status IN ('quoted','discount_offered','awaiting_prepayment','awaiting_final_payment')")


def list_unclaimed_orders() -> list[dict]:
    """ORDER BY делает порядок детерминированным между вызовами — на него
    полагается постраничная навигация в control_bot.py (индекс элемента на
    странице должен указывать на тот же заказ и при повторном запросе)."""
    return _orders_where("status='in_progress' AND claimed_by IS NULL")


def list_claimed_orders(telegram_id: int) -> list[dict]:
    """Все ещё не завершённые заказы, взятые этим исполнителем/админом — дашборд
    /myorders в control_bot.py (может быть несколько сразу)."""
    return _orders_where("claimed_by=? AND status NOT IN ('completed', 'cancelled', 'declined')", (telegram_id,))


def list_active_orders() -> list[dict]:
    """Все заказы в работе у кого-либо, по всем персонам — админский дашборд
    /active в control_bot.py (в отличие от list_unclaimed_orders — свободные —
    и list_claimed_orders — только свои). Включая заказы на правках — раньше их
    админ не видел нигде (issues.md #28); статус виден в карточке."""
    return _orders_where(
        "status IN ('in_progress','revision_requested','revision_in_progress') AND claimed_by IS NOT NULL"
    )


def list_release_requests() -> list[dict]:
    """Заказы, от которых исполнитель попросил его освободить, — от старых запросов к новым
    (очередь «📥 Ждут решения» в control_bot.py, issues.md #40)."""
    return _orders_where("release_requested_at IS NOT NULL AND claimed_by IS NOT NULL",
                         order_by="release_requested_at, order_id")


def list_orders_with_price() -> list[dict]:
    """Все оформленные (save_order) заказы с уже назначенной ценой — основа для кассы
    (control_bot._sync_cash_register). Фильтрация «есть непогашенный остаток» делается в
    Python (_client_due/_writer_due), чтобы не дублировать в SQL бизнес-логику стадий заказа."""
    return _orders_where("saved=1 AND price IS NOT NULL")


def list_pending_corrections() -> list[dict]:
    """Correction requests the control bot hasn't relayed to the claiming worker yet.
    Urgent ones first, then oldest first — mostly matters within a single poll tick
    when several corrections are pending at once."""
    return _orders_where("status='revision_requested' AND correction_notified=0",
                         order_by="correction_urgent DESC, correction_requested_at ASC")


def list_pending_deliverable_reviews() -> list[dict]:
    """Работа сдана через /deliver, но админ ещё не получил уведомление на
    проверку (см. control_bot.py /deliver, approve_delivery, reject_delivery)."""
    return _orders_where("delivered_at IS NOT NULL AND deliverable_approved=0 AND deliverable_review_notified=0")


def list_open_deliverable_reviews() -> list[dict]:
    """Та же выборка, что list_pending_deliverable_reviews, но без фильтра по
    deliverable_review_notified — «ещё ждёт решения админа» вообще, а не
    «карточка ещё не отправлена» (дашборд /reviews, в отличие от разового
    пуша). Совпадает с условием, которое проверяет _apply_approve_deliverable
    перед тем как принять решение."""
    return _orders_where("delivered_at IS NOT NULL AND deliverable_approved=0")


def list_pending_reply_reviews() -> list[dict]:
    """Ответ на правки сдан через /reply, но админ ещё не получил уведомление на
    проверку (тот же принцип, что list_pending_deliverable_reviews)."""
    return _orders_where("worker_replied_at IS NOT NULL AND worker_reply_approved=0 AND worker_reply_review_notified=0")


def list_open_reply_reviews() -> list[dict]:
    """Та же выборка, что list_pending_reply_reviews, но без фильтра по
    worker_reply_review_notified — см. list_open_deliverable_reviews."""
    return _orders_where("worker_replied_at IS NOT NULL AND worker_reply_approved=0")


def list_pending_payment_reviews() -> list[dict]:
    """Клиент заявил, что перевёл деньги (ручная оплата) — админы ещё не
    получили уведомление на проверку."""
    return _orders_where("payment_claim_at IS NOT NULL AND payment_claim_notified=0")


def list_pending_escalations() -> list[dict]:
    """Escalations the control bot hasn't notified the admins about yet — по чату (пауза
    глушит весь чат), с заказом в фокусе."""
    return _chats_where("escalated_at IS NOT NULL AND escalation_notified=0")


def list_active_escalations() -> list[dict]:
    """Все чаты, сейчас стоящие на паузе — AI-эскалации, ручной /pause и
    /pause_payment (тот же механизм, см. control_bot.py _apply_pause_payment)
    — независимо от escalation_notified, которое отслеживает только сам факт
    пуша, а не то, решён ли вопрос. /resume и /resume_payment всегда сбрасывают
    paused вместе с остальными полями эскалации, так что paused=1 — верный
    признак «ещё не решено» (дашборд /escalations)."""
    return _chats_where("paused=1")


def list_unalerted_client_send_failures(min_failures: int) -> list[dict]:
    """Заказы, где планировщик персоны уже min_failures раз подряд не смог что-то
    отправить клиенту, а админы об этом ещё не знают (issues.md #26)."""
    return _orders_where("client_send_failures>=? AND client_send_alerted=0", (min_failures,))


def list_pending_payment_pause_notices(persona: str) -> list[dict]:
    """/pause_payment был вызван админом — этот персональный аккаунт ещё не
    попросил клиента уточнить оплату."""
    return _orders_where("persona=? AND payment_pause_client_pending=1", (persona,))


def list_pending_payment_resume_notices(persona: str) -> list[dict]:
    """/resume_payment был вызван админом — этот персональный аккаунт ещё не
    сообщил клиенту, что оплата нашлась."""
    return _orders_where("persona=? AND payment_resume_client_pending=1", (persona,))


def list_resumed_chats(persona: str) -> list[int]:
    """Чаты, где админ включил бота, а клиент ещё ждёт обещанного ответа (agent.RESUMED, issues.md #89)."""
    return [s["chat_id"] for s in _chats_where("persona=? AND paused=0 AND escalation_source='resumed'", (persona,))]


def list_pending_manual_nudges(persona: str) -> list[dict]:
    """Админ нажал «📨 Напомнить клиенту» — этот персональный аккаунт ещё не отправил
    напоминание (issues.md #40, шаг 6)."""
    return _orders_where("persona=? AND manual_nudge_requested_at IS NOT NULL", (persona,))


def request_manual_nudge(order_id: str, telegram_id: int) -> bool:
    """Поставить ручное напоминание клиенту в очередь планировщика персоны. Атомарно: если
    два админа подтвердили одновременно, в очередь попадёт одно. False — запрос уже стоит
    или напоминание уже было."""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE active_orders SET manual_nudge_requested_at=?, manual_nudge_by=?, "
            "row_version=row_version+1, row_written_by=?, row_written_at=? "
            "WHERE order_id=? AND manual_nudge_requested_at IS NULL AND manual_nudge_at IS NULL",
            (now, telegram_id, _writer_name(), now, order_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_pending_worker_replies(persona: str) -> list[dict]:
    """Worker replies to a correction, approved by an admin and not yet relayed
    to the client by this persona's scheduler."""
    return _orders_where("persona=? AND worker_replied_at IS NOT NULL AND worker_reply_approved=1", (persona,))


def claim_order(order_id: str, telegram_id: int) -> bool:
    """Atomically claim an order. Returns True if this call won the claim. Закрытый заказ не взять (issues.md #135)."""
    conn = _connect()
    try:
        # row_version растёт и здесь: иначе claim, сделанный, пока у персоны идёт ход
        # по этому чату, остался бы невидим для проверки в save_session (issues.md #20).
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute(
            "UPDATE active_orders SET claimed_by=?, claimed_at=?, row_version=row_version+1, "
            "row_written_by=?, row_written_at=? "
            "WHERE order_id=? AND claimed_by IS NULL AND status NOT IN ('completed', 'cancelled', 'declined')",
            (telegram_id, now, _writer_name(), now, order_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_subscribers() -> list[int]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT telegram_id FROM subscribers WHERE subscribed=1").fetchall()
        return [telegram_id for (telegram_id,) in rows]
    finally:
        conn.close()


def get_subscribed(telegram_id: int) -> bool | None:
    """Подписан ли человек на оповещения о новых заказах; None — записи ещё нет
    (ни разу не нажимал /start и не переключал в «⚙️ Настройки»)."""
    conn = _connect()
    try:
        row = conn.execute("SELECT subscribed FROM subscribers WHERE telegram_id=?", (telegram_id,)).fetchone()
        return None if row is None else bool(row[0])
    finally:
        conn.close()


def set_subscribed(telegram_id: int, subscribed: bool) -> None:
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO subscribers (telegram_id, subscribed, added_at)
            VALUES (?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET subscribed=excluded.subscribed
            """,
            (telegram_id, 1 if subscribed else 0, time.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    finally:
        conn.close()


def add_staff(telegram_id: int, username: str | None, role: str, added_by: int) -> None:
    """Роль команды, добавленная динамически (см. control_bot.py /add_writer) —
    в дополнение к ADMIN_TELEGRAM_IDS/WORKER_TELEGRAM_IDS из .env, не вместо них."""
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO staff (telegram_id, username, role, added_by, added_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET username=excluded.username, role=excluded.role
            """,
            (telegram_id, username, role, added_by, time.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    finally:
        conn.close()


def list_staff(role: str | None = None) -> list[dict]:
    conn = _connect()
    try:
        if role:
            rows = conn.execute("SELECT telegram_id, username, role FROM staff WHERE role=?", (role,)).fetchall()
        else:
            rows = conn.execute("SELECT telegram_id, username, role FROM staff").fetchall()
        return [{"telegram_id": r[0], "username": r[1], "role": r[2]} for r in rows]
    finally:
        conn.close()


def remove_staff(telegram_id: int) -> bool:
    """Убирает динамически добавленного (см. add_staff/control_bot.py /add_writer)
    члена команды. Не затрагивает ADMIN_TELEGRAM_IDS/WORKER_TELEGRAM_IDS из .env —
    те снимаются только вручную там же. Возвращает True, если такая запись была."""
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM staff WHERE telegram_id=?", (telegram_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_pending_admin_input(telegram_id: int, kind: str, order_id: str | None = None,
                            payload: dict | None = None) -> None:
    """Персистентная замена прежним in-memory-словарям в control_bot.py — переживает
    рестарт бота между «пришлите причину/файл/username» и ответом админа (issues.md #6).
    payload — произвольные данные шага (сейчас: черновик сдачи работы исполнителем),
    перезаписывается вместе со строкой."""
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO pending_admin_input (telegram_id, kind, order_id, created_at, payload)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                kind=excluded.kind, order_id=excluded.order_id, created_at=excluded.created_at,
                payload=excluded.payload
            """,
            (telegram_id, kind, order_id, time.strftime("%Y-%m-%d %H:%M:%S"),
             json.dumps(payload) if payload is not None else None),
        )
        conn.commit()
    finally:
        conn.close()


def get_pending_admin_input(telegram_id: int) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT kind, order_id, payload FROM pending_admin_input WHERE telegram_id=?", (telegram_id,)
        ).fetchone()
        if row is None:
            return None
        return {"kind": row[0], "order_id": row[1], "payload": json.loads(row[2]) if row[2] else None}
    finally:
        conn.close()


def update_pending_admin_payload(telegram_id: int, payload: dict | None) -> bool:
    """Меняет только payload уже открытого шага (kind/order_id не трогает). False,
    если шага нет — например, его успели отменить, пока шёл долгий download."""
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE pending_admin_input SET payload=? WHERE telegram_id=?",
            (json.dumps(payload) if payload is not None else None, telegram_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def clear_pending_admin_input(telegram_id: int) -> None:
    conn = _connect()
    try:
        conn.execute("DELETE FROM pending_admin_input WHERE telegram_id=?", (telegram_id,))
        conn.commit()
    finally:
        conn.close()


def sheet_rows(persona: str) -> list[dict]:
    """Оформленные заказы и то, какими они последний раз попали в Google Таблицу."""
    names = ("order_id", "chat_id", "status", "price", "collected", "sheet_synced")
    rows = _query(f"SELECT {', '.join(names)} FROM active_orders WHERE persona=? AND saved=1 ORDER BY order_id", (persona,))
    return [{**(row := dict(zip(names, r))), "collected": json.loads(row["collected"] or "{}")} for r in rows]


def set_sheet_synced(order_id: str, state: str) -> None:
    _execute("UPDATE active_orders SET sheet_synced=? WHERE order_id=?", (state, order_id))


def record_sheet_sync_result(ok: bool, error: str | None = None) -> None:
    conn = _connect()
    try:
        conn.execute("INSERT OR IGNORE INTO sheet_sync_state (id) VALUES (1)")
        if ok:
            conn.execute(
                "UPDATE sheet_sync_state SET last_success_at=?, consecutive_failures=0, "
                "last_error=NULL, admin_alerted=0 WHERE id=1",
                (time.strftime("%Y-%m-%d %H:%M:%S"),),
            )
        else:
            conn.execute(
                "UPDATE sheet_sync_state SET last_failure_at=?, "
                "consecutive_failures=consecutive_failures+1, last_error=? WHERE id=1",
                (time.strftime("%Y-%m-%d %H:%M:%S"), str(error) if error else None),
            )
        conn.commit()
    finally:
        conn.close()


def get_sheet_sync_state() -> dict:
    conn = _connect()
    try:
        conn.execute("INSERT OR IGNORE INTO sheet_sync_state (id) VALUES (1)")
        conn.commit()
        row = conn.execute(
            "SELECT last_success_at, last_failure_at, consecutive_failures, last_error, admin_alerted "
            "FROM sheet_sync_state WHERE id=1"
        ).fetchone()
        return {
            "last_success_at": row[0],
            "last_failure_at": row[1],
            "consecutive_failures": row[2],
            "last_error": row[3],
            "admin_alerted": bool(row[4]),
        }
    finally:
        conn.close()


def mark_sheet_sync_alerted() -> None:
    conn = _connect()
    try:
        conn.execute("UPDATE sheet_sync_state SET admin_alerted=1 WHERE id=1")
        conn.commit()
    finally:
        conn.close()


# ---- Очередь чата (issues.md #113) ----------------------------------------------------------------
_EVENT_COLUMNS = "id, persona, chat_id, kind, payload, tg_id, seen, created_at"


def _query(sql: str, params: tuple = ()) -> list[tuple]:
    conn = _connect()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _execute(sql: str, params: tuple = ()) -> int:
    conn = _connect()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def _event(row: tuple) -> dict:
    return {**dict(zip(_EVENT_COLUMNS.split(", "), row)), "payload": json.loads(row[4])}


def add_event(persona: str, chat_id: int, kind: str, payload: dict | None = None, tg_id: int | None = None) -> bool:
    """False — это сообщение Telegram уже в очереди."""
    return _execute("INSERT OR IGNORE INTO events (persona, chat_id, kind, payload, tg_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (persona, chat_id, kind, json.dumps(payload or {}, ensure_ascii=False), tg_id, time.time())) > 0


def open_events(persona: str, chat_id: int) -> list[dict]:
    return [_event(r) for r in _query(f"SELECT {_EVENT_COLUMNS} FROM events WHERE persona=? AND chat_id=? AND closed_at IS NULL "
                                      "ORDER BY id", (persona, chat_id))]


def message_event(persona: str, chat_id: int, tg_id: int) -> tuple[dict, bool] | None:
    """(событие, открыто ли) по номеру сообщения Telegram."""
    rows = _query(f"SELECT {_EVENT_COLUMNS}, closed_at FROM events WHERE persona=? AND chat_id=? AND kind='message' AND tg_id=?",
                  (persona, chat_id, tg_id))
    return (_event(rows[0][:-1]), rows[0][-1] is None) if rows else None


def set_event_payload(event_id: int, payload: dict) -> None:
    _execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), event_id))


def mark_events_seen(ids) -> None:
    _execute(f"UPDATE events SET seen=1 WHERE id IN ({', '.join('?' * len(ids))})", tuple(ids))


def close_events(ids) -> None:
    _execute(f"UPDATE events SET closed_at=? WHERE closed_at IS NULL AND id IN ({', '.join('?' * len(ids))})", (time.time(), *ids))


def chats_with_open_events(persona: str) -> list[dict]:
    """Чаты с неотвеченным: на паузе ли, есть ли не записанное в переписку, когда пришли первое и последнее сообщения."""
    names = ("chat_id", "paused", "unseen", "first", "last")
    return [dict(zip(names, r)) for r in _query(
        "SELECT e.chat_id, COALESCE(MAX(s.paused), 0), SUM(e.seen=0 AND e.kind IN ('message', 'edit')), "
        "MIN(CASE WHEN e.kind IN ('message', 'edit') THEN e.created_at END), MAX(CASE WHEN e.kind IN ('message', 'edit') THEN e.created_at END) "
        "FROM events e LEFT JOIN sessions s ON s.persona=e.persona AND s.chat_id=e.chat_id "
        "WHERE e.persona=? AND e.closed_at IS NULL GROUP BY e.chat_id", (persona,))]


def has_events(persona: str, chat_id: int) -> bool:
    return bool(_query("SELECT 1 FROM events WHERE persona=? AND chat_id=? LIMIT 1", (persona, chat_id)))


def prune_events(days: int = 60) -> None:
    _execute("DELETE FROM events WHERE closed_at IS NOT NULL AND closed_at<?", (time.time() - days * 86400,))


# ---- Ответы клиентам (issues.md #125) --------------------------------------------------------------
_OUTGOING_COLUMNS = "id, persona, chat_id, text, send_id, events, created_at, tg_id"


def _outgoing_where(where: str, params: tuple) -> list[dict]:
    rows = _query(f"SELECT {_OUTGOING_COLUMNS} FROM outgoing WHERE {where} ORDER BY id", params)
    return [{**(row := dict(zip(_OUTGOING_COLUMNS.split(", "), r))), "events": json.loads(row["events"])} for r in rows]


def add_outgoing(persona: str, chat_id: int, text: str, events) -> dict:
    send_id = secrets.randbits(62) + 1
    _execute("INSERT INTO outgoing (persona, chat_id, text, send_id, events, created_at) VALUES (?, ?, ?, ?, ?, ?)",
             (persona, chat_id, text, send_id, json.dumps(sorted(events)), time.time()))
    return _outgoing_where("send_id=?", (send_id,))[0]


def waiting_outgoing(persona: str, chat_id: int | None = None) -> list[dict]:
    """Записаны, но не отмечены отправленными."""
    return _outgoing_where("persona=? AND sent_at IS NULL AND dropped_at IS NULL" + (" AND chat_id=?" if chat_id is not None else ""),
                           (persona,) if chat_id is None else (persona, chat_id))


def recent_outgoing(persona: str, chat_id: int, hours: int = 24) -> list[dict]:
    """Ответы, чьё сообщение ещё может прийти событием: записанные или ушедшие за hours и все, что ещё ждут отправки."""
    since = time.time() - hours * 3600
    return _outgoing_where("persona=? AND chat_id=? AND dropped_at IS NULL AND (created_at>? OR sent_at IS NULL OR sent_at>?)",
                           (persona, chat_id, since, since))


def _edit_messages(persona: str, chat_id: int, edit) -> None:
    """Поправить переписку в базе, не трогая остального. edit меняет список на месте. Только внутри transaction()."""
    conn = _connect()
    try:
        row = conn.execute("SELECT messages FROM sessions WHERE persona=? AND chat_id=?", (persona, chat_id)).fetchone()
        if row:
            messages = json.loads(row[0])
            edit(messages)
            conn.execute("UPDATE sessions SET messages=?, row_version=row_version+1, row_written_by=?, row_written_at=? "
                         "WHERE persona=? AND chat_id=?", (json.dumps(messages, ensure_ascii=False), _writer_name(),
                                                           time.strftime("%Y-%m-%d %H:%M:%S"), persona, chat_id))
            conn.commit()
    finally:
        conn.close()


def outgoing_sent(row: dict, tg_id: int | None) -> None:
    """Ответ у клиента: отметить и записать его номер в Telegram в переписку (по нему узнаём, на что клиент ответил)."""
    def number(messages):
        for m in messages:
            if m.get("out") == row["id"] and tg_id is not None:
                m["tg_id"] = tg_id
    with transaction():
        if _execute("UPDATE outgoing SET sent_at=?, tg_id=? WHERE id=? AND sent_at IS NULL", (time.time(), tg_id, row["id"])):
            _edit_messages(row["persona"], row["chat_id"], number)


def drop_outgoing(row: dict) -> None:
    """Не отправлять: чат взял человек. Из переписки ответ уходит, а то, на что он отвечал, снова открыто."""
    def remove(messages):
        messages[:] = [m for m in messages if m.get("out") != row["id"]]
    with transaction():
        if _execute("UPDATE outgoing SET dropped_at=? WHERE id=? AND sent_at IS NULL AND dropped_at IS NULL", (time.time(), row["id"])):
            _edit_messages(row["persona"], row["chat_id"], remove)
            _execute(f"UPDATE events SET closed_at=NULL WHERE id IN ({', '.join('?' * len(row['events']))})", tuple(row["events"]))


def prune_outgoing(days: int = 30) -> None:
    _execute("DELETE FROM outgoing WHERE COALESCE(sent_at, dropped_at)<?", (time.time() - days * 86400,))


# ---- Заявленные переводы (issues.md #113) ----------------------------------------------------------
_PAYMENT_COLUMNS = ("id, persona, chat_id, orders, words, receipts, hint, claimed_at, decision, amount, decided_by, decided_at, "
                    "applied_at, notify_count, last_notified_at, muted, cards")
_PAYMENT_JSON = ("orders", "receipts", "cards")


def _payments_where(where: str, params: tuple = ()) -> list[dict]:
    out = []
    for r in _query(f"SELECT {_PAYMENT_COLUMNS} FROM payments WHERE {where} ORDER BY id", params):
        row = dict(zip(_PAYMENT_COLUMNS.split(", "), r))
        out.append({**row, **{k: json.loads(row[k]) for k in _PAYMENT_JSON}})
    return out


def add_payment(persona: str, chat_id: int, orders: list[dict], words: str, receipts: list[str], hint: str) -> int:
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO payments (persona, chat_id, orders, words, receipts, hint, claimed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (persona, chat_id, json.dumps(orders), words, json.dumps(receipts, ensure_ascii=False), hint,
             time.strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_payment(payment_id: int) -> dict | None:
    return next(iter(_payments_where("id=?", (payment_id,))), None)


def chat_payments(persona: str, chat_id: int) -> list[dict]:
    return _payments_where("persona=? AND chat_id=?", (persona, chat_id))


def open_payments() -> list[dict]:
    """Ждут решения админа."""
    return _payments_where("decision IS NULL")


def payments_to_apply(persona: str) -> list[dict]:
    return _payments_where("persona=? AND decision IS NOT NULL AND applied_at IS NULL", (persona,))


def update_payment(payment_id: int, **fields) -> None:
    allowed = {"orders", "words", "receipts", "hint", "notify_count", "last_notified_at", "muted", "cards"}
    if set(fields) - allowed:
        raise TypeError(f"update_payment(): {set(fields) - allowed}")
    values = [json.dumps(v, ensure_ascii=False) if k in _PAYMENT_JSON else v for k, v in fields.items()]
    _execute(f"UPDATE payments SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*values, payment_id))


def decide_payment(payment_id: int, decision: str, admin_id: int, amount: int | None = None) -> bool:
    """False — уже решено: второй админ или второе нажатие ничего не меняют."""
    return _execute("UPDATE payments SET decision=?, amount=?, decided_by=?, decided_at=? WHERE id=? AND decision IS NULL",
                    (decision, amount, admin_id, time.strftime("%Y-%m-%d %H:%M:%S"), payment_id)) > 0


def _applied(table: str, kind: str, row: dict, tell_client: bool) -> None:
    """Решение выполнено, а клиенту об этом надо сказать — одной транзакцией."""
    conn = _connect()
    try:
        done = conn.execute(f"UPDATE {table} SET applied_at=? WHERE id=? AND applied_at IS NULL",
                            (time.strftime("%Y-%m-%d %H:%M:%S"), row["id"])).rowcount
        if done and tell_client:
            conn.execute("INSERT INTO events (persona, chat_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                         (row["persona"], row["chat_id"], kind, json.dumps({kind: row["id"]}), time.time()))
        conn.commit()
    finally:
        conn.close()


def payment_applied(payment: dict, tell_client: bool) -> None:
    _applied("payments", "payment", payment, tell_client)


def final_payment_confirmed(order: dict) -> bool:
    """Доплату по заказу подтвердил админ кнопкой."""
    return any(p["decision"] == "yes" and {"order_id": order["order_id"], "final": True}.items() <= o.items()
               for p in chat_payments(order["persona"], order["chat_id"]) for o in p["orders"])


def same_due(a: list[dict], b: list[dict]) -> bool:
    """Одни и те же деньги: тот же заказ и та же часть (предоплата или доплата)."""
    return bool({(o["order_id"], o["final"]) for o in a} & {(o["order_id"], o["final"]) for o in b})


def arrived_before(payments: list[dict], orders: list[dict], before: int | None = None) -> int:
    """Сколько из этих денег уже пришло частями (решения «Пришла другая сумма»)."""
    return sum(p["amount"] or 0 for p in payments
               if p["decision"] == "part" and (before is None or p["id"] < before) and same_due(p["orders"], orders))


# ---- Вопросы команде (issues.md #114) --------------------------------------------------------------
_QUESTION_COLUMNS = ("id, persona, chat_id, order_id, audience, kind, text, words, payload, created_at, decision, answer, amount, "
                     "decided_by, decided_at, applied_at, notify_count, last_notified_at, muted, cards")
_QUESTION_JSON = ("payload", "cards")


def _questions_where(where: str, params: tuple = ()) -> list[dict]:
    out = []
    for r in _query(f"SELECT {_QUESTION_COLUMNS} FROM questions WHERE {where} ORDER BY id", params):
        row = dict(zip(_QUESTION_COLUMNS.split(", "), r))
        out.append({**row, **{k: json.loads(row[k]) for k in _QUESTION_JSON}})
    return out


def add_question(persona: str, chat_id: int, order_id: str | None, kind: str, text: str, words: str = "",
                 payload: dict | None = None, audience: str = "admin") -> int:
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO questions (persona, chat_id, order_id, audience, kind, text, words, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (persona, chat_id, order_id, audience, kind, text, words, json.dumps(payload or {}, ensure_ascii=False),
             time.strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_question(question_id: int) -> dict | None:
    return next(iter(_questions_where("id=?", (question_id,))), None)


def chat_questions(persona: str, chat_id: int) -> list[dict]:
    return _questions_where("persona=? AND chat_id=?", (persona, chat_id))


def open_questions(audience: str | None = None) -> list[dict]:
    return _questions_where("decision IS NULL" + (" AND audience=?" if audience else ""), (audience,) if audience else ())


def questions_to_apply(persona: str) -> list[dict]:
    return _questions_where("persona=? AND decision IS NOT NULL AND applied_at IS NULL", (persona,))


def named_prices(limit: int = 15) -> list[tuple[dict, int]]:
    """Последние цены, которые назвали админы: (детали работы, цена). Без клиента."""
    asked = _questions_where("kind='price' AND decision='price' AND amount > 0")[-limit:]
    return [(q["payload"].get("details") or {}, q["amount"]) for q in asked]


def update_question(question_id: int, **fields) -> None:
    allowed = {"text", "words", "payload", "notify_count", "last_notified_at", "muted", "cards"}
    if set(fields) - allowed:
        raise TypeError(f"update_question(): {set(fields) - allowed}")
    values = [json.dumps(v, ensure_ascii=False) if k in _QUESTION_JSON else v for k, v in fields.items()]
    _execute(f"UPDATE questions SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*values, question_id))


def decide_question(question_id: int, decision: str, by: int | None = None, answer: str | None = None,
                    amount: int | None = None, applied: bool = False) -> bool:
    """False — уже решено. applied — выполнять и рассказывать клиенту нечего."""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    return _execute("UPDATE questions SET decision=?, answer=?, amount=?, decided_by=?, decided_at=?, applied_at=? "
                    "WHERE id=? AND decision IS NULL", (decision, answer, amount, by, now, now if applied else None, question_id)) > 0


def question_applied(question: dict, tell_client: bool) -> None:
    _applied("questions", "question", question, tell_client)


def add_rule(text: str, admin_id: int) -> None:
    _execute("INSERT INTO rules (text, created_by, created_at) VALUES (?, ?, ?)", (text, admin_id, time.strftime("%Y-%m-%d %H:%M:%S")))


def rules() -> list[tuple[int, str]]:
    return [tuple(r) for r in _query("SELECT id, text FROM rules WHERE removed_at IS NULL ORDER BY id")]


def remove_rule(rule_id: int) -> None:
    _execute("UPDATE rules SET removed_at=? WHERE id=?", (time.strftime("%Y-%m-%d %H:%M:%S"), rule_id))
