import asyncio
import logging
import os
import re
import time
import uuid
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv
from telethon import Button, TelegramClient, events
from telethon.errors import InputUserDeactivatedError, MessageNotModifiedError, PeerIdInvalidError, UserIsBlockedError

# .env — до импорта модулей бота: переключатели agent (COLLECT_HANDLER и др.) читаются при импорте (issues.md #61)
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from . import agent, briefs, db, health, one_loop, sheets
from .scheduler import (CLIENT_DELIVERY_TEXT_LIMIT, READY_TEXT, DEFAULT_REVISION_REPLY_TEXT, PREVIEW_TEXT,
                        MANUAL_NUDGE_AFTER_HOURS, completion_text, files_first, manual_nudge_blocker, manual_nudge_text,
                        ready_text)
from .pricing import writer_payout
from .tg_limits import send_files, send_long_message, split_text

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

SESSIONS_DIR = Path(__file__).resolve().parent.parent / "data"
DELIVERABLES_DIR = Path(__file__).resolve().parent.parent / "data" / "deliverables"

# Как часто control-бот проверяет новые заказы/правки/эскалации/оплаты — каждый
# тик почти всегда no-op (дешёвые SELECT'ы по data/bot.db), короткий интервал
# держит задержку уведомления сотрудника/админа в пределах минуты вместо
# прежних 15 (см. также bot/scheduler.py — та же логика на стороне персоны).
SCHEDULER_INTERVAL_SECONDS = 60

# (иконка, человекочитаемая метка) на каждый статус заказа — полный список значений
# status см. в bot/agent.py (stage_instruction). Неизвестный статус просто
# показывается как есть, с нейтральной иконкой — на случай нового статуса,
# который забыли сюда добавить.
STATUS_LABELS = {
    "collecting": ("📝", "Сбор данных"),
    "quoted": ("💬", "Названа цена"),
    "discount_offered": ("🎁", "Предложена скидка"),
    "awaiting_prepayment": ("⏳", "Ждём предоплату"),
    "in_progress": ("🛠", "В работе"),
    "awaiting_final_payment": ("💳", "Ждём доплату"),
    "awaiting_final_release": ("📦", "Файлы отправляются"),
    "completed": ("✅", "Завершён"),
    "revision_requested": ("🔧", "Правки переданы исполнителю"),
    "revision_in_progress": ("🔧", "Правки в работе"),
    "declined": ("🚫", "Отказано (техническая тема)"),
    "cancelled": ("✖️", "Отменён"),   # отмена расчёта клиентом (issues.md #75) или админом (#50)
}

# Сколько элементов было на странице старой списочной навигации (до #40): кнопки
# m:it:<раздел>:<страница>:<номер>, оставшиеся в чатах, открывают ту же по счёту карточку.
MENU_PAGE_SIZE = 6


# Двухшаговые диалоги с админом (/add_writer, /remove_writer, причина «На
# доработку», файл-замена) хранятся в db.pending_admin_input, а не в памяти
# процесса — переживает рестарт control-бота между вопросом и ответом
# (issues.md #6). kind ∈ {"add_writer", "remove_writer", "reject_delivery",
# "reject_reply", "replace_delivery", "replace_reply", "submit_work", "submit_reply"}.


def _admin_ids() -> set[int]:
    raw = os.environ.get("ADMIN_TELEGRAM_IDS", "")
    ids = {int(x.strip()) for x in raw.split(",") if x.strip()}
    ids |= {s["telegram_id"] for s in db.list_staff("admin")}
    return ids


def _worker_ids() -> set[int]:
    """.env — исходный список на запуске; db.staff — те, кого добавили динамически
    через /add_writer, без правки .env и рестарта (см. также _admin_ids)."""
    raw = os.environ.get("WORKER_TELEGRAM_IDS", "")
    ids = {int(x.strip()) for x in raw.split(",") if x.strip()}
    ids |= {s["telegram_id"] for s in db.list_staff("worker")}
    return ids


def _role_for(sender_id: int) -> str | None:
    """'admin' wins if the ID is in both lists — admins can do everything a
    worker can (claim/deliver/reply) plus see client identity/money and use
    admin-only commands."""
    if sender_id in _admin_ids():
        return "admin"
    if sender_id in _worker_ids():
        return "worker"
    return None


def _is_authorized(sender_id: int) -> bool:
    return _role_for(sender_id) is not None


def _claimant(session: dict) -> int | None:
    """Кому слать уведомления по заказу: claimed_by, если этот человек ещё в команде.
    Снятый через /remove_writer (или убранный из .env) исполнитель остаётся в
    claimed_by, пока админ не сделает /reassign или /unclaim, но ни правок клиента,
    ни его файлов, ни других сообщений по заказу больше не получает (issues.md #25)."""
    claimed_by = session.get("claimed_by")
    return claimed_by if claimed_by and _is_authorized(claimed_by) else None


# Статусы, в которых у заказа есть живая работа для исполнителя — только их можно
# передать другому (/reassign) или вернуть в свободные (/unclaim).
_REASSIGNABLE_STATUSES = ("in_progress", "revision_requested", "revision_in_progress")


def _other_orders_lines(session: dict, role: str) -> list[str]:
    """У клиента несколько открытых заказов сразу (issues.md #36) — карточка говорит, какой
    это из них, чтобы команда не путала их и не удивлялась второму заказу того же клиента.
    Админу — ещё и остальные заказы (id и стадия). Один заказ — ничего, карточка как раньше."""
    if not session.get("order_id") or "persona" not in session:
        return []
    orders = db.list_chat_orders(session["persona"], session["chat_id"])
    if not agent._is_multi(orders):
        return []
    live = agent._live_orders(orders)
    shown = agent._display_orders(orders)
    lines = []
    # Сданный и оплаченный заказ на гарантии в счётчик «в работе» не входит (issues.md #46);
    # админ всё равно видит его ниже строкой со стадией «✅ Завершён».
    if len(shown) > 1 and any(o["order_id"] == session["order_id"] for o in shown):
        what = "Открытых заказов" if not agent._on_guarantee(shown[0]) else "Сданных заказов на гарантии"
        lines.append(f"🗂 {what} у клиента: {len(shown)}")
    elif role == "admin":
        lines.append("🗂 Другие заказы клиента:")
    if role == "admin":
        for o in live:
            if o["order_id"] == session["order_id"]:
                continue
            icon, label = STATUS_LABELS.get(o.get("status"), ("🔘", o.get("status")))
            lines.append(f"   • {briefs.title(o)} — {icon} {label}")
    return lines


def _chat_claimants(persona: str, chat_id: int) -> dict[int, list[str]]:
    """Исполнители, у которых в этом чате есть живая работа: {telegram_id: [order_id, ...]}.
    Пауза — на весь чат (issues.md #36), поэтому предупреждать о ней нужно всех их, а не
    только исполнителя заказа в фокусе."""
    result: dict[int, list[str]] = {}
    for order in db.list_chat_orders(persona, chat_id):
        if order.get("status") not in _REASSIGNABLE_STATUSES:
            continue
        claimant = _claimant(order)
        if claimant:
            result.setdefault(claimant, []).append(order["order_id"])
    return result
CORRECTION_NOTIFY_ALERT_AFTER = 3
# Сколько неудачных отправок клиенту подряд (scheduler._send_failed) до алерта админам.
CLIENT_SEND_ALERT_AFTER = 3


def _save(session: dict) -> None:
    """Сохраняет сессию целиком (см. agent._persist — тот же приём: всё, что не
    входит в основные messages/collected/greeted/done, уходит как есть)."""
    db.persist_session(session["persona"], session["chat_id"], session)


def _price_check_lines(collected: dict) -> list[str]:
    """Ручная сверка цены по правилам 23-28 (bot/pricing.py): бот файлы не читает, а комментарий
    calculate_price «сверьте вручную» видит только модель. Здесь — тому, кто может сверить: только
    админу (исполнитель цен не видит). Условия как у комментариев в calculate_price, только «Нет.» с
    точкой тоже считается ответом «нет» (issues.md #34)."""
    lines = []
    if briefs.said(collected.get("methodics")):
        lines.append("⚠️ Есть методичка — сверьте её требования (объём, оригинальность, структура) с ценой")
    if briefs.said(collected.get("wishes")):
        lines.append("⚠️ Есть пожелания — проверьте, не влияют ли они на цену")
    return lines


def _format_order(session: dict, role: str) -> str:
    """Карточка в уведомлении (новый, взятый, переданный заказ): то же, что в меню, но сразу с заданием. Админ видит
    клиента и деньги, исполнитель — только работу. Без Telegram-разметки: часть полей — свободный текст клиента, и
    разметка в нём могла бы что-нибудь сломать или создать поддельную ссылку. Слова клиента целиком — в «📖 Подробнее»."""
    collected = session["collected"]
    lines = _card_header(session)
    if role == "admin":
        lines.append(f"👤 {_client_label(session)}")
        if money := _money_line(session):
            lines.append(money)
    lines += _other_orders_lines(session, role) + _essence_lines(session, FULL_FIELD_CHARS, role)
    lines += _task_block(session, role)
    if files := _files_line(session):
        lines += ["", files]
    if role == "admin" and session.get("claimed_by") and _claimant(session) is None:
        lines += ["", "⚠️ Исполнитель больше не в команде — передайте заказ: 🗂 Заказы → ⚠️ Проблемные"]
    if role == "admin" and not briefs.todo(session) and (checks := _price_check_lines(collected)):    # в «Что нужно» это уже есть
        lines += ["", *checks]
    if notes := _status_notes(session):
        lines += ["", *notes]
    return _clip("\n".join(lines), CARD_TEXT_LIMIT - 300)       # запас на заголовок уведомления


def _essence_lines(session: dict, topic_chars: int, role: str = "admin") -> list[str]:
    """Полная тема (если она не вся в имени), срок и оригинальность."""
    collected, lines = session["collected"], []
    topic = str(collected.get("topic") or "").strip()
    topic = topic if role == "admin" else agent._for_writer(topic, session)
    if topic and topic.lower() != briefs.short_name(session).lower():
        lines.append(f"📝 {_clip(topic, topic_chars)}")
    if collected.get("deadline"):
        lines.append(f"⏰ {_human_deadline(collected['deadline'])}")
    if briefs.said(collected.get("originality")):
        lines.append(f"🎓 Оригинальность: {_one_line(collected['originality'], 100)}")
    return lines


def _client_words(session: dict, role: str, limit: int) -> list[str]:
    """Методичка и пожелания, как их записали со слов клиента; «нет» не показываем, исполнителю — без контактов и цены."""
    collected, lines = session["collected"], []
    if role != "admin":
        collected = {k: agent._for_writer(str(collected.get(k) or ""), session) for k in ("methodics", "wishes")}
    if methodics := briefs.said(collected.get("methodics")):
        lines.append(f"📘 Методичка: {_clip(briefs.without_file_name(methodics), limit)}")
    if wishes := briefs.said(collected.get("wishes")):
        lines.append(f"💬 Пожелания: {_clip(wishes, limit)}")
    return lines


def _task_block(session: dict, role: str) -> list[str]:
    """«Что нужно» списком; пока списка нет — слова клиента. Правки — всегда словами клиента."""
    if items := briefs.todo(session):
        lines = ["", "Что нужно:", *(f"• {i}" for i in items)]
    else:
        lines = ["", *words] if (words := _client_words(session, role, TASK_FIELD_CHARS)) else []
    return lines + _correction_block(session)


def _correction_block(session: dict, limit: int = 1500) -> list[str]:
    if session["status"] not in ("revision_requested", "revision_in_progress") or not session.get("correction_text"):
        return []
    return ["", "🔧 Клиент просит исправить:", _clip(session["correction_text"], limit)]


def _files_line(session: dict) -> str:
    files = _uploaded_files(session["persona"], session["chat_id"], session.get("order_started_at"), session.get("order_id"))
    return f"📎 Файлов от клиента: {len(files)}" if files else ""


def _more_button(key: str, order_id: str):
    """«📖 Подробнее» под уведомлением: та же карточка в разделе меню, раскрытая."""
    return Button.inline("📖 Подробнее", _fit_callback(f"m:full:{key}:0:{order_id}", f"m:cat:{key}:0"))


def _status_notes(session: dict) -> list[str]:
    """Пояснения под статусом — общие для _format_order и карточек меню (_full_card,
    _short_card). «В работе» у исполнителя без кнопки сдачи иначе выглядит как поломка —
    поясняем, что работа уже сдана и ждёт админа (или одобрена и ждёт отправки клиенту)."""
    lines = []
    if session["status"] == "in_progress" and session.get("delivered_at"):
        lines.append("✅ Сдано, одобрено — уйдёт клиенту на ближайшем тике" if session.get("deliverable_approved")
                     else "🔎 Сдано, ждёт проверки администратора")
    if session["status"] in ("revision_requested", "revision_in_progress") and session.get("worker_replied_at"):
        lines.append("✅ Ответ на правки одобрен — уйдёт клиенту на ближайшем тике" if session.get("worker_reply_approved")
                     else "🔎 Ответ на правки ждёт проверки администратора")
        if (session.get("correction_requested_at") or "") >= session["worker_replied_at"]:
            lines.append("➕ Клиент дописал правки после этого ответа — после отправки они вернутся исполнителю")
    if session.get("correction_urgent") and session["status"] in ("revision_requested", "revision_in_progress"):
        lines.append("🚨 Правки отмечены как срочные")
    if _release_pending(session):
        lines.append(RELEASE_PENDING_NOTE)
    return lines


# ── «🙅 Отказаться»: исполнитель просит снять с него заказ (issues.md #40, шаг 5) ──────
# Решает админ: «↩️ В свободные», «👉 Передать» или «✋ Оставить». До решения заказ остаётся
# за исполнителем. Запрос живёт в release_requested_at / release_reason заказа.
RELEASE_REASON_KIND = "release_reason"   # ждём от исполнителя причину отказа
RELEASE_KEEP_KIND = "release_keep"       # ждём от админа комментарий к «Оставить»
RELEASE_REASON_LIMIT = 1000
RELEASE_PENDING_NOTE = "⏳ Запрос на отказ отправлен — ждёт решения админа"
RELEASE_GONE_TEXT = "Запроса на отказ по этому заказу уже нет — его отозвали или по нему уже решили."


def _release_pending(session: dict) -> bool:
    """Есть ли живой запрос на отказ: поле заполнено, заказ всё ещё у исполнителя и в стадии,
    где его можно передать. После отправки клиенту (доплата, завершён) запрос теряет смысл."""
    return (bool(session.get("release_requested_at")) and bool(session.get("claimed_by"))
            and session.get("status") in _REASSIGNABLE_STATUSES)


def _release_stage(session: dict) -> str:
    """Где сейчас заказ — чтобы админ понимал, что именно он забирает у исполнителя."""
    status = session.get("status")
    if status == "in_progress":
        return "работа сдана, ждёт проверки" if session.get("delivered_at") else "в работе, ещё не сдана"
    if status == "revision_in_progress" and session.get("worker_replied_at"):
        return "ответ на правки ждёт проверки"
    return "правки у исполнителя"


def _uploaded_files(persona: str, chat_id: int, since: str | None = None,
                    order_id: str | None = None) -> list[str]:
    """Файлы, присланные этим клиентом методисту/боту. data/uploads/<persona>/
    <chat_id>/ не разбита по заказам физически (в отличие от DELIVERABLES_DIR,
    которая хранится под order_id) — она копится за все заказы этого чата
    подряд. Без фильтра по времени файл из уже завершённого прошлого заказа
    того же клиента продолжал бы всплывать в бродкасте/дашбордах следующего
    (issues.md #12). `since` — session['order_started_at'] вызывающей стороны;
    None (сессия ещё не проставила штамп — старые записи до этого поля) не
    фильтрует ничего, как и раньше."""
    upload_dir = agent.UPLOADS_DIR / persona / str(chat_id)
    if not upload_dir.exists():
        return []
    # С issues.md #36 у клиента может быть несколько открытых заказов сразу, и отсечка по времени
    # отдала бы исполнителю файлы параллельного заказа. Новые файлы помечены заказом, к которому
    # их отнёс ход агента (db.order_files): помеченные отдаём только своему заказу; без пометки
    # (пришли до #36) — по-старому, по времени.
    tags = db.file_order_tags(persona, chat_id) if order_id else {}
    since_epoch = time.mktime(time.strptime(since, "%Y-%m-%d %H:%M:%S")) if since else None
    files = []
    for p in upload_dir.iterdir():
        if not p.is_file():
            continue
        tagged = tags.get(str(p))
        if tagged is not None:
            if tagged == order_id:
                files.append(str(p))
            continue
        if since_epoch is not None and p.stat().st_mtime < since_epoch:
            continue
        files.append(str(p))
    return files


def _env_ids(name: str) -> set[int]:
    return {int(x.strip()) for x in os.environ.get(name, "").split(",") if x.strip()}


def _team_members() -> list[dict]:
    """Вся команда для раздела «👥 Команда» (issues.md #40, шаг 4): из .env и добавленные
    через бота. Сначала админы, потом исполнители, внутри — по id (порядок не прыгает).
    removable — только добавленные через бота: людей из .env снимает владелец на сервере."""
    dynamic = {s["telegram_id"]: s for s in db.list_staff()}
    members = []
    for telegram_id in _admin_ids() | _worker_ids():
        role = _role_for(telegram_id)
        stored = dynamic.get(telegram_id)
        from_env = telegram_id in _env_ids("ADMIN_TELEGRAM_IDS") | _env_ids("WORKER_TELEGRAM_IDS")
        members.append({"telegram_id": telegram_id, "role": role,
                        "username": stored["username"] if stored else None,
                        "removable": stored is not None and not from_env})
    members.sort(key=lambda m: (m["role"] != "admin", m["telegram_id"]))
    return members


async def _member_name(client: TelegramClient, member: dict) -> str | None:
    """@username / имя; None — Telegram не отдал боту профиль (человек ни разу не писал боту)."""
    if member.get("username"):
        return f"@{member['username']}"
    name = await _display_name(client, member["telegram_id"])
    return None if name.startswith("id ") else name


def _member_card(member: dict, name: str | None, sender_id: int) -> str:
    """Карточка человека: имя, роль, сколько заказов в работе, оповещения. Без telegram_id."""
    you = " (это вы)" if member["telegram_id"] == sender_id else ""
    lines = [f"👤 {name or 'Без имени'}{you}",
             "🛡 Админ" if member["role"] == "admin" else "✍️ Исполнитель"]
    count = _open_orders_count(member["telegram_id"])
    lines.append(f"📋 Заказов в работе: {count}" if count else "📋 Заказов в работе нет")
    if db.get_subscribed(member["telegram_id"]) is False:
        lines.append("🔕 Оповещения о новых заказах выключены")
    if not member["removable"]:
        lines.append("\nℹ️ Записан(а) в настройках сервера — убрать отсюда нельзя, это делает владелец.")
    if name is None:
        lines.append("\nℹ️ Имя не определилось: Telegram не показывает боту тех, кто ему ни разу "
                     "не писал. Пусть человек пришлёт этому боту /start.")
    return "\n".join(lines)


def _locate_member(members: list[dict], index: int, member_id: int | None) -> int:
    if member_id is not None:
        for i, m in enumerate(members):
            if m["telegram_id"] == member_id:
                return i
    return max(0, min(index, len(members) - 1))


async def _team_view(client: TelegramClient, index: int, sender_id: int,
                     member_id: int | None = None) -> tuple[str, list]:
    """«👥 Команда»: один человек на экран, кнопки «📂 Заказы», «➖ Убрать», пейджер,
    «➕ Добавить исполнителя» и «🏠 Меню». member_id — открыть именно этого человека,
    даже если список сдвинулся (кого-то добавили или убрали)."""
    members = _team_members()
    add_row = [Button.inline("➕ Добавить исполнителя", "t:add")]
    home_row = [Button.inline("🏠 Меню", "m:home")]
    if not members:
        return "👥 Команда\n\nВ команде пока никого нет.", [add_row, home_row]
    index = _locate_member(members, index, member_id)
    member = members[index]
    target = member["telegram_id"]
    text = _member_card(member, await _member_name(client, member), sender_id)

    actions = []
    count = _open_orders_count(target)
    if count:
        actions.append(Button.inline(f"📂 Заказы ({count})", f"t:ord:{index}:{target}"))
    if member["removable"] and target != sender_id:
        actions.append(Button.inline("➖ Убрать", f"t:rm:{index}:{target}"))
    rows = [actions] if actions else []
    total = len(members)
    if total > 1:
        rows.append([Button.inline("◀️", f"m:staff:{(index - 1) % total}"),
                     Button.inline(f"{index + 1} / {total}", "m:noop"),
                     Button.inline("▶️", f"m:staff:{(index + 1) % total}")])
    rows += [add_row, home_row]
    return _clip(f"👥 Команда\n\n{text}", CARD_TEXT_LIMIT), rows


async def _member_orders_view(client: TelegramClient, index: int, member_id: int) -> tuple[str, list]:
    """«📂 Заказы» с карточки человека: его заказы в работе кнопками — каждая открывает
    карточку заказа с действиями («👉 Передать», «↩️ В свободные» …)."""
    member = next((m for m in _team_members() if m["telegram_id"] == member_id), None)
    name = (await _member_name(client, member) if member else None) or "Без имени"
    orders = [o for o in db.list_claimed_orders(member_id) if o["status"] in _REASSIGNABLE_STATUSES]
    rows = []
    for o in orders:
        data = _odata("cd", None, o["order_id"])
        if data:
            rows.append([Button.inline(f"📂 {_one_line(_order_line(o), 40)}", data)])
    text = (f"📂 Заказы в работе у {name}: {len(orders)}\n\nНажмите на заказ — откроется его карточка."
            if orders else f"У {name} сейчас нет заказов в работе.")
    rows.append([Button.inline("◀️ Назад", f"m:staff:{index}:{member_id}"), Button.inline("🏠 Меню", "m:home")])
    return text, rows


def _settings_view(role: str, sender_id: int) -> tuple[str, list]:
    """«⚙️ Настройки» (issues.md #40, шаг 4): оповещения о новых заказах вкл/выкл — вместо
    /subscribe и /unsubscribe. Нет записи — считаем «включены»: /start подписывает."""
    on = db.get_subscribed(sender_id) is not False
    lines = ["⚙️ Настройки", "",
             f"🔔 Оповещения о новых заказах: {'включены' if on else 'выключены'}",
             "Когда клиент оплатит заказ, придёт его карточка с кнопкой «✅ Взять заказ»."]
    if role == "admin":
        lines.append("\nОповещения админа (ждут решения, оплаты, проблемы с заказами) приходят всегда.")
    toggle = (Button.inline("🔕 Выключить оповещения", "m:sub:0") if on
              else Button.inline("🔔 Включить оповещения", "m:sub:1"))
    rules = [[Button.inline(f"📘 Правила Ирины ({len(db.rules())})", "rule:list:0")]] if role == "admin" else []
    return "\n".join(lines), [[toggle], *rules, [Button.inline("🏠 Меню", "m:home")]]


def _help_text(role: str) -> str:
    lines = ["ℹ️ Всё делается кнопками в меню — команды набирать не нужно.", "",
             "/start или /menu — главное меню.", ""]
    if role == "admin":
        lines += ["📥 Ждут решения — эскалации, сданные работы, ответы на правки и просьбы "
                  "исполнителей снять с них заказ.",
                  "📋 Мои заказы — заказы, которые вы взяли сами.",
                  "🗂 Заказы — все заказы по спискам; на карточке — передать, вернуть в свободные, "
                  "пауза бота, выплата исполнителю.",
                  "👥 Команда — кто в команде, их заказы; добавить или убрать исполнителя.",
                  "⚙️ Настройки — оповещения о новых заказах."]
    else:
        lines += ["🆕 Свободные заказы — посмотреть и взять заказ.",
                  "📋 Мои заказы — файлы клиента, сдать работу, ответить на правки; «🙅 Отказаться» — "
                  "попросить админа снять с вас заказ.",
                  "⚙️ Настройки — оповещения о новых заказах."]
    lines += ["", "Если кнопка ответила «Карточка устарела» — откройте меню заново: /start."]
    return "\n".join(lines)


# Команды в меню Telegram (кнопка «/» у поля ввода) — только эти три (issues.md #40, шаг 4).
BOT_COMMANDS = (("start", "Главное меню"), ("menu", "Главное меню"), ("help", "Как пользоваться ботом"))

# Набираемые команды, у которых теперь есть полная замена кнопками (issues.md #40, шаг 4).
# На них бот отвечает «теперь это в меню», а не молчит. /deliver, /reply, /pause, /resume,
# /pause_payment и /resume_payment остались скрытым запасным путём: у кнопок нет того же
# (сдача файлом с подписью-командой, пауза чата без заказа, комментарий к «оплаты нет»).
RETIRED_COMMANDS = ("orders", "myorders", "claim", "active", "escalations", "payments", "reviews",
                    "subscribe", "unsubscribe", "list_staff", "add_writer", "remove_writer",
                    "reassign", "unclaim", "paid_writer")
RETIRED_COMMAND_TEXT = ("Эта команда больше не нужна — всё теперь кнопками в меню. "
                        "Подсказка по разделам: /help")


async def _register_bot_commands(client: TelegramClient) -> None:
    """Короткий список команд в меню Telegram вместо прежних двух десятков."""
    from telethon.tl.functions.bots import SetBotCommandsRequest
    from telethon.tl.types import BotCommand, BotCommandScopeDefault
    try:
        await client(SetBotCommandsRequest(scope=BotCommandScopeDefault(), lang_code="",
                                           commands=[BotCommand(c, d) for c, d in BOT_COMMANDS]))
    except Exception:
        logger.exception("Failed to register control bot commands")


def _order_line(session: dict) -> str:
    """Однострочная подпись заказа — сейчас только в списке заказов снятого исполнителя
    (_removed_writer_orders_view). Тема обрезается, чтобы строка оставалась короткой."""
    deadline = _parse_deadline(session["collected"].get("deadline"))
    name = briefs.title(session)
    return f"{name}, до {_human_day(deadline)}" if deadline and _human_day(deadline) not in name else name


async def _display_name(client: TelegramClient, telegram_id: int) -> str:
    """@username если есть, иначе имя, иначе просто id — для любого места, где
    команде показывают, кто из своих что сделал (кто взял заказ, какой админ
    переиграл решение, список команды), вместо голого числового telegram_id.
    Резолвится через client.get_entity, которое падает для .env-админов, ни разу
    не писавших этому боту (Telegram не отдаёт такую сущность боту) — тогда
    просто остаётся id, как и раньше."""
    try:
        entity = await client.get_entity(telegram_id)
    except Exception:
        return f"id {telegram_id}"
    if getattr(entity, "username", None):
        return f"@{entity.username}"
    name = " ".join(filter(None, [getattr(entity, "first_name", None), getattr(entity, "last_name", None)]))
    return name or f"id {telegram_id}"


# Боту Telegram не даёт писать первым: подписчик, который ни разу не нажал Start (например, его
# добавили через «👥 Команда»), заблокировал бота или удалил аккаунт, ломал каждую рассылку с полным
# трейсбеком в логе (issues.md #57). Такой человек попадает сюда: рассылки его пропускают, админам
# один раз уходит просьба попросить его нажать Start. Любое его сообщение боту (/start тоже)
# убирает его отсюда. Память процесса, не БД: после рестарта бот один раз попробует снова.
_UNREACHABLE_ERRORS = (PeerIdInvalidError, UserIsBlockedError, InputUserDeactivatedError)
_unreachable: set[int] = set()


async def _mark_unreachable(client: TelegramClient, telegram_id: int, exc: Exception) -> None:
    if telegram_id in _unreachable:
        return
    _unreachable.add(telegram_id)
    logger.warning("subscriber_unreachable id=%s error=%s — skipped until they write to the bot",
                   telegram_id, type(exc).__name__)
    name = await _display_name(client, telegram_id)
    text = (f"⚠️ {name} не получает карточки заказов: бот не может написать ему первым "
            "(он не нажимал Start в этом боте или заблокировал его). Попросите открыть бота и "
            "нажать Start — после этого карточки снова начнут приходить.")
    for admin_id in _admin_ids():
        if admin_id == telegram_id:
            continue
        try:
            await client.send_message(admin_id, text)
        except Exception as notice_exc:
            logger.warning("Failed to tell admin=%s about unreachable id=%s: %s",
                           admin_id, telegram_id, type(notice_exc).__name__)


def _reachable_subscribers() -> list[int]:
    return [telegram_id for telegram_id in db.list_subscribers() if telegram_id not in _unreachable]


async def _apply_claim(client: TelegramClient, order_id: str, sender_id: int) -> bool:
    """Общая логика для /claim и кнопки «Взять заказ»: атомарный захват, короткое
    "занято" — остальным подписчикам (чтобы не пытались забрать тот же заказ), и
    отдельно ОБОИМ админам — полная карточка заказа с указанием, кто его взял.
    Второе не зависит от /subscribe (как и все остальные admin-уведомления в этом
    файле) — админы должны видеть это, даже если ни разу не подписывались сами."""
    won = db.claim_order(order_id, sender_id)
    if not won:
        return False
    claimant_name = await _display_name(client, sender_id)
    for telegram_id in _reachable_subscribers():
        if telegram_id == sender_id:
            continue
        try:
            await client.send_message(telegram_id, f"✅ {claimant_name} взял(а) заказ: {briefs.title(order_id)}")
        except _UNREACHABLE_ERRORS as exc:
            await _mark_unreachable(client, telegram_id, exc)
        except Exception:
            logger.exception("Failed to notify subscriber=%s about claim", telegram_id)

    order = db.get_order(order_id)
    if order:
        admin_text = f"✅ {claimant_name} взял(а) заказ\n\n{_format_order(order, 'admin')}"
        for admin_id in _admin_ids():
            if admin_id == sender_id:
                continue
            try:
                await client.send_message(admin_id, admin_text, buttons=[[_more_button("active", order_id), Button.inline("🏠 Меню", "m:home")]])
            except Exception:
                logger.exception("Failed to notify admin=%s about claim order_id=%s", admin_id, order_id)
    await _refresh_payment_cards(client, order_id)
    return True


async def _apply_reassign(client: TelegramClient, order_id: str, new_id: int | None,
                          actor_id: int) -> tuple[dict | None, str | None]:
    """/reassign (new_id — новый исполнитель) и /unclaim (new_id=None — обратно в
    свободные, заказ снова уйдёт подписчикам с кнопкой «Взять»). Нужны в первую
    очередь после /remove_writer: без них заказы снятого исполнителя зависали
    (issues.md #25). Возвращает (order, None) или (None, текст ошибки)."""
    order = db.get_order(order_id)
    if order is None:
        return None, "Нет такого заказа."
    if order["status"] not in _REASSIGNABLE_STATUSES:
        return None, f"Заказ в статусе «{order['status']}» — передавать по нему нечего."
    old_id = order.get("claimed_by")
    if new_id is None:
        if not old_id:
            return None, "Заказ и так свободен."
        if order["status"] != "in_progress":
            return None, (
                "Заказ на правках — в свободные его не вернуть (кнопки «Взять» для правок нет). "
                "Передайте его конкретному человеку — кнопкой «👉 Передать»."
            )
        if order.get("delivered_at"):
            return None, (
                "Работа по заказу уже сдана и ждёт проверки — сначала одобрите или верните её, "
                "либо передайте заказ конкретному человеку — кнопкой «👉 Передать»."
            )
    elif new_id == old_id:
        return None, "Заказ и так закреплён за этим исполнителем."

    if old_id:
        await _submit_cancel(old_id, order_id)  # брошенный черновик сдачи прежнего исполнителя

    release_granted = _release_pending(order)
    order["release_requested_at"] = None  # запрос на отказ решён — заказ ушёл от исполнителя
    order["release_reason"] = None
    order["claimed_by"] = new_id
    order["claimed_at"] = time.strftime("%Y-%m-%d %H:%M:%S") if new_id else None
    order["orphan_alerted"] = False
    order["correction_notify_failures"] = 0
    if new_id is None:
        order["broadcast_sent"] = False  # _broadcast_new_orders разошлёт его заново как свободный
    elif order["status"] == "revision_in_progress" and not order.get("worker_replied_at"):
        # Новому исполнителю нужны сами правки и кнопка ответа — их пришлёт
        # _notify_corrections на ближайшем тике.
        order["status"] = "revision_requested"
        order["correction_notified"] = False
    _save(order)

    name = briefs.title(order)
    actor_name = await _display_name(client, actor_id)
    old_name = await _display_name(client, old_id) if old_id else "никто"
    new_name = await _display_name(client, new_id) if new_id else "свободные заказы"

    if old_id and old_id != actor_id and _is_authorized(old_id):
        text = (f"✅ Ваш запрос на отказ принят, заказ снят с вас: {name}. Сдавать по нему больше "
                "ничего не нужно." if release_granted else
                f"Администратор снял с вас заказ: {name}. Сдавать по нему больше ничего не нужно.")
        try:
            await client.send_message(old_id, text)
        except Exception:
            logger.exception("Failed to notify previous claimant=%s about reassign order_id=%s", old_id, order_id)

    if new_id and new_id != actor_id:
        role = _role_for(new_id) or "worker"
        text = f"👉 Вам передан заказ\n\n{_format_order(order, role)}"
        rows = _my_order_buttons(order, new_id) or []
        rows.append([_more_button("my", order_id), Button.inline("🏠 Меню", "m:home")])
        if order["status"] == "revision_requested":
            text += "\n\nПо заказу есть правки клиента — они придут следующим сообщением."
        elif order.get("delivered_at") or order.get("worker_replied_at"):
            text += "\n\nПрежний исполнитель уже сдал результат, он на проверке у администратора. " \
                    "Если его вернут на доработку — уведомление придёт вам."
        try:
            await _send_card(client, new_id, text, rows)
        except Exception:
            logger.exception("Failed to notify new claimant=%s about reassign order_id=%s", new_id, order_id)

    for admin_id in _admin_ids():
        if admin_id == actor_id:
            continue
        try:
            await client.send_message(admin_id, f"👉 {actor_name} передал(а) заказ: {name}\n{old_name} → {new_name}")
        except Exception:
            logger.exception("Failed to notify admin=%s about reassign order_id=%s", admin_id, order_id)

    await _refresh_payment_cards(client, order_id)
    return order, None


def _removed_writer_orders_view(telegram_id: int) -> tuple[str, list | None]:
    """Хвост ответа на /remove_writer: открытые заказы снятого человека и как их
    передать. Правки и файлы клиентов по ним он больше не получает (_claimant)."""
    orders = [o for o in db.list_claimed_orders(telegram_id) if o["status"] in _REASSIGNABLE_STATUSES]
    if not orders:
        return "\n\nОткрытых заказов за ним нет.", None
    lines = [f"\n\n⚠️ За ним остались открытые заказы ({len(orders)}) — их нужно передать:"]
    rows = []
    for o in orders:
        status_label = STATUS_LABELS.get(o["status"], ("", o["status"]))[1]
        lines.append(f"• {_order_line(o)} ({status_label})")
        data = _odata("cd", None, o["order_id"])
        if data:
            rows.append([Button.inline(f"📂 {_one_line(_order_line(o), 40)}", data)])
    lines.append("\nНажмите на заказ — откроется карточка с кнопками «👉 Передать» и «↩️ В свободные». "
                 "Они же — в 🗂 Заказы → ⚠️ Проблемные.")
    return "\n".join(lines), rows or None


def _paused_for_payment(order: dict) -> bool:
    return bool(order["paused"]) and (order.get("escalation_reason") or "").startswith(db.PAYMENT_NOT_FOUND_REASON)


async def _apply_pause_payment(client: TelegramClient, order_id: str, note: str = "") -> tuple[dict | None, str | None]:
    """Общая логика для /pause_payment и кнопки «Оплата не найдена». Возвращает
    (order, None) при успехе или (None, текст ошибки)."""
    order = db.get_order(order_id)
    if order is None:
        return None, "Нет такого заказа."
    if order["status"] in agent._CLOSED_STATUSES:
        return None, "Заказ уже закрыт — предупреждать некого."
    if _paused_for_payment(order):      # второе нажатие снова писало исполнителю и клиенту (issues.md #135)
        return None, "Уже отмечено, что оплаты нет."

    reason = db.PAYMENT_NOT_FOUND_REASON + (f": {note}" if note else "")
    order["paused"] = True
    order["escalation_reason"] = reason
    order["escalated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    order["escalation_notified"] = True  # вы сами это инициировали, повторно уведомлять не нужно
    order["payment_pause_client_pending"] = True
    order["payment_card_msgs"] = []   # «⏸ Оплаты нет» нажата — карточку больше не обновляем (#70)
    _save(order)

    claimed_by = _claimant(order)
    if claimed_by:
        try:
            await client.send_message(
                claimed_by,
                f"⏸ {briefs.title(order)}\nПриостановите работу — оплата клиента пока не "
                "подтвердилась банком. Сообщим, когда можно будет продолжать.",
            )
        except Exception:
            logger.exception("Failed to notify claimant=%s about payment pause order_id=%s", claimed_by, order_id)

    return order, None


async def _apply_resume_payment(client: TelegramClient, order_id: str) -> tuple[dict | None, str | None]:
    """Общая логика для /resume_payment и кнопки «Оплата нашлась»."""
    order = db.get_order(order_id)
    if order is None:
        return None, "Нет такого заказа."
    if not _paused_for_payment(order):      # чат могли поставить на паузу уже по другой причине — её эта кнопка не снимает
        return None, "Пауза из-за оплаты уже снята."
    if order["status"] in agent._CLOSED_STATUSES:
        return None, "Заказ уже закрыт. Включить бота в чате можно на его карточке."

    order["paused"] = False
    order["escalation_reason"] = None
    order["escalated_at"] = None
    order["escalation_notified"] = False
    order["escalation_notify_count"] = 0
    order["escalation_last_notified_at"] = None
    order["payment_resume_client_pending"] = True
    _save(order)

    claimed_by = _claimant(order)
    if claimed_by:
        try:
            await client.send_message(claimed_by, f"▶️ {briefs.title(order)}\nОплата подтверждена — можно продолжать/начинать работу.")
        except Exception:
            logger.exception("Failed to notify claimant=%s about payment resume order_id=%s", claimed_by, order_id)

    return order, None


async def _apply_resume_generic(client: TelegramClient, persona: str, chat_id: int) -> bool:
    """Общая логика для /resume и кнопки «Resume» на обычной эскалации ИИ
    (не привязанной к конкретному order_id). True, если чат правда был на паузе.
    Если заказ был закреплён за исполнителем и мы предупреждали его о паузе
    (см. _notify_escalations) — сообщаем и о том, что можно продолжать."""
    session = db.get_session(persona, chat_id) | {"persona": persona, "chat_id": chat_id}
    if not session["paused"]:
        return False
    # Бот сам позвал человека (не ручной перехват и не «⏸ Пауза») — клиент ждёт обещанного ответа (issues.md #89)
    promised = session.get("escalation_source") is None and session.get("escalation_reason") != MANUAL_PAUSE_REASON
    session["paused"] = False
    session["escalation_reason"] = None
    session["escalated_at"] = None
    session["escalation_notified"] = False
    session["escalation_source"] = agent.RESUMED if promised else None
    session["escalation_notify_count"] = 0
    session["escalation_last_notified_at"] = None
    _save(session)

    # Приостановить работу исполнителя просили только тогда же: после ручной паузы сообщать ему не о чем (issues.md #128)
    for claimed_by, order_ids in (_chat_claimants(persona, chat_id) if promised else {}).items():
        try:
            await client.send_message(
                claimed_by,
                f"▶️ {', '.join(map(briefs.title, order_ids))}\nСпорная ситуация решена, можно продолжать работу.",
            )
        except Exception:
            logger.exception("Failed to notify claimant=%s about escalation resume chat=%s", claimed_by, chat_id)

    return True


MANUAL_PAUSE_REASON = "остановлено администратором вручную"


def _apply_pause_chat(persona: str, chat_id: int, reason: str = MANUAL_PAUSE_REASON) -> bool:
    """Общая логика для /pause и кнопки «⏸ Пауза бота» на карточке заказа (issues.md #40):
    бот перестаёт отвечать во всём чате (не в одном заказе — issues.md #36). Повторно
    админов не будим — паузу поставил сам админ. False, если чат уже на паузе."""
    session = db.get_session(persona, chat_id) | {"persona": persona, "chat_id": chat_id}
    if session["paused"]:
        return False
    session["paused"] = True
    session["escalation_reason"] = reason
    session["escalated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    session["escalation_notified"] = True  # вы сами это инициировали, повторно уведомлять не нужно
    _save(session)
    return True


def _apply_paid_writer(order_id: str) -> tuple[dict | None, str | None]:
    """Общая логика для /paid_writer и кнопки «💸 Исполнителю оплачено»: только флаг
    writer_paid — сам перевод идёт вне бота, строка уходит из «Кассы» на следующем тике
    _sync_cash_register. Возвращает (order, None) или (None, текст ошибки)."""
    order = db.get_order(order_id)
    if order is None:
        return None, "Заказ не найден."
    if not order.get("claimed_by"):
        return None, "У этого заказа нет исполнителя."
    if order.get("writer_paid"):
        return None, "Уже отмечено как выплачено."
    order["writer_paid"] = True
    _save(order)
    return order, None


def _release_request_error(order: dict | None, sender_id: int) -> str | None:
    """Может ли исполнитель сейчас попросить снять с него этот заказ."""
    if order is None:
        return "Заказ закрыт или в архиве."
    if order.get("claimed_by") != sender_id:
        return "Этот заказ закреплён не за вами."
    if order.get("status") not in _REASSIGNABLE_STATUSES:
        return "По этому заказу работа уже закончена — отказываться не от чего."
    if _release_pending(order):
        return "Запрос на отказ уже отправлен — ждите ответа админа."
    return None


async def _apply_release_request(client: TelegramClient, order_id: str, sender_id: int,
                                 reason: str) -> tuple[dict | None, str | None]:
    """Исполнитель прислал причину отказа: запрос записывается в заказ (точечно, без
    перезаписи всей строки) и уходит админам карточкой очереди «📥 Ждут решения»."""
    order = db.get_order(order_id)
    error = _release_request_error(order, sender_id)
    if error:
        return None, error
    db.save_order_state(order_id, release_requested_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                        release_reason=_clip(reason, RELEASE_REASON_LIMIT))
    order = db.get_order(order_id)
    names = await _claimant_names(client, order)
    text, buttons = _release_card(order, names, ctx=None)
    buttons = buttons + [_alert_nav_row(_queue_card_id(order, "rl"))]
    for admin_id in _admin_ids():
        try:
            await client.send_message(admin_id, text, buttons=buttons)
        except Exception:
            logger.exception("Failed to send release request to admin=%s order_id=%s", admin_id, order_id)
    return order, None


async def _apply_release_withdraw(client: TelegramClient, order_id: str, sender_id: int) -> str | None:
    """«↩️ Отозвать запрос на отказ»: заказ и так остаётся за исполнителем, админам — короткое
    «отозван», чтобы не решали по уже неактуальной карточке. None — успех, иначе текст ошибки."""
    order = db.get_order(order_id)
    if order is None:
        return "Заказ закрыт или в архиве."
    if order.get("claimed_by") != sender_id or not _release_pending(order):
        return RELEASE_GONE_TEXT
    db.save_order_state(order_id, release_requested_at=None, release_reason=None)
    name = await _display_name(client, sender_id)
    for admin_id in _admin_ids():
        try:
            await client.send_message(admin_id, f"↩️ {name} отозвал(а) запрос на отказ: {briefs.title(order)} — "
                                                "заказ остаётся за ним(ней), решать ничего не нужно.")
        except Exception:
            logger.exception("Failed to notify admin=%s about release withdraw order_id=%s", admin_id, order_id)
    return None


async def _apply_release_keep(client: TelegramClient, order_id: str, actor_id: int,
                              comment: str | None) -> tuple[dict | None, str | None]:
    """«✋ Оставить у исполнителя»: запрос снимается, заказ остаётся за ним; исполнителю —
    ответ (с комментарием админа, если он есть) и его карточка заказа с кнопками."""
    order = db.get_order(order_id)
    if order is None:
        return None, "Заказ закрыт или в архиве."
    if not _release_pending(order):
        return None, RELEASE_GONE_TEXT
    db.save_order_state(order_id, release_requested_at=None, release_reason=None)
    order = db.get_order(order_id)
    writer = order["claimed_by"]
    if _claimant(order) is not None:
        text = f"✋ Админ оставил заказ за вами — продолжайте работу.\n\n{_short_card(order, 'worker')}"
        if comment:
            text += f"\n\n💬 Комментарий админа:\n{_clip(comment, FULL_FIELD_CHARS)}"
        try:
            await _send_card(client, writer, text, _my_order_buttons(order, writer))
        except Exception:
            logger.exception("Failed to notify writer=%s about release keep order_id=%s", writer, order_id)
    return order, None


async def _apply_approve_deliverable(order_id: str, actor_id: int) -> tuple[dict | None, str | None]:
    order = db.get_order(order_id)
    if order is None:
        return None, "Заказ не найден."
    # Работа ещё должна ждать проверки (delivered_at) и не быть отправлена клиенту
    # (status меняется планировщиком с 'in_progress' сразу после одобрения — см.
    # check_deliveries в scheduler.py) — иначе это стало неактуально, пока карточка
    # висела у второго админа (issues.md #5).
    if order["status"] != "in_progress" or not order.get("delivered_at"):
        return None, "Эта работа уже не ждёт проверки — возможно, её уже отправили клиенту или обработал другой админ."
    if order.get("deliverable_approved"):
        return None, "Уже одобрено — возможно, другим админом."
    order["deliverable_approved"] = True
    _save(order)
    return order, None


CLIENT_TEXT_KIND = "client_delivery_text"


def _client_text_error(order: dict | None) -> str | None:
    """Текст клиенту к готовой работе (issues.md #29) меняется, только пока работа
    ждёт проверки и ещё не одобрена: после одобрения планировщик может отправить её
    в любой тик, и админ должен видеть ровно то, что уйдёт."""
    if order is None:
        return "Заказ не найден."
    if order["status"] != "in_progress" or not order.get("delivered_at"):
        return "Эта работа уже не ждёт проверки — возможно, её уже отправили клиенту или вернули на доработку."
    if order.get("deliverable_approved"):
        return "Работа уже одобрена — текст клиенту можно поменять только до одобрения."
    return None


async def _apply_client_delivery_text(client: TelegramClient, order_id: str, text: str | None,
                                      actor_id: int) -> tuple[dict | None, str | None]:
    """text=None — вернуть стандартный текст. Карточку проверки рассылаем всем
    админам заново, чтобы одобряли уже с новым текстом."""
    order = db.get_order(order_id)
    error = _client_text_error(order)
    if error:
        return None, error
    text = (text or "").strip() or None
    if text is None and not order.get("client_delivery_text"):      # иначе каждое нажатие рассылает карточку всем (issues.md #135)
        return None, "Текст и так стандартный."
    if text and len(text) > CLIENT_DELIVERY_TEXT_LIMIT:
        return None, f"Слишком длинно ({len(text)} симв.) — не больше {CLIENT_DELIVERY_TEXT_LIMIT}."
    order["client_delivery_text"] = text
    order["deliverable_review_notified"] = True  # карточку разошлём сами, ниже
    _save(order)
    if not await _send_deliverable_review(client, order):
        # ни один админ не получил — пусть периодический тик повторит
        order["deliverable_review_notified"] = False
        _save(order)
    return order, None


async def _apply_reject_deliverable(client: TelegramClient, order_id: str, reason: str,
                                     actor_id: int) -> tuple[dict | None, str | None]:
    """Сброс готовит заказ к повторному /deliver — статус остаётся 'in_progress'
    (сюда попадают только заказы, которые ещё не дошли до планировщика, см.
    check_deliveries в scheduler.py), поэтому исполнитель просто сдаёт заново."""
    order = db.get_order(order_id)
    if order is None:
        return None, "Заказ не найден."
    if order["status"] != "in_progress" or not order.get("delivered_at"):
        return None, ("Эта работа уже не ждёт проверки — возможно, её уже одобрили и отправили клиенту "
                       "(отменить нельзя), либо обработал другой админ.")

    was_approved = order.get("deliverable_approved")
    rejected_paths = order["deliverable_paths"]
    order["deliverable_paths"] = []
    order["deliverable_note"] = None  # иначе комментарий отклонённой сдачи всплыл бы при повторной (issues.md #23)
    order["client_delivery_text"] = None  # текст клиенту писался к отклонённым файлам (issues.md #29)
    order["delivered_at"] = None
    order["deliverable_approved"] = False
    order["deliverable_review_notified"] = False
    _save(order)
    _discard_draft_files(rejected_paths)  # иначе копились в data/deliverables (issues.md #28)

    if was_approved:
        # Второй админ уже успел одобрить эту же карточку — сообщаем ему, что его
        # решение только что переиграли, а не молча теряем его действие.
        actor_name = await _display_name(client, actor_id)
        for admin_id in _admin_ids():
            if admin_id == actor_id:
                continue
            try:
                await client.send_message(
                    admin_id,
                    f"⚠️ {briefs.title(order)}: вы одобрили сдачу работы, но админ {actor_name} только что "
                    "отправил её на доработку раньше, чем это ушло клиенту — отправка отменена.",
                )
            except Exception:
                logger.exception("Failed to notify admin=%s about overridden approval order_id=%s", admin_id, order_id)

    claimed_by = _claimant(order)
    if claimed_by:
        try:
            await client.send_message(
                claimed_by,
                f"❌ Работу вернули на доработку: {briefs.title(order)}\n"
                f"Комментарий: {reason}\n\n"
                "Исправьте и сдайте заново кнопкой ниже.",
                buttons=[[Button.inline("📤 Сдать заново", f"sub:w:{order_id}")]],
            )
        except Exception:
            logger.exception("Failed to notify claimant=%s about rejected deliverable order_id=%s", claimed_by, order_id)

    return order, None


async def _apply_approve_reply(order_id: str, actor_id: int) -> tuple[dict | None, str | None]:
    order = db.get_order(order_id)
    if order is None:
        return None, "Заказ не найден."
    if not order.get("worker_replied_at"):
        return None, "Этот ответ уже не ждёт проверки — возможно, его уже отправили клиенту или обработал другой админ."
    if order.get("worker_reply_approved"):
        return None, "Уже одобрено — возможно, другим админом."
    order["worker_reply_approved"] = True
    _save(order)
    return order, None


async def _apply_reject_reply(client: TelegramClient, order_id: str, reason: str,
                               actor_id: int) -> tuple[dict | None, str | None]:
    order = db.get_order(order_id)
    if order is None:
        return None, "Заказ не найден."
    if not order.get("worker_replied_at"):
        return None, ("Этот ответ уже не ждёт проверки — возможно, его уже одобрили и отправили клиенту "
                       "(отменить нельзя), либо обработал другой админ.")

    was_approved = order.get("worker_reply_approved")
    rejected_paths = order["worker_reply_paths"]
    order["worker_reply_text"] = None
    order["worker_reply_paths"] = []
    order["worker_replied_at"] = None
    order["worker_reply_approved"] = False
    order["worker_reply_review_notified"] = False
    _save(order)
    _discard_draft_files(rejected_paths)

    if was_approved:
        actor_name = await _display_name(client, actor_id)
        for admin_id in _admin_ids():
            if admin_id == actor_id:
                continue
            try:
                await client.send_message(
                    admin_id,
                    f"⚠️ {briefs.title(order)}: вы одобрили ответ на правки, но админ {actor_name} только что "
                    "отправил его на доработку раньше, чем это ушло клиенту — отправка отменена.",
                )
            except Exception:
                logger.exception("Failed to notify admin=%s about overridden reply approval order_id=%s", admin_id, order_id)

    claimed_by = _claimant(order)
    if claimed_by:
        try:
            await client.send_message(
                claimed_by,
                f"❌ Ответ на правки вернули на доработку: {briefs.title(order)}\n"
                f"Комментарий: {reason}\n\n"
                "Исправьте и ответьте заново кнопкой ниже.",
                buttons=[[Button.inline("📤 Ответить заново", f"sub:r:{order_id}")]],
            )
        except Exception:
            logger.exception("Failed to notify claimant=%s about rejected reply order_id=%s", claimed_by, order_id)

    return order, None


# Сдача работы исполнителем: и командами /deliver, /reply, и кнопками «📤 Сдать
# работу» / «📤 Ответить на правки» — оба пути идут через одни и те же проверки
# (_submit_precheck), сохранение файлов (_store_files) и запись в заказ
# (_finalize_delivery/_finalize_reply), чтобы правила не разошлись.
# kind: "w" — сдача готовой работы (in_progress), "r" — ответ на правки
# (revision_in_progress).

def _submit_precheck(order: dict | None, sender_id: int, kind: str, for_button: bool = False) -> str | None:
    """None, если этот исполнитель может сейчас сдавать по этому заказу; иначе
    текст причины. for_button=True дополнительно не пускает повторную сдачу, пока
    прежняя ещё ждёт админа (кнопка в этот момент и не показывается); /deliver и
    /reply этого не проверяют — как и раньше, они позволяют дослать файл."""
    if order is None:
        return "Нет такого заказа."
    if kind == "p":
        if _role_for(sender_id) != "admin":
            return "Показать клиенту часть работы может только администратор."
        return None if order["status"] == "in_progress" else "Часть работы показывают, пока заказ в работе. Сейчас он на другой стадии."
    if order["claimed_by"] != sender_id:
        return "Этот заказ закреплён не за вами."
    if kind == "w":
        if order["status"] != "in_progress":
            return f"Заказ сейчас в статусе «{order['status']}», сдать готовую работу можно только для заказа в работе."
        if for_button and order.get("delivered_at"):
            return "Работа по этому заказу уже сдана и ждёт проверки администратора."
    else:
        if order["status"] != "revision_in_progress":
            return f"По этому заказу сейчас не ждут ответа на правки (статус «{order['status']}»)."
        if for_button and order.get("worker_replied_at"):
            return "Ответ на правки уже отправлен и ждёт проверки администратора."
    return None


async def _store_files(order: dict, messages: list, corrections: bool = False) -> tuple[list[str], str | None]:
    """Проверяет (agent._file_rejection_reason) и скачивает файлы из messages в
    DELIVERABLES_DIR/<persona>/<order_id>[/corrections]. Возвращает (пути, None)
    или ([], текст ошибки) — проверка идёт по ВСЕМ файлам до первого скачивания,
    так что отклонённый файл альбома не оставляет на диске остальные."""
    files = [m for m in messages if m.file]
    for m in files:
        rejection = agent._file_rejection_reason(m)
        if rejection:
            return [], f"Файл «{m.file.name or m.file.ext or '?'}» не принят: {rejection}. Пришлите другой формат/файл поменьше."
    if not files:
        return [], None
    dest_dir = DELIVERABLES_DIR / order["persona"] / order["order_id"]
    if corrections:
        dest_dir = dest_dir / "corrections"
    # У каждого файла своя папка: в общей Telethon дописывал « (1)» к повторному «Работа_v1.docx», и это имя
    # уходило клиенту (issues.md #70). Пути хранятся в заказе, папку целиком никто не перебирает.
    paths = []
    for m in files:
        own = dest_dir / uuid.uuid4().hex[:8]
        own.mkdir(parents=True, exist_ok=True)
        paths.append(await m.download_media(file=str(own)))
    return paths, None


def _finalize_delivery(order: dict, new_paths: list[str], note: str | None) -> None:
    order["deliverable_paths"] = order["deliverable_paths"] + new_paths
    order["deliverable_note"] = note
    order["delivered_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    order["deliverable_approved"] = False
    order["deliverable_review_notified"] = False
    _save(order)


def _finalize_reply(order: dict, new_paths: list[str], reply_text: str | None) -> None:
    order["worker_reply_text"] = reply_text or None
    order["worker_reply_paths"] = list(order["worker_reply_paths"]) + new_paths
    order["worker_replied_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    order["worker_reply_approved"] = False
    order["worker_reply_review_notified"] = False
    _save(order)


async def _deliver_core(order_id: str, sender_id: int, messages: list, raw_text: str) -> str:
    """Общая логика для /deliver — как для обычного сообщения (одно `messages`),
    так и для альбома (несколько messages, см. events.Album ниже): NewMessage
    видит только то сообщение группы, где есть подпись «/deliver ID», остальные
    файлы альбома иначе терялись бы молча (issues.md #3)."""
    order = db.get_order(order_id)
    error = _submit_precheck(order, sender_id, "w")
    if error:
        return error
    if not [m for m in messages if m.file]:
        return "Прикрепите файл(ы) готовой работы к этому сообщению."
    saved_paths, error = await _store_files(order, messages)
    if error:
        return error

    parts = raw_text.split(maxsplit=2)
    note_text = parts[2].strip() if len(parts) > 2 else order["deliverable_note"]
    _finalize_delivery(order, saved_paths, note_text)
    return "Принято, отправлено на проверку администратору."


async def _reply_core(order_id: str, sender_id: int, messages: list, raw_text: str) -> str:
    """То же самое для /reply — см. _deliver_core."""
    order = db.get_order(order_id)
    error = _submit_precheck(order, sender_id, "r")
    if error:
        return error

    parts = raw_text.split(maxsplit=2)
    reply_text = parts[2].strip() if len(parts) > 2 else ""
    if not reply_text and not [m for m in messages if m.file]:
        return "Добавьте текст ответа и/или файл: /reply <ID заказа> <сообщение>"

    saved_paths, error = await _store_files(order, messages, corrections=True)
    if error:
        return error
    _finalize_reply(order, saved_paths, reply_text)
    return "Принято, отправлено на проверку администратору."


SUBMIT_KIND_BY_LETTER = {"w": "submit_work", "r": "submit_reply", "p": "send_preview"}     # p — админ показывает клиенту часть (#133)
SUBMIT_LETTER_BY_KIND = {kind: letter for letter, kind in SUBMIT_KIND_BY_LETTER.items()}

# Telethon обрабатывает входящие сообщения хендлерами параллельно: два файла,
# присланных подряд, иначе одновременно прочитали бы один и тот же черновик и
# один из них потерялся бы при записи. Замок — на исполнителя, не глобальный.
_submit_locks: dict[int, asyncio.Lock] = {}


def _submit_lock(sender_id: int) -> asyncio.Lock:
    lock = _submit_locks.get(sender_id)
    if lock is None:
        lock = _submit_locks[sender_id] = asyncio.Lock()
    return lock


def _submit_button(session: dict, sender_id: int):
    """Кнопка сдачи для заказа, взятого этим исполнителем, или None — когда сдавать
    сейчас нечего (уже на проверке у админа, одобрено, завершён, чужой заказ).
    Единственное место, которое решает, показывать ли кнопку."""
    order_id = session.get("order_id")
    if not order_id or session.get("claimed_by") != sender_id:
        return None
    if session["status"] == "in_progress" and not session.get("delivered_at"):
        return Button.inline("📤 Сдать работу", f"sub:w:{order_id}")
    if session["status"] == "revision_in_progress" and not session.get("worker_replied_at"):
        return Button.inline("📤 Ответить на правки", f"sub:r:{order_id}")
    return None


def _my_order_buttons(session: dict, sender_id: int) -> list[list] | None:
    """Кнопки под карточкой заказа в /myorders и в разделе «Мои заказы» меню."""
    rows = []
    files = _uploaded_files(session["persona"], session["chat_id"], session.get("order_started_at"), session.get("order_id"))
    if files:
        rows.append([Button.inline(f"📎 Файлы ({len(files)})", f"files:{session['order_id']}")])
    submit = _submit_button(session, sender_id)
    if submit is not None:
        rows.append([submit])
    release = _release_button(session, sender_id)
    if release is not None:
        rows.append([release])
    return rows or None


def _claimed_card(order: dict, sender_id: int) -> tuple[str, list[list]]:
    """Карточка после «Взять заказ»: уже не «Свободен», и сдать работу можно с неё же (issues.md #123)."""
    return (f"{_format_order(order, _role_for(sender_id))}\n\n✅ Взято вами.",
            (_my_order_buttons(order, sender_id) or []) + [[_more_button("my", order["order_id"]), Button.inline("🏠 Меню", "m:home")]])


def _release_button(session: dict, sender_id: int):
    """«🙅 Отказаться» / «↩️ Отозвать запрос» на своём заказе — только у исполнителя: админ,
    взявший заказ сам, передаёт его кнопками «👉 Передать» / «↩️ В свободные» без запроса."""
    order_id = session.get("order_id")
    if (not order_id or session.get("claimed_by") != sender_id or _role_for(sender_id) != "worker"
            or session.get("status") not in _REASSIGNABLE_STATUSES):
        return None
    if _release_pending(session):
        return Button.inline("↩️ Отозвать запрос на отказ", f"rl:undo:{order_id}")
    return Button.inline("🙅 Отказаться", f"rl:ask:{order_id}")


def _preview_button(order: dict) -> list:
    """«👀 Показать часть»: кусок или сокращённая версия клиенту до сдачи (issues.md #133). Только админу."""
    return _inline("👀 Показать часть", f"sub:p:{order['order_id']}") if order.get("order_id") and order.get("status") == "in_progress" else []


def _preview_draft_view(order_id: str, payload: dict) -> tuple[str, list]:
    """Черновик показывает ровно то, что получит клиент: проверять после админа некому."""
    paths = payload.get("paths") or []
    text = (f"👀 {briefs.title(order_id)}: часть работы клиенту\n\n"
            + (f"📎 Файлы: {', '.join(_short_name(p) for p in paths)}\n" if paths else
               "Пришлите файл: главу, план или сокращённую версию. Всю работу не присылайте, она уйдёт клиенту после «Одобрить».\n")
            + f"📨 Клиент получит текст: «{payload.get('note') or PREVIEW_TEXT}»\n\n"
            "Другой текст пришлите сообщением: клиент увидит его слово в слово вместо этого. Заказ останется в работе, доплату не просим.")
    return text, ([[Button.inline("✅ Отправить клиенту", f"sub:ok:{order_id}")]] if paths else []) + [[Button.inline("✖ Отмена", f"sub:no:{order_id}")]]


async def _send_preview(client: TelegramClient, order: dict, paths: list[str], note: str | None, admin_id: int) -> None:
    """Записать решение; файлы отправит аккаунт персоны (scheduler.check_previews). Просил сам клиент — это ответ на его вопрос."""
    asked = next((q for q in db.open_questions("admin") if q["kind"] == "preview" and q["order_id"] == order["order_id"]), None)
    question = asked["id"] if asked else db.add_question(order["persona"], order["chat_id"], order["order_id"], "preview", "показать клиенту часть работы")
    await _ask_decide(client, question, "shown", admin_id, payload={"paths": paths, "note": note})


def _submit_draft_view(order_id: str, letter: str, payload: dict, intro: bool = False) -> tuple[str, list]:
    if letter == "p":
        return _preview_draft_view(order_id, payload)
    what = "сдача готовой работы" if letter == "w" else "ответ на правки"
    if intro:
        if letter == "w":
            body = ("Пришлите файл(ы) готовой работы — можно несколькими сообщениями или альбомом. "
                    "Комментарий администратору — текстом или подписью к файлу (новый текст заменяет прежний). "
                    "Комментарий видит только команда, клиенту он не отправляется — клиент получит "
                    "файлы со стандартным сообщением.")
        else:
            body = ("Пришлите файл и/или текст ответа на правки — можно несколькими сообщениями. "
                    "Новый текст заменяет прежний. ⚠️ Текст ответа после проверки администратором "
                    "уйдёт клиенту как есть — пишите его клиенту, не команде.")
        text = f"📤 {briefs.title(order_id)} — {what}.\n\n{body}\n\nКогда всё готово — нажмите «Отправить на проверку»."
    else:
        label = "комментарий" if letter == "w" else "текст ответа"
        text = (
            f"📤 {briefs.title(order_id)} — {what}.\n"
            f"Принято файлов: {len(payload.get('paths') or [])}, {label}: {'есть' if payload.get('note') else 'нет'}.\n\n"
            "Ещё файл или текст — или нажмите «Отправить на проверку»."
        )
    buttons = [
        [Button.inline("✅ Отправить на проверку", f"sub:ok:{order_id}")],
        [Button.inline("✖ Отмена", f"sub:no:{order_id}")],
    ]
    return text, buttons


_OWN_FILE_DIR_RE = re.compile(r"[0-9a-f]{8}")


def _discard_draft_files(paths: list[str] | None) -> None:
    """Удаляет с диска файлы брошенного/отменённого черновика — только внутри
    DELIVERABLES_DIR, и только те, что мы сами скачали в этом черновике."""
    root = DELIVERABLES_DIR.resolve()
    for p in paths or []:
        try:
            path = Path(p).resolve()
            if root in path.parents:
                path.unlink(missing_ok=True)
                if _OWN_FILE_DIR_RE.fullmatch(path.parent.name) and not any(path.parent.iterdir()):
                    path.parent.rmdir()   # своя папка файла (issues.md #70), опустела
        except OSError:
            logger.exception("Failed to delete draft file %s", p)


async def _submit_start(sender_id: int, letter: str, order_id: str) -> tuple[str | None, tuple[str, list] | None]:
    """Нажата «📤 Сдать работу»/«📤 Ответить на правки». Возвращает (ошибка, None)
    или (None, (текст, кнопки)) для ответа исполнителю. Повторное нажатие по тому же
    заказу возвращает к уже начатому черновику; по другому — заменяет его (одна
    ячейка на пользователя, как и у остальных диалогов в pending_admin_input)."""
    error = _submit_precheck(db.get_order(order_id), sender_id, letter, for_button=True)
    if error:
        return error, None
    kind = SUBMIT_KIND_BY_LETTER[letter]
    async with _submit_lock(sender_id):
        previous = db.get_pending_admin_input(sender_id)
        if previous and previous["kind"] == kind and previous["order_id"] == order_id:
            return None, _submit_draft_view(order_id, letter, previous["payload"] or {})
        if previous and previous["kind"] in SUBMIT_LETTER_BY_KIND:
            _discard_draft_files((previous["payload"] or {}).get("paths"))
        payload = {"paths": [], "note": None}
        db.set_pending_admin_input(sender_id, kind, order_id, payload)
    return None, _submit_draft_view(order_id, letter, payload, intro=True)


async def _submit_collect(event, messages: list, text: str) -> None:
    """Очередное сообщение (или альбом) исполнителя, пока открыт черновик: файлы
    проверяются и скачиваются сразу, текст/подпись становится комментарием.
    `event` — NewMessage или Album: нужны только sender_id и respond()."""
    sender_id = event.sender_id
    async with _submit_lock(sender_id):
        pending = db.get_pending_admin_input(sender_id)
        letter = SUBMIT_LETTER_BY_KIND.get(pending["kind"]) if pending else None
        if letter is None:
            return  # черновик успели отправить/отменить, пока шло скачивание предыдущего сообщения
        payload = pending["payload"] or {"paths": [], "note": None}
        order_id = pending["order_id"]

        if not _is_authorized(sender_id):  # сняли доступ (/remove_writer) посреди сдачи
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            return
        if text.startswith("/"):
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            return  # передумал — команда обработается своим хендлером

        order = db.get_order(order_id)
        error = _submit_precheck(order, sender_id, letter, for_button=True)
        if error:
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            await event.respond(f"{error}\nЧерновик сдачи сброшен.")
            return

        has_files = any(m.file for m in messages)
        if not has_files and not text:
            await event.respond("Пришлите файл или текст — либо нажмите кнопку под предыдущим сообщением.")
            return
        new_paths, error = await _store_files(order, messages, corrections=(letter == "r"))
        if error:
            await event.respond(error)
            return

        payload["paths"] = list(payload.get("paths") or []) + new_paths
        if text:
            payload["note"] = text
        if not db.update_pending_admin_payload(sender_id, payload):
            _discard_draft_files(new_paths)
            return
        view_text, view_buttons = _submit_draft_view(order_id, letter, payload)
        await event.respond(view_text, buttons=view_buttons)


async def _submit_confirm(sender_id: int, order_id: str, client: TelegramClient | None = None) -> str | None:
    """«✅ Отправить на проверку»: None при успехе, иначе текст ошибки. Заказ читается
    заново — пока исполнитель собирал файлы, он мог измениться."""
    async with _submit_lock(sender_id):
        pending = db.get_pending_admin_input(sender_id)
        letter = SUBMIT_LETTER_BY_KIND.get(pending["kind"]) if pending else None
        if letter is None or pending["order_id"] != order_id:
            return "Эта сдача уже отправлена или отменена. Нажмите «Сдать работу» заново, если нужно."
        payload = pending["payload"] or {}
        paths = [p for p in (payload.get("paths") or []) if os.path.exists(p)]
        note = payload.get("note")

        order = db.get_order(order_id)
        error = _submit_precheck(order, sender_id, letter, for_button=True)
        if error:
            # Заказ ушёл из состояния, в котором эту сдачу вообще можно принять —
            # черновик больше никому не нужен.
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            return f"{error} Черновик сдачи сброшен."
        if letter == "w" and not paths:
            return "Сначала пришлите файл готовой работы."
        if letter == "p" and not paths:
            return "Сначала пришлите файл."
        if letter == "r" and not paths and not note:
            return "Добавьте текст ответа и/или файл."

        if letter == "w":
            _finalize_delivery(order, paths, note)
        elif letter == "p":
            await _send_preview(client, order, paths, note, sender_id)
        else:
            _finalize_reply(order, paths, note)
        db.clear_pending_admin_input(sender_id)
    return None


async def _submit_cancel(sender_id: int, order_id: str | None = None) -> bool:
    """«✖ Отмена» (order_id задан — только для этого заказа) или любая /команда
    посреди сдачи (order_id=None). Удаляет скачанные файлы. False — отменять нечего."""
    async with _submit_lock(sender_id):
        pending = db.get_pending_admin_input(sender_id)
        if pending is None or pending["kind"] not in SUBMIT_LETTER_BY_KIND:
            return False
        if order_id is not None and pending["order_id"] != order_id:
            return False
        _discard_draft_files((pending["payload"] or {}).get("paths"))
        db.clear_pending_admin_input(sender_id)
        return True


# Админская «📝 Заменить файл» (issues.md #27) — тоже черновик: файлы (по одному,
# несколькими сообщениями или альбомом) сначала копятся в payload["paths"], и только
# потом админ выбирает, что с ними сделать: заменить все файлы сдачи, добавить к
# текущим или заменить конкретный. Раньше первый же файл затирал весь список
# (работа + антиплагиат → один файл), а альбом обрабатывался по сообщению — каждое
# затирало предыдущее и рассылало новую карточку всем админам.
# payload = {"paths": новые файлы, "text": новый текст ответа (только для ответа на
# правки, из подписи), "base": список файлов заказа, который админ видел в последнем
# сообщении черновика — номера кнопок «Вместо N» относятся к нему}.
REPLACE_KIND_BY_LETTER = {"d": "replace_delivery", "r": "replace_reply"}
REPLACE_LETTER_BY_KIND = {kind: letter for letter, kind in REPLACE_KIND_BY_LETTER.items()}
REPLACE_PER_FILE_BUTTONS_MAX = 8  # дальше — только «заменить все»/«добавить»


def _replace_current_paths(order: dict, letter: str) -> list[str]:
    return list(order["deliverable_paths"] if letter == "d" else order["worker_reply_paths"])


def _replace_still_pending(order: dict, letter: str) -> bool:
    """Тот же принцип, что и в _apply_reject_* — не подменяем файл того, что
    уже могли отправить клиенту, пока карточка висела у второго админа."""
    if letter == "d":
        return bool(order["status"] == "in_progress" and order.get("delivered_at"))
    return bool(order.get("worker_replied_at"))


NOT_PENDING_TEXT = "Эта работа уже не ждёт проверки — возможно, её уже отправили клиенту или обработал другой админ."


def _short_name(path: str, limit: int = 32) -> str:
    name = Path(path).name
    return name if len(name) <= limit else name[: limit - 1] + "…"


def _replace_draft_view(order_id: str, letter: str, current: list[str], payload: dict,
                        intro: bool = False) -> tuple[str, list]:
    what = "готовой работы" if letter == "d" else "ответа на правки"
    listing = "\n".join(f"{i}. {Path(p).name}" for i, p in enumerate(current, 1)) or "(файлов нет)"
    text = f"📝 {briefs.title(order_id)} — замена файлов {what}.\n\nСейчас в сдаче:\n{listing}"
    cancel = [Button.inline("✖ Отмена", f"rpl:no:{letter}:{order_id}")]
    if intro:
        if letter == "d":
            hint = ("Подпись к файлу клиенту не уходит — клиент получит файлы со стандартным сообщением.")
        else:
            hint = ("Подпись к файлу станет новым текстом ответа, который клиент получит как есть "
                    "(без подписи текст останется прежним).")
        text += (
            "\n\nПришлите новый файл(ы) — можно несколькими сообщениями или альбомом. "
            f"{hint}\nПотом выберите: заменить все файлы, добавить к текущим или заменить конкретный."
        )
        return text, [cancel]

    new = payload.get("paths") or []
    text += "\n\nНовые файлы:\n" + "\n".join(f"• {Path(p).name}" for p in new)
    if letter == "r" and payload.get("text"):
        text += f"\n\nНовый текст ответа клиенту: «{payload['text']}»"
    text += "\n\nЕщё файл — или выберите, что сделать:"

    rows = []
    if current:
        rows.append([Button.inline("🔁 Заменить все файлы", f"rpl:all:{letter}:{order_id}")])
        rows.append([Button.inline("➕ Добавить к текущим", f"rpl:add:{letter}:{order_id}")])
        if 1 < len(current) <= REPLACE_PER_FILE_BUTTONS_MAX:
            for i, p in enumerate(current):
                rows.append([Button.inline(f"🔁 Вместо {i + 1}. {_short_name(p)}", f"rpl:{i}:{letter}:{order_id}")])
    else:
        rows.append([Button.inline("✅ Применить", f"rpl:add:{letter}:{order_id}")])
    rows.append(cancel)
    return text, rows


def _review_over(order: dict | None, letter: str) -> str | None:
    """Почему по этой карточке проверки уже нечего решать; None — ещё можно. Спрашиваем до «напишите следующим сообщением»,
    а не после (issues.md #135)."""
    if order is None:
        return "Заказ не найден."
    waits = order.get("delivered_at") and order["status"] == "in_progress" if letter == "d" else order.get("worker_replied_at")
    return None if waits and order["status"] not in agent._CLOSED_STATUSES else NOT_PENDING_TEXT


async def _replace_start(sender_id: int, letter: str, order_id: str) -> tuple[str | None, tuple[str, list] | None]:
    """Нажата «📝 Заменить файл» на карточке проверки. (ошибка, None) или (None, вид)."""
    order = db.get_order(order_id)
    if error := _review_over(order, letter):
        return error, None
    if not _replace_still_pending(order, letter):
        return NOT_PENDING_TEXT, None
    kind = REPLACE_KIND_BY_LETTER[letter]
    current = _replace_current_paths(order, letter)
    async with _submit_lock(sender_id):
        previous = db.get_pending_admin_input(sender_id)
        if previous and previous["kind"] == kind and previous["order_id"] == order_id and (previous["payload"] or {}).get("paths"):
            payload = previous["payload"]
            payload["base"] = current
            db.update_pending_admin_payload(sender_id, payload)
            return None, _replace_draft_view(order_id, letter, current, payload)
        if previous:
            _discard_draft_files((previous["payload"] or {}).get("paths"))
        payload = {"paths": [], "text": None, "base": current}
        db.set_pending_admin_input(sender_id, kind, order_id, payload)
    return None, _replace_draft_view(order_id, letter, current, payload, intro=True)


async def _replace_collect(event, messages: list, text: str) -> None:
    """Очередное сообщение (или альбом целиком) админа, пока открыта замена файла."""
    sender_id = event.sender_id
    async with _submit_lock(sender_id):
        pending = db.get_pending_admin_input(sender_id)
        letter = REPLACE_LETTER_BY_KIND.get(pending["kind"]) if pending else None
        if letter is None:
            return
        payload = pending["payload"] or {"paths": [], "text": None}
        order_id = pending["order_id"]

        if _role_for(sender_id) != "admin" or text.startswith("/"):
            # сняли права посреди замены — или админ передумал: команда обработается своим хендлером
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            return

        order = db.get_order(order_id)
        if order is None or not _replace_still_pending(order, letter):
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            await event.respond("Заказ не найден." if order is None else NOT_PENDING_TEXT)
            return

        if not any(m.file for m in messages):
            await event.respond("Прикрепите файл замены к сообщению (или отправьте команду, чтобы отменить).")
            return
        new_paths, error = await _store_files(order, messages, corrections=(letter == "r"))
        if error:
            await event.respond(error)
            return

        current = _replace_current_paths(order, letter)
        payload["paths"] = list(payload.get("paths") or []) + new_paths
        if letter == "r" and text:
            payload["text"] = text
        payload["base"] = current
        if not db.update_pending_admin_payload(sender_id, payload):
            _discard_draft_files(new_paths)
            return
        view_text, view_buttons = _replace_draft_view(order_id, letter, current, payload)
    await event.respond(view_text, buttons=view_buttons)


async def _replace_apply(client: TelegramClient, sender_id: int, action: str, letter: str,
                         order_id: str) -> tuple[str | None, str | None, tuple[str, list] | None]:
    """Кнопка под черновиком замены: action ∈ {"all", "add", "no", "<индекс>"}.
    Возвращает (ошибка, заметка для сообщения черновика, новый вид черновика или None).
    Новый вид — когда файлы сдачи изменились с тех пор, как админ видел список
    (исполнитель досдал файл через /deliver): номер в кнопке мог уже указывать не туда."""
    async with _submit_lock(sender_id):
        pending = db.get_pending_admin_input(sender_id)
        if (pending is None or pending["kind"] != REPLACE_KIND_BY_LETTER[letter]
                or pending["order_id"] != order_id):
            return "Эта замена уже применена или отменена.", None, None
        payload = pending["payload"] or {}

        if action == "no":
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            return None, "✖ Замена отменена, новые файлы удалены.", None

        order = db.get_order(order_id)
        if order is None or not _replace_still_pending(order, letter):
            _discard_draft_files(payload.get("paths"))
            db.clear_pending_admin_input(sender_id)
            return ("Заказ не найден." if order is None else NOT_PENDING_TEXT), None, None

        new = [p for p in (payload.get("paths") or []) if os.path.exists(p)]
        if not new:
            return "Сначала пришлите файл замены.", None, None

        current = _replace_current_paths(order, letter)
        if current != payload.get("base"):
            payload["base"] = current
            db.update_pending_admin_payload(sender_id, payload)
            return ("Файлы в сдаче изменились — проверьте список и выберите снова.", None,
                    _replace_draft_view(order_id, letter, current, payload))

        if action == "all":
            result, what = new, "заменил все файлы"
        elif action == "add":
            result, what = current + new, "добавил файл(ы)"
        else:
            index = int(action)
            if not 0 <= index < len(current):
                return "Нет такого файла — выберите снова.", None, None
            result = current[:index] + new + current[index + 1:]
            what = f"заменил файл «{Path(current[index]).name}»"

        if letter == "d":
            order["deliverable_paths"] = result
            order["deliverable_approved"] = False
            order["deliverable_review_notified"] = True  # карточку разошлём сами, ниже
            notice = f"{briefs.title(order)}: администратор {what} в готовой работе перед отправкой клиенту."
        else:
            order["worker_reply_paths"] = result
            if payload.get("text"):
                order["worker_reply_text"] = payload["text"]
            order["worker_reply_approved"] = False
            order["worker_reply_review_notified"] = True
            notice = f"{briefs.title(order)}: администратор {what} в ответе на правки перед отправкой клиенту."
        _save(order)
        db.clear_pending_admin_input(sender_id)
        _discard_draft_files([p for p in current if p not in result])  # заменённые файлы (issues.md #28)

    claimed_by = _claimant(order)
    if claimed_by:
        try:
            await client.send_message(claimed_by, notice)
        except Exception:
            logger.exception("Failed to notify claimant=%s about replaced file order_id=%s", claimed_by, order_id)
    if letter == "d":
        await _send_deliverable_review(client, order)
    else:
        await _send_reply_review(client, order)
    names = ", ".join(Path(p).name for p in result)
    return None, f"✅ Готово: {what}. В сдаче теперь: {names}. Карточка на одобрение отправлена заново.", None


def _queue_card_id(session: dict, kind: str) -> str:
    """Ключ карточки в очереди «📥 Ждут решения»: у одного заказа может одновременно
    висеть эскалация чата и проверка сдачи, поэтому номер заказа не годится. Без «:»,
    чтобы влезть в m:full:queue:<n>:<ключ> (callback_data делится по «:»)."""
    if kind == "esc":
        return f"e-{session['persona']}-{session['chat_id']}"
    return f"{kind}-{session['order_id']}"


def _alert_nav_row(card_id: str | None) -> list:
    """Нижний ряд разовых уведомлений админам: «📖 Подробнее» открывает эту же карточку
    в очереди «📥 Ждут решения» (в том же сообщении), «🏠 Меню» — главную (issues.md #40)."""
    row = []
    if card_id:
        row.append(Button.inline("📖 Подробнее", _fit_callback(f"m:full:queue:0:{card_id}", "m:cat:queue:0")))
    row.append(Button.inline("🏠 Меню", "m:home"))
    return row


async def _claimant_names(client: TelegramClient, session: dict) -> dict:
    """{id исполнителя: @username} для строки «✍️» в карточке админу; пусто, если заказ не взят."""
    claimant = _claimant(session)
    return {claimant: await _display_name(client, claimant)} if claimant else {}


async def _send_card(client: TelegramClient, to: int, text: str, buttons, files=None,
                     files_caption: str | None = None):
    """Карточка с кнопками и файлы к ней — двумя сообщениями.

    Telethon отправляет список файлов (даже из одного) альбомом — SendMultiMediaRequest,
    у которого нет reply_markup, и buttons= молча теряются (issues.md #22). Поэтому
    файлы уходят первым сообщением без кнопок, а карточка — следом обычным сообщением:
    кнопки всегда на месте и внизу, а текст не упирается в лимит подписи (1024).
    Если файлы не ушли, карточка всё равно отправляется — с пометкой об этом."""
    if files:
        try:
            failed = await send_files(client, to, list(files), files_caption, fatal=_UNREACHABLE_ERRORS)
        except _UNREACHABLE_ERRORS:
            raise   # карточка тоже не дойдёт — пусть вызывающий отметит человека (issues.md #57)
        if len(failed) == len(files):
            text += "\n\n⚠️ Файлы к этой карточке отправить не удалось."
        elif failed:
            text += "\n\n⚠️ Не отправились файлы: " + ", ".join(_one_line(Path(p).name, 60) for p in failed) + "."
    # Длинная тема/пожелания/правки клиента могли не влезть и в 4096 — тогда
    # карточка не уходила совсем (issues.md #26); кнопки остаются на последнем куске.
    return await send_long_message(client, to, text, buttons=buttons)   # последнее сообщение — с кнопками


async def _broadcast_new_orders(client: TelegramClient) -> None:
    for session in db.list_unbroadcast_orders():
        if briefs.awaited(session):
            continue
        files = _uploaded_files(session["persona"], session["chat_id"], session.get("order_started_at"), session.get("order_id"))
        buttons = [[Button.inline("✅ Взять заказ", f"claim:{session['order_id']}")], [_more_button("orders", session["order_id"])]]
        for telegram_id in _reachable_subscribers():
            role = _role_for(telegram_id)
            if role is None:
                continue
            text = "🆕 Новый заказ\n\n" + _format_order(session, role)
            try:
                await _send_card(client, telegram_id, text, buttons, files,
                                 f"Файлы клиента: {briefs.title(session)}")
            except _UNREACHABLE_ERRORS as exc:
                await _mark_unreachable(client, telegram_id, exc)
            except Exception:
                logger.exception("Failed to broadcast order_id=%s to subscriber=%s", session["order_id"], telegram_id)

        session["broadcast_sent"] = True
        _save(session)


async def _notify_corrections(client: TelegramClient) -> None:
    """Клиент запросил правки — уведомляем ТОЛЬКО того, кто взял заказ в работу
    (не рассылка всем), с текстом правок и всем, что клиент прислал по заказу."""
    for session in db.list_pending_corrections():
        claimed_by = session["claimed_by"]
        if not claimed_by:
            continue
        if _claimant(session) is None:
            # Исполнитель снят с команды — правки и файлы клиента ему не шлём, а один раз
            # говорим админам, что заказ надо передать (issues.md #25). Правки остаются в
            # очереди и уйдут новому исполнителю после /reassign.
            if not session.get("orphan_alerted"):
                name = await _display_name(client, claimed_by)
                await _alert_admins(
                    client,
                    f"⚠️ Пришли правки: {briefs.title(session)}. Но исполнитель {name} больше "
                    "не в команде — правки ему не отправлены. Передайте заказ — правки уйдут новому "
                    "исполнителю.",
                    _hand_over_buttons(session["order_id"]),
                )
                session["orphan_alerted"] = True
                _save(session)
            continue
        prefix = "🚨 СРОЧНО — " if session.get("correction_urgent") else ""
        if session.get("worker_replied_at"):
            # Клиент дописал правки, пока прежний ответ на проверке у админа (issues.md #24):
            # ответить сейчас нельзя (_submit_precheck), после отправки прежнего ответа
            # клиенту scheduler снова поставит правки в очередь — придёт карточка с кнопкой.
            text = (
                f"🔧 {prefix}Клиент дописал правки: {briefs.title(session)}\n"
                f"Ваш ответ пока на проверке у администратора.\n\n{session['correction_text']}\n\n"
                "Ответить на них можно будет после проверки — придёт ещё одно уведомление с кнопкой."
            )
            buttons = None
        else:
            text = (
                f"🔧 {prefix}Правки: {briefs.title(session)}\n\nКлиент просит исправить:\n{session['correction_text']}\n\n"
                "Ответить (можно приложить файл) — кнопкой ниже."
            )
            buttons = [[Button.inline("📤 Ответить на правки", f"sub:r:{session['order_id']}")]]
        files = _uploaded_files(session["persona"], session["chat_id"], session.get("order_started_at"), session.get("order_id"))
        try:
            await _send_card(client, claimed_by, text, buttons, files,
                             f"Файлы клиента: {briefs.title(session)}")
        except Exception:
            logger.exception("Failed to notify claimant=%s about correction order_id=%s", claimed_by, session["order_id"])
            # Повторим на следующем тике, но после нескольких неудач подряд говорим админам —
            # раньше это молча ретраилось вечно (issues.md #25).
            session["correction_notify_failures"] = session.get("correction_notify_failures", 0) + 1
            if session["correction_notify_failures"] == CORRECTION_NOTIFY_ALERT_AFTER:
                name = await _display_name(client, claimed_by)
                await _alert_admins(
                    client,
                    f"⚠️ Не удаётся отправить исполнителю {name} правки: {briefs.title(session)} "
                    f"({CORRECTION_NOTIFY_ALERT_AFTER} попытки подряд). Возможно, он заблокировал бота. "
                    "Попытки продолжаются; заказ можно передать другому.",
                    _hand_over_buttons(session["order_id"]),
                )
            _save(session)
            continue

        session["correction_notified"] = True
        session["correction_notify_failures"] = 0
        session["status"] = "revision_in_progress"
        _save(session)


_new_file_failures: dict[str, int] = {}      # заказ → неудачных отправок подряд; после перезапуска счёт с нуля


async def _notify_new_files(client: TelegramClient) -> None:
    """Клиент прислал файл к заказу, который уже в работе, — тому, кто его взял (issues.md #101). Заказ ещё не взят —
    файл ждёт в очереди. Клиента, цену и чеки исполнитель не видит."""
    for order_id, paths in db.files_for_writers().items():
        order = db.get_order(order_id)
        files = [p for p in paths if Path(p).exists()]
        if order is None or order["status"] in agent._CLOSED_STATUSES or not files:
            db.queue_files_for_writer(paths, waiting=False)
            continue
        claimed_by = _claimant(order)
        if claimed_by is None:
            if order.get("claimed_by") and not order.get("orphan_alerted"):
                await _alert_admins(client, f"⚠️ Клиент прислал файл: {briefs.title(order)}. Но исполнитель больше не в команде. "
                                            "Передайте заказ — файл уйдёт новому исполнителю.", _hand_over_buttons(order_id))
                order["orphan_alerted"] = True
                _save(order)
            continue
        text = (f"📎 Новый файл от клиента: {briefs.title(order)}\nПосмотрите, нет ли в нём новых требований: "
                "если они меняют работу, напишите администратору.")
        try:
            await _send_card(client, claimed_by, text, None, files, f"Файлы клиента: {briefs.title(order)}")
        except Exception:
            logger.exception("Failed to send new files to claimant=%s order_id=%s", claimed_by, order_id)
            _new_file_failures[order_id] = _new_file_failures.get(order_id, 0) + 1
            if _new_file_failures[order_id] == CORRECTION_NOTIFY_ALERT_AFTER:
                await _alert_admins(client, f"⚠️ Не удаётся отправить исполнителю новый файл клиента: {briefs.title(order)} "
                                            f"({CORRECTION_NOTIFY_ALERT_AFTER} попытки подряд). Возможно, он заблокировал бота. "
                                            "Попытки продолжаются; заказ можно передать другому.", _hand_over_buttons(order_id))
            continue
        _new_file_failures.pop(order_id, None)
        db.queue_files_for_writer(paths, waiting=False)


async def _alert_admins(client: TelegramClient, text: str, buttons=None) -> None:
    for admin_id in _admin_ids():
        try:
            await client.send_message(admin_id, text, buttons=buttons)
        except Exception:
            logger.exception("Failed to send alert to admin=%s", admin_id)


def _paused_scope_note(session: dict) -> str:
    """Пауза глушит весь чат, а не один заказ (issues.md #36) — при нескольких открытых заказах
    админ должен это видеть: бот молчит по всем ним."""
    orders = db.list_chat_orders(session["persona"], session["chat_id"])
    if not agent._is_multi(orders):
        return ""
    live = agent._live_orders(orders)
    done = sum(agent._on_guarantee(o) for o in live)     # сданные на гарантии — не «открытые» (issues.md #94)
    counts = ([f"открытых заказов: {len(live) - done}"] if len(live) > done else []) + (
        [f"сданных на гарантии: {done}"] if done else [])
    return (f"⚠️ У клиента {', '.join(counts)} — пауза действует на весь чат, бот молчит по всем ним. "
            "Ниже — заказ, о котором шла речь.\n\n")


def _decision_body(session: dict, names: dict | None, full: bool, task: bool = False) -> str:
    """Общая часть карточек «Ждут решения» (эскалация, проверка сдачи/ответа, оплата):
    та же короткая или полная карточка заказа, что и в разделах меню (issues.md #40)."""
    body = (_full_card if full else _short_card)(session, "admin", names)
    # Предупреждения, без которых решение принимать нельзя (клиент дописал правки после
    # ответа, срочно), — и в короткой карточке тоже.
    if task and not full:
        body = "\n".join([body, *_task_block(session, "admin"), ""]).rstrip()
    warnings = [line for line in _status_notes(session) if line.startswith(("➕", "🚨")) and line not in body]
    return "\n".join([body, *warnings])


def _escalation_card(session: dict, names: dict | None = None, full: bool = False) -> tuple[str, list]:
    """Текст и кнопки карточки эскалации — общие для разового пуша
    (_notify_escalations), дашборда /escalations и очереди «📥 Ждут решения»,
    чтобы не держать несколько текстов в синхроне вручную. Без chat_id и без
    подсказок «пришлите /resume …» — всё делается кнопками (issues.md #40)."""
    persona_label = PERSONA_LABELS.get(session["persona"], session["persona"])
    body = _decision_body(session, names, full) if session.get("order_id") else f"👤 {_client_label(session)}"
    resume_button = Button.inline("▶️ Включить бота", f"resume_esc:{session['persona']}:{session['chat_id']}")
    # «Не напоминать мне» — только нажавшему (_apply_mute_me); «…всем» / «Оставить
    # выключенным» — всем админам сразу (_apply_keep_off). Чат в обоих случаях на паузе.
    mute_me_button = Button.inline("🔕 Не напоминать мне", f"mute_me_esc:{session['persona']}:{session['chat_id']}")

    if session.get("escalation_source") == "manual":
        # Админ сам написал клиенту напрямую из аккаунта персоны (см.
        # agent.handle_manual_admin_message) — это не спорная ситуация, поэтому
        # текст и набор кнопок другие: без "решите вопрос и пришлите /resume",
        # а с явным выбором "оставить выключенным" (просто подтвердить и убрать
        # кнопки) или "включить обратно" (бот снова отвечает в этом чате).
        text = (
            f"⏸ Бот {persona_label} на паузе — админ написал клиенту вручную из этого аккаунта.\n\n"
            f"{_paused_scope_note(session)}"
            f"{body}\n\n"
            "Бот не отвечает в этом чате, пока его не включат обратно."
        )
        buttons = [
            [Button.inline("🔒 Оставить выключенным (всем)", f"keep_off_esc:{session['persona']}:{session['chat_id']}")],
            [mute_me_button],
            [resume_button],
        ]
        return text, buttons

    text = (
        f"🚨 Нужна помощь админа — {persona_label}:\n"
        f"{_clip(session.get('escalation_reason') or 'причина не указана', FULL_FIELD_CHARS)}\n\n"
        f"{_paused_scope_note(session)}"
        f"{body}\n\n"
        f"Бот молчит в этом чате. Ответьте клиенту сами из аккаунта {persona_label} и нажмите "
        "«▶️ Включить бота». «🔕» оставляют чат на паузе и только выключают повторные "
        "напоминания — себе или всем админам."
    )
    if not agent.answers_after_resume(session["persona"], session["chat_id"], session):
        pass
    elif session["status"] in agent.turn_loop.PAY_STAGES and not agent._one_loop_enabled(session["chat_id"]):
        due = agent._due_text(session["persona"], session["chat_id"], session)
        text += (f"\n\nЕсли просто включить бота, он напишет клиенту, что нужна вся сумма — {due}, "
                 "а если так ответить нельзя (переплата, возврат, «пришли ли деньги?») — позовёт Вас снова. Деньги "
                 "пришли или решили иначе — сначала напишите клиенту.")
    elif session["status"] not in agent.turn_loop.QUOTE_STAGES:
        text += ("\n\nЕсли просто включить бота, он сам ответит клиенту по обычным условиям, а если не сможет — позовёт "
                 "Вас снова. Решили иначе — сначала напишите клиенту.")
    else:
        text += ("\n\nЕсли просто включить бота, он сам ответит клиенту по обычным условиям: цена прежняя, скидки больше "
                 "нет. Решили иначе — сначала напишите клиенту.")
    # «…всем админам» — тот же keep_off_esc, что и «Оставить выключенным» у ручного
    # перехвата: без этих кнопок единственный способ остановить напоминания раз в 30 минут —
    # снять паузу, даже если админ ещё не решил, что ответить клиенту.
    buttons = [
        [resume_button],
        [mute_me_button],
        [Button.inline("🔕 Не напоминать всем админам", f"keep_off_esc:{session['persona']}:{session['chat_id']}")],
    ]
    return text, buttons


def _apply_keep_off(persona: str, chat_id: int) -> bool:
    """«Оставить выключенным» / «Не напоминать» на карточке эскалации: чат остаётся
    на паузе, escalation_notified=True убирает его из list_pending_escalations, и
    повторные напоминания (_notify_escalations) прекращаются для всех админов.
    False, если чат уже не на паузе (кто-то успел нажать «Включить обратно»)."""
    session = db.get_session(persona, chat_id) | {"persona": persona, "chat_id": chat_id}
    if not session["paused"]:
        return False
    if not session["escalation_notified"]:
        session["escalation_notified"] = True
        _save(session)
    return True


def _muted_admins(session: dict) -> set[int]:
    """Кто из админов нажал «Не напоминать мне» именно для текущей эскалации чата."""
    if session.get("escalation_muted_for") != session.get("escalated_at"):
        return set()
    return {int(x) for x in session.get("escalation_muted_by") or []}


def _apply_mute_me(persona: str, chat_id: int, admin_id: int) -> bool:
    """«Не напоминать мне»: повторные напоминания по этой эскалации больше не идут
    нажавшему админу, остальным — идут по расписанию. Чат остаётся на паузе.
    False, если чат уже не на паузе."""
    session = db.get_session(persona, chat_id) | {"persona": persona, "chat_id": chat_id}
    if not session["paused"]:
        return False
    muted = _muted_admins(session)
    if admin_id not in muted:
        session["escalation_muted_by"] = sorted(muted | {admin_id})
        session["escalation_muted_for"] = session.get("escalated_at")
        _save(session)
    return True


def _escalation_reminder_interval_minutes(notify_count: int) -> int:
    """Расписание повторных пушей, пока эскалация открыта: 1-й пуш сразу
    (notify_count=0), следующие 4 — раз в 5 минут (доводит до 5 пушей за первые
    ~20 минут), затем 5 — раз в 15 минут, дальше — раз в 30 минут, пока админ не
    нажмёт «Resume»/«Включить обратно» (см. _apply_resume_generic)."""
    if notify_count == 0:
        return 0
    if notify_count < 5:
        return 5
    if notify_count < 10:
        return 15
    return 30


def _minutes_since(timestamp_str: str | None) -> float:
    if not timestamp_str:
        return float("inf")
    then = time.mktime(time.strptime(timestamp_str, "%Y-%m-%d %H:%M:%S"))
    return max(time.time() - then, 0) / 60


async def _mention_markdown(client: TelegramClient, telegram_id: int) -> str:
    """Настоящий Telegram-тег, а не просто текст с именем: Telethon распознаёт
    ссылку вида tg://user?id=... в markdown-сообщении и сам подменяет её на
    MentionName-сущность при отправке (см. MessageParseMethods._parse_message_text
    в самой библиотеке) — получается кликабельное подсвеченное упоминание, как
    обычный тег в группе. Если сущность админа не резолвится (ещё ни разу не
    писал ни одному из ботов), Telethon тихо превращает это обратно в plain-текст
    — сообщение всё равно уходит, просто без подсветки."""
    name = await _display_name(client, telegram_id)
    return f"[{name}](tg://user?id={telegram_id})"


async def _notify_escalations(client: TelegramClient) -> None:
    """Эскалация от ИИ, ручной перехват админом (см. agent.handle_manual_admin_message)
    и т.п. — уведомляем ОБОИХ админов с полным контекстом, и — если заказ уже
    кем-то взят в работу — отдельно самого исполнителя (один раз, при первом
    пуше; не при ручном перехвате: там спора нет и работу останавливать незачем),
    коротко и без деталей спора/клиента (тот же принцип, что и у
    _apply_pause_payment ниже), чтобы работа не продолжалась, пока админ не
    разберётся. В отличие от разового пуша раньше, эскалация теперь пушит
    админов повторно по нарастающему расписанию (_escalation_reminder_interval_minutes),
    пока кто-то явно не нажмёт «Resume»/«Включить обратно» (снимает паузу и
    останавливает напоминания — _apply_resume_generic), «Не напоминать мне»
    (_apply_mute_me — только этому админу) или «Оставить выключенным» /
    «Не напоминать всем админам» (_cb_keep_off_esc → _apply_keep_off — чат остаётся на паузе,
    но напоминания останавливаются для всех админов сразу, не только у того, кто
    нажал)."""
    for session in db.list_pending_escalations():
        count = session.get("escalation_notify_count") or 0
        last = session.get("escalation_last_notified_at") or session.get("escalated_at")
        if _minutes_since(last) < _escalation_reminder_interval_minutes(count):
            continue

        muted = _muted_admins(session)
        recipients = [a for a in _admin_ids() if a not in muted]
        if not recipients:
            # каждый админ по отдельности нажал «Не напоминать мне» — то же, что «всем»
            session["escalation_notified"] = True
            _save(session)
            continue
        text, buttons = _escalation_card(session, await _claimant_names(client, session))
        buttons = buttons + [_alert_nav_row(_queue_card_id(session, "esc"))]
        by_hand = session.get("escalation_source") == "manual"      # админ сам написал клиенту, спора нет
        # Первая карточка — не напоминание: заголовок у неё свой, первой строкой текста (issues.md #128).
        header = "" if count == 0 else (f"🔔 Напоминание #{count}\n" if by_hand else
                                        f"🚨🚨🚨 НАПОМИНАНИЕ #{count}: БОТ {session['persona'].upper()} ЖДЁТ АДМИНА 🚨🚨🚨\n")
        for admin_id in recipients:
            mention = await _mention_markdown(client, admin_id)
            try:
                await client.send_message(admin_id, f"{header}{mention}\n\n{text}", buttons=buttons)
            except Exception:
                logger.exception("Failed to notify admin=%s about escalation chat=%s", admin_id, session["chat_id"])

        if count == 0 and not by_hand:
            for claimed_by, order_ids in _chat_claimants(session["persona"], session["chat_id"]).items():
                ids = ", ".join(map(briefs.title, order_ids))
                try:
                    await client.send_message(
                        claimed_by,
                        f"⏸ {ids}\nПо заказу возникла спорная ситуация, "
                        "администратор сейчас разбирается с клиентом напрямую. Пожалуйста, "
                        "приостановите работу над заказом — сообщим, когда можно будет продолжать.",
                    )
                except Exception:
                    logger.exception("Failed to notify claimant=%s about escalation chat=%s", claimed_by, session["chat_id"])

        session["escalation_notify_count"] = count + 1
        session["escalation_last_notified_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save(session)


def _decline_card(session: dict) -> str:
    """Карточка для админов: персона сама вежливо отказала клиенту по технической теме. Только
    текст без Telegram-разметки — поля свободный ввод клиента (см. _format_order)."""
    lines = ["🚫 Отказали клиенту: техническая тема", f"📚 {briefs.title(session, subject=True)}", f"👤 {_client_label(session)}",
             *_essence_lines(session, FULL_FIELD_CHARS)]
    lines.append(f"Причина: {session.get('decline_reason') or 'не указана'}")
    lines.append("")
    lines.append(
        "Бот сам вежливо отказал клиенту, чат не на паузе. Если хотите взять заказ — напишите "
        f"клиенту вручную из аккаунта {PERSONA_LABELS.get(session['persona'], session['persona'])}: бот сам замолчит в этом чате."
    )
    return "\n".join(lines)


async def _notify_declines(client: TelegramClient) -> None:
    """Персона отказала клиенту по технической теме — оба админа узнают об этом один раз, без паузы."""
    for session in db.list_pending_declines():
        text = _decline_card(session)
        for admin_id in _admin_ids():
            try:
                await client.send_message(admin_id, text)
            except Exception:
                logger.exception("Failed to notify admin=%s about decline chat=%s", admin_id, session["chat_id"])
        session["decline_notified"] = True
        _save(session)


def _payment_review_card(session: dict, names: dict | None = None) -> tuple[str, list, list]:
    """Текст, кнопки и файлы карточки проверки оплаты — общие для разового пуша
    (_notify_payment_reviews), дашборда /payments и drill-in из /start-меню."""
    text = (
        f"💳 Проверьте оплату — {session['payment_claim_note']}.\n\n"
        f"{_decision_body(session, names, False)}\n\n"
        "Если перевода нет в банке — «⏸ Оплаты нет»: клиента попросят уточнить оплату, "
        "а исполнителя (если заказ уже взят) — приостановиться."
    )
    # Скриншот(ы), приложенные именно к этому confirm_payment_sent, отдельно от
    # остальных файлов клиента (методичка и т.п.) — см. agent._tool_confirm_payment_sent.
    proof_files = session.get("payment_proof_paths") or []
    all_files = _uploaded_files(session["persona"], session["chat_id"], session.get("order_started_at"), session.get("order_id"))
    other_count = len([f for f in all_files if f not in proof_files])
    if other_count:
        text += f"\n\nЕщё файлов в переписке (методичка и т.п.): {other_count}."
    files = proof_files or all_files
    buttons = [[Button.inline("⏸ Оплаты нет", f"pause_payment:{session['order_id']}")]]
    if files:
        buttons.append([Button.inline("📎 Чек", f"m:proof:{session['order_id']}")])
    return text, buttons, files


async def _notify_payment_reviews(client: TelegramClient) -> None:
    """Клиент заявил, что перевёл деньги (ручная оплата, никто это не проверял
    автоматически) — уведомляем ОБОИХ админов постфактум, с любым чеком/
    скриншотом, который клиент прислал, чтобы можно было свериться с банком."""
    for session in db.list_pending_payment_reviews():
        text, buttons, files = _payment_review_card(session, await _claimant_names(client, session))
        # Оплаты нет в очереди «Ждут решения» (у проверки оплаты нет состояния «решено» —
        # см. issues.md #40), поэтому здесь только «🏠 Меню», без «📖 Подробнее». И это
        # «Меню» открывает главную НОВЫМ сообщением: после уведомления проверка пропадает
        # из списков меню, и эта карточка — единственное место с «⏸ Оплаты нет»; заменить
        # её меню значит потерять кнопку (issues.md #41).
        buttons = buttons + [[Button.inline("🏠 Меню", "m:homenew")]]
        delivered = 0
        cards = []
        for admin_id in _admin_ids():
            try:
                sent = await _send_card(client, admin_id, text, buttons, files,
                                        f"Чек / файлы клиента: {briefs.title(session)}")
                delivered += 1
                if getattr(sent, "id", None) and len(split_text(text)) == 1:
                    cards.append([admin_id, sent.id])   # карточку из одного сообщения можно обновить (#70)
            except Exception:
                logger.exception("Failed to notify admin=%s about payment review chat=%s", admin_id, session["chat_id"])
        if not delivered:
            continue  # ни один админ не получил — повторим на следующем тике (issues.md #26)

        session["payment_claim_notified"] = True
        session["payment_card_msgs"] = cards
        _save(session)


# ── Поступление денег: решает админ (issues.md #113) ───────────────────────────────

MONEY_SUM_KIND = "money_sum"      # ждём от админа, сколько пришло
MONEY_DECIDED = {"yes": "✅ Деньги пришли", "no": "❌ Перевод не нашли", "part": "✏️ Пришла другая сумма"}


def _money_totals(payment: dict) -> tuple[int, int]:
    """(сколько ждём всего, сколько уже пришло частями раньше)"""
    before = db.arrived_before(db.chat_payments(payment["persona"], payment["chat_id"]), payment["orders"], payment["id"])
    return sum(o["due"] for o in payment["orders"]), before


def _money_card(payment: dict, confirm: str = "") -> tuple[str, list]:
    """Карточка заявленного перевода. confirm — «yes»/«no»: вопрос перед вторым нажатием. Только для админов."""
    orders = [db.get_order(o["order_id"]) or {"order_id": o["order_id"]} for o in payment["orders"]]
    labels, (total, before) = {o["order_id"]: briefs.title(o if o.get("persona") else None) for o in orders}, _money_totals(payment)
    client = next((o for o in orders if o.get("persona")), payment)
    lines = [f"💰 Проверьте поступление: {total - before} ₽", f"👤 {_client_label(client)}", ""]
    lines += [f"• {labels[o['order_id']]}: {'доплата' if o['final'] else 'предоплата'} {o['due']} ₽" for o in payment["orders"]]
    if before:
        lines.append(f"Раньше уже пришло {before} ₽ из {total} ₽")
    lines += ["", f"💬 Клиент: «{_one_line(payment['words'], 600)}»" if payment["words"] else "💬 Клиент прислал только чек",
              f"🧾 {payment['hint'][:1].upper()}{payment['hint'][1:]} (прочитала модель — сверьте с банком)" if payment["receipts"] else "🧾 Чека нет"]
    sent = {o["order_id"] for o in orders if o.get("owes_balance")}        # работа уже у клиента (#115)
    after = [text for text, fits in (("заказ уйдёт исполнителям", lambda o: not o["final"]),
                                     ("клиент получит файлы", lambda o: o["final"] and o["order_id"] not in sent),
                                     ("заказ будет оплачен полностью: файлы уже у клиента", lambda o: o["order_id"] in sent))
             if any(fits(o) for o in payment["orders"])]
    data = lambda action: f"money:{action}:{payment['id']}"      # noqa: E731
    if payment["decision"]:
        return "\n".join([*lines, "", _money_stamp(payment)]), []
    if confirm:
        question = (f"❓ {total - before} ₽ точно пришли? Сразу после этого {' и '.join(after)}." if confirm == "yes"
                    else "❓ Перевода точно нет? Клиента попросят прислать чек или проверить перевод.")
        return "\n".join([*lines, "", question]), [
            [Button.inline("Да, пришли" if confirm == "yes" else "Да, не пришли", data(f"{confirm}!"))], [Button.inline("◀️ Назад", data("back"))]]
    lines += ["", f"После «Деньги пришли» {' и '.join(after)}. До этого ничего не происходит, клиент знает, что оплату проверяют."]
    buttons = [[Button.inline("✅ Деньги пришли", data("yes"))], [Button.inline("❌ Не пришли", data("no"))],
               [Button.inline("✏️ Пришла другая сумма", data("sum"))]]
    if payment["receipts"]:
        buttons.append([Button.inline("🧾 Чек", data("file"))])
    if not payment["muted"]:
        buttons.append([Button.inline("🔕 Не напоминать", data("mute"))])
    return "\n".join(lines), buttons


def _money_stamp(payment: dict, who: str = "") -> str:
    amount = f": {payment['amount']} ₽" if payment["decision"] == "part" else ""
    return f"{MONEY_DECIDED[payment['decision']]}{amount}" + (f" · {who}" if who else "") + f", {_human_time(payment['decided_at'])}"


async def _notify_money(client: TelegramClient) -> None:
    """Карточка о переводе — всем админам, и повторно по тому же расписанию, что эскалации, пока её не решили."""
    for payment in db.open_payments():
        count = payment["notify_count"]
        if payment["muted"] or _minutes_since(payment["last_notified_at"]) < _escalation_reminder_interval_minutes(count):
            continue
        text, buttons = _money_card(payment)
        if count:
            text = f"⏰ Напоминание: клиент ждёт\n{text}"
        buttons = buttons + [[Button.inline("🏠 Меню", "m:homenew")]]
        cards = list(payment["cards"])
        for admin_id in _admin_ids():
            try:
                sent = await _send_card(client, admin_id, text, buttons, None if count else payment["receipts"], "Чек клиента")
                if getattr(sent, "id", None):
                    cards.append([admin_id, sent.id])
            except Exception:
                logger.exception("Failed to notify admin=%s about payment=%s", admin_id, payment["id"])
        if len(cards) > len(payment["cards"]):      # не дошло никому — повторим на следующем тике
            db.update_payment(payment["id"], notify_count=count + 1, last_notified_at=time.strftime("%Y-%m-%d %H:%M:%S"), cards=cards)


async def _money_decide(client: TelegramClient, payment_id: int, decision: str, admin_id: int, amount: int | None = None) -> str:
    """Записать решение; заказы двигает аккаунт персоны (inbox.apply_payment). Возвращает ответ админу."""
    done = db.decide_payment(payment_id, decision, admin_id, amount)
    payment = db.get_payment(payment_id)
    stamp = _money_stamp(payment, await _display_name(client, payment["decided_by"]))
    if not done:
        return f"Уже решено: {stamp}"
    text = _money_card(payment)[0].rsplit("\n", 1)[0] + f"\n{stamp}"
    for chat_id, message_id in payment["cards"]:        # у всех админов: старой карточкой решить второй раз нельзя
        try:
            await client.edit_message(chat_id, message_id, text, buttons=[[Button.inline("🏠 Меню", "m:homenew")]])
        except Exception as exc:
            logger.warning("payment card %s was not updated chat=%s: %s", payment_id, chat_id, exc)
    return stamp


def _money_amount(payment: dict, text: str) -> tuple[int | None, str]:
    """(сумма, ошибка) из сообщения админа. Полная сумма — это «Деньги пришли», её здесь не принимаем."""
    digits = re.sub(r"[\s₽]|руб\w*\.?", "", text)
    total, before = _money_totals(payment)
    if not digits.isdigit() or not int(digits):
        return None, "Нужна сумма числом, например 1500. Пришлите ещё раз или нажмите «✖ Отмена»."
    if int(digits) >= total - before:
        return None, (f"Ждём {total - before} ₽. Пришло столько же или больше — нажмите «✅ Деньги пришли»; лишнее верните клиенту "
                      "сами. Пришло меньше — пришлите сумму ещё раз.")
    return int(digits), ""


# ── Вопросы персоны команде и исполнителю (issues.md #114) ─────────────────────────

ASK_TEXT_KIND, ASK_PRICE_KIND, ASK_RULE_KIND = "ask_text", "ask_price", "ask_rule"
ASK_DECIDED = {"answer": "✍️ Ответ", "refuse": "✋ Обычные условия", "price": "💰 Цена", "refunded": "💸 Деньги возвращены, заказ закрыт",
               "shown": "👀 Клиенту отправлена часть работы", "self": "🙋 Клиенту ответит админ", "gone": "☑️ Уже не нужно", "told": "✅ Сообщено"}
ASK_YES_NO = {"payment": ("✅ Деньги пришли", "❌ Не пришли"), "guarantee": ("✅ Исправить бесплатно", None),
              "deadline": ("✅ Успею", "❌ Не успею")}
ASK_URGENT = ("money_back", "complaint")        # об этих напоминаем и ночью
QUIET_HOURS = (23, 9)


def _ask_stamp(q: dict, who: str = "") -> str:
    label = (ASK_YES_NO.get(q["kind"], (None, None))[q["decision"] == "no"] if q["decision"] in ("yes", "no") else None) or ASK_DECIDED.get(q["decision"], q["decision"])
    detail = f": {q['amount']} ₽" if q["decision"] == "price" else f": {_one_line(q['answer'], 300)}" if q["answer"] else ""
    return f"{label}{detail}" + (f" · {who}" if who else "") + f", {_human_time(q['decided_at'])}"


def _ask_card(q: dict, confirm: bool = False) -> tuple[str, list]:
    """Карточка вопроса. Исполнителю — без клиента, цены и доплаты."""
    order = db.get_order(q["order_id"]) or {"order_id": q["order_id"]}
    data = lambda action: f"ask:{action}:{q['id']}"      # noqa: E731
    if q["audience"] == "writer":
        text = f"⏰ Клиент просит изменить срок. Успеете?\n📚 {briefs.title(q['order_id'])}\n\n{q['text']}"
        yes, no = ASK_YES_NO["deadline"]
        return text, [] if q["decision"] else [[Button.inline(yes, data("yes")), Button.inline(no, data("no"))]]
    title = {**one_loop.WHY_BY_CODE, "money_back": "Клиент просит вернуть деньги", "complaint": "Серьёзная жалоба", "guarantee": "Правки после гарантии",
             "preview": "Клиент просит показать часть работы", "price": "Нужна цена", "fact": "Клиент спрашивает о нас", "other": "Нужен ваш ответ"}.get(q["kind"], "Нужен ваш ответ")
    lines = [f"❓ {title}", f"👤 {_client_label(order if order.get('persona') else q)}"]
    if order.get("status"):
        volume, paid = _volume_text(order["collected"]), _paid_amount(order)
        lines.insert(1, f"📚 {briefs.title(order, subject=True)}" + (f" · {volume}" if volume else ""))
        status = agent._STATUS_HUMAN.get(order["status"], order["status"])
        lines.append(f"📍 {status[:1].upper()}{status[1:]}" + (f" · цена {order['price']} ₽" if order.get("price") else ""))
        lines += _essence_lines(order, SHORT_TOPIC_CHARS)
        if q["kind"] in ("price", "money_back", "complaint", "guarantee"):
            lines += _task_block(order, "admin")
        if q["kind"] in ("money_back", "complaint"):
            lines.append(f"💳 Клиент заплатил: {paid or 0} ₽")
    asked = "" if q["kind"] == "price" and q["text"].startswith("Назовите цену: ") else q["text"]       # это уже в заголовке
    lines += ["", *([asked] if asked else [])] + ([f"💬 Клиент: «{_one_line(q['words'], 600)}»"] if q["words"] else [])
    if q["decision"]:
        return "\n".join([*lines, "", _ask_stamp(q)]), []
    if suggest := q["payload"].get("suggest"):
        lines.append(f"💡 Предлагаю {suggest} ₽" + (f": {_one_line(q['payload'].get('why') or '', 200)}" if q["payload"].get("why") else "")
                     + "\nЭто прикидка модели, клиент её не видел.")
    if confirm:
        return "\n".join([*lines, "", "❓ Деньги клиенту уже переведены? Заказ закроется, исполнителю напишем остановить работу, клиенту — что деньги отправлены."]), [
            [Button.inline("Да, переведены", data("refunded!"))], [Button.inline("◀️ Назад", data("back"))]]
    lines += ["", "Ирина сказала клиенту, что узнает, и отвечает ему на всё остальное." if q["kind"] != "failed" else
              "Клиент ответа пока не видел. Подскажите, что ответить, или напишите ему сами."]
    buttons = [row] if q["kind"] == "preview" and (row := _preview_button(order)) else []
    if yes_no := ASK_YES_NO.get(q["kind"]):
        buttons.append([Button.inline(label, data(action)) for label, action in zip(yes_no, ("yes", "no")) if label])
    if q["payload"].get("suggest") and order.get("status") not in (None, "cancelled", "declined"):
        buttons.append([Button.inline(f"✅ Назначить {q['payload']['suggest']} ₽", data(f"take{q['payload']['suggest']}"))])
    if order.get("status") and order["status"] not in ("cancelled", "declined") and q["kind"] in ("price", "guarantee", "other", "complaint", "promise"):
        buttons.append([Button.inline("💰 Назвать цену", data("price"))])
    if q["kind"] in ("money_back", "complaint") and order.get("status") not in (None, "cancelled"):
        buttons.append([Button.inline("💸 Деньги вернули, закрыть заказ", data("refunded"))])
    buttons.append([Button.inline("✍️ Ответить", data("text"))])
    if q["kind"] not in ("failed", "price", "payment", "fact"):
        buttons.append([Button.inline("✋ Обычные условия, без исключений", data("refuse"))])
    if q["payload"].get("files"):
        buttons.append([Button.inline("🧾 Чек", data("show"))])
    buttons.append([Button.inline("🙋 Напишу клиенту сам", data("self"))] + ([] if q["muted"] else [Button.inline("🔕 Не напоминать", data("mute"))]))
    return "\n".join(lines), buttons


def _ask_is_due(q: dict, hour: int | None = None) -> bool:
    """Первая карточка — сразу, напоминания — через 30 минут, потом раз в 2 часа и не ночью."""
    count = q["notify_count"]
    if not count:
        return True
    hour = time.localtime().tm_hour if hour is None else hour
    if q["muted"] or q["kind"] not in ASK_URGENT and (hour >= QUIET_HOURS[0] or hour < QUIET_HOURS[1]):
        return False
    return _minutes_since(q["last_notified_at"]) >= (30 if count == 1 else 120)


async def _notify_questions(client: TelegramClient) -> None:
    for q in db.open_questions():
        order = db.get_order(q["order_id"]) if q["order_id"] else None
        writer = _claimant(order) if order else None
        if q["kind"] == "change":       # исполнителю для сведения: ответа не ждём
            if writer is None:
                if order is None or not order.get("claimed_by"):
                    db.decide_question(q["id"], "gone", applied=True)
                continue        # исполнитель ушёл из команды — получит тот, кому передадут заказ
            try:
                await client.send_message(writer, f"✏️ Заказ изменился: {briefs.title(order)}\n\n{q['text']}",
                                          buttons=[[_more_button("my", order["order_id"]), Button.inline("🏠 Меню", "m:homenew")]])
                db.decide_question(q["id"], "told", applied=True)
            except Exception:
                logger.exception("Failed to tell claimant=%s about change of order=%s", writer, q["order_id"])
            continue
        if not _ask_is_due(q):
            continue
        text, buttons = _ask_card(q)
        if q["audience"] == "writer":
            receivers = {writer} if writer else _admin_ids()        # исполнителя нет — решает админ
        else:
            receivers, buttons = _admin_ids(), buttons + [[Button.inline("🏠 Меню", "m:homenew")]]
        if q["notify_count"]:
            text = f"⏰ Напоминание\n{text}"
        cards = list(q["cards"])
        for to in receivers:
            try:
                sent = await _send_card(client, to, text, buttons, None if q["notify_count"] else q["payload"].get("files"), "Чек клиента")
                if getattr(sent, "id", None):
                    cards.append([to, sent.id])
            except Exception:
                logger.exception("Failed to send question=%s to=%s", q["id"], to)
        if len(cards) > len(q["cards"]):
            db.update_question(q["id"], notify_count=q["notify_count"] + 1, last_notified_at=time.strftime("%Y-%m-%d %H:%M:%S"), cards=cards)


async def _ask_decide(client: TelegramClient, question_id: int, decision: str, by: int, answer: str | None = None,
                      amount: int | None = None, payload: dict | None = None) -> str:
    """Записать решение; выполняет его и пишет клиенту аккаунт персоны (inbox.apply_question)."""
    if payload is not None:
        db.update_question(question_id, payload=payload)
    done = db.decide_question(question_id, decision, by, answer, amount, applied=decision == "self")
    q = db.get_question(question_id)
    stamp = _ask_stamp(q, await _display_name(client, q["decided_by"]) if q["decided_by"] else "")
    if not done:
        return f"Уже решено: {stamp}"
    if decision == "self":
        _apply_pause_chat(q["persona"], q["chat_id"])
    text = _ask_card(q)[0]
    text = f"{text}\n\n{stamp}" if q["audience"] == "writer" else text.rsplit("\n", 1)[0] + f"\n{stamp}"
    for chat_id, message_id in q["cards"]:
        try:
            await client.edit_message(chat_id, message_id, text, buttons=[[Button.inline("🏠 Меню", "m:homenew")]])
        except Exception as exc:
            logger.warning("question card %s was not updated chat=%s: %s", question_id, chat_id, exc)
    return stamp


def _ask_price_error(q: dict, text: str) -> tuple[int | None, str]:
    digits = re.sub(r"[\s₽]|руб\w*\.?", "", text)
    if not digits.isdigit() or not int(digits):
        return None, "Нужна вся цена работы числом, например 5000. Пришлите ещё раз или нажмите «✖ Отмена»."
    order = db.get_order(q["order_id"]) or {}
    if order.get("status") in ("in_progress", "awaiting_final_payment") and int(digits) < (order.get("prepaid_amount") or 0):
        return None, f"Клиент уже заплатил {order['prepaid_amount']} ₽ — цена не может быть меньше. Пришлите всю цену работы, вместе с уплаченным."
    return int(digits), ""


def _rules_view() -> tuple[str, list]:
    rules = db.rules()
    lines = ["📘 Правила Ирины", "", "Их добавляют кнопкой под ответом на её вопрос. Действуют для всех клиентов."]
    lines += [""] + [f"{n}. {text}" for n, (_, text) in enumerate(rules, 1)] if rules else ["", "Пока ни одного."]
    return "\n".join(lines), [[Button.inline(f"🗑 Убрать {n}", f"rule:del:{rule_id}")] for n, (rule_id, _) in enumerate(rules, 1)] + [
        [Button.inline("🏠 Меню", "m:home")]]


async def _ask_input(client: TelegramClient, event, kind: str, question_id: int, text: str) -> None:
    """Сообщение админа, которого ждала карточка вопроса."""
    sender_id, q = event.sender_id, db.get_question(question_id)
    if text.startswith("/") or _role_for(sender_id) != "admin" or q is None:
        db.clear_pending_admin_input(sender_id)
        return
    menu, payload = [[Button.inline("🏠 Меню", "m:homenew")]], None
    if kind == ASK_RULE_KIND:
        if not text or len(text) > 400:
            await event.respond("Нужна одна фраза, до 400 символов.", buttons=[_cancel_row(kind)])
            return
        db.clear_pending_admin_input(sender_id)
        db.add_rule(text, sender_id)
        await event.respond("📘 Правило сохранено, Ирина уже им пользуется. Все правила — в «⚙️ Настройки».", buttons=menu)
        return
    answer = amount = None
    if kind == ASK_PRICE_KIND:
        amount, error = _ask_price_error(q, text)
        decision = "price"
    else:
        decision, answer, error = "answer", text, "" if text else "Нужен текст обычным сообщением."
    if error and not q["decision"]:
        await event.respond(error, buttons=[_cancel_row(kind)])
        return
    db.clear_pending_admin_input(sender_id)
    stamp = await _ask_decide(client, question_id, decision, sender_id, answer, amount, payload)
    rule = [[Button.inline("📘 Сделать правилом для всех", f"ask:rule:{question_id}")]] if decision == "answer" and not q["decision"] else []
    await event.respond(stamp + ("" if q["decision"] else "\nИрина напишет клиенту."), buttons=rule + menu)


async def _refresh_payment_cards(client: TelegramClient, order_id: str) -> None:
    """Заказ взяли или передали — карточки «💳 Проверьте оплату» у админов показывают нового исполнителя
    вместо «🆓 Свободен» (issues.md #70). Ошибка правки не мешает ни захвату, ни передаче."""
    order = db.get_order(order_id)
    if not order or not order.get("payment_card_msgs") or not order.get("payment_claim_note"):
        return
    text, buttons, _files = _payment_review_card(order, await _claimant_names(client, order))
    if len(split_text(text)) > 1:
        return
    buttons = buttons + [[Button.inline("🏠 Меню", "m:homenew")]]
    for chat_id, message_id in order["payment_card_msgs"]:
        try:
            await client.edit_message(chat_id, message_id, text, buttons=buttons)
        except Exception as exc:   # удалено, не изменилось и т.п.
            logger.warning("payment card refresh failed order_id=%s chat=%s: %s", order_id, chat_id, exc)


def _left_to_pay(order: dict) -> int:
    """Вторая часть, реквизиты которой уйдут вместе с готовой работой (issues.md #115). 0 — работа уйдёт прежним порядком."""
    return max((order.get("price") or 0) - (order.get("prepaid_amount") or 0), 0) if files_first(order) else 0


def _deliverable_review_card(session: dict, names: dict | None = None,
                             full: bool = False) -> tuple[str, list, list]:
    """Текст, кнопки и файлы карточки проверки сданной работы — общие для
    _send_deliverable_review (пуш и /reviews) и очереди «📥 Ждут решения»."""
    text = (
        f"📦 Работа на проверку\n\n"
        f"{_decision_body(session, names, full, task=True)}\n\n"
        + (f"💬 Комментарий исполнителя (клиенту не уходит): {session['deliverable_note']}\n\n" if session.get("deliverable_note") else "") +
        f"📨 Клиент получит файлы с текстом: «{ready_text(session) if (left := _left_to_pay(session)) else completion_text(session)}»"
        + (f"\n💳 В том же сообщении — реквизиты второй части, {left} ₽: работа уходит до доплаты." if left else "")
    )
    if session.get("client_delivery_text"):
        text += ("\n\n✏️ Это текст админа, он уйдёт слово в слово. Поменять его можно только до "
                 "одобрения; после каждой правки карточка приходит всем админам заново.")
    buttons = [
        [Button.inline("✅ Одобрить", f"approve_delivery:{session['order_id']}")],
        [Button.inline("❌ На доработку", f"reject_delivery:{session['order_id']}")],
        [Button.inline("📝 Заменить файл", f"replace_delivery:{session['order_id']}")],
        [Button.inline("✏️ Текст клиенту", f"cdt:set:{session['order_id']}")],
    ]
    if row := _preview_button(session):
        buttons.append(row)
    if session.get("client_delivery_text"):
        buttons.append([Button.inline("↩️ Стандартный текст", f"cdt:reset:{session['order_id']}")])
    paths = session["deliverable_paths"]
    if paths:
        buttons.append([Button.inline("📎 Файлы", f"m:file:d:{session['order_id']}")])
    return text, buttons, paths


async def _send_deliverable_review(client: TelegramClient, session: dict, admin_ids: list[int] | None = None) -> int:
    """Отправляет карточку на проверку сданной работы. Общая для периодического
    тика (_notify_pending_deliveries, всем админам), мгновенной пересылки после
    замены файла админом (replace_delivery ниже) и дашборда /reviews (только
    запросившему админу, через admin_ids). Возвращает, скольким админам карточка ушла."""
    text, buttons, paths = _deliverable_review_card(session, await _claimant_names(client, session))
    buttons = buttons + [_alert_nav_row(_queue_card_id(session, "d"))]
    delivered = 0
    for admin_id in (admin_ids if admin_ids is not None else _admin_ids()):
        try:
            await _send_card(client, admin_id, text, buttons, paths,
                             f"Сданная работа: {briefs.title(session)}")
            delivered += 1
        except Exception:
            logger.exception("Failed to notify admin=%s about deliverable review order_id=%s", admin_id, session["order_id"])
    return delivered


async def _notify_pending_deliveries(client: TelegramClient) -> None:
    """Работа сдана через /deliver — клиенту ничего не уйдёт (см. check_deliveries
    в scheduler.py), пока админ не нажмёт «Одобрить»."""
    for session in db.list_pending_deliverable_reviews():
        if not await _send_deliverable_review(client, session):
            # Ни один админ карточку не получил — раньше флаг ставился всё равно, и пуша
            # больше не было никогда (issues.md #26). Повторим на следующем тике.
            continue
        session["deliverable_review_notified"] = True
        _save(session)


def _reply_warnings(session: dict) -> str:
    """Что в ответе исполнителя клиенту видеть нельзя или нечего (issues.md #112). Решает админ: слова уходят как есть."""
    text, lines = session.get("worker_reply_text") or "", []
    if agent._for_writer(text, {}) != text.strip():
        lines.append("⚠️ В тексте похоже есть контакт (телефон, @ник, почта или ссылка): клиент его увидит")
    if not session["worker_reply_paths"] and re.search(r"\bфайл|во вложени|прикреп|прилага|приложил", text, re.IGNORECASE):
        lines.append("⚠️ Исполнитель пишет о файле, а файла нет")
    return "\n\n" + "\n".join(lines) if lines else ""


def _reply_review_card(session: dict, names: dict | None = None,
                       full: bool = False) -> tuple[str, list, list]:
    """Тот же принцип, что и _deliverable_review_card, но для ответа на правки."""
    text = (
        f"🔧 Ответ на правки на проверку\n\n"
        f"{_decision_body(session, names, full, task=True)}\n\n"
        f"📨 Клиент получит этот текст как есть: "
        f"«{session.get('worker_reply_text') or DEFAULT_REVISION_REPLY_TEXT}»"
        f"{'' if session.get('worker_reply_text') else ' (исполнитель текста не написал — стандартный)'}"
        f"{_reply_warnings(session)}"
    )
    buttons = [
        [Button.inline("✅ Одобрить", f"approve_reply:{session['order_id']}")],
        [Button.inline("❌ На доработку", f"reject_reply:{session['order_id']}")],
        [Button.inline("📝 Заменить файл", f"replace_reply:{session['order_id']}")],
    ]
    paths = session["worker_reply_paths"]
    if paths:
        buttons.append([Button.inline("📎 Файлы", f"m:file:r:{session['order_id']}")])
    return text, buttons, paths


async def _send_reply_review(client: TelegramClient, session: dict, admin_ids: list[int] | None = None) -> int:
    """Тот же принцип, что и _send_deliverable_review, но для ответа на правки."""
    text, buttons, paths = _reply_review_card(session, await _claimant_names(client, session))
    buttons = buttons + [_alert_nav_row(_queue_card_id(session, "r"))]
    delivered = 0
    for admin_id in (admin_ids if admin_ids is not None else _admin_ids()):
        try:
            await _send_card(client, admin_id, text, buttons, paths,
                             f"Ответ на правки: {briefs.title(session)}")
            delivered += 1
        except Exception:
            logger.exception("Failed to notify admin=%s about reply review order_id=%s", admin_id, session["order_id"])
    return delivered


async def _notify_pending_replies(client: TelegramClient) -> None:
    """Ответ на правки сдан через /reply — тот же принцип, что и у деливери:
    клиенту ничего не уйдёт, пока админ не одобрит (см. check_correction_replies
    в scheduler.py)."""
    for session in db.list_pending_reply_reviews():
        if not await _send_reply_review(client, session):
            continue  # см. _notify_pending_deliveries (issues.md #26)
        session["worker_reply_review_notified"] = True
        _save(session)


async def _notify_client_send_failures(client: TelegramClient) -> None:
    """Планировщик персоны (scheduler._send_failed) несколько тиков подряд не может
    отправить клиенту работу / реквизиты / ответ на правки. Сам аккаунт персоны
    админам не пишет, поэтому алерт шлёт бот команды — один раз на серию неудач;
    попытки при этом продолжаются (issues.md #26)."""
    for session in db.list_unalerted_client_send_failures(CLIENT_SEND_ALERT_AFTER):
        who = session.get("client_username") or "без username"
        open_data = _odata("cd", None, session["order_id"]) if session.get("order_id") else None
        buttons = [([Button.inline("📂 Открыть заказ", open_data)] if open_data else [])
                   + [Button.inline("🏠 Меню", "m:home")]]
        delivered = 0
        for admin_id in _admin_ids():
            try:
                await client.send_message(
                    admin_id,
                    f"⚠️ Аккаунт {session['persona']} не может отправить клиенту {who} "
                    f"({briefs.title(session)}) уже "
                    f"{session['client_send_failures']} раз подряд.\n"
                    f"{session.get('client_send_failure_info') or ''}\n\n"
                    "Статус заказа не менялся, попытки продолжаются раз в минуту. Возможно, клиент "
                    f"заблокировал аккаунт или удалил чат — проверьте переписку в аккаунте {session['persona']}.",
                    buttons=buttons,
                )
                delivered += 1
            except Exception:
                logger.exception("Failed to alert admin=%s about client send failure chat=%s", admin_id, session["chat_id"])
        if not delivered:
            continue
        # Перечитываем перед записью: планировщик персоны пишет эту же строку (issues.md #20),
        # и его успешная отправка между нашим чтением и записью не должна откатиться.
        fresh = db.get_order(session["order_id"])
        if fresh is None:
            continue
        if fresh.get("client_send_failures", 0) < CLIENT_SEND_ALERT_AFTER:
            continue  # уже ушло — алерт устарел, но и флаг ставить незачем
        fresh["client_send_alerted"] = True
        _save(fresh)


def _client_due(order: dict) -> int:
    """Сколько сейчас должен клиент — только та сумма, которую бот уже назвал
    и ждёт подтверждения (см. agent._tool_request_prepayment/_tool_confirm_payment_sent):
    на стадии awaiting_prepayment это вся предоплата, на awaiting_final_payment —
    остаток. На остальных стадиях 0 — либо оплата ещё не запрошена (collecting/
    quoted/discount_offered), либо клиент уже заявил «оплатил» и бот ему верит
    (trust-on-word — см. README «Реквизиты для оплаты»), так что это больше не
    «ждём от клиента», а «ждём проверки/исполнителя»."""
    status = order.get("status")
    price = order.get("price") or 0
    prepaid = order.get("prepaid_amount") or 0
    if status == "awaiting_prepayment":
        return prepaid
    if agent.awaits_balance(order):
        return max(price - prepaid, 0)
    return 0


def _writer_due(order: dict) -> int:
    """Сколько сейчас должны исполнителю — фиксированный % от цены
    (pricing.writer_payout), с момента, когда админ одобрил сданную работу
    (deliverable_approved — см. _apply_approve_deliverable; не просто
    delivered_at, чтобы не показывать «должны», пока работу могут ещё
    вернуть на доработку), и до тех пор, пока админ не отметит /paid_writer
    <order_id>. Не привязано к тому, подтвердил ли уже клиент доплату —
    исполнитель отработал независимо от того, когда компания получит деньги."""
    if not order.get("claimed_by") or not order.get("deliverable_approved") or order.get("writer_paid"):
        return 0
    return writer_payout(order.get("price") or 0)


async def _sync_cash_register(client: TelegramClient) -> None:
    """Полностью перезаписывает вкладку «Касса» снимком того, что сейчас не
    закрыто — клиентские остатки (_client_due) и невыплаченные гонорары
    исполнителям (_writer_due). Не журнал (та роль у «Заказы» — sheets.py
    upsert_order, одна строка на заказ на все стадии), а живой список: как
    только обе стороны закрыты, заказ просто пропадает из следующего снимка."""
    rows = []
    for order in db.list_orders_with_price():
        client_due = _client_due(order)
        writer_due = _writer_due(order)
        if client_due <= 0 and writer_due <= 0:
            continue
        writer_name = await _display_name(client, order["claimed_by"]) if order.get("claimed_by") else ""
        rows.append({
            "order_id": order["order_id"],
            "persona": order["persona"],
            "client": order.get("client_username") or str(order["chat_id"]),
            "status": STATUS_LABELS.get(order.get("status"), ("", order.get("status") or ""))[1],
            "price": order.get("price"),
            "client_due": client_due,
            "writer": writer_name,
            "writer_due": writer_due,
        })

    try:
        sheets.sync_cash_register(rows)
    except Exception as exc:
        logger.exception("Failed to sync cash register to Google Sheets")
        db.record_sheet_sync_result(False, str(exc))
        return
    db.record_sheet_sync_result(True)


_last_referrals_snapshot: list | None = None


async def _sync_referrals() -> None:
    """Вкладка «Рефералы» (issues.md #63) — журнал рекомендаций и кредитов для учёта. Пишется,
    только когда журнал изменился, и в потоке: запрос к Google не держит цикл событий."""
    global _last_referrals_snapshot
    rows = db.list_referrals()
    snapshot = [{k: v for k, v in r.items() if k != "updated_at"} for r in rows]
    if snapshot == _last_referrals_snapshot:
        return
    try:
        await asyncio.to_thread(sheets.sync_referrals, rows)
    except Exception as exc:
        logger.exception("Failed to sync referrals to Google Sheets")
        db.record_sheet_sync_result(False, str(exc))
        return
    _last_referrals_snapshot = snapshot
    db.record_sheet_sync_result(True)


SHEET_SYNC_ALERT_THRESHOLD = 3  # подряд неудачных попыток синхронизации, прежде чем бить тревогу


def _plain_error(error: str | None) -> str:
    """Ошибка для людей: Google при сбое отвечает целой веб-страницей (issues.md #123)."""
    text = str(error or "неизвестна")
    if re.search(r"<(?:!doctype|html|title|style|p)\b", text, re.IGNORECASE):
        code = re.search(r"\b[45]\d\d\b", text)
        return "Google временно не отвечает" + (f" (ошибка {code.group(0)})" if code else "") + ", обычно это проходит само"
    return _clip(text, 300)


async def _check_sheet_sync_health(client: TelegramClient) -> None:
    """Google Таблица — не источник истины для бота (это data/bot.db), но на
    неё смотрят люди; молчаливое расхождение иначе никто не заметит (см.
    agent.sync_order_to_sheet, issues.md #9). Бьёт тревогу один раз за серию
    неудач — admin_alerted сбрасывается при первой же успешной синхронизации."""
    state = db.get_sheet_sync_state()
    if state["consecutive_failures"] < SHEET_SYNC_ALERT_THRESHOLD or state["admin_alerted"]:
        return
    text = (
        f"⚠️ Синхронизация с Google Таблицей не работает уже {state['consecutive_failures']} "
        f"попыток подряд (с {state['last_failure_at']}).\n"
        f"Последняя ошибка: {_plain_error(state['last_error'])}\n\n"
        "Заказы в самом боте (data/bot.db) продолжают обрабатываться нормально — "
        "проблема только с отражением в таблице."
    )
    for admin_id in _admin_ids():
        try:
            await client.send_message(admin_id, text)
        except Exception:
            logger.exception("Failed to notify admin=%s about sheet sync failure", admin_id)
    db.mark_sheet_sync_alerted()


def _parse_deadline(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date(*time.strptime(value, "%Y-%m-%d")[:3])
    except ValueError:
        return None


def _deadline_when_text(days_left: int) -> str:
    if days_left < 0:
        return f"просрочен на {-days_left} дн."
    if days_left == 0:
        return "сегодня"
    if days_left == 1:
        return "завтра"
    return f"через {days_left} дн."


# Пороги дней-до-срока → номер стадии напоминания (см. db._SESSION_EXTRA_COLUMNS
# ['deadline_reminder_stage']): чем меньше дней осталось, тем выше стадия. Идём по
# ним от большей к меньшей, чтобы не отправить два напоминания за один тик, если
# бот был выключен и пропустил промежуточный порог.
DEADLINE_REMINDER_THRESHOLDS = [(0, 3), (1, 2), (3, 1)]  # (days_left <=, stage)


async def _notify_deadline_reminders(client: TelegramClient) -> None:
    """Срок сдачи (collected['deadline'], формат ГГГГ-ММ-ДД — agent.py учит модель
    приводить его к этому формату) приближается или прошёл — напоминаем исполнителю,
    который взял заказ, а если заказ ещё никем не взят или срок уже просрочен — и
    админам, чтобы заказ не потерялся. deadline_reminder_stage не даёт слать одно и
    то же напоминание повторно на каждом тике."""
    today = date.today()
    for session in db.list_in_progress_orders():
        deadline = _parse_deadline(session["collected"].get("deadline"))
        if deadline is None:
            continue
        days_left = (deadline - today).days

        target_stage = 0
        for max_days_left, stage in DEADLINE_REMINDER_THRESHOLDS:
            if days_left <= max_days_left:
                target_stage = stage
                break
        if target_stage <= session.get("deadline_reminder_stage", 0):
            continue

        order_id = session.get("order_id") or f"{session['persona']}-{session['chat_id']}"
        text = f"⏰ Срок сдачи: {_human_day(deadline)} ({_deadline_when_text(days_left)})\n📚 {briefs.title(session)}"

        claimed_by = _claimant(session)
        recipients = {claimed_by} if claimed_by else set()
        if not claimed_by or target_stage >= 3:
            # никем не взятый заказ или уже просроченный — обязательно подключаем админов
            recipients |= _admin_ids()

        admin_ids = _admin_ids()
        for telegram_id in recipients:
            # Админу — кнопка «Передать» (просрочено или никто не взял); исполнителю — нет.
            buttons = (_hand_over_buttons(session["order_id"])
                       if telegram_id in admin_ids and telegram_id != claimed_by and session.get("order_id") else None)
            try:
                await client.send_message(telegram_id, text, buttons=buttons)
            except Exception:
                logger.exception("Failed to send deadline reminder order_id=%s to=%s", order_id, telegram_id)

        session["deadline_reminder_stage"] = target_stage
        _save(session)


# Правки висят без ответа исполнителя: (часов с последних правок >=, стадия). Стадия 1 —
# напоминание исполнителю, 2 — ему же и админам. Срочные правки — короче. Как и у сроков
# сдачи, идём от большей стадии к меньшей, чтобы после простоя не слать обе сразу.
CORRECTION_REMINDER_THRESHOLDS = [(48, 2), (24, 1)]
CORRECTION_REMINDER_THRESHOLDS_URGENT = [(8, 2), (3, 1)]


async def _notify_unanswered_corrections(client: TelegramClient) -> None:
    """Правки переданы исполнителю (revision_in_progress), а ответа всё нет — раньше
    об этом никто не напоминал: _notify_deadline_reminders смотрит только in_progress
    (issues.md #28). Отсчёт от correction_requested_at — клиент дописал правки, и
    круг напоминаний начинается заново."""
    now = time.time()
    for session in db.list_active_orders():
        if session["status"] != "revision_in_progress" or session.get("worker_replied_at"):
            continue  # ответ уже на проверке у админа — ждём не исполнителя
        requested_at = session.get("correction_requested_at")
        if not requested_at:
            continue
        try:
            hours = (now - time.mktime(time.strptime(requested_at, "%Y-%m-%d %H:%M:%S"))) / 3600
        except ValueError:
            continue
        urgent = bool(session.get("correction_urgent"))
        thresholds = CORRECTION_REMINDER_THRESHOLDS_URGENT if urgent else CORRECTION_REMINDER_THRESHOLDS
        target_stage = next((stage for min_hours, stage in thresholds if hours >= min_hours), 0)
        same_round = session.get("correction_reminder_for") == requested_at
        if target_stage <= (session.get("correction_reminder_stage", 0) if same_round else 0):
            continue

        order_id = session["order_id"]
        prefix = "🚨 СРОЧНО — " if urgent else ""
        excerpt = session.get("correction_text") or ""
        if len(excerpt) > 300:
            excerpt = excerpt[:299] + "…"
        waiting = f"{int(hours)} ч."
        claimed_by = _claimant(session)
        if claimed_by:
            try:
                await client.send_message(
                    claimed_by,
                    f"⏰ {prefix}Правки ждут вашего ответа уже {waiting}\n📚 {briefs.title(session)}\n\nКлиент просит исправить:\n{excerpt}",
                    buttons=[[Button.inline("📤 Ответить на правки", f"sub:r:{order_id}")]],
                )
            except Exception:
                logger.exception("Failed to send correction reminder order_id=%s to=%s", order_id, claimed_by)
        if target_stage >= 2 or not claimed_by:
            who = await _display_name(client, claimed_by) if claimed_by else "исполнитель больше не в команде"
            await _alert_admins(
                client,
                f"⏰ {prefix}Правки без ответа уже {waiting} ({who})\n📚 {briefs.title(session)}",
                _hand_over_buttons(order_id),
            )

        session["correction_reminder_stage"] = target_stage
        session["correction_reminder_for"] = requested_at
        _save(session)


# ── Карточки меню (issues.md #40, шаг 1) ─────────────────────────────────────
# Любой список в /start-меню — пейджер по одной карточке на экран. У заказа две
# версии карточки: короткая (по ней решают, смотреть ли дальше; влезает в экран
# телефона) и полная — по кнопке «📖 Подробнее». Обе — простой текст без разметки,
# как и _format_order: поля заказа — свободный текст клиента. Исполнитель, как и
# раньше, не видит ни клиента, ни цены, ни оплаты (issues.md #2, #11).

MONTHS_SHORT = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
PERSONA_LABELS = {"irina": "Ирина", "albert": "Альберт"}
SHORT_TOPIC_CHARS = 300    # тема в короткой карточке: настоящие темы короче
SHORT_LINE_CHARS = 60      # одна строка короткой карточки (тема и т.п.) — дальше «…»
FULL_FIELD_CHARS = 1500    # одно поле клиента в полной карточке
TASK_FIELD_CHARS = 700     # то же в коротких карточках: внизу ещё следующий шаг, он не должен обрезаться
CARD_TEXT_LIMIT = 4000     # с запасом до 4096 символов сообщения Telegram
CALLBACK_DATA_LIMIT = 64   # байт callback_data у инлайн-кнопки (лимит Telegram)
STALE_CARD_TEXT = "Карточка устарела — откройте меню: /start"


def _one_line(value, limit: int = SHORT_LINE_CHARS) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _clip(value, limit: int) -> str:
    text = str(value).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _human_day(day: date) -> str:
    return f"{day.day} {MONTHS_SHORT[day.month - 1]}"


def _human_deadline(value) -> str:
    """«20 дек (через 5 дн.)» вместо 2026-12-20. Нераспознанный срок — как есть."""
    deadline = _parse_deadline(value)
    if deadline is None:
        return _one_line(value)
    return f"{_human_day(deadline)} ({_deadline_when_text((deadline - date.today()).days)})"


def _human_time(value) -> str:
    """«сегодня в 14:02» / «вчера в 09:10» / «12 дек в 18:30» для штампов ГГГГ-ММ-ДД ЧЧ:ММ:СС."""
    try:
        moment = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(value or "")
    days_ago = (date.today() - moment.date()).days
    clock = moment.strftime("%H:%M")
    if days_ago == 0:
        return f"сегодня в {clock}"
    if days_ago == 1:
        return f"вчера в {clock}"
    return f"{_human_day(moment.date())} в {clock}"


def _volume_text(collected: dict) -> str:
    if collected.get("page_count"):
        return f"{collected['page_count']} стр."
    if collected.get("slide_count"):
        return f"{collected['slide_count']} слайдов"
    return ""


def _card_header(session: dict) -> list[str]:
    """Две строки, всегда сверху и в одном порядке: что это за работа и в каком она состоянии."""
    title, volume = f"📚 {briefs.title(session, subject=True)}", _volume_text(session["collected"])
    if volume:
        title += f" · {volume}"
    if session["status"] == "in_progress" and not session.get("claimed_by"):
        state = "🆓 Свободен"
    else:
        icon, label = STATUS_LABELS.get(session["status"], ("🔘", session["status"]))
        state = f"{icon} {label}"
    return [title, state]


def _client_label(session: dict) -> str:
    # только для админа: без username клиента больше никак не найти, а номера заказа на карточке нет (issues.md #123)
    client = session.get("client_username") or "клиент без username" + (f" (id {session['chat_id']})" if session.get("chat_id") else "")
    persona = PERSONA_LABELS.get(session.get("persona"), session.get("persona") or "?")
    return f"{client} · {persona}"


# Правки бывают только после сдачи и доплаты (agent._CORRECTION_STATUSES начинаются с completed), так что
# на них тоже оплачена вся цена — раньше карточка показывала одну предоплату (issues.md #70, «оплачено 4095 ₽»).
FULLY_PAID_STATUSES = ("awaiting_final_release", "completed", "revision_requested", "revision_in_progress")


# До отметки предоплаты prepaid_amount — сколько попросили перевести, а не сколько заплатили (issues.md #94)
NOTHING_PAID_STATUSES = ("collecting", "quoted", "discount_offered", "awaiting_prepayment")


def _paid_amount(session: dict):
    """Сколько клиент (по его словам) уже заплатил. prepaid_amount — только предоплата:
    после доплаты (awaiting_final_release / completed) оплачена вся цена, а не она одна."""
    if session.get("status") in NOTHING_PAID_STATUSES:
        return None
    if session.get("status") in FULLY_PAID_STATUSES and session.get("price") is not None and not agent.awaits_balance(session):
        return session["price"]
    return session.get("prepaid_amount")


def _money_line(session: dict) -> str | None:
    price, paid = session.get("price"), _paid_amount(session)
    if price is None and paid is None:
        return None
    parts = []
    if price is not None:
        parts.append(f"{price} ₽")
    if paid is not None:
        parts.append(f"оплачено {paid} ₽")
    elif session.get("status") == "awaiting_prepayment" and session.get("prepaid_amount"):
        parts.append(f"ждём предоплату {session['prepaid_amount']} ₽")
    return "💰 " + " · ".join(parts)


def _writer_line(session: dict, names: dict) -> str | None:
    claimed_by = session.get("claimed_by")
    if not claimed_by:
        return None
    if _claimant(session) is None:
        return "⚠️ Исполнитель больше не в команде — передайте заказ"
    return f"✍️ {names.get(claimed_by) or 'исполнитель назначен'}"


def _next_step_lines(session: dict) -> list[str]:
    """Что дальше по заказу — одна-две строки короткой карточки."""
    notes = [n for n in _status_notes(session) if not n.startswith("🚨") and n != RELEASE_PENDING_NOTE]
    lines = notes[:1]
    if not lines and session.get("claimed_by"):
        step = {"in_progress": "➡️ Ждёт сдачи",
                "revision_in_progress": "✏️ Есть правки — нужен ответ",
                "revision_requested": "🔧 Клиент прислал правки"}.get(session["status"])
        if step:
            lines.append(step)
    if session.get("correction_urgent") and session["status"] in ("revision_requested", "revision_in_progress"):
        lines.append("🚨 Правки срочные")
    if _release_pending(session):
        lines.append(RELEASE_PENDING_NOTE)
    return lines


def _short_card(session: dict, role: str, names: dict | None = None) -> str:
    """Короткая карточка: заголовок и по одному факту на строку, пустые поля не показываем."""
    names = names or {}
    lines = _card_header(session)
    if role == "admin":
        lines.append(f"👤 {_client_label(session)}")
        money = _money_line(session)
        if money:
            lines.append(money)
        writer = _writer_line(session, names)
        if writer:
            lines.append(writer)
    multi = _other_orders_lines(session, "worker")
    if multi:
        lines.append(multi[0])
    lines += _essence_lines(session, SHORT_TOPIC_CHARS, role)
    if role != "admin":
        if files := _files_line(session):
            lines.append(files)
        lines += _task_block(session, role)
    if steps := _next_step_lines(session):
        lines += [*([""] if role != "admin" else []), *steps]
    return "\n".join(lines)


# Строка под «🤝 Реферал» на карточке админа (issues.md #63).
_REFERRAL_CARD_STATE = {
    "pending": "   ✅ рекомендатель найден — получит 1000 ₽ на следующий заказ, когда клиент оплатит",
    "used": "   ✅ рекомендатель найден, его скидка уже использована",
    "unmatched": "   ❔ рекомендатель не найден (нет ника или контакта) — скидки никому",
    "ineligible": "   ❌ скидки рекомендателю нет",
}


def _full_card(session: dict, role: str, names: dict | None = None) -> str:
    """Полная карточка: всё, что нужно для работы, небольшими блоками через пустую строку."""
    names = names or {}
    collected = session["collected"]
    lines = _card_header(session)
    if role == "admin":
        lines.append(f"👤 {_client_label(session)}")
    lines.extend(_other_orders_lines(session, role))

    if collected.get("topic"):
        lines += ["", "📝 Тема", _clip(collected["topic"], FULL_FIELD_CHARS)]

    if briefs.said(collected.get("originality")):
        lines += ["", f"🎓 Оригинальность: {_clip(collected['originality'], FULL_FIELD_CHARS)}"]
    if items := briefs.todo(session):
        lines += ["", "Что нужно:", *(f"• {i}" for i in items)]
    if words := _client_words(session, role, FULL_FIELD_CHARS):
        lines += ["", *(["Со слов клиента полностью:"] if items else []), *words]
    lines += _correction_block(session)
    if files := _files_line(session):
        lines += ["", files]

    timing = []
    if collected.get("deadline"):
        timing.append(f"⏰ Срок: {_human_deadline(collected['deadline'])}")
    if session.get("claimed_at"):
        timing.append(f"🕒 Взят в работу: {_human_time(session['claimed_at'])}")
    if role == "admin":
        writer = _writer_line(session, names)
        if writer:
            timing.append(writer)
    if timing:
        lines += ["", *timing]

    if role == "admin" and collected.get("referral"):       # кто привёл клиента — исполнителю это знать незачем
        lines += ["", f"🤝 Реферал: {_clip(collected['referral'], 200)}"]
        if session.get("chat_id") is not None:
            # issues.md #63: нашёлся ли рекомендатель — кредит ему начисляется сам, без админа
            ref = db.get_referral(session["chat_id"])
            if ref:
                lines.append(_REFERRAL_CARD_STATE.get(ref["state"], ref["state"])
                             + (f" ({ref['note']})" if ref.get("note") else ""))

    if role == "admin":
        money = []
        if session.get("price") is not None:
            money.append(f"💰 Цена: {session['price']} ₽")
        if session.get("discount_type") == "referral_credit":
            money.append("🎁 В цене скидка 1000 ₽ за приведённого клиента")
        if _paid_amount(session) is not None:
            money.append(f"💵 Уже оплачено: {_paid_amount(session)} ₽")
        if money:
            lines += ["", *money]

    if notes := _status_notes(session):
        lines += ["", *notes]
    if role == "admin" and session.get("claimed_by") and _claimant(session) is None:
        lines.append("⚠️ Исполнитель больше не в команде — передайте заказ кнопкой «👉 Передать»")
    return _clip("\n".join(lines), CARD_TEXT_LIMIT)


def _cat_orders_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    rows = [[Button.inline("✅ Взять заказ", f"claim:{session['order_id']}")]]
    if role == "admin":
        rows += _order_actions(session, session.get("_ctx"))
    return _short_card(session, role, names), rows


def _cat_my_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    # Раздел «Мои заказы» показывает только заказы, взятые смотрящим (см.
    # db.list_claimed_orders), поэтому claimed_by и есть тот, кто нажимает.
    return _short_card(session, role, names), _my_order_buttons(session, session.get("claimed_by"))


def _cat_active_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    return _short_card(session, "admin", names), _order_actions(session, session.get("_ctx"))


def _cat_admin_full(session: dict, role: str, names: dict) -> str:
    return _full_card(session, "admin", names)


def _cat_esc_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    return _escalation_card(session, names)


def _cat_pay_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    text, buttons, _files = _payment_review_card(session, names)
    return text, buttons


def _cat_stalled_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    text = _short_card(session, "admin", names)
    minutes = _minutes_since(session.get("last_activity_at"))
    if minutes != float("inf"):
        text += f"\n🤐 Клиент молчит {minutes / 60:.0f} ч"
    lines = _nudge_lines(session, names)
    if lines:
        text += "\n" + "\n".join(lines)
    ctx = session.get("_ctx")
    rows = _order_actions(session, ctx)
    if manual_nudge_blocker(session) is None:
        rows = [_inline("📨 Напомнить клиенту", _odata("nd", ctx, session["order_id"]))] + rows
    return text, [row for row in rows if row]


def _nudge_lines(session: dict, names: dict | None) -> list[str]:
    """Строки карточки «Ждём клиента» про напоминания (issues.md #40, шаг 6): ушло ли
    автонапоминание и когда, и было ли ручное — кем и когда."""
    lines = []
    if session.get("nudged_at"):
        lines.append(f"🔔 Автонапоминание: отправлено {_human_time(session['nudged_at'])}")
    else:
        lines.append("🔔 Автонапоминание после последнего сообщения клиента ещё не отправлялось")
    by = session.get("manual_nudge_by")
    who = (names or {}).get(by) or f"id {by}"
    if session.get("manual_nudge_at"):
        lines.append(f"📨 Напомнено вручную · {who}, {_human_time(session['manual_nudge_at'])}")
    elif session.get("manual_nudge_requested_at"):
        lines.append(f"📨 Ручное напоминание отправляется · {who}")
    elif session.get("nudged_at"):
        left = MANUAL_NUDGE_AFTER_HOURS - _minutes_since(session["nudged_at"]) / 60
        if left > 0:
            lines.append(f"📨 Напомнить вручную можно будет через {max(int(left + 0.999), 1)} ч")
    return lines


def _cat_rev_fetch(sender_id: int) -> list[dict]:
    """Сдачи и ответы на правки, ждущие решения, одним списком — каждая сессия
    помечается временным ключом _rev_kind ('d'/'r'), чтобы card знала, какую
    карточку строить (сессия теоретически может ждать решения по обоим сразу,
    поэтому это не взаимоисключающий флаг на самой session)."""
    items = []
    for s in db.list_open_deliverable_reviews():
        s["_rev_kind"] = "d"
        items.append(s)
    for s in db.list_open_reply_reviews():
        s["_rev_kind"] = "r"
        items.append(s)
    return items


def _cat_rev_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    if session.get("_rev_kind") == "d":
        text, buttons, _files = _deliverable_review_card(session, names)
    else:
        text, buttons, _files = _reply_review_card(session, names)
    return text, buttons


def _cat_queue_fetch(sender_id: int) -> list[dict]:
    """«📥 Ждут решения» — всё, что ждёт решения админа, одной стопкой (issues.md #40):
    сначала эскалации (бот молчит, клиент ждёт), потом сдачи и ответы на правки —
    каждая группа от старых к новым. Каждая сессия помечается _q ('esc'/'d'/'r') и
    _card_id (см. _queue_card_id) — по нему «Подробнее»/«Свернуть» находят свою карточку.
    Оплаты, о которых сообщил клиент (#113), — первыми; прежние проверки оплаты состояния «решено» не имеют (#40)."""
    escalations = sorted(db.list_active_escalations(), key=lambda s: s.get("escalated_at") or "")
    reviews = ([("d", s.get("delivered_at") or "", s) for s in db.list_open_deliverable_reviews()]
               + [("r", s.get("worker_replied_at") or "", s) for s in db.list_open_reply_reviews()])
    reviews.sort(key=lambda t: t[1])
    items = []
    for payment in db.open_payments():
        if order := db.get_order(payment["orders"][0]["order_id"]):
            items.append({**order, "_q": "pay", "_payment": payment, "_card_id": f"m-{payment['id']}"})
    for question in db.open_questions("admin"):
        if order := db.get_order(question["order_id"]):
            items.append({**order, "_q": "ask", "_question": question, "_card_id": f"q-{question['id']}"})
    releases = [s for s in db.list_release_requests() if _release_pending(s)]
    for kind, session in ([("esc", s) for s in escalations] + [(k, s) for k, _, s in reviews]
                          + [("rl", s) for s in releases]):
        session["_q"] = kind
        session["_card_id"] = _queue_card_id(session, kind)
        items.append(session)
    return items


def _release_card(session: dict, names: dict | None = None, full: bool = False,
                  ctx: str | None = None) -> tuple[str, list]:
    """Карточка запроса исполнителя на отказ — для очереди «📥 Ждут решения» и для разового
    уведомления админам. Кнопки — только те решения, что сейчас возможны: «↩️ В свободные»
    лишь пока работа не сдана и заказ не на правках (как и на карточке заказа)."""
    names = names or {}
    order_id = session["order_id"]
    writer = names.get(session.get("claimed_by")) or "Исполнитель"
    reason = session.get("release_reason") or "причина не указана"
    reason = _clip(reason, FULL_FIELD_CHARS) if full else _one_line(reason, 2 * SHORT_LINE_CHARS)
    body = "\n".join(line for line in _decision_body(session, names, full).split("\n")
                     if line != RELEASE_PENDING_NOTE)
    text = (f"🙅 {writer} хочет отказаться от заказа\n"
            f"💬 {reason}\n"
            f"🔧 Сейчас: {_release_stage(session)}\n"
            f"🕒 Запрос: {_human_time(session.get('release_requested_at'))}\n\n"
            f"{body}")
    first = []
    if session.get("status") == "in_progress" and not session.get("delivered_at"):
        first += _inline("↩️ В свободные", _odata("fr", ctx, order_id))
    first += _inline("👉 Передать", _odata("pk", ctx, order_id))
    keep = [Button.inline(f"✋ Оставить у {_one_line(writer, 24)}", f"rl:keep:{order_id}")]
    return _clip(text, CARD_TEXT_LIMIT), [row for row in (first, keep) if row]


def _queue_card(session: dict, role: str, names: dict, full: bool = False) -> tuple[str, list | None]:
    kind = session.get("_q")
    if kind == "pay":
        return _money_card(session["_payment"])
    if kind == "ask":
        return _ask_card(session["_question"])
    if kind == "esc":
        return _escalation_card(session, names, full)
    if kind == "rl":
        return _release_card(session, names, full, session.get("_ctx"))
    builder = _deliverable_review_card if kind == "d" else _reply_review_card
    text, buttons, _files = builder(session, names, full)
    return text, buttons


def _queue_full(session: dict, role: str, names: dict) -> str:
    return _queue_card(session, role, names, full=True)[0]


# ── «🗂 Заказы»: фильтры и действия с заказом (issues.md #40, шаг 3) ─────────────

def _problem_reasons(session: dict, today: date | None = None) -> list[str]:
    """Почему заказ в «⚠️ Проблемные»: срок сдачи прошёл, исполнитель снят с команды,
    аккаунт персоны не может ничего отправить клиенту. Пусто — заказ не проблемный."""
    today = today or date.today()
    reasons = []
    if session.get("status") in _REASSIGNABLE_STATUSES and session.get("claimed_by") and _claimant(session) is None:
        reasons.append("⚠️ Исполнитель больше не в команде")
    if session.get("status") == "in_progress" and not session.get("delivered_at"):
        deadline = _parse_deadline(session["collected"].get("deadline"))
        if deadline is not None and deadline < today:
            reasons.append("⚠️ Срок сдачи прошёл, работа не сдана")
    failures = session.get("client_send_failures") or 0
    if failures >= CLIENT_SEND_ALERT_AFTER:
        reasons.append(f"⚠️ Не удаётся отправить клиенту ({failures} раз подряд)")
    return reasons


def _cat_problem_fetch(sender_id: int) -> list[dict]:
    """Все открытые заказы (оформленные с ценой — сюда входят и свободные, и взятые, и
    ждущие доплаты), у которых есть хоть одна проблема из _problem_reasons."""
    seen, items = set(), []
    for s in db.list_orders_with_price() + db.list_active_orders():
        if s["order_id"] in seen or (s.get("status") == "completed" and not s.get("client_send_failures")):
            continue
        seen.add(s["order_id"])
        if _problem_reasons(s):
            items.append(s)
    return items


def _cat_problem_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    text = _short_card(session, "admin", names)
    reasons = [r for r in _problem_reasons(session) if r not in text and "больше не в команде" not in r]
    return "\n".join([text, *reasons]), _order_actions(session, session.get("_ctx"))


def _cat_payout_fetch(sender_id: int) -> list[dict]:
    """Работа одобрена, а исполнителю ещё не отмечена выплата — те же строки, что в
    «Кассе» (_writer_due). После одобрения заказ уходит из «В работе», и без этого
    списка кнопку «Исполнителю оплачено» было бы негде нажать."""
    return [s for s in db.list_orders_with_price() if _writer_due(s) > 0]


def _cat_payout_card(session: dict, role: str, names: dict) -> tuple[str, list | None]:
    text = _short_card(session, "admin", names) + f"\n💸 Исполнителю к выплате: {_writer_due(session)} ₽"
    return text, _order_actions(session, session.get("_ctx"))


# Разделы, на карточках которых у админа есть кнопки действий с заказом. Буква — короткий
# код раздела в callback_data (o:<действие>:<буква><номер карточки>:<заказ>…), чтобы после
# действия вернуться на ту же карточку того же списка и уложиться в 64 байта.
# «queue» — карточки запросов на отказ в «📥 Ждут решения» (их «В свободные» / «Передать»).
ORDER_CTX_LETTERS = {"active": "a", "orders": "f", "stalled": "s", "problem": "p", "payout": "w", "queue": "q"}
_ORDER_CTX_KEYS = {letter: key for key, letter in ORDER_CTX_LETTERS.items()}


def _order_ctx(key: str, index: int) -> str | None:
    letter = ORDER_CTX_LETTERS.get(key)
    return f"{letter}{index}" if letter else None


def _parse_ctx(ctx: str | None) -> tuple[str | None, int]:
    """(раздел, номер карточки) из кода контекста; (None, 0) — карточка открыта не из
    списка (из уведомления), «назад» тогда ведёт в меню."""
    if ctx and ctx[0] in _ORDER_CTX_KEYS and ctx[1:].isdigit():
        return _ORDER_CTX_KEYS[ctx[0]], int(ctx[1:])
    return None, 0


def _odata(action: str, ctx: str | None, order_id: str, extra: str | None = None) -> str | None:
    """callback_data кнопки действия с заказом. Если с контекстом не влезает в 64 байта —
    без него (после действия вернёмся в меню, а не к списку); не влезает и так — None,
    кнопку не показываем, иначе Telegram отклонит всё сообщение."""
    tail = f"{order_id}:{extra}" if extra is not None else order_id
    for prefix in ([ctx] if ctx else []) + ["-"]:
        data = f"o:{action}:{prefix}:{tail}"
        if len(data.encode()) <= CALLBACK_DATA_LIMIT:
            return data
    return None


def _inline(label: str, data: str | None) -> list:
    return [Button.inline(label, data)] if data else []


def _order_actions(session: dict, ctx: str | None) -> list[list]:
    """Кнопки админа на карточке заказа — только те, что сейчас имеют смысл:
    «👉 Передать» (есть работа для исполнителя), «↩️ В свободные» (взят, не сдан, не на
    правках — правки в свободные не вернуть), «👀 Показать часть» (заказ в работе), «⏸ Пауза бота» / «▶️ Включить бота» (весь чат
    клиента), «💸 Исполнителю оплачено» (работа одобрена, выплата не отмечена), «✖️ Отменить заказ»
    (названа цена, реквизиты ещё не отправлены — issues.md #50)."""
    order_id = session.get("order_id")
    if not order_id:
        return []
    status = session.get("status")
    first, second = [], []
    if status in agent._QUOTE_STATUSES:
        first += _inline("✖️ Отменить заказ", _odata("cx", ctx, order_id))
    if status in _REASSIGNABLE_STATUSES:
        first += _inline("👉 Передать", _odata("pk", ctx, order_id))
        if session.get("claimed_by") and status == "in_progress" and not session.get("delivered_at"):
            first += _inline("↩️ В свободные", _odata("fr", ctx, order_id))
    if session.get("paused"):
        second += _inline("▶️ Включить бота", _odata("rs", ctx, order_id))
    else:
        second += _inline("⏸ Пауза бота", _odata("pz", ctx, order_id))
    if _writer_due(session) > 0:
        second += _inline("💸 Исполнителю оплачено", _odata("pw", ctx, order_id))
    return [row for row in (first, _preview_button(session), second) if row]


ADMIN_CANCEL_REFUSED = "Отменить можно только заказ, по которому названа цена и реквизиты ещё не отправлены."


def _persona_display_name(persona: str) -> str:
    """Имя персоны, как его пишет в таблицу сам процесс персоны (userbot: IRINA_NAME и т.п.)."""
    return os.environ.get(f"{persona.upper()}_NAME") or PERSONA_LABELS.get(persona) or persona.capitalize()


def _apply_admin_cancel(order_id: str, actor_id: int) -> bool:
    """Отмена заказа админом (issues.md #50) — той же функцией, что и отмена клиентом (#75): статус
    cancelled, кредит рекомендателя возвращается, строка в таблице обновляется. Если заказ был в
    фокусе чата — фокус на следующий открытый заказ клиента (как #76). Блокирующая (Sheets) — через
    asyncio.to_thread. False — заказ уже не в статусе с названной ценой."""
    order = db.get_order(order_id)
    if order is None or order.get("status") not in agent._QUOTE_STATUSES:
        return False
    persona, chat_id = order["persona"], order["chat_id"]
    orders = db.list_chat_orders(persona, chat_id)
    done = agent._cancel_quotes(persona, _persona_display_name(persona), chat_id, order.get("tg_username"),
                                {}, [order_id], by="admin", actor_id=actor_id)
    if not done:
        return False
    if order.get("focus_order_id") == order_id:
        nxt = agent._focus_after_cancel(orders, done)
        if nxt:
            db.move_focus(persona, chat_id, order_id, nxt)
    return True


def _hand_over_buttons(order_id: str) -> list[list]:
    """Кнопки под уведомлением админам «заказ надо передать» (просрочен, исполнитель снят,
    не отвечает на правки): «👉 Передать заказ» — сразу выбор человека — и «🏠 Меню»."""
    return [_inline("👉 Передать заказ", _odata("pk", None, order_id)) + [Button.inline("🏠 Меню", "m:home")]]


def _back_data(ctx: str | None, order_id: str) -> str:
    """Куда ведёт «✖ Отмена» на экранах выбора и подтверждения: на ту же карточку
    списка, а если карточка открыта из уведомления — на отдельную карточку заказа."""
    key, index = _parse_ctx(ctx)
    if key:
        return _fit_callback(f"m:cat:{key}:{index}:{order_id}", f"m:cat:{key}:{index}")
    return _odata("cd", None, order_id) or "m:home"


def _back_rows(ctx: str | None) -> list[list]:
    """Навигация под карточкой после действия: «◀️ К списку» (если пришли из списка) и «🏠 Меню»."""
    key, index = _parse_ctx(ctx)
    row = [Button.inline("◀️ К списку", f"m:cat:{key}:{index}")] if key else []
    return [row + [Button.inline("🏠 Меню", "m:home")]]


def _order_card_view(order: dict, ctx: str | None, names: dict | None = None) -> tuple[str, list]:
    """Отдельная карточка заказа (не из списка) — из уведомлений и из ответа на удаление
    исполнителя: короткая админская карточка, причины «проблемности» и кнопки действий."""
    text = _short_card(order, "admin", names)
    reasons = [r for r in _problem_reasons(order) if r not in text and "больше не в команде" not in r]
    return "\n".join([text, *reasons]), _order_actions(order, ctx) + _back_rows(ctx)


def _team_choices(exclude: int | None, sender_id: int) -> list[int]:
    """Кому можно передать заказ: все из команды (админы и исполнители), кроме нынешнего
    исполнителя; сам нажавший — первым («🙋 Себе»), остальные по id для стабильного порядка."""
    ids = sorted((_admin_ids() | _worker_ids()) - {exclude})
    if sender_id in ids:
        ids.remove(sender_id)
        ids.insert(0, sender_id)
    return ids


def _open_orders_count(telegram_id: int) -> int:
    return sum(1 for o in db.list_claimed_orders(telegram_id) if o["status"] in _REASSIGNABLE_STATUSES)


async def _picker_view(client: TelegramClient, order: dict, ctx: str | None, sender_id: int) -> tuple[str, list]:
    """«👉 Передать»: список людей кнопками (в скобках — сколько у человека открытых заказов),
    «🙋 Себе» первым и «✖ Отмена». Тут список кнопок лучше пейджера — это выбор, а не чтение."""
    names = await _claimant_names(client, order)
    rows = []
    for telegram_id in _team_choices(order.get("claimed_by"), sender_id):
        count = _open_orders_count(telegram_id)
        label = "🙋 Себе" if telegram_id == sender_id else await _display_name(client, telegram_id)
        data = _odata("to", ctx, order["order_id"], str(telegram_id))
        if data:
            rows.append([Button.inline(f"{label} ({count})", data)])
    rows.append([Button.inline("✖ Отмена", _back_data(ctx, order["order_id"]))])
    text = _short_card(order, "admin", names) + "\n\n👉 Кому передать заказ? В скобках — сколько заказов у человека сейчас."
    if len(rows) == 1:
        text += "\n\nВ команде больше никого нет."
    return _clip(text, CARD_TEXT_LIMIT), rows


def _confirm_view(order: dict, ctx: str | None, question: str, yes_label: str, yes_data: str | None,
                  names: dict | None = None) -> tuple[str, list]:
    """Экран подтверждения: карточка, вопрос, [✅ Да, …] [✖ Отмена]."""
    text = _clip(f"{_short_card(order, 'admin', names)}\n\n{question}", CARD_TEXT_LIMIT)
    return text, [_inline(yes_label, yes_data) + [Button.inline("✖ Отмена", _back_data(ctx, order["order_id"]))]]


async def _stamp_line(client: TelegramClient, actor_id: int, stamp: str) -> str:
    who = await _display_name(client, actor_id)
    return f"{stamp} · {who}, {_human_time(time.strftime('%Y-%m-%d %H:%M:%S'))}"


async def _order_done_view(client: TelegramClient, order_id: str, ctx: str | None, stamp: str,
                           actor_id: int) -> tuple[str, list]:
    """Экран после действия с заказом. Если заказ всё ещё в том же списке — та же карточка
    с обновлёнными кнопками и пейджером; если ушёл из него (передан, вернулся в свободные)
    или открыт из уведомления — свежая карточка заказа. Внизу — штамп «что · кто, когда»."""
    line = await _stamp_line(client, actor_id, stamp)
    key, index = _parse_ctx(ctx)
    role = "admin"
    if key and any(s.get("order_id") == order_id for s in _MENU_CATEGORIES[key]["fetch"](actor_id)):
        names = await _card_names(client, key, index, role, actor_id, order_id)
        text, rows = _card_view(key, index, role, actor_id, order_id=order_id, names=names)
    else:
        order = db.get_order(order_id)
        if order is None:
            return _clip(f"Заказ закрыт или в архиве.\n\n{line}", CARD_TEXT_LIMIT), _back_rows(ctx)
        text = _short_card(order, "admin", await _claimant_names(client, order))
        rows = _back_rows(ctx)
    return _clip(text, CARD_TEXT_LIMIT - len(line) - 2) + f"\n\n{line}", rows


# Реестр разделов /start-меню: fetch(sender_id) — список сессий (порядок
# детерминированный, см. db._orders_where), card(session, role, names) — (текст,
# кнопки) короткой карточки, full(session, role, names) — текст полной карточки.
# admin_only гейтит доступ в самом _cb_menu (нельзя обойти прямым callback_data).
# На главной видны не все: esc/pay/rev остались для кнопок старых сообщений, их
# заменила общая очередь queue (issues.md #40).
_MENU_CATEGORIES = {
    "queue": {"label": "📥 Ждут решения", "admin_only": True,
              "fetch": _cat_queue_fetch, "card": _queue_card, "full": _queue_full},
    "orders": {"label": "🆕 Свободные заказы", "admin_only": False,
               "fetch": lambda sid: db.list_unclaimed_orders(), "card": _cat_orders_card, "full": _full_card},
    "my": {"label": "📋 Мои заказы", "admin_only": False,
           "fetch": lambda sid: db.list_claimed_orders(sid), "card": _cat_my_card, "full": _full_card},
    "active": {"label": "🛠 В работе", "admin_only": True,
               "fetch": lambda sid: db.list_active_orders(), "card": _cat_active_card, "full": _cat_admin_full},
    "esc": {"label": "🚨 Эскалации", "admin_only": True,
            "fetch": lambda sid: db.list_active_escalations(), "card": _cat_esc_card},
    "pay": {"label": "💳 Платежи", "admin_only": True,
            "fetch": lambda sid: db.list_pending_payment_reviews(), "card": _cat_pay_card},
    "rev": {"label": "✅ Проверки", "admin_only": True,
            "fetch": _cat_rev_fetch, "card": _cat_rev_card},
    # Названа цена/выставлен счёт, но клиент дальше молчит — раньше это было видно
    # только вручную по Google Таблице (issues.md #14); check_silence отдельно
    # шлёт автонапоминание клиенту по тому же набору статусов.
    "stalled": {"label": "⏳ Ждём клиента", "admin_only": True,
                "fetch": lambda sid: db.list_stalled_quotes_and_invoices(),
                "card": _cat_stalled_card, "full": _cat_admin_full},
    "problem": {"label": "⚠️ Проблемные", "admin_only": True,
                "fetch": _cat_problem_fetch, "card": _cat_problem_card, "full": _cat_admin_full},
    "payout": {"label": "💸 Выплаты исполнителям", "admin_only": True,
               "fetch": _cat_payout_fetch, "card": _cat_payout_card, "full": _cat_admin_full},
}


# Списки под кнопкой «🗂 Заказы» у админа (issues.md #40) — экраны этих разделов
# получают ряд «◀️ Назад» к этому подменю.
ORDERS_MENU_KEYS = ("active", "orders", "stalled", "problem", "payout")


def _deadline_soon_count(sessions: list[dict], today: date) -> int:
    """Сколько заказов в работе со сроком сегодня, завтра или уже прошедшим. Заказы на
    правках не считаем: срок сдачи у них уже в прошлом и ничего не значит."""
    count = 0
    for s in sessions:
        if s.get("status") != "in_progress":
            continue
        deadline = _parse_deadline(s["collected"].get("deadline"))
        if deadline is not None and (deadline - today).days <= 1:
            count += 1
    return count


def _counted(label: str, count: int) -> str:
    return f"{label} ({count})" if count else label


def _menu_home_view(role: str, sender_id: int) -> tuple[str, list]:
    """Главная (issues.md #40): несколько строк о главном и по кнопке на раздел.
    Исполнитель: свободные и свои заказы. Админ: «Ждут решения», свои заказы (админ тоже
    может писать), все заказы и команда."""
    claimed = db.list_claimed_orders(sender_id)
    due = _deadline_soon_count(claimed, date.today())
    revisions = sum(1 for s in claimed if s.get("status") == "revision_in_progress")
    mine = [f"✍️ У вас в работе: {len(claimed)}" if claimed else "✍️ У вас в работе пока ничего нет"]
    if due:
        mine.append(f"⏰ Срок сегодня, завтра или уже прошёл: {due}")
    if revisions:
        mine.append(f"✏️ Правки ждут вашего ответа: {revisions}")
    my_button = [Button.inline(_counted("📋 Мои заказы", len(claimed)), "m:cat:my:0")]

    if role == "admin":
        queue = len(_cat_queue_fetch(sender_id))
        lines = ["🏠 Главное меню · админ", "",
                 f"📥 Ждут вашего решения: {queue}" if queue else "📥 Решений сейчас никто не ждёт", *mine]
        rows = [[Button.inline(_counted("📥 Ждут решения", queue), "m:cat:queue:0")],
                my_button,
                [Button.inline("🗂 Заказы", "m:orders")],
                [Button.inline(_counted("👥 Команда", len(_team_members())), "m:staff")]]
    else:
        free = len(db.list_unclaimed_orders())
        lines = ["🏠 Главное меню", "", *mine, f"🆕 Свободных заказов: {free}"]
        rows = [[Button.inline(_counted("🆕 Свободные заказы", free), "m:cat:orders:0")], my_button]
    rows.append([Button.inline("⚙️ Настройки", "m:set")])
    return "\n".join(lines), rows


def _orders_menu_view(sender_id: int) -> tuple[str, list]:
    """Админское подменю «🗂 Заказы» (issues.md #40): фильтры-списки, в карточках которых
    есть кнопки действий с заказом (_order_actions)."""
    rows = [[Button.inline(_counted(_MENU_CATEGORIES[key]["label"], len(_MENU_CATEGORIES[key]["fetch"](sender_id))),
                           f"m:cat:{key}:0")] for key in ORDERS_MENU_KEYS]
    rows.append([Button.inline("🏠 Меню", "m:home")])
    return "🗂 Заказы\n\nВыберите список:", rows


def _nav_row(key: str, role: str) -> list:
    """Нижний ряд экрана раздела: «◀️ Назад» к «🗂 Заказы» (только у админа и только для
    списков оттуда) и «🏠 Меню»."""
    home = Button.inline("🏠 Меню", "m:home")
    if role == "admin" and key in ORDERS_MENU_KEYS:
        return [Button.inline("◀️ Назад", "m:orders"), home]
    return [home]


def _fit_callback(data: str, fallback: str) -> str:
    """callback_data длиннее 64 байт Telegram не примет — тогда кнопка без номера заказа."""
    return data if len(data.encode()) <= CALLBACK_DATA_LIMIT else fallback


def _locate_card(items: list[dict], index: int, order_id: str | None) -> int:
    """Номер карточки в списке. Если кнопка несёт номер заказа (Подробнее/Свернуть), ищем
    сам заказ: пока карточка была открыта, список мог сдвинуться (кто-то взял заказ)."""
    if order_id:
        for i, s in enumerate(items):
            if s.get("_card_id", s.get("order_id")) == order_id:
                return i
    return max(0, min(index, len(items) - 1))


def _card_view(key: str, index: int, role: str, sender_id: int, full: bool = False,
               order_id: str | None = None, names: dict | None = None) -> tuple[str, list]:
    """Один экран раздела: карточка, её кнопки, «📖 Подробнее»/«🔼 Свернуть», пейджер
    `◀️ n / N ▶️` (по кругу; скрыт, если карточка одна) и «🏠 Меню» — всегда в этом порядке."""
    cat = _MENU_CATEGORIES[key]
    home_row = _nav_row(key, role)
    items = cat["fetch"](sender_id)
    if not items:
        return f"{cat['label']}\n\nСейчас пусто.", [home_row]

    total = len(items)
    index = _locate_card(items, index, order_id)
    session = items[index]
    session["_ctx"] = _order_ctx(key, index)  # для кнопок действий с заказом (_order_actions)
    names = names or {}
    text, actions = cat["card"](session, role, names)
    rows = [list(r) for r in actions] if actions else []

    oid = session.get("_card_id") or session.get("order_id")
    if cat.get("full") and oid:
        if full:
            text = cat["full"](session, role, names)
            toggle = Button.inline("🔼 Свернуть", _fit_callback(f"m:cat:{key}:{index}:{oid}", f"m:cat:{key}:{index}"))
        else:
            toggle = Button.inline("📖 Подробнее", _fit_callback(f"m:full:{key}:{index}:{oid}", f"m:full:{key}:{index}"))
        if rows and len(rows[0]) == 1:
            rows[0].insert(0, toggle)
        else:
            rows.insert(0, [toggle])

    if total > 1:
        rows.append([Button.inline("◀️", f"m:cat:{key}:{(index - 1) % total}"),
                     Button.inline(f"{index + 1} / {total}", "m:noop"),
                     Button.inline("▶️", f"m:cat:{key}:{(index + 1) % total}")])
    rows.append(home_row)
    return _clip(text, CARD_TEXT_LIMIT), rows


async def _card_names(client: TelegramClient, key: str, index: int, role: str, sender_id: int,
                      order_id: str | None) -> dict:
    """Имя исполнителя для админской карточки (@username вместо id) — резолвится через
    Telegram, поэтому отдельно и асинхронно от самой (синхронной) _card_view."""
    if role != "admin":
        return {}
    items = _MENU_CATEGORIES[key]["fetch"](sender_id)
    if not items:
        return {}
    item = items[_locate_card(items, index, order_id)]
    # Кто нажал «📨 Напомнить клиенту» — строка на карточке «Ждём клиента» (шаг 6).
    ids = [i for i in (_claimant(item), item.get("manual_nudge_by")) if i]
    return {i: await _display_name(client, i) for i in ids}


# Кнопки навигации, которые остаются на карточке после действия: пейджер, «◀️ Назад»,
# «🏠 Меню». Кнопки действий («Одобрить», «Включить бота» …) уходят — второй раз их не нажать.
_NAV_CALLBACK = re.compile(rb"^m:(cat:\w+:\d+|staff(:\d+(:-?\d+)?)?|noop|home|orders)$")

# Ожидания текста от админа, которые снимает «✖ Отмена» (issues.md #40). У черновиков
# сдачи и замены файла своя отмена (sub:no / rpl:no) — они удаляют скачанные файлы.
CANCELLABLE_KINDS = ("reject_delivery", "reject_reply", CLIENT_TEXT_KIND, "add_writer", "remove_writer",
                     RELEASE_REASON_KIND, RELEASE_KEEP_KIND, MONEY_SUM_KIND, ASK_TEXT_KIND, ASK_PRICE_KIND,
                     ASK_RULE_KIND)


def _cancel_row(kind: str) -> list:
    return [Button.inline("✖ Отмена", _fit_callback(f"m:cancel:{kind}", "m:cancel"))]


def _callback_data(button) -> bytes | None:
    """callback_data кнопки: у кнопок пришедшего сообщения (MessageButton) — .data, у
    собранных через Button.inline (Telethon 1.45) — .type.data."""
    data = getattr(button, "data", None)
    if data is None:
        data = getattr(getattr(button, "type", None), "data", None)
    return data if isinstance(data, bytes) else None


def _nav_rows(buttons) -> list:
    rows = []
    if isinstance(buttons, list):
        for row in buttons:
            keep = [(b.text, data) for b in (row if isinstance(row, list) else [row])
                    if (data := _callback_data(b)) is not None and _NAV_CALLBACK.match(data)]
            if keep:
                rows.append([Button.inline(text, data) for text, data in keep])
    return rows or [[Button.inline("🏠 Меню", "m:home")]]


async def _show_files(client: TelegramClient, event, files: list, caption: str) -> None:
    """Кнопки «📎 Файлы» и «🧾 Чек». Файла уже нет или Telegram его не принял — говорим об этом, а не молчим (issues.md #135)."""
    if not files:
        await event.answer("Файлов нет.", alert=True)
        return
    await event.answer()
    if failed := await send_files(client, event.sender_id, files, caption):
        names = ", ".join(_short_name(p) for p in failed[:5])
        await event.respond(f"⚠️ Не удалось прислать: {names}. Попробуйте ещё раз; не поможет — попросите прислать файл заново.")


async def _redraw(event, text: str, buttons=None) -> None:
    """event.edit для карточек. Нажали второй раз, а на карточке уже то же самое — Telegram отвечает ошибкой, обработчик падал
    до event.answer(), и кнопка крутилась, будто бот завис (issues.md #135)."""
    try:
        await event.edit(text, buttons=buttons)
    except MessageNotModifiedError:
        pass


async def _stamp_card(client: TelegramClient, event, stamp: str, extra_rows: list | None = None) -> None:
    """После действия карточка остаётся на месте: внизу «✅ Одобрено · @кто, сегодня в 14:02»,
    кнопки действий убраны, навигация (пейджер, Назад/Меню) — нет (issues.md #40).
    extra_rows — кнопки, которые после действия нужны (например «▶️ Оплата нашлась»).
    Карточки этого же события у других админов не меняются — им ответит сам обработчик
    («уже одобрено» и т.п.), если нажмут."""
    try:
        msg = await event.get_message()
        who = await _display_name(client, event.sender_id)
        line = f"{stamp} · {who}, {_human_time(time.strftime('%Y-%m-%d %H:%M:%S'))}"
        text = _clip(getattr(msg, "text", "") or "", CARD_TEXT_LIMIT - len(line) - 2)
        await event.edit(f"{text}\n\n{line}", buttons=(extra_rows or []) + _nav_rows(getattr(msg, "buttons", None)))
    except Exception:
        logger.exception("Failed to stamp card for sender=%s", event.sender_id)


async def run_control_loop(client: TelegramClient) -> None:
    logger.info("Control bot broadcast loop started")
    while True:
        try:
            await _broadcast_new_orders(client)
            await _notify_corrections(client)
            await _notify_new_files(client)
            await _notify_payment_reviews(client)
            await _notify_money(client)
            await _notify_questions(client)
            await _notify_escalations(client)
            await _notify_declines(client)
            await _notify_pending_deliveries(client)
            await _notify_pending_replies(client)
            await _notify_client_send_failures(client)
            await _sync_cash_register(client)
            await _sync_referrals()
            await _check_sheet_sync_health(client)
            await _notify_deadline_reminders(client)
            await _notify_unanswered_corrections(client)
            health.beat("control", client)
        except Exception:
            logger.exception("Control bot broadcast tick failed")
        await asyncio.sleep(SCHEDULER_INTERVAL_SECONDS)


def run_control_bot() -> None:
    token = os.environ["CONTROL_BOT_TOKEN"]
    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]

    session_path = SESSIONS_DIR / "session_control"
    # connection_retries=None — см. issues.md #17: с дефолтными 5 попытками этот
    # процесс уже падал целиком (control_bot.log, 2026-09-24) после ConnectionError
    # из run_until_disconnected(), без какого-либо супервизора, который бы его поднял.
    client = TelegramClient(str(session_path), api_id, api_hash, connection_retries=None)

    @client.on(events.NewMessage(pattern=r"^/start$"))
    async def _start(event: events.NewMessage.Event) -> None:
        role = _role_for(event.sender_id)
        if role is None:
            await event.respond("Доступ закрыт. Обратитесь к администратору, чтобы добавил ваш Telegram ID в список команды.")
            return
        # Подписываем только в первый раз: если человек выключил оповещения в «⚙️ Настройки»,
        # повторный /start не должен молча включать их обратно (issues.md #40, шаг 4).
        if db.get_subscribed(event.sender_id) is None:
            db.set_subscribed(event.sender_id, True)
        sender = await event.get_sender()
        greeting_name = getattr(sender, "first_name", None) or (
            f"@{sender.username}" if getattr(sender, "username", None) else "коллега"
        )
        text, buttons = _menu_home_view(role, event.sender_id)
        await event.respond(f"Привет, {greeting_name}!\n\n{text}", buttons=buttons)

    @client.on(events.NewMessage(pattern=r"^/menu$"))
    async def _menu(event: events.NewMessage.Event) -> None:
        role = _role_for(event.sender_id)
        if role is None:
            return
        text, buttons = _menu_home_view(role, event.sender_id)
        await event.respond(text, buttons=buttons)

    @client.on(events.NewMessage(pattern=r"^/help$"))
    async def _help(event: events.NewMessage.Event) -> None:
        role = _role_for(event.sender_id)
        if role is None:
            return
        await event.respond(_help_text(role), buttons=[[Button.inline("🏠 Меню", "m:home")]])

    @client.on(events.NewMessage(pattern=r"^/(" + "|".join(RETIRED_COMMANDS) + r")(@\w+)?(\s|$)"))
    async def _retired_command(event: events.NewMessage.Event) -> None:
        """Убранные набираемые команды (issues.md #40, шаг 4) — короткий ответ «теперь в меню»
        вместо тишины, чтобы человек по старой памяти не решил, что бот сломался."""
        if not _is_authorized(event.sender_id):
            return
        await event.respond(RETIRED_COMMAND_TEXT, buttons=[[Button.inline("🏠 Меню", "m:home")]])

    @client.on(events.NewMessage())
    async def _catch_pending_admin_input(event: events.NewMessage.Event) -> None:
        """Один хендлер на все случаи 'ждём от админа следующее сообщение как
        ответ' — /add_writer (username), /remove_writer (username/id),
        reject_delivery/reject_reply (причина доработки) и replace_delivery/
        replace_reply (файл-замена). Состояние — db.pending_admin_input, не
        память процесса (issues.md #6): переживает рестарт бота между вопросом
        и ответом. Independent from slash-command handlers below, so a slash
        command still routes normally once the pending state is cleared here."""
        sender_id = event.sender_id
        text = (event.raw_text or "").strip()
        if sender_id in _unreachable:
            # Написал боту — теперь бот может писать ему (issues.md #57).
            _unreachable.discard(sender_id)
            logger.info("subscriber_reachable_again id=%s", sender_id)

        pending = db.get_pending_admin_input(sender_id)
        if pending is None:
            return
        kind = pending["kind"]
        order_id = pending["order_id"]

        if text.startswith("/") and kind in CANCELLABLE_KINDS:
            # Передумал: команда обработается своим хендлером. Но молчать нельзя — напечатанная после неё причина
            # уходила в пустоту, а человек думал, что вернул работу (issues.md #112)
            db.clear_pending_admin_input(sender_id)
            if kind != "remove_writer" and _role_for(sender_id) is not None:
                await event.respond("✖ Вы начали отвечать и не закончили, поэтому ничего не отправлено и не изменено. "
                                    "Если это ещё нужно, нажмите ту же кнопку снова.")
            return

        if kind in SUBMIT_LETTER_BY_KIND:
            # Черновик сдачи работы исполнителем (кнопки «📤 Сдать работу»/«📤 Ответить
            # на правки»). Альбом приходит как несколько NewMessage подряд — их
            # обработает _deliver_reply_album целиком, одним ответом.
            if event.message.grouped_id is not None:
                return
            await _submit_collect(event, [event.message], text)
            return

        if kind == "add_writer":
            if not text:
                await event.respond("Нужен @username текстом — или нажмите «✖ Отмена».", buttons=[_cancel_row(kind)])
                return
            if _role_for(sender_id) != "admin":
                db.clear_pending_admin_input(sender_id)
                return  # сняли с роли, пока ждали ответ
            username = text.lstrip("@")
            try:
                entity = await client.get_entity(username)
            except Exception:
                logger.exception("Failed to resolve username=%s for add_writer by admin=%s", username, sender_id)
                await event.respond(
                    f"Не нашёл @{username}. Возможно, у него нет публичного username или он ещё "
                    "ни разу не писал этому боту — попросите сначала прислать боту /start. "
                    "Пришлите другой @username или нажмите «✖ Отмена».",
                    buttons=[_cancel_row("add_writer")],
                )
                return  # состояние осталось — админ может сразу попробовать другой username

            db.clear_pending_admin_input(sender_id)
            back = [[Button.inline("👥 Команда", f"m:staff:0:{entity.id}"), Button.inline("🏠 Меню", "m:home")]]
            if _is_authorized(entity.id):
                await event.respond(f"@{username} уже в команде.", buttons=back)
                return
            db.add_staff(entity.id, getattr(entity, "username", None), "worker", sender_id)
            if db.get_subscribed(entity.id) is None:
                db.set_subscribed(entity.id, True)
            await event.respond(
                f"Готово — @{username} добавлен(а) как исполнитель и подписан(а) на новые заказы.",
                buttons=back,
            )
            return

        if kind == "remove_writer":
            # Вопрос от убранной команды /remove_writer, оставшийся открытым с прошлой версии
            # бота. Убирают теперь кнопкой «➖ Убрать» с подтверждением (issues.md #40, шаг 4).
            db.clear_pending_admin_input(sender_id)
            if text:
                await event.respond("Убрать человека теперь можно кнопкой «➖ Убрать» на его карточке в "
                                    "«👥 Команда».", buttons=[[Button.inline("👥 Команда", "m:staff")]])
            return

        if kind in ("reject_delivery", "reject_reply"):
            if not text:        # прислали скриншот без подписи: раньше доработка молча терялась (issues.md #135)
                await event.respond("Нужен текст: напишите, что доработать, — или нажмите «✖ Отмена».", buttons=[_cancel_row(kind)])
                return

            db.clear_pending_admin_input(sender_id)
            own_text = kind == "reject_delivery" and (db.get_order(order_id) or {}).get("client_delivery_text")
            if kind == "reject_delivery":
                order, error = await _apply_reject_deliverable(client, order_id, text, sender_id)
            else:
                order, error = await _apply_reject_reply(client, order_id, text, sender_id)
            if error:
                await event.respond(error)
                return
            await event.respond(f"Возвращено исполнителю на доработку: {briefs.title(order)}" + (
                f"\n\nВаш текст клиенту снят вместе с этой версией. Нужен к новой — вставьте его снова:\n{own_text}" if own_text else ""))
            return

        if kind in (ASK_TEXT_KIND, ASK_PRICE_KIND, ASK_RULE_KIND):
            await _ask_input(client, event, kind, int(order_id), text)
            return

        if kind == MONEY_SUM_KIND:
            if text.startswith("/") or _role_for(sender_id) != "admin":
                db.clear_pending_admin_input(sender_id)
                return
            payment = db.get_payment(int(order_id))
            amount, error = _money_amount(payment, text) if not payment["decision"] else (0, "")
            if error:
                await event.respond(error, buttons=[_cancel_row(MONEY_SUM_KIND)])
                return
            db.clear_pending_admin_input(sender_id)
            await event.respond(await _money_decide(client, payment["id"], "part", sender_id, amount)
                                + ("" if payment["decision"] else "\nКлиенту напишут, сколько не хватает."))
            return

        if kind == CLIENT_TEXT_KIND:
            if text.startswith("/") or _role_for(sender_id) != "admin":
                db.clear_pending_admin_input(sender_id)
                return  # админ передумал (команда обработается своим хендлером) или снят с роли
            if not text:
                await event.respond("Нужен текст обычным сообщением — или нажмите «✖ Отмена».",
                                    buttons=[_cancel_row(CLIENT_TEXT_KIND)])
                return
            if len(text) > CLIENT_DELIVERY_TEXT_LIMIT:
                await event.respond(f"Слишком длинно ({len(text)} симв.) — не больше "
                                    f"{CLIENT_DELIVERY_TEXT_LIMIT}. Пришлите текст короче.")
                return
            db.clear_pending_admin_input(sender_id)
            order, error = await _apply_client_delivery_text(client, order_id, text, sender_id)
            if error:
                await event.respond(error)
                return
            await event.respond(f"Готово — текст клиенту сохранён: {briefs.title(order)}. Карточка с ним "
                                "разослана админам заново — проверьте и одобрите.")
            return

        if kind == RELEASE_REASON_KIND:
            # Причина «🙅 Отказаться» от исполнителя (issues.md #40, шаг 5).
            if not text:
                await event.respond("Нужна причина обычным текстом — или нажмите «✖ Отмена».",
                                    buttons=[_cancel_row(RELEASE_REASON_KIND)])
                return
            db.clear_pending_admin_input(sender_id)
            order, error = await _apply_release_request(client, order_id, sender_id, text)
            if error:
                await event.respond(error, buttons=[[Button.inline("🏠 Меню", "m:home")]])
                return
            await event.respond(
                "⏳ Запрос на отказ отправлен админам. Пока они не ответят, заказ остаётся за вами — "
                f"продолжайте работу по нему.\n\n{_short_card(order, 'worker')}",
                buttons=(_my_order_buttons(order, sender_id) or []) + [[Button.inline("🏠 Меню", "m:home")]],
            )
            return

        if kind == RELEASE_KEEP_KIND:
            # Комментарий админа исполнителю к «✋ Оставить» (issues.md #40, шаг 5).
            if text.startswith("/") or _role_for(sender_id) != "admin":
                db.clear_pending_admin_input(sender_id)
                return
            if not text:
                await event.respond("Нужен текст обычным сообщением — или нажмите «✅ Оставить без "
                                    "комментария» / «✖ Отмена» выше.")
                return
            db.clear_pending_admin_input(sender_id)
            _, error = await _apply_release_keep(client, order_id, sender_id, text)
            if error:
                await event.respond(error, buttons=[[Button.inline("🏠 Меню", "m:home")]])
                return
            line = await _stamp_line(client, sender_id, "✋ Заказ оставлен у исполнителя, комментарий отправлен")
            await event.respond(line, buttons=[[Button.inline("📥 Ждут решения", "m:cat:queue:0"),
                                                Button.inline("🏠 Меню", "m:home")]])
            return

        if kind in REPLACE_LETTER_BY_KIND:
            # Замена файла админом (issues.md #27): альбом целиком обработает
            # _deliver_reply_album, здесь — одиночные сообщения.
            if event.message.grouped_id is not None:
                return
            await _replace_collect(event, [event.message], text)
            return

    @client.on(events.CallbackQuery(pattern=rb"^m:(.+)$"))
    async def _cb_menu(event: events.CallbackQuery.Event) -> None:
        """Навигация /start-меню: главная → раздел (список, с постраничкой) →
        элемент (полная карточка с теми же кнопками действий, что и в разовых
        уведомлениях) — всё одним редактируемым сообщением, плюс отдельные
        действия («Показать чек/файл» — пересылает вложение новым сообщением,
        поскольку Telegram не позволяет добавить медиа в текстовое сообщение
        через edit)."""
        role = _role_for(event.sender_id)
        if role is None:
            await event.answer("Нет доступа.", alert=True)
            return
        parts = event.pattern_match.group(1).decode().split(":")
        action = parts[0]

        if action == "noop":
            await event.answer()
            return

        if action == "home":
            await event.answer()
            text, buttons = _menu_home_view(role, event.sender_id)
            await _redraw(event, text, buttons=buttons)
            return

        if action == "homenew":
            # Главная новым сообщением — карточка, с которой нажали, остаётся как была
            # (уведомление о проверке оплаты, issues.md #41).
            await event.answer()
            text, buttons = _menu_home_view(role, event.sender_id)
            await event.respond(text, buttons=buttons)
            return

        if action == "orders":
            if role != "admin":
                await event.answer("Нет доступа.", alert=True)
                return
            await event.answer()
            text, buttons = _orders_menu_view(event.sender_id)
            await _redraw(event, text, buttons=buttons)
            return

        if action == "cancel":
            # «✖ Отмена» под вопросом «напишите следующим сообщением…». Кнопка несёт вид
            # ожидания: старая кнопка не должна отменить более новый вопрос другого вида.
            pending = db.get_pending_admin_input(event.sender_id)
            wanted = parts[1] if len(parts) > 1 else None
            if (pending is None or pending["kind"] not in CANCELLABLE_KINDS
                    or (wanted and pending["kind"] != wanted)):
                await event.answer("Уже нечего отменять.")
                await _stamp_card(client, event, "✖ Неактуально")
                return
            db.clear_pending_admin_input(event.sender_id)
            _discard_draft_files((pending["payload"] or {}).get("paths"))
            await event.answer()
            await _stamp_card(client, event, "✖ Отменено")
            return

        if action == "staff":
            # m:staff[:<n>[:<telegram_id>]] — карточка человека n в «👥 Команда» (issues.md #40, шаг 4).
            if role != "admin":
                await event.answer("Нет доступа.", alert=True)
                return
            try:
                index = int(parts[1]) if len(parts) > 1 else 0
                member_id = int(parts[2]) if len(parts) > 2 else None
            except ValueError:
                await event.answer(STALE_CARD_TEXT, alert=True)
                return
            await event.answer()
            text, buttons = await _team_view(client, index, event.sender_id, member_id)
            await _redraw(event, text, buttons=buttons)
            return

        if action in ("set", "sub"):
            # «⚙️ Настройки» и переключатель оповещений о новых заказах (m:sub:1 / m:sub:0).
            if action == "sub":
                if len(parts) < 2 or parts[1] not in ("0", "1"):
                    await event.answer(STALE_CARD_TEXT, alert=True)
                    return
                db.set_subscribed(event.sender_id, parts[1] == "1")
            await event.answer()
            text, buttons = _settings_view(role, event.sender_id)
            await _redraw(event, text, buttons=buttons)
            return

        if action in ("cat", "full", "it"):
            # m:cat:<раздел>:<n>[:<заказ>] — короткая карточка n, m:full:… — полная (issues.md #40).
            # m:it:<раздел>:<страница>:<номер> — кнопки старых списков до #40, ещё лежащие в чатах.
            cat = _MENU_CATEGORIES.get(parts[1]) if len(parts) > 1 else None
            try:
                if action == "it":
                    index, order_id = int(parts[2]) * MENU_PAGE_SIZE + int(parts[3]), None
                else:
                    index, order_id = int(parts[2]), (parts[3] if len(parts) > 3 else None)
            except (IndexError, ValueError):
                cat = None
            if cat is None:
                await event.answer(STALE_CARD_TEXT, alert=True)
                return
            if cat["admin_only"] and role != "admin":
                await event.answer("Нет доступа.", alert=True)
                return
            await event.answer()
            key = parts[1]
            names = await _card_names(client, key, index, role, event.sender_id, order_id)
            text, buttons = _card_view(key, index, role, event.sender_id, full=(action == "full"),
                                       order_id=order_id, names=names)
            await _redraw(event, text, buttons=buttons)
            return

        if action in ("proof", "file") and len(parts) == (2 if action == "proof" else 3):
            # Чек и файлы на проверке — только админам: чек исполнителю показывать нельзя (issues.md #11, #135).
            if role != "admin":
                await event.answer("Нет доступа.", alert=True)
                return
            order = db.get_order(parts[-1]) or {}
            if action == "proof":
                files, title = order.get("payment_proof_paths"), "Чек"
            else:
                files, title = order.get("deliverable_paths" if parts[1] == "d" else "worker_reply_paths"), "Файл"
            await _show_files(client, event, files, f"{title}: {briefs.title(order)}" if files else "")
            return

        await event.answer(STALE_CARD_TEXT, alert=True)

    @client.on(events.CallbackQuery(pattern=rb"^t:(.+)$"))
    async def _cb_team(event: events.CallbackQuery.Event) -> None:
        """«👥 Команда» (issues.md #40, шаг 4): t:add — добавить исполнителя (следующим сообщением
        @username, с «✖ Отмена»); t:ord:<n>:<id> — заказы человека; t:rm:<n>:<id> — подтверждение
        «убрать»; t:yrm:<n>:<id> — убрать. Только админ; убрать можно только добавленных через
        бота (людей из .env снимает владелец) и не себя."""
        sender_id = event.sender_id
        if _role_for(sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        parts = event.pattern_match.group(1).decode().split(":")
        action = parts[0]

        if action == "add":
            await event.answer()
            db.set_pending_admin_input(sender_id, "add_writer")
            await _redraw(event,
                "➕ Пришлите @username нового исполнителя следующим сообщением.\n\n"
                "Бот найдёт человека, только если у него есть публичный @username и он хотя бы раз "
                "писал этому боту (ограничение Telegram). Если не найдёт — попросите его сначала "
                "прислать боту /start.",
                buttons=[_cancel_row("add_writer")],
            )
            return

        try:
            index, target = int(parts[1]), int(parts[2])
        except (IndexError, ValueError):
            await event.answer(STALE_CARD_TEXT, alert=True)
            return
        back = Button.inline("✖ Отмена", f"m:staff:{index}:{target}")

        if action == "ord":
            await event.answer()
            text, rows = await _member_orders_view(client, index, target)
            await _redraw(event, text, buttons=rows)
            return

        if action in ("rm", "yrm"):
            member = next((m for m in _team_members() if m["telegram_id"] == target), None)
            if member is None:
                await event.answer("Этого человека уже нет в команде.", alert=True)
                return
            if target == sender_id:
                await event.answer("Себя убрать нельзя.", alert=True)
                return
            if not member["removable"]:
                await event.answer("Этот человек записан в настройках сервера — убрать его может "
                                   "только владелец.", alert=True)
                return
            name = await _member_name(client, member) or "Без имени"
            if action == "rm":
                await event.answer()
                count = _open_orders_count(target)
                orders = (f"\n\nЗа ним(ней) заказов в работе: {count} — после этого их нужно будет передать "
                          "другим." if count else "")
                await _redraw(event,
                    f"👥 Команда\n\n{_member_card(member, name, sender_id)}\n\n➖ Убрать {name} из команды? "
                    f"Доступ к боту пропадёт сразу.{orders}",
                    buttons=[[Button.inline("✅ Да, убрать", f"t:yrm:{index}:{target}"), back]],
                )
                return
            if not db.remove_staff(target):
                await event.answer("Этого человека уже нет в команде.", alert=True)
                return
            await event.answer()
            line = await _stamp_line(client, sender_id, f"➖ {name} убран(а) из команды")
            tail, order_rows = _removed_writer_orders_view(target)
            await _redraw(event, _clip(f"{line}{tail}", CARD_TEXT_LIMIT),
                             buttons=(order_rows or []) + [[Button.inline("◀️ К команде", "m:staff"),
                                                            Button.inline("🏠 Меню", "m:home")]])
            return

        await event.answer(STALE_CARD_TEXT, alert=True)

    @client.on(events.CallbackQuery(pattern=rb"^o:(.+)$"))
    async def _cb_order(event: events.CallbackQuery.Event) -> None:
        """Действия админа с заказом из «🗂 Заказы» и уведомлений (issues.md #40, шаг 3):
        o:<действие>:<контекст>:<заказ>[:<кому>]. Контекст — раздел и номер карточки
        (см. _order_ctx) или «-». Необратимое (передать, в свободные, выплата) — через экран
        «✅ Да, … / ✖ Отмена»; пауза и включение бота — сразу."""
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        parts = event.pattern_match.group(1).decode().split(":")
        if len(parts) < 3:
            await event.answer(STALE_CARD_TEXT, alert=True)
            return
        action, ctx, order_id = parts[0], (parts[1] if parts[1] != "-" else None), parts[2]
        extra = parts[3] if len(parts) > 3 else None
        order = db.get_order(order_id)
        if order is None:
            await event.answer("Заказ закрыт или в архиве.", alert=True)
            return
        sender_id = event.sender_id

        if action == "cd":
            await event.answer()
            text, rows = _order_card_view(order, ctx, await _claimant_names(client, order))
            await _redraw(event, text, buttons=rows)
            return

        if action == "pk":
            if order["status"] not in _REASSIGNABLE_STATUSES:
                await event.answer("По этому заказу сейчас нечего передавать.", alert=True)
                return
            await event.answer()
            text, rows = await _picker_view(client, order, ctx, sender_id)
            await _redraw(event, text, buttons=rows)
            return

        if action in ("to", "yto"):
            try:
                target = int(extra or "")
            except ValueError:
                await event.answer(STALE_CARD_TEXT, alert=True)
                return
            if not _is_authorized(target):
                await event.answer("Этого человека уже нет в команде.", alert=True)
                return
            name = "вам" if target == sender_id else await _display_name(client, target)
            if action == "to":
                await event.answer()
                text, rows = _confirm_view(
                    order, ctx, f"👉 Передать заказ {name}? Прежнему исполнителю (если был) придёт "
                    "уведомление, что заказ с него снят, новому — карточка заказа.",
                    "✅ Да, передать", _odata("yto", ctx, order_id, str(target)),
                    await _claimant_names(client, order))
                await _redraw(event, text, buttons=rows)
                return
            _, error = await _apply_reassign(client, order_id, target, sender_id)
            if error:
                await event.answer(error[:200], alert=True)
                return
            await event.answer()
            text, rows = await _order_done_view(client, order_id, ctx, f"👉 Передан: {name}", sender_id)
            await _redraw(event, text, buttons=rows)
            return

        if action in ("fr", "yfr"):
            if action == "fr":
                await event.answer()
                text, rows = _confirm_view(
                    order, ctx, "↩️ Вернуть заказ в свободные? Он снимется с исполнителя, и всей "
                    "команде снова придёт оповещение с кнопкой «Взять».",
                    "✅ Да, в свободные", _odata("yfr", ctx, order_id), await _claimant_names(client, order))
                await _redraw(event, text, buttons=rows)
                return
            _, error = await _apply_reassign(client, order_id, None, sender_id)
            if error:
                await event.answer(error[:200], alert=True)
                return
            await event.answer()
            text, rows = await _order_done_view(client, order_id, ctx, "↩️ Возвращён в свободные", sender_id)
            await _redraw(event, text, buttons=rows)
            return

        if action in ("pw", "ypw"):
            due = _writer_due(order)
            if due <= 0:
                await event.answer("Выплачивать по этому заказу нечего — или уже отмечено.", alert=True)
                return
            if action == "pw":
                await event.answer()
                writer = await _display_name(client, order["claimed_by"])
                text, rows = _confirm_view(
                    order, ctx, f"💸 Отметить, что исполнителю {writer} перевели {due} ₽? Сам перевод бот "
                    "не делает — только убирает строку из вкладки «Касса».",
                    "✅ Да, выплачено", _odata("ypw", ctx, order_id), await _claimant_names(client, order))
                await _redraw(event, text, buttons=rows)
                return
            _, error = _apply_paid_writer(order_id)
            if error:
                await event.answer(error[:200], alert=True)
                return
            await event.answer()
            text, rows = await _order_done_view(client, order_id, ctx, "💸 Выплата исполнителю отмечена", sender_id)
            await _redraw(event, text, buttons=rows)
            return

        if action in ("nd", "ynd"):
            # «📨 Напомнить клиенту» (issues.md #40, шаг 6): сообщение клиенту не в ответ на
            # его — поэтому только по правилам manual_nudge_blocker и фиксированным текстом.
            blocker = manual_nudge_blocker(order)
            text = manual_nudge_text(order["persona"], order)
            if blocker or not text:
                await event.answer((blocker or "Напоминать по этому заказу нечего.")[:200], alert=True)
                return
            if action == "nd":
                await event.answer()
                persona = PERSONA_LABELS.get(order["persona"], order["persona"])
                question = (f"📨 Отправить клиенту от имени «{persona}» это напоминание?\n\n«{text}»\n\n"
                            "Вручную напомнить можно только один раз по заказу. Уйдёт в течение минуты; "
                            "если клиент за это время напишет сам — не уйдёт.")
                view_text, rows = _confirm_view(order, ctx, question, "✅ Да, напомнить", _odata("ynd", ctx, order_id),
                                                await _claimant_names(client, order))
                await _redraw(event, view_text, buttons=rows)
                return
            if not db.request_manual_nudge(order_id, sender_id):
                await event.answer("Напоминание уже поставлено в очередь или уже было.", alert=True)
                return
            await event.answer()
            view_text, rows = await _order_done_view(client, order_id, ctx,
                                                     "📨 Напоминание клиенту поставлено в очередь", sender_id)
            await _redraw(event, view_text, buttons=rows)
            return

        if action in ("cx", "ycx"):
            # «✖️ Отменить заказ» (issues.md #50): только пока названа цена — реквизиты не ушли,
            # денег нет. Клиенту ничего не пишем (сообщений не в ответ на его — нельзя).
            if order["status"] not in agent._QUOTE_STATUSES:
                await event.answer(ADMIN_CANCEL_REFUSED, alert=True)
                return
            if action == "cx":
                await event.answer()
                persona = PERSONA_LABELS.get(order["persona"], order["persona"])
                question = ("✖️ Отменить заказ? Он закроется со статусом «Отменён» и уйдёт из «Ждём клиента», "
                            "напоминаний клиенту по нему больше не будет. Клиенту ничего не отправится; "
                            f"если он напишет снова, «{persona}» увидит, что заказ отменён.")
                text, rows = _confirm_view(order, ctx, question, "✅ Да, отменить", _odata("ycx", ctx, order_id),
                                           await _claimant_names(client, order))
                await _redraw(event, text, buttons=rows)
                return
            if not await asyncio.to_thread(_apply_admin_cancel, order_id, sender_id):
                await event.answer(ADMIN_CANCEL_REFUSED, alert=True)
                return
            await event.answer()
            text, rows = await _order_done_view(client, order_id, ctx, "✖️ Заказ отменён", sender_id)
            await _redraw(event, text, buttons=rows)
            return

        if action in ("pz", "rs"):
            if action == "pz":
                if not _apply_pause_chat(order["persona"], order["chat_id"]):
                    await event.answer("Бот в этом чате уже на паузе.", alert=True)
                    return
                stamp = "⏸ Бот на паузе в чате с клиентом (по всем его заказам)"
            else:
                if not await _apply_resume_generic(client, order["persona"], order["chat_id"]):
                    await event.answer("Бот в этом чате и так включён.", alert=True)
                    return
                stamp = "▶️ Бот снова отвечает в чате"
            await event.answer()
            text, rows = await _order_done_view(client, order_id, ctx, stamp, sender_id)
            await _redraw(event, text, buttons=rows)
            return

        await event.answer(STALE_CARD_TEXT, alert=True)

    @client.on(events.CallbackQuery(pattern=rb"^rl:(ask|undo|keep|kp):(.+)$"))
    async def _cb_release(event: events.CallbackQuery.Event) -> None:
        """«🙅 Отказаться» (issues.md #40, шаг 5). Исполнитель: rl:ask — причина следующим
        сообщением, rl:undo — отозвать запрос. Админ: rl:keep — оставить заказ у исполнителя
        (комментарий следующим сообщением), rl:kp — оставить без комментария. «В свободные» и
        «Передать» на карточке запроса — обычные кнопки заказа (o:fr / o:pk)."""
        sender_id = event.sender_id
        role = _role_for(sender_id)
        action = event.pattern_match.group(1).decode()
        order_id = event.pattern_match.group(2).decode()
        if role is None or (action in ("keep", "kp") and role != "admin"):
            await event.answer("Нет доступа.", alert=True)
            return
        order = db.get_order(order_id)

        if action == "ask":
            error = _release_request_error(order, sender_id)
            if error:
                await event.answer(error, alert=True)
                return
            await _submit_cancel(sender_id)  # незаконченный черновик сдачи иначе остался бы на диске
            db.set_pending_admin_input(sender_id, RELEASE_REASON_KIND, order_id)
            await event.answer()
            await _redraw(event,
                f"🙅 Отказ от заказа\n\n{_short_card(order, 'worker')}\n\n"
                "Напишите коротко, почему отказываетесь. Это увидят только админы.\n\n"
                "Пока админ не ответит, заказ остаётся за вами — продолжайте работу по нему.",
                buttons=[_cancel_row(RELEASE_REASON_KIND)],
            )
            return

        if action == "undo":
            error = await _apply_release_withdraw(client, order_id, sender_id)
            if error:
                await event.answer(error, alert=True)
                return
            await event.answer()
            await _stamp_card(client, event, "↩️ Запрос на отказ отозван")
            return

        if order is None:
            await event.answer("Заказ закрыт или в архиве.", alert=True)
            return
        if not _release_pending(order):
            await event.answer(RELEASE_GONE_TEXT, alert=True)
            return

        if action == "keep":
            names = await _claimant_names(client, order)
            writer = names.get(order["claimed_by"]) or "исполнителя"
            db.set_pending_admin_input(sender_id, RELEASE_KEEP_KIND, order_id)
            await event.answer()
            await _redraw(event,
                f"{_short_card(order, 'admin', names)}\n\n✋ Оставить заказ у {writer}?\n\n"
                "Можно написать исполнителю комментарий следующим сообщением — его увидит только он. "
                "Или нажмите «✅ Оставить без комментария».",
                buttons=[[Button.inline("✅ Оставить без комментария", f"rl:kp:{order_id}")],
                         _cancel_row(RELEASE_KEEP_KIND)],
            )
            return

        # kp — оставить без комментария
        pending = db.get_pending_admin_input(sender_id)
        if pending and pending["kind"] == RELEASE_KEEP_KIND and pending["order_id"] == order_id:
            db.clear_pending_admin_input(sender_id)
        _, error = await _apply_release_keep(client, order_id, sender_id, None)
        if error:
            await event.answer(error, alert=True)
            return
        await event.answer()
        await _stamp_card(client, event, "✋ Заказ оставлен у исполнителя",
                          [[Button.inline("📥 Ждут решения", "m:cat:queue:0")]])

    @client.on(events.CallbackQuery(pattern=rb"^files:(.+)$"))
    async def _cb_files(event: events.CallbackQuery.Event) -> None:
        role = _role_for(event.sender_id)
        if role is None:
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        order = db.get_order(order_id)
        if order is None:
            await event.answer("Заказ не найден.", alert=True)
            return
        if order["claimed_by"] != event.sender_id and role != "admin":
            await event.answer("Этот заказ закреплён не за вами.", alert=True)
            return
        files = _uploaded_files(order["persona"], order["chat_id"], order.get("order_started_at"), order.get("order_id"))
        await _show_files(client, event, files, f"Файлы: {briefs.title(order_id)}")

    @client.on(events.CallbackQuery(pattern=rb"^claim:(.+)$"))
    async def _cb_claim(event: events.CallbackQuery.Event) -> None:
        if not _is_authorized(event.sender_id):
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        won = await _apply_claim(client, order_id, event.sender_id)
        if not won:
            order = db.get_order(order_id)
            free = order and not order["claimed_by"]
            await event.answer("Этот заказ уже закрыт." if free or not order else "Уже кто-то забрал этот заказ.", alert=True)
            return
        await event.answer("Заказ закреплён за вами.")
        try:
            text, buttons = _claimed_card(db.get_order(order_id), event.sender_id)
            await _redraw(event, text, buttons=buttons)
        except Exception:
            logger.exception("Failed to edit claim message for order_id=%s", order_id)

    @client.on(events.CallbackQuery(pattern=rb"^unclaim:(.+)$"))
    async def _cb_unclaim(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        order, error = await _apply_reassign(client, order_id, None, event.sender_id)
        if error:
            await event.answer(error[:200], alert=True)
            return
        await event.answer(f"Возвращён в свободные: {briefs.title(order_id)}")

    @client.on(events.NewMessage(pattern=r"^/deliver (\S+)"))
    async def _deliver(event: events.NewMessage.Event) -> None:
        if not _is_authorized(event.sender_id):
            return
        if event.message.grouped_id is not None:
            return  # альбом из нескольких файлов — обработает _deliver_reply_album ниже
        order_id = event.pattern_match.group(1)
        reply = await _deliver_core(order_id, event.sender_id, [event.message], event.raw_text or "")
        await event.respond(reply)

    @client.on(events.NewMessage(pattern=r"^/reply (\S+)"))
    async def _reply(event: events.NewMessage.Event) -> None:
        if not _is_authorized(event.sender_id):
            return
        if event.message.grouped_id is not None:
            return  # альбом из нескольких файлов — обработает _deliver_reply_album ниже
        order_id = event.pattern_match.group(1)
        reply = await _reply_core(order_id, event.sender_id, [event.message], event.raw_text or "")
        await event.respond(reply)

    @client.on(events.Album())
    async def _deliver_reply_album(event: events.Album.Event) -> None:
        """/deliver и /reply, но для файлов, присланных альбомом (несколько
        фото/документов одним сообщением-группой) — обычный NewMessage-хендлер
        видит только то сообщение группы, где есть подпись-команда, остальные
        файлы иначе терялись бы молча (issues.md #3). event.raw_text уже находит
        подпись среди всех сообщений альбома (см. telethon.events.Album)."""
        if not _is_authorized(event.sender_id):
            return
        text = (event.raw_text or "").strip()

        # Открыт черновик сдачи кнопкой — альбом это его очередная порция файлов.
        # Подпись-команда («/deliver ID …») черновик отменяет, дальше как обычно.
        pending = db.get_pending_admin_input(event.sender_id)
        if pending is not None and pending["kind"] in SUBMIT_LETTER_BY_KIND:
            if text.startswith("/"):
                await _submit_cancel(event.sender_id)
            else:
                await _submit_collect(event, list(event.messages), text)
                return
        if pending is not None and pending["kind"] in REPLACE_LETTER_BY_KIND:
            await _replace_collect(event, list(event.messages), text)
            if not text.startswith("/"):
                return

        match = re.match(r"^/deliver (\S+)", text)
        if match:
            reply = await _deliver_core(match.group(1), event.sender_id, list(event.messages), text)
            await event.respond(reply)
            return
        match = re.match(r"^/reply (\S+)", text)
        if match:
            reply = await _reply_core(match.group(1), event.sender_id, list(event.messages), text)
            await event.respond(reply)

    @client.on(events.CallbackQuery(pattern=rb"^sub:(w|r|p|ok|no):(.+)$"))
    async def _cb_submit(event: events.CallbackQuery.Event) -> None:
        """Кнопки сдачи работы исполнителем: w/r — начать («📤 Сдать работу» /
        «📤 Ответить на правки»), ok — «✅ Отправить на проверку», no — «✖ Отмена».
        Дальше сданное идёт по тому же пути, что и после /deliver//reply: карточка
        на проверку обоим админам на ближайшем тике (_notify_pending_deliveries /
        _notify_pending_replies)."""
        if not _is_authorized(event.sender_id):
            await event.answer("Нет доступа.", alert=True)
            return
        action = event.pattern_match.group(1).decode()
        order_id = event.pattern_match.group(2).decode()

        if action in ("w", "r", "p"):
            error, view = await _submit_start(event.sender_id, action, order_id)
            if error:
                await event.answer(error, alert=True)
                return
            await event.answer()
            await event.respond(view[0], buttons=view[1])
            return

        preview = (db.get_pending_admin_input(event.sender_id) or {}).get("kind") == SUBMIT_KIND_BY_LETTER["p"]
        if action == "no":
            if not await _submit_cancel(event.sender_id, order_id):
                await event.answer("Эта сдача уже закрыта.", alert=True)
                return
            await event.answer("Отменено, файлы удалены.")
            note = "✖ Клиенту ничего не отправлено." if preview else "✖ Сдача отменена."
        else:
            error = await _submit_confirm(event.sender_id, order_id, client)
            if error:
                await event.answer(error, alert=True)
                return
            await event.answer("Отправляем клиенту." if preview else "Отправлено на проверку.")
            note = "✅ Уйдёт клиенту в течение минуты." if preview else "✅ Отправлено на проверку администратору."
        try:
            msg = await event.get_message()
            await _redraw(event, f"{msg.text}\n\n{note}", buttons=None)
        except Exception:
            logger.exception("Failed to edit submit message for order_id=%s", order_id)

    @client.on(events.CallbackQuery(pattern=rb"^approve_delivery:(.+)$"))
    async def _cb_approve_delivery(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        order, error = await _apply_approve_deliverable(order_id, event.sender_id)
        if error:
            await event.answer(error, alert=True)
            return
        await event.answer()
        await _stamp_card(client, event, "✅ Одобрено — отправляем клиенту")

    @client.on(events.CallbackQuery(pattern=rb"^reject_delivery:(.+)$"))
    async def _cb_reject_delivery(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        if error := _review_over(db.get_order(order_id), "d"):
            await event.answer(error[:200], alert=True)
            return
        db.set_pending_admin_input(event.sender_id, "reject_delivery", order_id)
        await event.answer()
        await event.respond("↩️ Что доработать? Напишите следующим сообщением — текст уйдёт исполнителю, "
                            "клиент его не увидит.", buttons=[_cancel_row("reject_delivery")])

    @client.on(events.CallbackQuery(pattern=rb"^cdt:(set|reset):(.+)$"))
    async def _cb_client_delivery_text(event: events.CallbackQuery.Event) -> None:
        """«✏️ Текст клиенту» / «↩️ Стандартный текст» на карточке проверки (issues.md #29)."""
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        action = event.pattern_match.group(1).decode()
        order_id = event.pattern_match.group(2).decode()
        error = _client_text_error(db.get_order(order_id))
        if error:
            await event.answer(error[:200], alert=True)
            return
        if action == "reset":
            _, error = await _apply_client_delivery_text(client, order_id, None, event.sender_id)
            if error:
                await event.answer(error[:200], alert=True)
                return
            await event.answer()
            await _stamp_card(client, event, "↩️ Текст сброшен на стандартный — новая карточка ниже")
            return
        previous = db.get_pending_admin_input(event.sender_id)
        if previous:
            _discard_draft_files((previous["payload"] or {}).get("paths"))
        db.set_pending_admin_input(event.sender_id, CLIENT_TEXT_KIND, order_id)
        await event.answer()
        await event.respond(
            f"Напишите следующим сообщением текст для клиента ({briefs.title(order_id)}) — например, "
            "«отчёт об антиплагиате во втором файле». Он уйдёт вместе с файлами слово в слово, вместо "
            f"«{READY_TEXT}». Остальное бот допишет сам: реквизиты остатка или спасибо за заказ.\n\nДо {CLIENT_DELIVERY_TEXT_LIMIT} символов.",
            buttons=[_cancel_row(CLIENT_TEXT_KIND)],
        )

    @client.on(events.CallbackQuery(pattern=rb"^replace_delivery:(.+)$"))
    async def _cb_replace_delivery(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        error, view = await _replace_start(event.sender_id, "d", order_id)
        if error:
            await event.answer(error[:200], alert=True)
            return
        await event.answer()
        await event.respond(view[0], buttons=view[1])

    @client.on(events.CallbackQuery(pattern=rb"^replace_reply:(.+)$"))
    async def _cb_replace_reply(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        error, view = await _replace_start(event.sender_id, "r", order_id)
        if error:
            await event.answer(error[:200], alert=True)
            return
        await event.answer()
        await event.respond(view[0], buttons=view[1])

    @client.on(events.CallbackQuery(pattern=rb"^rpl:(all|add|no|\d+):(d|r):(.+)$"))
    async def _cb_replace_draft(event: events.CallbackQuery.Event) -> None:
        """Кнопки под черновиком замены файла (issues.md #27)."""
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        action, letter, order_id = (g.decode() for g in event.pattern_match.groups())
        error, note, view = await _replace_apply(client, event.sender_id, action, letter, order_id)
        if error:
            await event.answer(error[:200], alert=True)
            if view:
                await event.respond(view[0], buttons=view[1])
            return
        await event.answer()
        try:
            msg = await event.get_message()
            await _redraw(event, f"{msg.text}\n\n{note}", buttons=None)
        except Exception:
            logger.exception("Failed to edit replace-draft message for order_id=%s", order_id)

    @client.on(events.CallbackQuery(pattern=rb"^approve_reply:(.+)$"))
    async def _cb_approve_reply(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        order, error = await _apply_approve_reply(order_id, event.sender_id)
        if error:
            await event.answer(error, alert=True)
            return
        await event.answer()
        await _stamp_card(client, event, "✅ Одобрено — отправляем клиенту")

    @client.on(events.CallbackQuery(pattern=rb"^reject_reply:(.+)$"))
    async def _cb_reject_reply(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        if error := _review_over(db.get_order(order_id), "r"):
            await event.answer(error[:200], alert=True)
            return
        db.set_pending_admin_input(event.sender_id, "reject_reply", order_id)
        await event.answer()
        await event.respond("↩️ Что доработать в ответе на правки? Напишите следующим сообщением — текст "
                            "уйдёт исполнителю, клиент его не увидит.", buttons=[_cancel_row("reject_reply")])

    @client.on(events.NewMessage(pattern=r"^/pause_payment (\S+)"))
    async def _pause_payment(event: events.NewMessage.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            return
        order_id = event.pattern_match.group(1)
        parts = (event.raw_text or "").split(maxsplit=2)
        note = parts[2].strip() if len(parts) > 2 else ""

        order, error = await _apply_pause_payment(client, order_id, note)
        if error:
            await event.respond(error)
            return

        claimed_by = _claimant(order)
        await event.respond(
            f"⏸ На паузе: {briefs.title(order)}. Клиенту (от лица {order['persona']}) уйдёт "
            "просьба уточнить оплату"
            + (", исполнитель уведомлён, что нужно приостановиться." if claimed_by else " (заказ пока никем не взят).")
            + "\nКогда оплата найдётся, нажмите кнопку.",
            buttons=[[Button.inline("▶️ Оплата нашлась", f"resume_payment:{order_id}")]],
        )

    @client.on(events.CallbackQuery(pattern=rb"^money:([a-z]+!?):(\d+)$"))
    async def _cb_money(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        action, payment_id = event.pattern_match.group(1).decode(), int(event.pattern_match.group(2))
        payment = db.get_payment(payment_id)
        if payment is None:
            await event.answer("Такой оплаты нет.", alert=True)
            return
        if action == "file":
            await _show_files(client, event, payment["receipts"], "Чек клиента")
            return
        if payment["decision"]:
            await event.answer(f"Уже решено: {_money_stamp(payment, await _display_name(client, payment['decided_by']))}", alert=True)
            return
        menu = [[Button.inline("🏠 Меню", "m:homenew")]]
        if action in ("yes!", "no!"):
            stamp = await _money_decide(client, payment_id, action[:-1], event.sender_id)
            await event.answer(stamp[:200])
            text = _money_card(db.get_payment(payment_id))[0]
            await _redraw(event, text, buttons=menu)       # карточка могла быть открыта и из «Ждут решения»
            return
        if action == "sum":
            db.set_pending_admin_input(event.sender_id, MONEY_SUM_KIND, str(payment_id))
            await event.answer()
            await event.respond("Сколько пришло? Пришлите сумму числом, например 1500.", buttons=[_cancel_row(MONEY_SUM_KIND)])
            return
        if action == "mute":
            db.update_payment(payment_id, muted=1)
            payment["muted"] = 1
        await event.answer("Напоминаний больше не будет. Карточка осталась в «Ждут решения»." if action == "mute" else None)
        text, buttons = _money_card(payment, action if action in ("yes", "no") else "")
        await _redraw(event, text, buttons=buttons + menu)

    @client.on(events.CallbackQuery(pattern=rb"^ask:([a-z]+!?|take\d+):(\d+)$"))
    async def _cb_ask(event: events.CallbackQuery.Event) -> None:
        action, question_id = event.pattern_match.group(1).decode(), int(event.pattern_match.group(2))
        q, sender_id = db.get_question(question_id), event.sender_id
        order = db.get_order(q["order_id"]) if q else None
        is_admin = _role_for(sender_id) == "admin"
        if q is None or not is_admin and not (q["audience"] == "writer" and order and _claimant(order) == sender_id and action in ("yes", "no")):
            await event.answer("Нет доступа.", alert=True)
            return
        if action == "rule":
            db.set_pending_admin_input(sender_id, ASK_RULE_KIND, str(question_id))
            await event.answer()
            await event.respond(f"Напишите правило одной фразой, без этого клиента. Например:\n«{_one_line(q['answer'], 300)}»", buttons=[_cancel_row(ASK_RULE_KIND)])
            return
        if action == "show":
            await _show_files(client, event, q["payload"].get("files"), "Чек клиента")
            return
        if q["decision"]:
            await event.answer(f"Уже решено: {_ask_stamp(q)}"[:200], alert=True)
            return
        asks = {"text": (ASK_TEXT_KIND, "Что ответить клиенту? Напишите суть, Ирина передаст своими словами."),
                "price": (ASK_PRICE_KIND, "Вся цена работы числом, например 5000. Предоплату 50% посчитает бот.")}
        if action in asks:
            kind, prompt = asks[action]
            db.set_pending_admin_input(sender_id, kind, str(question_id))
            await event.answer()
            await event.respond(prompt, buttons=[_cancel_row(kind)])
            return
        menu = [[Button.inline("🏠 Меню", "m:homenew")]] if is_admin else []
        price = None
        if action.startswith("take"):       # сумма — с нажатой кнопки: у старой карточки она могла быть за другой объём
            price, error = _ask_price_error(q, action[4:])
            if price and price != q["payload"].get("suggest"):
                error = "Детали заказа изменились. Посмотрите новую карточку."
            if error:
                await event.answer(error, alert=True)
                return
            action = "price!"
        if action in ("yes", "no", "refuse", "self", "refunded!", "price!"):
            stamp = await _ask_decide(client, question_id, action.rstrip("!"), sender_id, amount=price)
            await event.answer(stamp[:200])
            text = _ask_card(db.get_question(question_id))[0]
            try:
                await _redraw(event, text if q["audience"] == "admin" else f"{text}\n\n{stamp}", buttons=menu or None)
            except MessageNotModifiedError:     # эту карточку уже обновил _ask_decide
                pass
            return
        if action == "mute":
            db.update_question(question_id, muted=1)
            q["muted"] = 1
        await event.answer("Напоминаний больше не будет. Карточка осталась в «Ждут решения»." if action == "mute" else None)
        text, buttons = _ask_card(q, confirm=action == "refunded")
        await _redraw(event, text, buttons=buttons + menu)

    @client.on(events.CallbackQuery(pattern=rb"^rule:(list|del):(\d+)$"))
    async def _cb_rules(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        if event.pattern_match.group(1) == b"del":
            db.remove_rule(int(event.pattern_match.group(2)))
        await event.answer()
        text, buttons = _rules_view()
        await _redraw(event, text, buttons=buttons)

    @client.on(events.CallbackQuery(pattern=rb"^pause_payment:(.+)$"))
    async def _cb_pause_payment(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        order, error = await _apply_pause_payment(client, order_id)
        if error:
            await event.answer(error, alert=True)
            return
        await event.answer()
        await _stamp_card(client, event, "⏸ Оплаты нет — клиента и исполнителя предупредили",
                          [[Button.inline("▶️ Оплата нашлась", f"resume_payment:{order_id}")]])

    @client.on(events.NewMessage(pattern=r"^/resume_payment (\S+)$"))
    async def _resume_payment(event: events.NewMessage.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            return
        order_id = event.pattern_match.group(1)
        order, error = await _apply_resume_payment(client, order_id)
        if error:
            await event.respond(error)
            return

        claimed_by = _claimant(order)
        await event.respond(
            f"▶️ Снят с паузы: {briefs.title(order)}. Клиенту (от лица {order['persona']}) уйдёт "
            "подтверждение, что всё в порядке"
            + (", исполнитель уведомлён, что можно продолжать." if claimed_by else ".")
        )

    @client.on(events.CallbackQuery(pattern=rb"^resume_payment:(.+)$"))
    async def _cb_resume_payment(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        order_id = event.pattern_match.group(1).decode()
        order, error = await _apply_resume_payment(client, order_id)
        if error:
            await event.answer(error, alert=True)
            return
        await event.answer()
        await _stamp_card(client, event, "▶️ Оплата нашлась — пауза снята")

    @client.on(events.NewMessage(pattern=r"^/pause (\S+) (\S+)"))
    async def _pause(event: events.NewMessage.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            return
        persona, chat_id_str = event.pattern_match.group(1), event.pattern_match.group(2)
        try:
            chat_id = int(chat_id_str)
        except ValueError:
            await event.respond("chat_id должен быть числом.")
            return

        parts = (event.raw_text or "").split(maxsplit=3)
        reason = parts[3].strip() if len(parts) > 3 else MANUAL_PAUSE_REASON

        if not _apply_pause_chat(persona, chat_id, reason):
            await event.respond("Этот чат уже на паузе.")
            return
        await event.respond(f"Бот поставлен на паузу для {persona}/{chat_id}. Вернуть: /resume {persona} {chat_id}")

    @client.on(events.NewMessage(pattern=r"^/resume (\S+) (\S+)$"))
    async def _resume(event: events.NewMessage.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            return
        persona, chat_id_str = event.pattern_match.group(1), event.pattern_match.group(2)
        try:
            chat_id = int(chat_id_str)
        except ValueError:
            await event.respond("chat_id должен быть числом.")
            return

        if not await _apply_resume_generic(client, persona, chat_id):
            await event.respond("Этот чат и так не на паузе.")
            return
        await event.respond(f"Бот возобновлён для {persona}/{chat_id}.")

    @client.on(events.CallbackQuery(pattern=rb"^resume_esc:([^:]+):(-?\d+)$"))
    async def _cb_resume_esc(event: events.CallbackQuery.Event) -> None:
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        persona = event.pattern_match.group(1).decode()
        chat_id = int(event.pattern_match.group(2).decode())
        if not await _apply_resume_generic(client, persona, chat_id):
            await event.answer("Этот чат и так не на паузе.", alert=True)
            return
        await event.answer()
        await _stamp_card(client, event, "▶️ Бот снова отвечает в этом чате")

    @client.on(events.CallbackQuery(pattern=rb"^mute_me_esc:([^:]+):(-?\d+)$"))
    async def _cb_mute_me_esc(event: events.CallbackQuery.Event) -> None:
        """«Не напоминать мне» — см. _apply_mute_me. Кнопки у нажавшего не убираем:
        «Включить обратно» и «…всем админам» по-прежнему нужны."""
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        persona = event.pattern_match.group(1).decode()
        chat_id = int(event.pattern_match.group(2).decode())
        if not _apply_mute_me(persona, chat_id, event.sender_id):
            await event.answer("Этот чат уже не на паузе.", alert=True)
            return
        await event.answer("Вам больше не будет напоминаний по этому чату. Остальным админам — будут.", alert=True)

    @client.on(events.CallbackQuery(pattern=rb"^keep_off_esc:([^:]+):(-?\d+)$"))
    async def _cb_keep_off_esc(event: events.CallbackQuery.Event) -> None:
        """«Оставить выключенным» на карточке ручного перехвата (см.
        _escalation_card) — пауза уже стоит, кнопка подтверждает выбор, убирает
        кнопки у этого админа и ставит escalation_notified=True, что останавливает
        повторные напоминания (_notify_escalations) для ВСЕХ админов, не только
        нажавшего — чат при этом остаётся на паузе, снять её может по-прежнему
        только «Включить обратно» (resume_esc) или /resume."""
        if _role_for(event.sender_id) != "admin":
            await event.answer("Нет доступа.", alert=True)
            return
        persona = event.pattern_match.group(1).decode()
        chat_id = int(event.pattern_match.group(2).decode())
        if not _apply_keep_off(persona, chat_id):
            await event.answer("Этот чат уже не на паузе.", alert=True)
            return
        await event.answer()
        await _stamp_card(client, event, "🔒 Остаётся на паузе, напоминания выключены всем")

    control_loop_started = False
    while True:
        try:
            client.start(bot_token=token)
            if not control_loop_started:
                client.loop.create_task(_register_bot_commands(client))
                client.loop.create_task(run_control_loop(client))
                control_loop_started = True
            logger.info("Control bot started, listening for staff commands...")
            client.run_until_disconnected()
            logger.warning("Control bot run_until_disconnected() returned, reconnecting...")
        except Exception:
            logger.exception("Control bot crashed, reconnecting in 5s...")
        time.sleep(5)
