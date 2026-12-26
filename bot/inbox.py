"""Очередь чата (issues.md #113, #114, docs/core-design.md): всё, на что надо ответить клиенту, сначала записывается в базу.

Событие закрывается, только когда ответ ушёл: сбой, перезапуск или пауза ничего не теряют. Один цикл (run_loop) ждёт, пока
клиент допишет, и отвечает на всё открытое сразу. Виды событий: message, edit — от клиента; payment — решение админа об оплате;
question — ответ команды или исполнителя. Работает там, где включён один путь (agent.ONE_LOOP).

Решения выполняет этот же процесс, под замком чата: бот команды только записывает их. Чат молчит, лишь пока его ведёт человек.
"""
import asyncio
import logging
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from . import agent, client_files, db, one_loop, presence

logger = logging.getLogger(__name__)

POLL_SECONDS = 3
MAX_WAIT_SECONDS = 90       # клиент пишет без остановки — отвечаем, не дожидаясь тишины
MAX_TRIES = 3               # сбоев подряд, потом о них узнаёт команда, а попытки идут дальше
RETRY_AFTER_SECONDS = 30
RETRY_SLOW_SECONDS = 600
MISSED_HOURS = 24           # старше — после простоя сами не отвечаем
MISSED_DIALOGS = 50

_receiving: Counter = Counter()                 # файлы скачиваются: ход подождёт
_failed: dict[tuple[str, int], tuple[int, float, float]] = {}       # (сбоев подряд, когда пробовать снова, когда был сбой)

class Taken:
    """Открытые события чата, на которые отвечает этот ход."""
    def __init__(self, persona_key: str, chat_id: int, events: list[dict], store_only: bool = False):
        self.key, self.chat_id, self.store_only = persona_key, chat_id, store_only
        self.ids: set[int] = {e["id"] for e in events}
        self.answered = self.failed = False
        self.trouble = ""
        self.presence: presence.Presence | None = None

    def more(self) -> tuple[str, list[str]] | None:
        """Что клиент дописал, пока готовился ответ."""
        new = [e for e in db.open_events(self.key, self.chat_id) if e["kind"] in ("message", "edit") and e["id"] not in self.ids]
        if not new:
            return None
        self.ids |= {e["id"] for e in new}
        if self.presence:
            self.presence.see(_last_message(new))
        db.mark_events_seen([e["id"] for e in new])
        return _text(new), _files(new)

    async def typed(self, text: str) -> None:
        """Ответ готов: «допечатать» его (issues.md #117)."""
        if self.presence:
            await self.presence.typed(text)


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


def _last_message(events: list[dict]) -> int | None:
    return max((e["tg_id"] for e in events if e["tg_id"]), default=None)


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
        before = {} if db.has_events(persona_key, dialog.id) else db.get_session(persona_key, dialog.id)
        known = [str(m.get("content") or "") for m in before.get("messages") or [] if m.get("role") == "user"]
        handled = before.get("last_activity_at")        # у файла без подписи сравнить нечего, кроме времени
        handled = datetime.strptime(handled, "%Y-%m-%d %H:%M:%S").astimezone() if handled else None
        for message in reversed(missed):
            raw = (message.raw_text or "").strip()
            event = SimpleNamespace(chat_id=dialog.id, raw_text=raw, message=message, get_sender=message.get_sender)
            if (any(raw in text for text in known) if raw else handled and message.date <= handled) or await agent._is_non_client_sender(event):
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
        for q in db.chat_questions(persona_key, chat_id):
            if q["decision"] is None and q["audience"] == "admin":
                db.decide_question(q["id"], "self", applied=True)


# ---- решения админа об оплате ----------------------------------------------------------------------
async def apply_payment(persona_key: str, persona_name: str, payment: dict) -> None:
    """«Деньги пришли» — заказы идут дальше; иначе стадии прежние. Не зависит ни от паузы, ни от модели."""
    async with agent._chat_locks[(persona_key, payment["chat_id"])]:
        tell = payment["decision"] != "yes"
        for item in payment["orders"]:
            order = db.get_order(item["order_id"])
            if order is None or not (
                    agent.awaits_balance(order) if item["final"] else order["status"] == "awaiting_prepayment"):
                logger.warning("payment %s: order %s is not waiting for it", payment["id"], item["order_id"])
                continue
            if payment["decision"] == "no":      # чеки остаются в заявке; заказ они больше не запирают
                db.save_order_state(item["order_id"], payment_proof_paths=[
                    p for p in order.get("payment_proof_paths") or [] if p not in payment["receipts"]])
            if payment["decision"] != "yes":
                continue
            # payment_claim_at: чек, присланный вдогонку, не должен попасть к исполнителю (#11)
            sent = item["final"] and order["owes_balance"]       # работа уже у клиента (#115); идут правки — пусть идут
            status = ("completed" if order["status"] == "awaiting_final_payment" else order["status"]) if sent else (
                "awaiting_final_release" if item["final"] else "in_progress")
            fields = {"status": status, "owes_balance": False, "payment_claim_at": agent._now(),
                      "payment_claim_note": f"{'Доплата' if item['final'] else 'Предоплата'} {item['due']} ₽ — поступление подтвердил админ",
                      "payment_claim_notified": True, "payment_receipt_rerequested": False}
            db.save_order_state(item["order_id"], **fields)
            await asyncio.to_thread(agent.sync_order_to_sheet, persona_name, payment["chat_id"], order.get("client_username"),
                                    {**order, **fields})
            tell = tell or not item["final"] or sent     # файлы ещё не у клиента — о доплате он узнает из сообщения с ними
        db.payment_applied(payment, tell)


def _news(payment: dict, labels: dict[str, str]) -> str:
    """Решение админа — словами для модели."""
    names = ", ".join(labels.get(o["order_id"], "заказ") for o in payment["orders"])
    total = sum(o["due"] for o in payment["orders"])
    if payment["decision"] == "yes":
        waits = {o["order_id"] for o in payment["orders"] if (db.get_order(o["order_id"]) or {}).get("status") == "awaiting_final_release"}
        after = [f"{labels.get(o['order_id'], 'заказ')}: " + (
            "работа передана исполнителю" if not o["final"] else "файлы придут отдельным сообщением" if o["order_id"] in waits
            else "оплачено полностью, работа уже у клиента") for o in payment["orders"]]
        thanks = " Поблагодари и коротко напомни о скидке за приведённых клиентов." if any(o["final"] for o in payment["orders"]) else ""
        return f"Деньги пришли: {total} ₽ ({names}). {'; '.join(after)}. Сообщи это клиенту.{thanks}"
    if payment["decision"] == "no":
        return (f"Перевод {total} ₽ ({names}) не нашёлся. Скажи об этом клиенту спокойно, без обвинений, и попроси чек, где видны "
                "сумма и получатель, или проверить, ушёл ли перевод.")
    came = payment["amount"] or 0
    left = total - came - db.arrived_before(db.chat_payments(payment["persona"], payment["chat_id"]), payment["orders"], payment["id"])
    return f"Пришло {came} ₽, а нужно было {total} ₽ ({names}). Не хватает {left} ₽: скажи об этом клиенту и попроси доперевести."


# ---- ответы команды и исполнителя ------------------------------------------------------------------
async def apply_question(persona_key: str, persona_name: str, question: dict) -> None:
    """Выполнить решение по вопросу и сказать о нём клиенту (issues.md #114)."""
    async with agent._chat_locks[(persona_key, question["chat_id"])]:
        order, decision, chat_id = db.get_order(question["order_id"]), question["decision"], question["chat_id"]
        fields: dict = {}
        if order is None:
            logger.warning("question %s: order %s is gone", question["id"], question["order_id"])
        elif decision == "price":
            fields = _set_price(persona_key, order, question)
        elif decision == "refunded":
            fields = {"status": "cancelled"}
            if db.release_referral_credit(order["order_id"]) and order.get("discount_type") == "referral_credit":
                fields["discount_type"] = "none"
            if order.get("claimed_by") and order["status"] in ("in_progress", "revision_requested", "revision_in_progress"):
                db.add_question(persona_key, chat_id, order["order_id"], "change", "заказ отменён, работу по нему остановите", audience="writer")
        elif question["kind"] == "deadline" and decision == "yes" and order["status"] == "in_progress" and not order.get("delivered_at"):
            one_loop.apply_change(order, question["payload"])
            fields = {k: order[k] for k in ("collected", "price", "deadline_reminder_stage")}
        if fields:
            db.save_order_state(order["order_id"], **fields)
            await asyncio.to_thread(agent.sync_order_to_sheet, persona_name, chat_id, order.get("client_username"), {**order, **fields})
        if question["kind"] == "deadline" and fields:
            client_files.announce(persona_key, chat_id, db.get_session(persona_key, chat_id), [], {order["order_id"]})
        db.question_applied(question, True)


def _set_price(persona_key: str, order: dict, question: dict) -> dict:
    """Цена от админа. Неоплаченный заказ ждёт согласия клиента; у оплаченного меняется остаток; к сданному — новый заказ на доработку."""
    amount = question["amount"]
    if order["status"] in ("in_progress", "awaiting_final_payment"):
        return {"price": amount, "admin_price": amount}
    quoted = {"status": "quoted", "saved": True, "price": amount, "admin_price": amount, "prepaid_amount": None, "discount_type": "none"}
    if order["status"] in one_loop.EDITABLE:
        db.release_referral_credit(order["order_id"])
        return quoted
    old = order["collected"]
    new_id = db.create_order(persona_key, question["chat_id"])
    db.save_order_state(new_id, **quoted, collected={"work_type": f"доработка: {old.get('work_type') or 'работа'}", "topic": old.get("topic"),
                                                     "wishes": agent._for_writer(question["words"], order)})
    return {}


def _question_news(question: dict, labels: dict[str, str]) -> str:
    """Ответ — словами для модели."""
    order, decision, about = db.get_order(question["order_id"]) or {}, question["decision"], question["text"].rstrip(".?")
    name = labels.get(question["order_id"], "заказ")
    if question["kind"] == "deadline":
        extra = question["payload"].get("extra")
        if decision == "yes" and one_loop.has_change(order, question["payload"]):
            return (f"Исполнитель успевает, изменения записаны ({name}): {about}." + (
                f" Доплата {extra} ₽ — вместе с остатком, когда работа будет готова." if extra else "") + " Сообщи клиенту.")
        same = f"Исполнитель не успевает к новому сроку ({name}). Срок прежний: {agent._human_date((order.get('collected') or {}).get('deadline'))}, доплаты за срочность нет. Скажи клиенту прямо и мягко, что к {agent._human_date(question['payload']['fields'].get('deadline')) or 'этой дате'} не успеть."
        rest = {k: v for k, v in question["payload"]["fields"].items() if k != "deadline" and str((order.get("collected") or {}).get(k) or "") != str(v)}
        if rest:        # отказ — только о сроке: остальное клиенту по-прежнему нужно (issues.md #118)
            same += (f" Вместе со сроком он просил и другое, это пока не записано: {one_loop._change_text({}, rest)}. Вызови save_details без нового "
                     "срока (в client_words его прежние слова, где он об этом просил) и в том же ответе скажи, что это сделать можно и сколько доплатить; доплаты нет — что записала.")
        return same
    if question["kind"] == "payment":
        return (f"Деньги, о которых писал клиент, пришли, хотя заказ «{name}» оплаты не ждал. Узнай, чего он хочет: продолжить этот заказ или вернуть "
                "деньги." if decision == "yes" else f"Перевод, о котором писал клиент ({name}), не нашёлся. Скажи спокойно, без обвинений, и попроси чек.")
    if question["kind"] == "guarantee" and decision == "yes":
        return f"Правки после гарантии ({name}) сделаем бесплатно: передай их через request_correction и скажи об этом клиенту."
    if decision == "price":
        price = question["amount"]
        if order.get("status") in one_loop.PAID and order.get("price") == price:
            return f"Полная цена работы «{name}» теперь {price} ₽, доплатить, когда будет готова: {price - (order.get('prepaid_amount') or 0)} ₽. Сообщи клиенту."
        half = one_loop._halves(price)[0]
        return f"Цена есть ({about}): {price} ₽, предоплата {half} ₽. Назови её клиенту и предложи начать; оплатить он сможет, когда согласится."
    if decision == "refunded":
        return f"Деньги клиенту вернули переводом, заказ «{name}» закрыт. Сообщи ему об этом."
    if decision == "refuse":
        return f"По вопросу «{about}» решили: исключения нет, действуют обычные условия. Скажи это клиенту мягко, без слова «решили»."
    return f"На вопрос «{about}» есть ответ: {question['answer']}. Передай его клиенту своими словами."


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


async def _answer(client, persona_key: str, persona_name: str, chat_id: int, again: bool = False) -> str:
    """Ход по всему открытому. "" — готово, иначе почему ответить не вышло: события остались."""
    events = db.open_events(persona_key, chat_id)
    session = db.get_session(persona_key, chat_id)
    messages = [e for e in events if e["kind"] in ("message", "edit")]
    if session["paused"]:
        if unseen := [e for e in messages if not e["seen"]]:
            await _messages(client, persona_key, persona_name, chat_id, unseen, Taken(persona_key, chat_id, unseen))
        return ""
    labels = agent._order_labels(agent._chat_orders(persona_key, chat_id, session))
    news = [_news(p, labels) for e in events if e["kind"] == "payment" and (p := db.get_payment(e["payload"]["payment"]))]
    questions = [q for e in events if e["kind"] == "question" and (q := db.get_question(e["payload"]["question"]))]
    news += [_question_news(q, labels) for q in questions]
    if session.get("escalation_source") == agent.RESUMED:       # пауза, начатая до #114
        news.append(one_loop.RETURNED)
    taken, note = Taken(persona_key, chat_id, events), "\n".join(news)
    if events:
        taken.presence = presence.Presence(client, persona_key, chat_id, _last_message(messages), again).start()
    try:
        if messages:
            await _messages(client, persona_key, persona_name, chat_id, messages, taken, note)
        elif events:
            session["escalation_source"] = None
            await one_loop.handle(persona_key, persona_name, _Event(client, chat_id, {}), session, {}, "", session.get("client_username"),
                                  uuid.uuid4().hex[:8], past=list(session["messages"]), note=note, queue=taken, news=True)
    finally:
        if taken.presence:
            await taken.presence.stop(taken.answered)
    if not taken.answered:
        return "" if db.get_session(persona_key, chat_id)["paused"] else taken.trouble or "ответ не отправлен"
    db.close_events(taken.ids)
    for q in db.chat_questions(persona_key, chat_id):       # сбой прошёл сам
        if q["kind"] == "failed" and q["decision"] is None:
            db.decide_question(q["id"], "gone", applied=True)
    return ""


async def process(client, persona_key: str, persona_name: str, chat_id: int) -> None:
    key = (persona_key, chat_id)
    async with agent._chat_locks[key]:
        tries = _failed.get(key, (0, 0.0, 0.0))[0] + 1
        try:
            trouble = await _answer(client, persona_key, persona_name, chat_id, again=tries > 1)
        except Exception as exc:
            logger.exception("inbox turn failed persona=%s chat=%s try=%s", persona_key, chat_id, tries)
            trouble = f"ошибка {type(exc).__name__}, подробности в логе"
        if not trouble:
            _failed.pop(key, None)
            return
        slow = tries >= MAX_TRIES
        _failed[key] = (tries, time.time() + (RETRY_SLOW_SECONDS if slow else RETRY_AFTER_SECONDS), time.time())
        if slow and not any(q["kind"] == "failed" and q["decision"] is None for q in db.chat_questions(persona_key, chat_id)):
            words = _text([e for e in db.open_events(persona_key, chat_id) if e["kind"] in ("message", "edit")])
            db.add_question(persona_key, chat_id, db.get_session(persona_key, chat_id).get("order_id"), "failed",
                            f"Ответить не вышло {tries} раза подряд ({trouble}). Попытки продолжаются.", words[-1000:])


def ready(chat: dict, persona_key: str, now: float) -> bool:
    key = (persona_key, chat["chat_id"])
    if not agent._one_loop_enabled(chat["chat_id"]) or _receiving[key] or agent.chat_is_busy(*key):
        return False
    _, again, failed_at = _failed.get(key, (0, 0.0, 0.0))
    if now < again and (chat["last"] or 0) <= failed_at:       # новое сообщение клиента не ждёт следующей попытки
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
    for question in db.questions_to_apply(persona_key):
        if not agent.chat_is_busy(persona_key, question["chat_id"]):
            try:
                await apply_question(persona_key, persona_name, question)
            except Exception:
                logger.exception("question %s was not applied, will retry", question["id"])
    now = time.time()
    return [asyncio.create_task(process(client, persona_key, persona_name, chat["chat_id"]))
            for chat in db.chats_with_open_events(persona_key) if ready(chat, persona_key, now)]


async def run_loop(client, persona_key: str, persona_name: str) -> None:
    if agent.ONE_LOOP != "on":
        logger.warning("ONE_LOOP=%s: %s клиентам отвечает прежний код (issues.md #118)", agent.ONE_LOOP,
                       "всем" if agent.ONE_LOOP == "off" else "не всем, остальным")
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
