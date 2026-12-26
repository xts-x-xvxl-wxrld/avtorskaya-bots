"""Очередь чата (issues.md #113, docs/core-design.md): всё, на что надо ответить клиенту, сначала записывается в базу.

Событие закрывается, только когда ответ ушёл: сбой, перезапуск или пауза ничего не теряют. Один цикл (run_loop) ждёт, пока
клиент допишет, и отвечает на всё открытое сразу. Виды событий: message, edit — от клиента; payment — решение админа об оплате;
promise — на паузе обещали вернуться с ответом. Работает там, где включён один путь (agent.ONE_LOOP).

Стадию заказа после «Деньги пришли» меняет этот же процесс, под замком чата: бот команды записывает только решение.
"""
import asyncio
import logging
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from . import agent, db, one_loop

logger = logging.getLogger(__name__)

POLL_SECONDS = 3
MAX_WAIT_SECONDS = 90       # клиент пишет без остановки — отвечаем, не дожидаясь тишины
MAX_TRIES = 3               # сбоев подряд, потом зовём админа
RETRY_AFTER_SECONDS = 30
MISSED_HOURS = 24           # старше — после простоя сами не отвечаем
MISSED_DIALOGS = 50

_receiving: Counter = Counter()                 # файлы скачиваются: ход подождёт
_failed: dict[tuple[str, int], tuple[int, float]] = {}      # (сбоев подряд, когда пробовать снова)


class Taken:
    """Открытые события чата, на которые отвечает этот ход."""
    def __init__(self, persona_key: str, chat_id: int, events: list[dict], last_try: bool = False, store_only: bool = False):
        self.key, self.chat_id, self.last_try, self.store_only = persona_key, chat_id, last_try, store_only
        self.ids: set[int] = {e["id"] for e in events}
        self.answered = self.promised = self.failed = False

    def more(self) -> tuple[str, list[str]] | None:
        """Что клиент дописал, пока готовился ответ."""
        new = [e for e in db.open_events(self.key, self.chat_id) if e["kind"] in ("message", "edit") and e["id"] not in self.ids]
        if not new:
            return None
        self.ids |= {e["id"] for e in new}
        db.mark_events_seen([e["id"] for e in new])
        return _text(new), _files(new)


class _Event:
    """То, что ходу нужно от события Telegram."""
    def __init__(self, client, chat_id: int, sender: dict, reply_to: int | None = None):
        self._client, self.chat_id, self._sender = client, chat_id, sender
        self.message = SimpleNamespace(reply_to_msg_id=reply_to)

    async def get_sender(self):
        return SimpleNamespace(username=self._sender.get("username"), first_name=self._sender.get("first_name"))

    async def respond(self, text: str):
        return await self._client.send_message(self.chat_id, text)


def _ordered(events: list[dict]) -> list[dict]:
    """Сообщения — в том порядке, в каком их написал клиент: файл скачивается дольше текста."""
    return sorted(events, key=lambda e: (e["tg_id"] or float("inf"), e["id"]))


def _text(events: list[dict]) -> str:
    return "\n".join(t for e in _ordered(events) if (t := e["payload"].get("text"))) or "(пустое сообщение без текста)"


def _files(events: list[dict]) -> list[str]:
    return [f for e in _ordered(events) if (f := e["payload"].get("file"))]


# ---- что приходит от клиента -----------------------------------------------------------------------
async def receive(persona_key: str, event) -> None:
    """Сообщение клиента — в очередь. Пропало до записи — после перезапуска его найдёт catch_up."""
    chat_id, message = event.chat_id, event.message
    if db.message_event(persona_key, chat_id, message.id):
        return
    key = (persona_key, chat_id)
    _receiving[key] += 1
    try:
        text, file_path = await agent._extract_text_and_file(persona_key, chat_id, event)
        sender = await event.get_sender()
        contact = agent._pending_contacts.pop(key, None)
        db.add_event(persona_key, chat_id, "message", {
            "text": text, "raw": (event.raw_text or "").strip(), "file": file_path, "contact": contact,
            "reply_to": getattr(message, "reply_to_msg_id", None),
            "sender": {"username": getattr(sender, "username", None), "first_name": getattr(sender, "first_name", None)}}, message.id)
    finally:
        _receiving[key] -= 1


async def edited(persona_key: str, event) -> None:
    """Клиент исправил своё сообщение. Реакции и предпросмотр ссылок Telegram присылает так же: текст у них прежний."""
    found = db.message_event(persona_key, event.chat_id, event.message.id)
    new = (event.raw_text or "").strip()
    if not found or not new or found[0]["payload"].get("raw") == new:
        return
    message, is_open = found
    payload, old = message["payload"], message["payload"].get("raw") or ""
    if is_open and not message["seen"]:
        text = payload["text"].replace(old, new, 1) if old else f"{new}\n{payload['text']}"
        db.set_event_payload(message["id"], {**payload, "raw": new, "text": text})
        return
    db.set_event_payload(message["id"], {**payload, "raw": new})
    db.add_event(persona_key, event.chat_id, "edit", {
        "text": f"[Клиент исправил своё сообщение «{old[:300]}», теперь там:] {new}", "sender": payload.get("sender") or {}})


async def catch_up(client, persona_key: str) -> None:
    """После запуска: сообщения клиентов, которые пришли, пока бот не работал. Только если последним писал клиент."""
    since = datetime.now(timezone.utc) - timedelta(hours=MISSED_HOURS)
    async for dialog in client.iter_dialogs(limit=MISSED_DIALOGS):
        last = dialog.message
        if (not dialog.is_user or last is None or last.out or last.date < since or not agent._one_loop_enabled(dialog.id)
                or db.message_event(persona_key, dialog.id, last.id)):
            continue
        missed = []
        async for message in client.iter_messages(dialog.id, limit=30):
            if message.out or message.date < since:
                break
            missed.append(message)
        # До очереди сообщения записывал прежний код: уже сохранённое второй раз не берём
        known = [] if db.has_events(persona_key, dialog.id) else [
            str(m.get("content") or "") for m in db.get_session(persona_key, dialog.id)["messages"] if m.get("role") == "user"]
        for message in reversed(missed):
            raw = (message.raw_text or "").strip()
            event = SimpleNamespace(chat_id=dialog.id, raw_text=raw, message=message, get_sender=message.get_sender)
            if raw and any(raw in text for text in known) or await agent._is_non_client_sender(event):
                continue
            await receive(persona_key, event)
            logger.info("inbox caught up persona=%s chat=%s message=%s", persona_key, dialog.id, message.id)


async def person_took_over(persona_key: str, persona_name: str, chat_id: int) -> None:
    """Админ сам написал клиенту: всё, что клиент написал до этого, — в переписку, отвечать на это уже не нам."""
    async with agent._chat_locks[(persona_key, chat_id)]:
        events = db.open_events(persona_key, chat_id)
        if unseen := [e for e in events if e["kind"] in ("message", "edit") and not e["seen"]]:
            await _messages(None, persona_key, persona_name, chat_id, unseen, Taken(persona_key, chat_id, unseen, store_only=True))
        if events:
            db.close_events([e["id"] for e in events])


# ---- решения админа об оплате ----------------------------------------------------------------------
async def apply_payment(persona_key: str, persona_name: str, payment: dict) -> None:
    """«Деньги пришли» — заказы идут дальше; иначе стадии прежние. Не зависит ни от паузы, ни от модели."""
    async with agent._chat_locks[(persona_key, payment["chat_id"])]:
        tell = payment["decision"] != "yes"
        for item in payment["orders"]:
            order = db.get_order(item["order_id"])
            if order is None or order["status"] != ("awaiting_final_payment" if item["final"] else "awaiting_prepayment"):
                logger.warning("payment %s: order %s is not waiting for it", payment["id"], item["order_id"])
                continue
            if payment["decision"] == "no":      # чеки остаются в заявке; заказ они больше не запирают
                db.save_order_state(item["order_id"], payment_proof_paths=[
                    p for p in order.get("payment_proof_paths") or [] if p not in payment["receipts"]])
            if payment["decision"] != "yes":
                continue
            # payment_claim_at: чек, присланный вдогонку, не должен попасть к исполнителю (#11)
            fields = {"status": "awaiting_final_release" if item["final"] else "in_progress", "payment_claim_at": agent._now(),
                      "payment_claim_note": f"{'Доплата' if item['final'] else 'Предоплата'} {item['due']} ₽ — поступление подтвердил админ",
                      "payment_claim_notified": True, "payment_receipt_rerequested": False}
            db.save_order_state(item["order_id"], **fields)
            await asyncio.to_thread(agent.sync_order_to_sheet, persona_name, payment["chat_id"], order.get("client_username"),
                                    {**order, **fields})
            tell = tell or not item["final"]     # о доплате клиент узнает из сообщения с файлами
        db.payment_applied(payment, tell)


def _news(payment: dict, labels: dict[str, str]) -> str:
    """Решение админа — словами для модели."""
    names = ", ".join(labels.get(o["order_id"], "заказ") for o in payment["orders"])
    total = sum(o["due"] for o in payment["orders"])
    if payment["decision"] == "yes":
        after = [f"{labels.get(o['order_id'], 'заказ')}: " + ("файлы придут отдельным сообщением" if o["final"] else "работа передана исполнителю")
                 for o in payment["orders"]]
        return f"Деньги пришли: {total} ₽ ({names}). {'; '.join(after)}. Сообщи это клиенту."
    if payment["decision"] == "no":
        return (f"Перевод {total} ₽ ({names}) не нашёлся. Скажи об этом клиенту спокойно, без обвинений, и попроси чек, где видны "
                "сумма и получатель, или проверить, ушёл ли перевод.")
    came = payment["amount"] or 0
    left = total - came - db.arrived_before(db.chat_payments(payment["persona"], payment["chat_id"]), payment["orders"], payment["id"])
    return f"Пришло {came} ₽, а нужно было {total} ₽ ({names}). Не хватает {left} ₽: скажи об этом клиенту и попроси доперевести."


# ---- ходы ------------------------------------------------------------------------------------------
async def _messages(client, persona_key: str, persona_name: str, chat_id: int, events: list[dict], taken: Taken, note: str = "") -> None:
    first = _ordered(events)
    sender = next((e["payload"]["sender"] for e in reversed(first) if e["payload"].get("sender")), {})
    reply_to = next((e["payload"]["reply_to"] for e in reversed(first) if e["payload"].get("reply_to")), None)
    for e in first:
        if not e["seen"] and e["payload"].get("contact"):
            agent._pending_contacts[(persona_key, chat_id)] = tuple(e["payload"]["contact"])
    db.mark_events_seen([e["id"] for e in events])
    await agent._process_message(persona_key, persona_name, _Event(client, chat_id, sender, reply_to), _text(events), _files(events),
                                 queue=taken, note=note)


async def _answer(client, persona_key: str, persona_name: str, chat_id: int, last_try: bool) -> bool:
    """Ход по всему открытому. False — ответить не вышло, события остались."""
    events = db.open_events(persona_key, chat_id)
    session = db.get_session(persona_key, chat_id)
    messages = [e for e in events if e["kind"] in ("message", "edit")]
    returned = session.get("escalation_source") == agent.RESUMED     # человек посмотрел и вернул чат
    if session["paused"]:
        if unseen := [e for e in messages if not e["seen"]]:
            await _messages(client, persona_key, persona_name, chat_id, unseen, Taken(persona_key, chat_id, unseen))
        return True
    promises = [e for e in events if e["kind"] == "promise"]
    labels = agent._order_labels(agent._chat_orders(persona_key, chat_id, session))
    payments = [p for e in events if e["kind"] == "payment" and (p := db.get_payment(e["payload"]["payment"]))]
    note = "\n".join(_news(p, labels) for p in payments)
    taken = Taken(persona_key, chat_id, events, last_try)
    if messages:
        if promises or returned:
            note = f"{note}\n{one_loop.RETURNED}".strip()
        await _messages(client, persona_key, persona_name, chat_id, messages, taken, note)
    elif events:
        if returned:
            session["escalation_source"] = None
        text, past = "", session["messages"]
        if promises and not payments:       # обещанный ответ: вопрос клиента — отдельно, прежний ответ «вернусь» не мешает
            text, about = promises[-1]["payload"]["text"], set(promises[-1]["payload"]["events"])
            past = [m for m in past if not about & set(m.get("events") or m.get("answers") or [])]
            note = agent._ONE_LOOP_AFTER_PAUSE
        elif promises:
            note = f"{note}\n{one_loop.RETURNED}"
        username = session.get("client_username")
        if not await one_loop.handle(persona_key, persona_name, _Event(client, chat_id, {}), session, {}, text, username, uuid.uuid4().hex[:8],
                                     past=list(past), after_pause=not payments, note=note, queue=taken, news=bool(payments)):
            if taken.last_try or not taken.failed:
                await agent._still_needs_person(persona_key, persona_name, chat_id, username, session,
                                                "Ответа нет в условиях и данных заказа", text or note)
                return True     # чат на паузе, события ждут
    if not taken.answered:
        return bool(db.get_session(persona_key, chat_id)["paused"])
    if taken.promised:
        db.add_event(persona_key, chat_id, "promise", {"text": _text(messages) if messages else note, "events": sorted(taken.ids)})
    db.close_events(taken.ids)
    return True


async def process(client, persona_key: str, persona_name: str, chat_id: int) -> None:
    key = (persona_key, chat_id)
    async with agent._chat_locks[key]:
        tries = _failed.get(key, (0, 0.0))[0] + 1
        try:
            done = await _answer(client, persona_key, persona_name, chat_id, last_try=tries >= MAX_TRIES)
        except Exception:
            logger.exception("inbox turn failed persona=%s chat=%s try=%s", persona_key, chat_id, tries)
            done = False
            if tries >= MAX_TRIES:
                session = db.get_session(persona_key, chat_id)
                await agent._still_needs_person(persona_key, persona_name, chat_id, session.get("client_username"), session,
                                                f"Ответ не удался {tries} раза подряд, ошибка в логе",
                                                _text([e for e in db.open_events(persona_key, chat_id) if e["kind"] != "payment"]))
                done = True
        if done:
            _failed.pop(key, None)
        else:
            _failed[key] = (tries, time.time() + RETRY_AFTER_SECONDS)


def ready(chat: dict, persona_key: str, now: float) -> bool:
    key = (persona_key, chat["chat_id"])
    if not agent._one_loop_enabled(chat["chat_id"]) or _receiving[key] or agent.chat_is_busy(*key) or now < _failed.get(key, (0, 0.0))[1]:
        return False
    if chat["paused"]:
        return bool(chat["unseen"])
    return chat["last"] is None or now - chat["last"] >= agent.DEBOUNCE_SECONDS or now - chat["first"] >= MAX_WAIT_SECONDS


async def tick(client, persona_key: str, persona_name: str) -> list[asyncio.Task]:
    for payment in db.payments_to_apply(persona_key):
        if not agent.chat_is_busy(persona_key, payment["chat_id"]):
            try:
                await apply_payment(persona_key, persona_name, payment)
            except Exception:
                logger.exception("payment %s was not applied, will retry", payment["id"])
    now = time.time()
    return [asyncio.create_task(process(client, persona_key, persona_name, chat["chat_id"]))
            for chat in db.chats_with_open_events(persona_key) if ready(chat, persona_key, now)]


async def run_loop(client, persona_key: str, persona_name: str) -> None:
    if agent.ONE_LOOP == "off":
        return
    db.prune_events()
    try:
        await catch_up(client, persona_key)
    except Exception:
        logger.exception("inbox catch-up failed persona=%s", persona_key)
    tasks: set[asyncio.Task] = set()        # ссылки: иначе задачу может убрать сборщик мусора
    while True:
        try:
            tasks = {t for t in tasks if not t.done()} | set(await tick(client, persona_key, persona_name))
        except Exception:
            logger.exception("inbox tick failed persona=%s", persona_key)
        await asyncio.sleep(POLL_SECONDS)
