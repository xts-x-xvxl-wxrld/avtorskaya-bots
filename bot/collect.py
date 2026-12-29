"""Сбор данных заказа решает код (issues.md #60, шаг 2).

На входе — разбор сообщения клиента (bot/reader.py), открытые заказы и что уже спрашивали; на выходе —
план: какие поля куда записать, открыть ли новый заказ и какой шаг дальше (спросить поле, ответить на
вопрос, посчитать цену…). Модуль чистый: ни модели, ни БД, ни Telegram — всё проверяется офлайн-тестами.
Выполняет план и пишет ответ клиенту agent (шаг 4).
"""
import re
from collections import Counter
from dataclasses import dataclass, field as dc_field, replace

from . import pricing, reader

# Шаги
ASK_FIELD = "ask_field"                # спросить поле (готовый вопрос, bot/phrases.py)
CONFIRM_DEADLINE = "confirm_deadline"  # срок назван словами — проговорить дату
ANSWER = "answer"                      # ответить на вопрос клиента (модель), затем спросить field
ASK_WHICH = "ask_which"                # непонятно, о каком из заказов речь
ASK_REPLACE = "ask_replace"            # другая работа вместо заказа с ценой — спросить клиента
PRICE = "price"                        # всё собрано — считать цену (calculate_price, код)
DECLINE = "decline"                    # техническая тема — существующий отказ
ESCALATE = "escalate"                  # к человеку
OTHER = "other"                        # не по делу — короткий ответ (модель), затем спросить field
TO_WRITER = "to_writer"                # замечания к сданной работе — исполнителю (request_correction, код)
TO_PERSON = "to_person"                # изменение, которое решает человек (escalate_to_admin, код)
CONFIRM_PAYMENT = "confirm_payment"    # клиент перевёл, сколько просили (confirm_payment_sent, код)
WAIT_PAYMENT = "wait_payment"          # обещает перевести позже: короткий ответ, ничего не меняется
HAND_OVER = "hand_over"                # не стадия сбора данных — ход ведёт прежний цикл

NEW_ORDER = "new"                      # order_id заказа, который этот ход откроет

COLLECTING = "collecting"
QUOTE_STATUSES = ("quoted", "discount_offered")
CANCELLED = "cancelled"
DELIVERED = ("completed", "revision_requested", "revision_in_progress")
PAID = ("awaiting_prepayment", "in_progress", "awaiting_final_payment", "awaiting_final_release")
# Деньги назад, жалоба, угроза — решает человек, даже если в том же сообщении есть замечания к работе.
_CONFLICT_RE = re.compile(
    r"верн\w*\s+(?:\w+\s+){0,2}(?:деньг|предоплат|оплат)|(?:деньг\w*|предоплат\w*)\s+(?:\w+\s+)?(?:верн|назад|обратно)|"
    r"возврат\w*\s+(?:денег|средств|оплат|предоплат)|жалоб|пожалу(?:юсь|емся)|в\s+суд\b|мошенни|обманул|компенсац",
    re.IGNORECASE,
)
REQUIRED = ("work_type", "topic", "deadline", "originality")
ASK_ONCE = ("methodics", "wishes", "referral")   # необязательные: спрашиваем один раз
# Ключ в asked: вопросы, которые уже не задаём ни по одному заказу чата. Рекомендацию спрашиваем один раз
# на клиента, а не на заказ: тот, кто уже заказывал, «новым» не считается и скидку никому не принесёт (#73).
CHAT_WIDE = "*"
CHAT_WIDE_ONCE = ("referral",)
ORDER = ("work_type", "topic", "deadline", "originality", "volume", "methodics", "wishes", "referral")
MAX_ASKS = 2                           # обязательное поле спросили столько раз без ответа — к человеку

# Срок назван конкретно (число, месяц, день недели, «завтра») — переспрашивать дату не нужно.
_EXPLICIT_DATE_RE = re.compile(
    r"\d{1,2}\s*[./]\s*\d{1,2}|\d{4}-\d{2}-\d{2}|"
    r"январ|феврал|март|апрел|ма[яй]\b|июн|июл|август|сентябр|октябр|ноябр|декабр|"
    r"понедельник|вторник|сред[уыа]|четверг|пятниц|суббот|воскресень|завтра|послезавтра",
    re.IGNORECASE,
)
_SHORT_FIELDS = ("deadline", "page_count", "slide_count", "originality")


@dataclass
class Plan:
    step: str
    order_id: str | None = None                          # о каком заказе дальше разговор (NEW_ORDER — откроется)
    updates: dict = dc_field(default_factory=dict)          # {order_id: {поле: значение}} — записать
    open_new: dict | None = None                         # поля нового заказа, если он открывается
    field: str | None = None                             # какое поле спросить (ASK_FIELD, ANSWER, OTHER)
    question: str = ""                                   # вопрос клиента (ANSWER)
    unpaid_quotes: list = dc_field(default_factory=list)    # названа цена, не оплачено — вопрос, нужен ли ещё
    choices: list = dc_field(default_factory=list)          # ASK_WHICH: id заказов на выбор
    cancel_ids: list = dc_field(default_factory=list)       # клиент сказал, что заказ не нужен
    same_work: bool = False                              # просил новую работу, а она уже оформляется
    saved: bool = False                                  # в этом ходу записаны поля (подтвердить словом)
    reason: str = ""                                     # для журнала


def volume_field(work_type: str | None) -> str | None:
    """Какой объём обязателен для цены: страницы у мелких работ, слайды у презентации, иначе никакой."""
    category = pricing._classify_by_keywords(work_type or "")
    if category == "small_presentation":
        return "slide_count"
    if category == "small_other":
        return "page_count"
    return None


def _norm(value) -> str:
    return re.sub(r"\s+", " ", str(value).strip().lower().replace("ё", "е"))


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"\w+", _norm(text)) if len(w) >= 4]


def accept(key: str, old, new, client_text: str) -> bool:
    """Записать ли new поверх old. Разбор часто повторяет поля из прежних реплик и иногда своими словами
    («про Петра I» вместо «Реформы Петра I», проверка 2026-12-17) — такой пересказ известное не затирает.
    Короткие поля (срок, объём, оригинальность) клиент поправляет сам — их новое значение принимается.
    Текстовое поле заменяется, только если новое значение по большей части сказано в этом сообщении."""
    if old in (None, ""):
        return True
    if _norm(old) == _norm(new):
        return False
    if key in _SHORT_FIELDS:
        if key == "originality" and re.sub(r"\D", "", str(old)) == re.sub(r"\D", "", str(new)) != "":
            return False
        return True
    words = _words(new)
    if not words:
        return False
    said = set(_words(client_text))
    return sum(1 for w in words if w in said) * 2 >= len(words)


_SAME_STEM = {"курса": "курсо", "курся": "курсо", "преза": "презе", "презу": "презе", "презы": "презе", "презк": "презе"}     # курсач — курсовая


def _stem(work_type: str | None) -> str:
    word = _norm(work_type or "").split()
    stem = word[0][:5] if word else ""
    return _SAME_STEM.get(stem, stem)


def _same_work(order: dict, fields: dict) -> bool:
    """Новая работа совпадает с заказом в сборе: тот же вид и (тема не названа или та же по словам)."""
    have = order.get("collected") or {}
    if not _stem(fields.get("work_type")) or _stem(fields.get("work_type")) != _stem(have.get("work_type")):
        return False
    new_topic, old_topic = _words(fields.get("topic") or ""), set(_words(have.get("topic") or ""))
    if not new_topic or not old_topic:
        return True
    return sum(1 for w in new_topic if w in old_topic) * 2 >= len(new_topic)


def _is_empty(order: dict) -> bool:
    return order.get("status") == COLLECTING and not any((order.get("collected") or {}).values())


def asked_counts(messages: list[dict]) -> dict[str, Counter]:
    """Сколько раз по каждому заказу задан каждый вопрос: ответы кода помечаются {"asked": поле}."""
    out: dict[str, Counter] = {}
    for m in messages:
        if m.get("role") == "assistant" and m.get("asked") and m.get("order"):
            out.setdefault(m["order"], Counter())[m["asked"]] += 1
            if m["asked"] in CHAT_WIDE_ONCE:
                out.setdefault(CHAT_WIDE, Counter())[m["asked"]] = 1
        if m.get("no_referral"):    # сам сказал, что никто не рекомендовал (#96)
            out.setdefault(CHAT_WIDE, Counter())["referral"] = 1
    return out


def order_asked(asked: dict[str, Counter], order_id: str | None) -> Counter:
    """Счётчик вопросов по заказу вместе с теми, что больше не задаём во всём чате (#73)."""
    return asked.get(order_id, Counter()) + asked.get(CHAT_WIDE, Counter())


def next_field(collected: dict, asked: Counter) -> str | None:
    """Следующее поле для вопроса, в порядке инструкции персоны; None — всё нужное для цены известно.
    Необязательное поле, которое уже спрашивали, пропускается (на «нет рекомендации» поля не будет)."""
    for name in ORDER:
        key = volume_field(collected.get("work_type")) if name == "volume" else name
        if key is None or collected.get(key) not in (None, ""):
            continue
        if name in ASK_ONCE and asked[key]:
            continue
        return key
    return None


def decide_change(read: "reader.ReadResult", orders: list[dict], client_text: str,
                  expired: set[str] = frozenset(), asked_which: bool = False) -> Plan:
    """Клиент просит изменить работу, которая уже делается или сдана (issues.md #85). Модель только узнаёт
    такую просьбу, а что с ней делать, решает стадия заказа:
      - сдан, исправления в рамках договорённого → исполнителю (TO_WRITER);
      - сдан, но новая часть сверх договорённого или гарантия (expired) прошла → к человеку;
      - оплачен или пишется → к человеку: менять оплаченный заказ бот не может;
      - требует деньги назад, жалуется → к человеку на любой стадии;
      - непонятно, о какой работе, → один раз спросить (asked_which), потом к человеку."""
    by_id = {o["order_id"]: o for o in orders if o.get("order_id")}
    changeable = [o for o in orders if o.get("order_id") and o.get("status") in DELIVERED + PAID]
    target = by_id.get(read.order_id) if read.order_id else None
    if target is None and len(changeable) == 1:
        target = changeable[0]
    if _CONFLICT_RE.search(client_text or ""):
        return Plan(TO_PERSON, (target or {}).get("order_id"), reason="спор или требование вернуть деньги")
    if target is None:
        if len(changeable) > 1 and not asked_which:
            return Plan(ASK_WHICH, None, choices=[o["order_id"] for o in changeable],
                        reason="не понять, какую работу изменить")
        if changeable:
            return Plan(TO_PERSON, None, reason="не понять, какую работу изменить")
        return Plan(HAND_OVER, None, reason="нет заказа, который можно изменить")
    oid = target["order_id"]
    if target.get("status") in PAID:
        return Plan(TO_PERSON, oid, reason="просит изменить заказ, который уже оформлен и ещё не сдан")
    if target.get("status") not in DELIVERED:
        return Plan(HAND_OVER, oid, reason="изменение до оплаты")
    if read.new_scope:
        return Plan(TO_PERSON, oid, reason="просит новую часть сверх договорённого в сданной работе")
    if oid in expired:
        return Plan(TO_PERSON, oid, reason="правки после окончания гарантии")
    return Plan(TO_WRITER, oid, question=read.question, reason="замечания к сданной работе")


def decide_payment(read: "reader.ReadResult", orders: list[dict], due: dict[str, int | None],
                   named: set[str] = frozenset(), claim_seen: bool = False, client_text: str = "") -> Plan:
    """Сообщение об оплате (issues.md #86). Модель только узнаёт его и называет сумму, а сравнивает код.
      - сумма другая или клиент с ней спорит → к человеку, оплата не отмечается;
      - перевёл, с суммой не спорит → отметить оплату (CONFIRM_PAYMENT);
      - переведёт позже и ничего не просит → короткий ответ (WAIT_PAYMENT);
      - всё остальное → прежний цикл: перевод не проходит, заказ оплаты не ждёт, не ясно, за какой из заказов.
    due — сколько клиент должен сейчас по заказам, которые ждут оплаты; named — заказы, чей вид работы он назвал;
    claim_seen — о переводе говорят и сами слова (или чек), а не только разбор: ошибочно отметить оплату хуже,
    чем лишний раз отдать ход модели."""
    by_id = {o["order_id"]: o for o in orders if o.get("order_id")}
    read_order = by_id.get(read.order_id) if read.order_id else None
    dispute = read.payment_state == reader.DISPUTE
    if dispute and read_order is not None and read_order.get("status") not in PAID:
        return Plan(HAND_OVER, read.order_id, reason="спор о цене заказа, который ещё не ждёт оплаты")
    waiting = list(due)
    if not waiting:
        if dispute and read_order is not None:
            return Plan(TO_PERSON, read.order_id, reason="клиент спорит о сумме уже отмеченной оплаты")
        return Plan(HAND_OVER, read.order_id, reason="оплаты никто не ждёт")
    target = waiting[0] if len(waiting) == 1 else None
    if named and not named & set(waiting):
        return Plan(HAND_OVER, read.order_id, reason="оплата не за тот заказ, который её ждёт")
    if target is None and len(named & set(waiting)) == 1:
        target = next(iter(named & set(waiting)))
    if target is None and read.paid_amount:
        same = [oid for oid in waiting if due[oid] == read.paid_amount]
        target = same[0] if len(same) == 1 else None
        if not same:
            return Plan(TO_PERSON, None, reason="сумма не совпадает ни с одним заказом, который ждёт оплаты")
    if _CONFLICT_RE.search(client_text or ""):
        return Plan(TO_PERSON, target, reason="спор или требование вернуть деньги")
    if dispute:
        return Plan(TO_PERSON, target, reason="клиент спорит с суммой или платит не столько, сколько просили")
    if target is None:
        return Plan(HAND_OVER, read.order_id, reason="не ясно, за какой заказ оплата")
    if read.paid_amount and read.paid_amount != due[target]:
        return Plan(TO_PERSON, target, reason="клиент назвал другую сумму")
    if read.payment_state == reader.SENT and claim_seen:
        return Plan(CONFIRM_PAYMENT, target, question=read.question, reason="перевёл")
    if read.payment_state == reader.LATER and not read.question and not claim_seen:
        return Plan(WAIT_PAYMENT, target, reason="переведёт позже")
    return Plan(HAND_OVER, target, reason="оплаты ещё нет или она не ясна")


def decide(read: "reader.ReadResult | None", orders: list[dict], focus_id: str | None, client_text: str,
           asked: dict[str, Counter] | None = None) -> Plan:
    asked = asked or {}
    if read is None:
        return Plan(HAND_OVER, focus_id, reason="разбор не удался")
    if read.kind == reader.PAYMENT:
        return Plan(HAND_OVER, read.order_id or focus_id, reason="оплата")

    by_id = {o["order_id"]: o for o in orders if o.get("order_id")}
    collecting = [o for o in orders if o.get("status") == COLLECTING and o.get("order_id")]
    quotes = [o["order_id"] for o in orders if o.get("status") in QUOTE_STATUSES and o.get("order_id")]
    cancel_ids = list(read.cancel_order_ids)

    if read.kind == reader.NEW_WORK:
        again = by_id.get(read.order_id) if read.order_id else None
        if again is not None and again.get("status") == CANCELLED:
            # Клиент снова хочет работу из отменённого заказа (issues.md #79): новый заказ берёт всё, что было
            # известно по отменённому, поверх — сказанное сейчас. Сам отменённый заказ не возвращаем.
            known = {k: v for k, v in (again.get("collected") or {}).items() if v}
            read = replace(read, order_id=None, fields={**known, **read.fields})
        same = next((o for o in collecting if not _is_empty(o) and _same_work(o, read.fields)), None)
        empty = next((o for o in collecting if _is_empty(o)), None)
        if same is not None:
            plan = _continue(same, read, client_text, asked, cancel_ids)
            plan.same_work = True
            return plan
        if empty is not None:
            return _continue(empty, read, client_text, asked, cancel_ids)
        collected = dict(read.fields)
        plan = Plan(ASK_FIELD, NEW_ORDER, open_new=collected, unpaid_quotes=quotes, cancel_ids=cancel_ids,
                    saved=bool(collected))
        return _next_step(plan, collected, asked.get(CHAT_WIDE, Counter()), read, client_text, newly={})

    if read.kind == reader.REPLACE_WORK:
        target = by_id.get(read.order_id) if read.order_id else None
        if target is not None and target.get("status") in QUOTE_STATUSES:
            return Plan(ASK_REPLACE, target["order_id"], open_new=dict(read.fields), reason="вместо заказа с ценой")
        if target is None or target.get("status") != COLLECTING:
            return Plan(HAND_OVER, read.order_id or focus_id, reason="замена не на сборе данных")
        return _continue(target, read, client_text, asked, cancel_ids, allow_work_change=True)

    # details, question, cancel, other; change сюда приходит только для заказа на сборе данных
    target = by_id.get(read.order_id) if read.order_id else None
    if target is None:
        focus = by_id.get(focus_id)
        if focus is not None and focus.get("status") == COLLECTING:
            target = focus
        elif len(collecting) == 1:
            target = collecting[0]
        elif len(collecting) > 1 and read.fields:
            return Plan(ASK_WHICH, focus_id, choices=[o["order_id"] for o in collecting], cancel_ids=cancel_ids,
                        reason="не понять, к какому заказу данные")
    if target is None or target.get("status") != COLLECTING:
        return Plan(HAND_OVER, read.order_id or focus_id, cancel_ids=cancel_ids, reason="не стадия сбора данных")
    return _continue(target, read, client_text, asked, cancel_ids)


def _continue(order: dict, read, client_text: str, asked: dict, cancel_ids: list,
              allow_work_change: bool = False) -> Plan:
    oid = order["order_id"]
    if oid in cancel_ids:
        # Клиент говорит, что не нужен заказ, по которому идёт сбор данных: отмены у заказов пока нет
        # (решение владельца о статусе, #60), а гадать нельзя — к человеку.
        return Plan(ESCALATE, oid, cancel_ids=cancel_ids, reason="клиент отказывается от заказа в сборе данных")
    have = dict(order.get("collected") or {})
    newly = {}
    for key, value in read.fields.items():
        old = have.get(key)
        ok = True if (allow_work_change and key == "work_type") else accept(key, old, value, client_text)
        if ok and _norm(old or "") != _norm(value):
            newly[key] = value
    have.update(newly)
    plan = Plan(ASK_FIELD, oid, updates={oid: newly} if newly else {}, cancel_ids=cancel_ids, saved=bool(newly))
    return _next_step(plan, have, order_asked(asked, oid), read, client_text, newly)


def _next_step(plan: Plan, collected: dict, asked: Counter, read, client_text: str, newly: dict) -> Plan:
    if collected.get("topic") and pricing._is_technical(collected.get("topic"), collected.get("work_type") or ""):
        plan.step, plan.reason = DECLINE, "техническая тема"
        return plan
    following = next_field(collected, asked)
    plan.field = following
    if read.question:
        plan.step, plan.question = ANSWER, read.question
        return plan
    if "deadline" in newly and not _EXPLICIT_DATE_RE.search(client_text or ""):
        plan.step = CONFIRM_DEADLINE
        return plan
    if following is None:
        plan.step = PRICE
        return plan
    if following in REQUIRED and asked[following] >= MAX_ASKS and not newly:
        plan.step, plan.reason = ESCALATE, f"{following}: спросили {asked[following]} раза без ответа"
        return plan
    plan.step = OTHER if (read.kind == reader.OTHER and not newly) else ASK_FIELD
    return plan
