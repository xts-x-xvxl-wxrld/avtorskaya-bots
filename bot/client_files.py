"""Файлы клиента в одном пути (issues.md #99): что в файле, чек это или нет, к какому заказу он относится.

Файл описывается один раз, когда пришёл; описание хранится в сообщении клиента (user_msg["files"]) и видно модели на
следующих ходах. Один живой заказ — файл его. Несколько — к какому, решает модель (file_for_order); пока не решено, файл
придержан и исполнителям не виден (#55). Чеки лежат отдельно и исполнителям не видны никогда (#11).
"""
import asyncio
import logging
import re
import shutil
from pathlib import Path

from . import agent, ai_client, db, file_text, methodics

logger = logging.getLogger(__name__)

MARKER_RE = re.compile(r"\[Клиент прислал файл: ([^\]]*)\]")
WORKING = ("in_progress", "awaiting_final_payment", "awaiting_final_release", "revision_requested", "revision_in_progress")
UNPAID = ("collecting", "quoted", "discount_offered", "awaiting_prepayment")


def words(text: str) -> str:
    """Слова клиента без пометок о файлах: число в имени файла — не сумма."""
    return MARKER_RE.sub(" ", text).strip()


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


def _fact_text(fact) -> str:
    if fact.kind != methodics.REQUIREMENTS:
        return f"не требования к работе. {fact.summary}"
    named = [f"{label}: {methodics._amount(key, fact.hints[key])}" for key, label in
             (("page_count", "объём"), ("slide_count", "слайды")) if key in fact.hints]
    if "originality" in fact.hints:
        named.append(f"оригинальность: от {fact.hints['originality']}%")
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
            entry["text"] = _fact_text(facts[name])
            if facts[name].kind == methodics.REQUIREMENTS:
                entry["note"] = methodics.methodics_note(facts[name])
        elif is_image(path):
            entry["text"] = "изображение. Что на нём, тебе не видно, исполнитель его получит"
        else:
            entry["text"] = "прочитать не удалось, исполнитель его получит. Если это требования — спроси, какие там объём и оригинальность"
        out.append(entry)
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
        entry["text"] = "изображение. Что на нём, тебе не видно, исполнитель его получит"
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
