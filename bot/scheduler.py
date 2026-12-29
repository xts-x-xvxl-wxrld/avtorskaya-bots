import asyncio
import logging
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from telethon import TelegramClient

from . import agent, db, health, outbox, phrases
from .tg_limits import as_one_kind, goes_as_photo, send_files_with_text, split_text

logger = logging.getLogger(__name__)

SCHEDULER_INTERVAL_SECONDS = 60    # как часто проверять тишину клиента и статус доставки —
                                    # каждый тик почти всегда no-op (дешёвые SELECT'ы), поэтому
                                    # короткий интервал ничего не стоит, а держит задержку
                                    # доставки клиенту (например, ответа на правки) в пределах
                                    # минуты вместо прежних 15
SILENCE_NUDGE_HOURS = 20           # через сколько часов тишины после котировки/скидки напомнить о себе

# Эти тексты клиент получает без модели: они должны звучать как у занятого человека, а не как уведомление (issues.md #134)
NUDGE_TEXT = "Добрый день! Что решили по заказу?"
PAYMENT_SILENCE_NUDGE_TEXT = (
    "Добрый день! Получилось перевести?"
)
# Статусы, за тишиной в которых следит check_silence, и текст напоминания для
# каждого — раньше следили только за котировкой/скидкой, а клиент, которому
# уже ушли реквизиты на (пре)оплату и который потом просто пропал, был не
# виден нигде, кроме ручного просмотра Google Таблицы (issues.md #14).
_SILENCE_NUDGE_TEXT_BY_STATUS = {
    "quoted": NUDGE_TEXT,
    "discount_offered": NUDGE_TEXT,
    "awaiting_prepayment": PAYMENT_SILENCE_NUDGE_TEXT,
    "awaiting_final_payment": PAYMENT_SILENCE_NUDGE_TEXT,
}
READY_TEXT = "Всё готово, держите"
THANKS_TEXT = "Спасибо за заказ! Посоветуете нас знакомым, на следующий будет скидка"
DEFAULT_COMPLETION_TEXT = f"{READY_TEXT}. {THANKS_TEXT}"
PREVIEW_TEXT = "Скидываю пока часть, посмотрите. Если что не так, пишите"
PAID_TEXT = "Деньги пришли, спасибо! Посоветуете нас знакомым, на следующий заказ будет скидка"
# Подпись к сданной работе для клиента — всегда этот текст. deliverable_note
# (комментарий исполнителя при сдаче) — внутренний, для админа, клиенту не
# уходит никогда (issues.md #23). Ответ на правки (worker_reply_text), наоборот,
# адресован клиенту и пересылается как есть; без текста — DEFAULT_REVISION_REPLY_TEXT.
DEFAULT_REVISION_REPLY_TEXT = "Правки готовы, посмотрите"
# Предел текста админа клиенту (issues.md #29): длинный текст и так уйдёт отдельным
# сообщением (tg_limits), а предел держит карточку проверки и сообщение в разумных рамках.
CLIENT_DELIVERY_TEXT_LIMIT = 3000


def files_first(session: dict) -> bool:
    """Готовая работа уходит клиенту сразу, вторая часть оплаты — после неё (решение владельца 2026-12-26, issues.md #115)."""
    return agent._one_loop_enabled(session["chat_id"])


def ready_text(session: dict) -> str:
    """Начало сообщения с готовой работой, вторая часть которой ещё не оплачена. Текст админа — вместо стандартного (#134)."""
    return (session.get("client_delivery_text") or "").strip() or READY_TEXT


def completion_text(session: dict) -> str:
    """Текст клиенту вместе с готовой работой. Текст админа (client_delivery_text)
    заменяет «Всё готово, держите», а строка про скидку за рекомендацию остаётся (issues.md #29, #134)."""
    custom = (session.get("client_delivery_text") or "").strip()
    return f"{custom}\n\n{THANKS_TEXT}" if custom else DEFAULT_COMPLETION_TEXT


# «📨 Напомнить клиенту» в боте команды (issues.md #40, шаг 6): одно ручное напоминание на
# заказ, не раньше чем через столько часов после автонапоминания check_silence, и тем же
# текстом — ничего, написанного моделью или админом.
MANUAL_NUDGE_AFTER_HOURS = 24


def manual_nudge_text(persona_key: str, session: dict) -> str | None:
    """Текст ручного напоминания — тот же, что у автонапоминания для этого статуса."""
    base = _SILENCE_NUDGE_TEXT_BY_STATUS.get(session.get("status"))
    return _named(base, _work_label(persona_key, session)) if base else None


def manual_nudge_blocker(session: dict, sending: bool = False) -> str | None:
    """Почему ручное напоминание сейчас нельзя (текст для админа), или None — можно.
    sending=True — проверка планировщика прямо перед отправкой уже поставленного запроса."""
    if session.get("status") not in _SILENCE_NUDGE_TEXT_BY_STATUS:
        return "Заказ уже не ждёт клиента."
    if session.get("manual_nudge_at"):
        return "Вручную по этому заказу уже напоминали — это можно только один раз."
    if session.get("manual_nudge_requested_at") and not sending:
        return "Напоминание уже поставлено в очередь на отправку."
    if session.get("paused"):
        return "Бот в этом чате на паузе — клиенту сейчас ничего не уходит."
    if not session.get("nudged_at"):
        return "Автонапоминания клиенту после его последнего сообщения ещё не было."
    if _hours_since(session["nudged_at"]) < MANUAL_NUDGE_AFTER_HOURS:
        return f"После автонапоминания ещё не прошло {MANUAL_NUDGE_AFTER_HOURS} ч."
    for other in db.list_chat_orders(session["persona"], session["chat_id"]):
        if other["order_id"] == session["order_id"]:
            continue
        if other.get("manual_nudge_requested_at") or (
                other.get("manual_nudge_at") and _hours_since(other["manual_nudge_at"]) < MANUAL_NUDGE_AFTER_HOURS):
            return "Этому клиенту только что напоминали вручную по другому заказу."
    return None


PAYMENT_PAUSE_NUDGE_TEXT = (
    "Добрый день! Перевод пока не вижу, скиньте чек, пожалуйста"
)
PAYMENT_RESUME_TEXT = "Нашлась оплата, спасибо! Продолжаем"


def _hours_since(timestamp_str: str | None) -> float:
    if not timestamp_str:
        return 0.0
    then = time.mktime(time.strptime(timestamp_str, "%Y-%m-%d %H:%M:%S"))
    return max(time.time() - then, 0) / 3600


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _send_failed(persona_key: str, session: dict, what: str, exc: BaseException) -> None:
    """Отправка клиенту не удалась: статус заказа НЕ трогаем (вызывающий делает
    continue — попробуем на следующем тике), а считаем неудачи подряд. После
    control_bot.CLIENT_SEND_ALERT_AFTER неудач бот команды пишет админам — сам
    аккаунт персоны им писать не может (issues.md #26)."""
    session["client_send_failures"] = (session.get("client_send_failures") or 0) + 1
    session["client_send_failure_info"] = f"{what}: {type(exc).__name__}: {exc}"[:500]
    _persist(persona_key, session)


def _send_succeeded(session: dict) -> None:
    """Сбросить счётчик неудач — вызывающий сохранит сессию сам."""
    session["client_send_failures"] = 0
    session["client_send_failure_info"] = None
    session["client_send_alerted"] = False


def _persist(persona_key: str, session: dict) -> None:
    db.persist_session(
        persona_key, session["chat_id"], session,
        messages=agent.trim_history(session["messages"]),
        greeted=True,
        done=session["status"] == "completed",
    )


def _fresh(session: dict) -> dict | None:
    """Свежая копия заказа прямо перед отправкой: списки берутся в начале тика, а у клиента
    может быть несколько заказов (issues.md #36) — сохранение предыдущего заказа того же чата
    в этом же тике дописало переписку, и устаревший снимок её бы затёр."""
    return db.get_order(session["order_id"]) if session.get("order_id") else None


def _work_label(persona_key: str, session: dict) -> str | None:
    """Имя работы («эссе»), если у клиента сейчас больше одного открытого заказа, — тогда
    сообщение клиенту называет, о какой работе речь (issues.md #36). Иначе None."""
    orders = db.list_chat_orders(persona_key, session["chat_id"])
    if not agent._is_multi(orders):
        return None
    return agent._order_labels(orders).get(session["order_id"])


def _named(text: str, label: str | None) -> str:
    """Работ несколько: сказать, о какой речь, как сказал бы человек: «Это по курсовой. …», «Добрый день! Я по курсовой. …»."""
    if not label:
        return text
    kind, _, topic = label.partition(": ")
    kind, _, number = kind.partition(" №")
    about = f"по {phrases.forms(kind)[2]}" + (f" №{number}" if number else "") + (f", {topic}" if topic else "")
    hello = "Добрый день! "
    return f"{hello}Я {about}. {text[len(hello):]}" if text.startswith(hello) else f"Это {about}. {text}"


def _message_id(sent) -> int | None:
    if isinstance(sent, list):
        sent = sent[-1] if sent else None
    msg_id = getattr(sent, "id", None)
    return msg_id if isinstance(msg_id, int) else None


def _record_outbound(session: dict, text: str, sent=None) -> None:
    """Исходящее сообщение по заказу: в переписку с пометкой заказа, и фокус чата — на этот
    заказ (правило 4 в issues.md #36: «спасибо, но введение короткое» сразу после выдачи
    работы относится к ней)."""
    message = {"role": "assistant", "content": text, "order": session["order_id"]}
    msg_id = _message_id(sent)
    if msg_id is not None:
        message["tg_id"] = msg_id
    session["messages"].append(message)
    session["focus_order_id"] = session["order_id"]
    session["focus_set_at"] = _now()


SEEN_LIMIT = 100        # сообщений чата, среди которых ищем уже отправленное


async def _already_sent(client, chat_id: int, sending: dict) -> tuple[list, list[str], int | None]:
    """Прошлая попытка оборвалась: каких файлов и текста клиент ещё не получил и номер последнего, что получил (None — ничего)."""
    parts = {outbox._as_sent(part): part for part in split_text(sending["text"])}
    photo = {path: goes_as_photo(path, sending["paths"]) for path in sending["paths"]}
    expected = {Path(path).name for path in photo if not photo[path]}
    names, photos, texts, last = Counter(), 0, set(), None
    async for message in client.iter_messages(chat_id, limit=SEEN_LIMIT):
        if message.id <= sending["after"] or message.date.timestamp() < sending["at"] - outbox.CLOCK_SLACK:
            break
        if not message.out:
            continue
        name, words = message.file.name if message.file else None, (message.raw_text or "").strip()
        a_photo = bool(message.photo) and any(photo.values())
        if name in expected or a_photo or words in parts:
            last = last or message.id           # от новых к старым
            names[name] += 1
            photos += a_photo
            texts.add(words)
    paths = []
    for path in sending["paths"]:
        if photo[path]:
            photos -= 1
            missing = photos < 0
        else:
            names[Path(path).name] -= 1
            missing = names[Path(path).name] < 0
        if missing:
            paths.append(path)
    return paths, [part for sent_as, part in parts.items() if sent_as not in texts], last


async def _send_work(client, persona_key: str, session: dict, what: str, paths: list, text: str) -> tuple[str, object]:
    """Работа, реквизиты или ответ на правки клиенту — один раз, даже если процесс погибнет посередине (issues.md #126). Что
    отправляем, записано в заказе заранее (client_sending); осталось с прошлого раза — смотрим в чат и досылаем только то, чего
    там нет. Возвращает текст и последнее сообщение; client_sending вызывающий сохранит пустым вместе с итогом."""
    chat_id, sending = session["chat_id"], session["client_sending"]
    if sending and (sending["what"], sending["paths"]) == (what, list(paths)):
        left, parts, last = await _already_sent(client, chat_id, sending)
        if last is not None:
            logger.info("delivery persona=%s chat=%s order=%s was interrupted: %s files and %s texts left",
                        persona_key, chat_id, session["order_id"], len(left), len(parts))
            sent = SimpleNamespace(id=last)
            if left:
                sent = await client.send_file(chat_id, left, **as_one_kind(paths))
            for part in parts:
                sent = await client.send_message(chat_id, part)
            session["client_sending"] = {}
            return sending["text"], sent
    session["client_sending"] = {"what": what, "paths": list(paths), "text": text, "at": time.time(),
                                 "after": max((m.get("tg_id") or 0 for m in session["messages"]), default=0)}
    _persist(persona_key, session)
    sent = await send_files_with_text(client, chat_id, paths, text)
    session["client_sending"] = {}
    return text, sent


async def check_silence(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Напоминание о тишине — одно на чат, а не на заказ (issues.md #36): если у клиента два
    заказа ждут решения/оплаты, второе сообщение подряд было бы лишним. Текст — про оплату,
    если хоть один из них ждёт оплаты; работа названа, если она одна из нескольких открытых."""
    by_chat: dict[int, list[dict]] = {}
    for session in db.list_sessions_by_status(persona_key, list(_SILENCE_NUDGE_TEXT_BY_STATUS)):
        by_chat.setdefault(session["chat_id"], []).append(session)
    for chat_id, stalled in by_chat.items():
        if agent.chat_is_busy(persona_key, chat_id):
            continue  # идёт ход модели в этом чате — на следующем тике (см. agent.chat_is_busy)
        first = stalled[0]
        if first["paused"]:
            # На паузе (эскалация/ручной /pause) — бот должен молчать в этом чате,
            # даже если статус заказа отдельно позволил бы напоминание (issues.md #10).
            continue
        if any(p["decision"] is None for p in db.chat_payments(persona_key, chat_id)):
            continue  # клиент уже сообщил о переводе, админы его проверяют (issues.md #113)
        if any(q["decision"] is None and q["kind"] != "change" for q in db.chat_questions(persona_key, chat_id)):
            continue  # клиент сам ждёт от нас ответа (issues.md #114)
        if any(s["nudged_at"] for s in stalled) or _hours_since(first["last_activity_at"]) < SILENCE_NUDGE_HOURS:
            continue
        paying = [s for s in stalled if s["status"] in agent._AWAITING_PAYMENT_STATUSES]
        target = paying[0] if paying else stalled[0]
        text = _SILENCE_NUDGE_TEXT_BY_STATUS[target["status"]]
        if len(stalled) == 1:
            text = _named(text, _work_label(persona_key, target))
        try:
            with agent.own_send(persona_key, chat_id, text):
                sent = await client.send_message(chat_id, text)
        except Exception:
            logger.exception("Failed to send silence nudge persona=%s chat=%s", persona_key, chat_id)
            continue
        session = _fresh(target)
        if session is None:
            continue
        _record_outbound(session, text, sent)
        session["nudged_at"] = _now()
        _persist(persona_key, session)
        for other in stalled:
            if other["order_id"] != target["order_id"]:
                db.save_order_state(other["order_id"], nudged_at=session["nudged_at"])


async def check_previews(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Часть работы, которую админ решил показать клиенту до сдачи (issues.md #133). Стадия заказа и деньги не меняются. Пауза чата
    не держит: отправку только что подтвердил человек."""
    for question in db.questions_to_apply(persona_key):
        if (question["kind"], question["decision"]) != ("preview", "shown") or agent.chat_is_busy(persona_key, question["chat_id"]):
            continue
        session = db.get_order(question["order_id"])
        if session is None or session["status"] != "in_progress":       # пока отправляли, клиент получил всю работу или заказ закрыли
            logger.warning("preview %s is not needed any more order=%s", question["id"], question["order_id"])
            db.question_applied(question, False)
            continue
        payload = question["payload"]
        text = payload.get("note") or _named(PREVIEW_TEXT, _work_label(persona_key, session))
        try:
            text, sent = await _send_work(client, persona_key, session, f"preview:{question['id']}", payload["paths"], text)
        except Exception as exc:
            logger.exception("Failed to send a preview persona=%s chat=%s", persona_key, question["chat_id"])
            _send_failed(persona_key, session, "часть работы на ознакомление", exc)
            continue
        with db.transaction():
            _send_succeeded(session)
            _record_outbound(session, text, sent)
            _persist(persona_key, session)
            db.question_applied(question, False)


async def check_deliveries(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Исполнитель сдал работу через /deliver (delivered_at выставлен) — считаем
    остаток к доплате и присылаем клиенту реквизиты. Файлы держим у себя, пока
    клиент не напишет, что оплатил — тогда agent._tool_confirm_payment_sent
    переводит заказ в 'awaiting_final_release', а фактическую отправку файлов
    делает check_final_release ниже на следующем тике (issues.md #7). Статус,
    ушедший из 'in_progress', сам по себе не даёт зайти сюда повторно —
    отдельный флаг не нужен. paused проверяем отдельно от статуса — заказ
    может быть 'in_progress' и одновременно на паузе (эскалация не меняет
    status), и тогда клиенту нельзя писать про доплату (issues.md #10)."""
    for session in db.list_sessions_by_status(persona_key, ["in_progress"]):
        if agent.chat_is_busy(persona_key, session["chat_id"]):
            continue
        session = _fresh(session)
        if session is None or session["status"] != "in_progress" or session["paused"]:
            continue
        if not session["delivered_at"] or not session["deliverable_approved"]:
            continue
        chat_id = session["chat_id"]
        price = session["price"] or 0
        prepaid = session["prepaid_amount"] or 0
        remaining = max(price - prepaid, 0)
        label = _work_label(persona_key, session)

        if remaining <= 0:
            # ничего не осталось к доплате (например скидка покрыла остаток) — сразу отдаём работу
            paths = session["deliverable_paths"]
            note = _named(completion_text(session), label)
            try:
                note, sent = await _send_work(client, persona_key, session, "work", paths, note)
            except Exception as exc:
                # Раньше заказ всё равно становился 'completed' — клиент так и не получал
                # работу, а повторной попытки не было (issues.md #26).
                logger.exception("Failed to deliver finished work persona=%s chat=%s", persona_key, chat_id)
                _send_failed(persona_key, session, "сданная работа (доплаты нет)", exc)
                continue
            _send_succeeded(session)
            _record_outbound(session, note, sent)
            session["status"] = "completed"
            _persist(persona_key, session)
            continue

        try:
            requisites = agent._payment_requisites(persona_key)
        except KeyError:
            logger.exception("Missing payment requisites env vars for persona=%s", persona_key)
            continue

        details = f"{requisites['phone']}\n{requisites['recipient']}\n{requisites['bank']}\n"
        first = files_first(session)
        text = _named(
            f"{ready_text(session)}\n\nОстаток {remaining} ₽ сюда\n{details}Потом скиньте чек, пожалуйста. Если что поправить, пишите" if first else
            f"Работа готова! Для получения файлов нужно доплатить {remaining} ₽\n{details}\n"
            "Пришлите, пожалуйста, чек",
            label,
        )
        try:
            text, sent = await _send_work(client, persona_key, session, "requisites", session["deliverable_paths"] if first else [], text)
        except Exception as exc:
            # Раньше статус всё равно уходил в 'awaiting_final_payment': клиент не видел
            # реквизитов, а через 20 ч check_silence спрашивал, получилось ли оплатить
            # (issues.md #26). Остаёмся в 'in_progress' — повторим на следующем тике.
            logger.exception("Failed to send final payment requisites persona=%s chat=%s", persona_key, chat_id)
            _send_failed(persona_key, session, "сданная работа и реквизиты" if first else "реквизиты доплаты", exc)
            continue
        _send_succeeded(session)
        session["status"] = "awaiting_final_payment"
        session["owes_balance"] = first
        # Новое окно ожидания оплаты — не тащим скриншот предоплаты в карточку
        # проверки доплаты (см. agent._capture_payment_proof_images, issues.md #11).
        session["payment_proof_paths"] = []
        session["payment_receipt_rerequested"] = False
        _record_outbound(session, text, sent)
        _persist(persona_key, session)


async def check_final_release(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Клиент подтвердил доплату (confirm_payment_sent) — файл не уходит в тот
    же момент. Он ждёт здесь до ближайшего тика, что даёт админу окно
    вмешаться через /pause_payment (см. control_bot.py), если платёж не
    находится в банке — пока сессия на паузе, файл не отправляется, и
    /resume_payment отпускает его на следующем тике (issues.md #7)."""
    for session in db.list_sessions_by_status(persona_key, ["awaiting_final_release"]):
        if agent.chat_is_busy(persona_key, session["chat_id"]):
            continue
        session = _fresh(session)
        # Один путь: сюда заказ попадает только после «Деньги пришли», и пауза чата файлы уже не держит (#113)
        if session is None or session["status"] != "awaiting_final_release" or (
                session["paused"] and not db.final_payment_confirmed(session)):
            continue
        chat_id = session["chat_id"]
        # Работа уже у клиента: файлы второй раз не шлём (#115)
        paths = [] if session["owes_balance"] else session["deliverable_paths"]
        note = _named(PAID_TEXT if session["owes_balance"] else completion_text(session), _work_label(persona_key, session))
        try:
            note, sent = await _send_work(client, persona_key, session, "release", paths, note)
        except Exception as exc:
            logger.exception("Failed to release final deliverable persona=%s chat=%s", persona_key, chat_id)
            _send_failed(persona_key, session, "сданная работа после доплаты", exc)
            continue
        _send_succeeded(session)
        _record_outbound(session, note, sent)
        session["status"] = "completed"
        session["owes_balance"] = False
        _persist(persona_key, session)


async def check_correction_replies(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Правки: исполнитель ответил через /reply в внутреннем боте — переслать
    клиенту и вернуть заказ в статус 'сдан', готовый к следующему кругу правок.
    paused проверяем отдельно — ответ на правки не должен уйти клиенту, пока
    чат стоит на паузе (issues.md #10)."""
    for session in db.list_pending_worker_replies(persona_key):
        if agent.chat_is_busy(persona_key, session["chat_id"]):
            continue
        session = _fresh(session)
        if session is None or session["paused"] or not session["worker_replied_at"] or not session["worker_reply_approved"]:
            continue
        chat_id = session["chat_id"]
        text = _named(session["worker_reply_text"] or DEFAULT_REVISION_REPLY_TEXT, _work_label(persona_key, session))
        paths = session["worker_reply_paths"]
        try:
            # Длинный ответ исполнителя раньше не влезал в подпись (1024) и падал
            # на каждом тике вечно (issues.md #26) — теперь уходит отдельным сообщением.
            text, sent = await _send_work(client, persona_key, session, "corrections", paths, text)
        except Exception as exc:
            logger.exception("Failed to relay worker reply persona=%s chat=%s", persona_key, chat_id)
            _send_failed(persona_key, session, "ответ на правки", exc)
            continue
        _send_succeeded(session)
        _record_outbound(session, text, sent)
        # Клиент дописал правки уже после этого ответа (agent._tool_request_correction
        # дописывает их в correction_text) — ответ на них ещё не дан, так что заказ не
        # закрываем, а снова ставим правки в очередь исполнителю: control_bot.
        # _notify_corrections пришлёт их с кнопкой ответа (issues.md #24). >=, а не >:
        # штампы с точностью до секунды, лишнее уведомление лучше потерянных правок.
        newer_remarks = (session.get("correction_requested_at") or "") >= session["worker_replied_at"]
        session["worker_reply_text"] = None
        session["worker_reply_paths"] = []
        session["worker_replied_at"] = None
        if newer_remarks:
            session["status"] = "revision_requested"
            session["correction_notified"] = False
        else:
            session["status"] = "awaiting_final_payment" if session["owes_balance"] else "completed"
        _persist(persona_key, session)


async def check_payment_pause_notices(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Админ вызвал /pause_payment или /resume_payment во внутреннем боте (см.
    control_bot.py) — но сообщить об этом клиенту может только сам персональный
    аккаунт (Ирина/Альберт), не бот команды, поэтому отправка живёт здесь."""
    for flag, base_text, what in (
        ("payment_pause_client_pending", PAYMENT_PAUSE_NUDGE_TEXT, "payment-pause nudge"),
        ("payment_resume_client_pending", PAYMENT_RESUME_TEXT, "payment-resume notice"),
    ):
        pending = (db.list_pending_payment_pause_notices(persona_key) if flag == "payment_pause_client_pending"
                   else db.list_pending_payment_resume_notices(persona_key))
        for session in pending:
            if agent.chat_is_busy(persona_key, session["chat_id"]):
                continue
            session = _fresh(session)
            if session is None or not session[flag]:
                continue
            chat_id = session["chat_id"]
            text = _named(base_text, _work_label(persona_key, session))
            try:
                with agent.own_send(persona_key, chat_id, text):
                    sent = await client.send_message(chat_id, text)
            except Exception:
                logger.exception("Failed to send %s persona=%s chat=%s", what, persona_key, chat_id)
                continue
            _record_outbound(session, text, sent)
            session[flag] = False
            _persist(persona_key, session)


async def check_resumed_chats(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Админ включил бота после «разберусь и вернусь к Вам» — клиент получает обещанный ответ (issues.md #89)."""
    for chat_id in db.list_resumed_chats(persona_key):
        try:
            await agent.answer_after_resume(client, persona_key, persona_name, chat_id)
        except Exception:
            logger.exception("Failed to answer after resume persona=%s chat=%s", persona_key, chat_id)


async def check_manual_nudges(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    """Админ нажал «📨 Напомнить клиенту» (issues.md #40, шаг 6) — бот команды только ставит
    запрос, а написать клиенту может лишь аккаунт персоны. Перед отправкой всё проверяется
    заново: если клиент тем временем написал, чат поставили на паузу или заказ ушёл из
    «Ждём клиента», запрос молча снимается — напоминать уже незачем."""
    for session in db.list_pending_manual_nudges(persona_key):
        if agent.chat_is_busy(persona_key, session["chat_id"]):
            continue
        session = _fresh(session)
        if session is None or not session["manual_nudge_requested_at"]:
            continue
        chat_id = session["chat_id"]
        blocker = manual_nudge_blocker(session, sending=True)
        if blocker:
            logger.info("Manual nudge dropped persona=%s chat=%s order=%s: %s",
                        persona_key, chat_id, session["order_id"], blocker)
            db.save_order_state(session["order_id"], manual_nudge_requested_at=None)
            continue
        text = manual_nudge_text(persona_key, session)
        try:
            with agent.own_send(persona_key, chat_id, text):
                sent = await client.send_message(chat_id, text)
        except Exception as exc:
            logger.exception("Failed to send manual nudge persona=%s chat=%s", persona_key, chat_id)
            _send_failed(persona_key, session, "ручное напоминание клиенту", exc)
            continue
        _send_succeeded(session)
        _record_outbound(session, text, sent)
        session["manual_nudge_at"] = _now()
        session["manual_nudge_requested_at"] = None
        _persist(persona_key, session)


SHEET_RETRY_SECONDS = 300           # Google не ответил: столько не пробуем снова
_sheet_retry_at: dict[str, float] = {}


async def check_sheet(persona_key: str, persona_name: str) -> None:
    """Google Таблица догоняет заказы (issues.md #126): у каждого помним, каким он записан, и переписываем изменившиеся. Поэтому
    строка не остаётся старой, что бы ни случилось: сбой Google, гибель процесса или правка заказа из бота команды."""
    if time.time() < _sheet_retry_at.get(persona_key, 0):
        return
    for row in db.sheet_rows(persona_key):
        state = agent.sheet_state(row)
        if row["sheet_synced"] == state or agent.chat_is_busy(persona_key, row["chat_id"]):
            continue
        if row["sheet_synced"] == db.SHEET_UNKNOWN:
            db.set_sheet_synced(row["order_id"], state)
            continue
        order = db.get_order(row["order_id"])
        if order and not await asyncio.to_thread(agent.sync_order_to_sheet, persona_name, row["chat_id"], order.get("client_username"), order):
            _sheet_retry_at[persona_key] = time.time() + SHEET_RETRY_SECONDS
            return


async def run_loop(client: TelegramClient, persona_key: str, persona_name: str) -> None:
    logger.info("Scheduler started for persona=%s", persona_key)
    while True:
        try:
            await check_silence(client, persona_key, persona_name)
            await check_previews(client, persona_key, persona_name)
            await check_deliveries(client, persona_key, persona_name)
            await check_final_release(client, persona_key, persona_name)
            await check_correction_replies(client, persona_key, persona_name)
            await check_payment_pause_notices(client, persona_key, persona_name)
            await check_resumed_chats(client, persona_key, persona_name)
            await check_manual_nudges(client, persona_key, persona_name)
            await check_sheet(persona_key, persona_name)
            health.beat(persona_key, client)
        except Exception:
            logger.exception("Scheduler tick failed for persona=%s", persona_key)
        await asyncio.sleep(SCHEDULER_INTERVAL_SECONDS)
