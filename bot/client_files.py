"""Файлы клиента в одном пути (issues.md #99): что в файле, чек это или нет, к какому заказу он относится.

Файл описывается один раз, когда пришёл; описание хранится в сообщении клиента (user_msg["files"]) и видно модели на
следующих ходах. Один живой заказ — файл его. Несколько — к какому, решает модель (file_for_order); пока не решено, файл
придержан и исполнителям не виден (#55). Чеки лежат отдельно и исполнителям не видны никогда (#11).
"""
import asyncio
import base64
import logging
import os
import re
import shutil
from pathlib import Path

from . import agent, ai_client, db, file_text, methodics, usage, voice

logger = logging.getLogger(__name__)

MARKER_RE = re.compile(r"\[Клиент прислал файл: ([^\]]*)\]")
WORKING = ("in_progress", "awaiting_final_payment", "awaiting_final_release", "revision_requested", "revision_in_progress")
PHOTO_TYPES = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp"}     # остальное модель не принимает
MAX_PHOTO_BYTES = 10 * 1024 * 1024
UNPAID = ("collecting", "quoted", "discount_offered", "awaiting_prepayment")


def words(text: str) -> str:
    """Слова клиента без пометок о файлах и голосовых: число в имени файла — не сумма."""
    return voice.NOTES_RE.sub(" ", MARKER_RE.sub(" ", text)).strip()


def is_image(path) -> bool:
    return Path(path).suffix.lower() in agent.IMAGE_EXTS


def amount_on(entry: dict) -> int | None:
    """Сумма на чеке; None — это не чек или её не видно."""
    result = entry.get("receipt") or {}
    amount = None if result.get("error") else agent._parse_amount(result.get("amount_seen"))
    return round(amount) if amount else None


def not_a_receipt(entry: dict) -> bool:
    """Картинка пришла, когда ждали оплату, но это точно не чек: например, фото методички."""
    result = entry.get("receipt") or {}
    return result.get("looks_valid") is False and not result.get("error") and amount_on(entry) is None


def _receipt_text(entry: dict) -> str:
    if entry["receipt"].get("error"):
        return "изображение, рассмотреть не удалось. Не ясно из слов — спроси, чек ли это и вся ли сумма переведена"
    if amount := amount_on(entry):
        return f"чек перевода на {amount} ₽"
    if not_a_receipt(entry):
        return "изображение, но не чек перевода. Исполнитель его пока не увидит: это материалы к работе — вызови file_for_order"
    return "похоже на чек, но суммы не видно"


async def _read_photo(key: str, chat_id: int, session: dict, path: str, turn_id: str):
    """FileFacts; "unclear" — не разобрать; None — прочитать не удалось. Сбой ход не ломает."""
    kind, source = PHOTO_TYPES.get(Path(path).suffix.lower()), Path(path)
    if not agent.FILE_READING or not kind or not source.exists() or source.stat().st_size > MAX_PHOTO_BYTES:
        return None
    data = base64.b64encode(await asyncio.to_thread(source.read_bytes)).decode()
    meta = {"persona": key, "chat_id": chat_id, "turn": turn_id, "iteration": 0, "status": session["status"],
            "tool_choice": "required", "nudge": False, "history_msgs": 0}
    vision = os.environ.get("LLM_VISION_MODEL", "").strip()
    messages = methodics.build_photo_messages(source.name, f"data:image/{kind};base64,{data}")
    for _ in range(2):      # обрыв связи — ещё раз
        try:
            response = await agent._chat_with_rate_limit_retry(messages, methodics.photo_tools(), "required", [0], meta, purpose="photo_read",
                                                               other_model={"model": vision, "reasoning": None} if vision else None)
            calls = response.choices[0].message.tool_calls or []
            args = methodics.load_args(calls[0].function.arguments) if calls else {}
        except Exception:   # noqa: BLE001
            logger.warning("photo_read persona=%s chat=%s file=%s failed", key, chat_id, source.name, exc_info=True)
            continue
        fact = methodics.parse(source.name, args, agent._strip_injection)
        usage.record_event("photo_read", {"persona": key, "chat_id": chat_id, "turn": turn_id, "status": session["status"]},
                           kind=fact.kind if fact else None, hints=fact.hints if fact else {}, clear=args.get("clear"))
        if args.get("clear") == "no":
            return "unclear"
        if fact:
            methodics.drop_unproven(fact, args)
        if fact:
            return fact
    return None


def _unread_text(path: str) -> str:
    """Что сказать модели о файле, который не прочитан."""
    ask = "Если это требования — попроси {} либо написать, какие там объём и оригинальность"
    suffix = Path(path).suffix.lower()
    if is_image(path):
        return "фотография, прочитать не удалось. " + ask.format("прислать её ещё раз обычным фото")
    if suffix == ".pdf":
        return "PDF без текста, скорее скан: прочитать нельзя. " + ask.format("фото страниц")
    if suffix in (".doc", ".odt", ".rtf"):
        return "документ в формате, который не открывается. " + ask.format("прислать его в .docx или PDF")
    return "прочитать не удалось. " + ask.format("прислать его в .docx или PDF")


def _use(entry: dict, fact) -> None:
    """Прочитанное — в описание файла."""
    if fact == "unclear":
        entry["text"] = "фотография, текст не разобрать. Попроси фото почётче либо написать, какие там объём и оригинальность"
        return
    entry["text"] = _fact_text(fact)
    if fact.kind == methodics.REQUIREMENTS:
        entry["note"], entry["hints"] = methodics.methodics_note(fact), fact.hints


def _fact_text(fact) -> str:
    if fact.kind != methodics.REQUIREMENTS:
        return f"не требования к работе. {fact.summary}"
    named = [f"{label}: {methodics._amount(key, fact.hints[key])}" for key, label in
             (("page_count", "объём"), ("slide_count", "слайды")) if key in fact.hints]
    if "originality" in fact.hints:
        named.append(f"оригинальность: от {fact.hints['originality']}%")
    named += [f"{label}: {value}" for label, value in (("тема", fact.topic), ("срок сдачи", fact.deadline)) if value]
    return f"требования к работе. {fact.summary}" + (f" ({'; '.join(named)})" if named else "")


async def describe(key: str, chat_id: int, session: dict, paths: list[str], turn_id: str) -> list[dict]:
    """[{name, path, text, note, receipt}] — по одному на файл. Сбой чтения ход не ломает."""
    facts = {f.name: f for f in await agent._read_files(key, chat_id, session, paths, turn_id, any_stage=True)}
    if missed := [p for p in paths if file_text.is_readable(p) and Path(p).name not in facts]:      # обрыв связи — ещё раз
        facts |= {f.name: f for f in await agent._read_files(key, chat_id, session, missed, turn_id, any_stage=True)}
    proofs = {Path(p).name: (p, o) for o in agent._chat_orders(key, chat_id, session) for p in o.get("payment_proof_paths") or []}
    out = []
    for path in paths:
        name = Path(path).name
        entry = {"name": name, "path": str(path)}
        if is_image(path) and name in proofs and not Path(path).exists():      # агент уже увёл картинку из общей папки
            entry["path"], order = proofs[name]
            result = await asyncio.to_thread(ai_client.analyze_payment_screenshot, entry["path"], agent._amount_due(order) or 0,
                                             agent._payment_requisites(key)["recipient"])
            entry["receipt"] = result if isinstance(result, dict) else {"error": "непонятный ответ"}
            entry["text"] = _receipt_text(entry)
        elif name in facts:
            _use(entry, facts[name])
        else:
            entry["text"] = _unread_text(path)
        out.append(entry)
    # Фото требований: и обычное, и то, что пришло вместо чека
    photos = [e for e in out if is_image(e["path"]) and (not e.get("receipt") or not_a_receipt(e))]
    for entry, fact in zip(photos, await asyncio.gather(*(_read_photo(key, chat_id, session, e["path"], turn_id) for e in photos))):
        if fact:
            _use(entry, fact)
            if entry.get("receipt"):
                entry["text"] += ". Это не чек. Исполнитель его пока не увидит: материалы к работе — вызови file_for_order"
    return out


def held(key: str, chat_id: int) -> list[str]:
    return [p for p, tag in db.file_order_tags(key, chat_id).items() if tag == agent.HELD_FILE_TAG and Path(p).exists()]


def owner(orders: list[dict]) -> str | None:
    """Чей файл, если спрашивать не о чем: единственный живой заказ. Сданный — тоже, если других заказов нет."""
    alive = [o for o in orders if o.get("status") not in agent._CLOSED_STATUSES]
    working = [o for o in alive if o.get("status") != "completed"]
    if len(alive) == 1:
        return alive[0]["order_id"]
    return working[0]["order_id"] if len(working) == 1 else None


def put(key: str, chat_id: int, session: dict, entry: dict, order_id: str) -> None:
    """Файл — к заказу. Требования из него записываются в методичку, пока заказ не оплачен, и уходят из прежнего заказа."""
    path = Path(entry["path"])
    if entry.get("receipt") and not_a_receipt(entry) and path.exists():     # не чек: вернуть к материалам
        folder = agent.UPLOADS_DIR / key / str(chat_id)
        folder.mkdir(parents=True, exist_ok=True)
        entry["path"] = shutil.move(str(path), str(folder / path.name))
        for o in agent._chat_orders(key, chat_id, session):
            if str(path) in (o.get("payment_proof_paths") or []):
                _change(session, o, payment_proof_paths=[p for p in o["payment_proof_paths"] if p != str(path)])
        entry.pop("receipt")
        entry["text"] = entry["text"].split(". Это не чек.")[0] if ". Это не чек." in entry["text"] else _unread_text(entry["path"])
    db.tag_uploaded_file(entry["path"], order_id, key, chat_id)
    note = entry.get("note")
    for o in agent._chat_orders(key, chat_id, session) if note else []:
        current = str((o.get("collected") or {}).get("methodics") or "")
        if o["order_id"] != order_id and note in current:
            rest = current.replace(note, "").strip("; ")
            _change(session, o, collected={**o["collected"], "methodics": rest})
        elif o["order_id"] == order_id and note not in current and o["status"] in UNPAID:
            keep = "" if agent._PLAIN_NO_RE.match(current) or entry["name"].lower() in current.lower() else current
            _change(session, o, collected={**(o.get("collected") or {}), "methodics": "; ".join(t for t in (keep, note) if t)[:agent._FILE_NOTES_LIMIT]})


def changes_paid_work(entry: dict, order: dict) -> str:
    """Чем требования файла дороже оплаченного; '' — ничем. Объём и оригинальность, за которые прайс не берёт больше
    (до пяти страниц сверху), заказ не меняют: исполнитель увидит их в файле."""
    hints, collected = entry.get("hints") or {}, order.get("collected") or {}
    if order.get("status") not in WORKING:
        return ""
    price = lambda fields: agent.calculate_price(**agent._price_kwargs(fields)).get("price")      # noqa: E731
    for field, label in (("page_count", "страниц"), ("slide_count", "слайдов"), ("originality", "% оригинальности")):
        if hint := hints.get(field):
            need = hint[0] if isinstance(hint, list) else hint
            have = methodics._first_int(collected.get(field))
            before, after = price(collected), price({**collected, field: f"{need}%" if field == "originality" else str(need)})
            if (have is None or need > have) and (after is None or before is None or after > before):
                return f"а в файле {need} {label}: такая работа стоит дороже"
    return ""


def for_writer(order: dict) -> bool:
    """Исполнитель уже видел заказ, а сам о новом файле не узнает: его пришлёт бот команды. К правкам (revision_requested)
    файлы и так уйдут вместе с карточкой."""
    return order.get("status") in ("in_progress", "revision_in_progress") and bool(order.get("claimed_by") or order.get("broadcast_sent"))


def announce(key: str, chat_id: int, session: dict, entries: list[dict], decided=()) -> list[str]:
    """Файлы хода — в очередь исполнителю (control_bot._notify_new_files). Чеки туда не попадают никогда. Файл, по которому
    работа дороже оплаченной, ждёт (entry["held"]), пока по заказу не решат с клиентом (decided — номера таких заказов)."""
    tags, orders = db.file_order_tags(key, chat_id), {o["order_id"]: o for o in agent._chat_orders(key, chat_id, session) if o.get("order_id")}
    entries = [*entries, *(f for m in session["messages"] for f in m.get("files") or [] if f.get("held") and not any(f is e for e in entries))]
    paths = []
    for e in entries:
        order = None if e.get("receipt") else orders.get(tags.get(e["path"]))
        if order is None or not for_writer(order):
            continue
        if order["order_id"] not in decided and changes_paid_work(e, order):
            e["held"] = True
            continue
        e.pop("held", None)
        paths.append(e["path"])
    if paths:
        db.queue_files_for_writer(paths)
    return paths


def _change(session: dict, order: dict, **fields) -> None:
    if order is session:
        if "collected" in fields:       # на словарь заказа держат ссылки — меняем его, а не подменяем
            session["collected"].clear()
            session["collected"].update(fields.pop("collected"))
        session.update(fields)
    else:
        db.save_order_state(order["order_id"], **fields)


def settle(key: str, chat_id: int, session: dict, paths: list[str]) -> None:
    """Конец хода: файлы без заказа — единственному живому заказу или придержать."""
    tags = db.file_order_tags(key, chat_id)
    target = owner([o for o in agent._chat_orders(key, chat_id, session) if o.get("order_id")])
    for path in {*map(str, paths), *held(key, chat_id)}:
        if Path(path).exists() and tags.get(path) in (None, agent.HELD_FILE_TAG):
            db.tag_uploaded_file(path, target or agent.HELD_FILE_TAG, key, chat_id)
    logger.info("client_files persona=%s chat=%s new=%d order=%s", key, chat_id, len(paths), target or "held")
