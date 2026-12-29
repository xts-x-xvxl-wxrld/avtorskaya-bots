"""Что решили люди: один источник и для новости, и для памяти (issues.md #121).

Каждое решение — админа о деньгах, команды, исполнителя — описывается здесь один раз. Из этого описания берётся и новость, о
которой она сейчас напишет клиенту (bot/inbox.py), и строка «Уже было» в «[Сейчас]» (one_loop.Turn.facts), когда переписка об
этом уже обрезана. Раньше это были два текста в двух файлах, второй забывали, и событие пропадало.

Решение, для которого здесь нет своих слов, всё равно остаётся в памяти: общими словами (_plain). Забыть его нельзя.
"""
from dataclasses import dataclass

from . import agent, db, one_loop

REMEMBERED = 15
SILENT = ("gone", "told")       # уже не нужно; передано исполнителю — клиента не касается


@dataclass(frozen=True)
class Outcome:
    fact: str               # что произошло: и в новости, и в памяти
    now: str = ""           # что сделать, сообщая об этом клиенту
    later: str = ""         # что об этом помнить потом; действует, пока о том же не решили заново
    allows: str = ""        # какое обещание из one_loop.CONDITIONS после этого — правда: проверка ответа его не запрещает

    def __post_init__(self):
        if not self.fact.strip():
            raise ValueError("у решения нет описания")

    def news(self) -> str:
        return f"{self.fact} {self.now}".strip()


def _named(order_ids: list[str | None], orders: list[dict]) -> str:
    """Работа словами и номер, под которым она стоит в «[Сейчас]», если их несколько."""
    labels, numbers = agent._order_labels(orders), {o["order_id"]: n for n, o in enumerate(orders, 1) if o.get("order_id")}
    return ", ".join(labels[i] + (f", заказ {numbers[i]}" if len(numbers) > 1 else "") if i in numbers else "прежний заказ" for i in order_ids)


def _plain(about: str, name: str, decision: str, answer: str | None = None) -> Outcome:
    said = answer or {"yes": "да", "no": "нет"}.get(decision, decision)
    return Outcome(f"По вопросу «{about}» ({name}) решили: {said.rstrip('.')}.", "Скажи об этом клиенту своими словами.")


def of_payment(payment: dict, orders: list[dict], payments: list[dict]) -> Outcome:
    items, decision = payment["orders"], payment["decision"]
    ids, total = [o["order_id"] for o in items], sum(o["due"] for o in items)
    name = _named(ids, orders)
    if decision == "yes":
        labels, status = agent._order_labels(orders), {o["order_id"]: o["status"] for o in orders if o.get("order_id")}
        after = [f"{labels.get(o['order_id'], 'заказ')}: " + (
            "можно приступать, скажи, что приступаешь к работе" if not o["final"] else "файлы придут отдельным сообщением" if status.get(o["order_id"]) == "awaiting_final_release"
            else "оплачено полностью, работа уже у клиента") for o in items]
        thanks = " Поблагодари и коротко напомни о скидке за приведённых клиентов." if any(o["final"] for o in items) else ""
        return Outcome(f"Деньги пришли: {total} ₽ ({name}).", f"{'; '.join(after)}. Сообщи это клиенту.{thanks}")
    if decision == "no":
        return Outcome(f"Перевод {total} ₽ ({name}) проверили и не нашли.",
                       "Скажи об этом клиенту спокойно, без обвинений, и попроси чек, где видны сумма и получатель, или проверить, ушёл ли перевод.",
                       "Клиент настаивает, что платил, или прислал чек — payment_sent, проверят ещё раз.")
    if decision == "part":
        amount = payment["amount"] or 0
        came = amount + db.arrived_before(payments, items, payment["id"])
        return Outcome(f"Пришло {amount} ₽" + (f", всего {came} ₽" if came != amount else "") + f" из {total} ₽ ({name}), не хватает {total - came} ₽.",
                       "Скажи об этом клиенту и попроси доперевести.")
    return _plain(f"перевод {total} ₽", name, decision)


def of_question(q: dict, orders: list[dict]) -> Outcome:
    order = next((o for o in orders if o.get("order_id") == q["order_id"]), None) or db.get_order(q["order_id"]) or {}
    kind, decision, about, name = q["kind"], q["decision"], q["text"].rstrip(".?"), _named([q["order_id"]], orders)
    if decision == "self":
        return Outcome(f"На вопрос «{about}» ({name}) клиенту ответил человек, его слова в переписке.")
    if kind == "deadline" and decision in ("yes", "no"):
        return _deadline(q, order, about, name)
    if kind == "payment" and decision in ("yes", "no"):
        if decision == "yes":
            return Outcome(f"Деньги, о которых писал клиент, пришли, хотя заказ оплаты не ждал ({name}).",
                           "Узнай, чего он хочет: продолжить этот заказ или вернуть деньги.",
                           "Они у нас, второй раз платить не проси. Хочет продолжить — ask_team, other; вернуть — money_back.")
        return Outcome(f"Перевод, о котором писал клиент ({name}), проверили и не нашли.", "Скажи спокойно, без обвинений, и попроси чек.",
                       "Настаивает или прислал чек — payment_sent, проверят ещё раз.")
    if kind == "guarantee" and decision == "yes":
        return Outcome(f"Правки после гарантии ({name}) разрешили сделать бесплатно.", "Оформи их через request_correction и скажи клиенту, что внесёшь.",
                       "Оформляет их request_correction.")
    if decision == "shown":
        if not q["applied_at"]:
            return Outcome(f"Часть работы ({name}) клиенту сейчас отправляют.")
        return Outcome(f"Клиенту отправили часть работы на ознакомление ({name}), вся работа ещё не готова.",
                       later="Его замечания к этой части передавай через request_correction.")
    if decision == "price":
        price = q["amount"]
        if order.get("status") in one_loop.PAID and order.get("price") == price:
            return Outcome(f"Полная цена работы ({name}) теперь {price} ₽, доплатить, когда будет готова: {price - (order.get('prepaid_amount') or 0)} ₽.",
                           "Сообщи клиенту.")
        return Outcome(f"Цена есть ({about}): {price} ₽, предоплата {one_loop._halves(price)[0]} ₽.",
                       "Назови её клиенту и предложи начать; оплатить он сможет, когда согласится.")
    if decision == "refunded":
        return Outcome(f"Деньги клиенту вернули переводом, заказ закрыт ({name}).", "Сообщи ему об этом.", allows="refund")
    if decision == "refuse":
        return Outcome(f"По вопросу «{about}» ({name}) решили: исключения нет, действуют обычные условия.", "Скажи это клиенту мягко, без слова «решили».",
                       "О том же второй раз не спрашивай.")
    if decision == "answer" and q["answer"]:
        return Outcome(f"На вопрос «{about}» ({name}) есть ответ: {q['answer'].rstrip('.')}.", "Передай его клиенту своими словами.")
    return _plain(about, name, decision, q["answer"])


def _deadline(q: dict, order: dict, about: str, name: str) -> Outcome:
    payload = q["payload"]
    fields, collected = payload.get("fields") or {}, order.get("collected") or {}
    date = agent._human_date(fields.get("deadline")) or "этой дате"
    if q["decision"] == "yes" and (payload.get("written") or one_loop.has_change(order, payload)):
        extra = payload.get("extra")
        return Outcome(f"Успеваем, изменения записаны ({name}): {about}." + (
            f" Доплата {extra} ₽ — вместе с остатком, когда работа будет готова." if extra else ""), "Сообщи клиенту.")
    if q["decision"] == "yes":      # пока он отвечал, работу уже сдали или закрыли
        return Outcome(f"К {date} успевали ({name}), но в заказе уже ничего не меняется.", "Скажи клиенту, что срок прежний, доплаты нет.")
    now = (f"Срок прежний: {agent._human_date(collected.get('deadline'))}, доплаты за срочность нет. Скажи клиенту прямо и мягко, что к {date} не успеть.")
    rest = {k: v for k, v in fields.items() if k != "deadline" and str(collected.get(k) or "") != str(v)}
    if rest:        # отказ — только о сроке: остальное клиенту по-прежнему нужно (issues.md #118)
        now += (f" Вместе со сроком он просил и другое, это пока не записано: {one_loop._change_text({}, rest)}. Вызови save_details без нового "
                "срока (в client_words его прежние слова, где он об этом просил) и в том же ответе скажи, что это сделать можно и сколько доплатить; доплаты нет — что записала.")
    return Outcome(f"К {date} не успеваем ({name}).", now, "Срок тогда не изменился; спросит об этой дате — так и скажи.")


def news(payments: list[dict], questions: list[dict], orders: list[dict], all_payments: list[dict]) -> list[str]:
    """О чём сейчас написать клиенту."""
    return [of_payment(p, orders, all_payments).news() for p in payments] + [of_question(q, orders).news() for q in questions]


def allows(questions: list[dict]) -> dict[str, set[str]]:
    """Что люди уже разрешили и по каким заказам: {условие: заказы}. Проверка ответа смотрит сюда же, куда новость и память (issues.md #122)."""
    allowed: dict[str, set[str]] = {}
    for q in questions:
        if q["decision"] and q["decision"] not in SILENT and (condition := of_question(q, []).allows):
            allowed.setdefault(condition, set()).add(q["order_id"])
    return allowed


def history(payments: list[dict], questions: list[dict], orders: list[dict], news_now: str = "") -> list[str]:
    """Все прежние решения по чату, от старых к новым. news_now — новость этого хода: то же самое второй раз не пишем."""
    rows = [(p["decided_at"], ("деньги", *sorted(o["order_id"] for o in p["orders"])), of_payment(p, orders, payments))
            for p in payments if p["decision"] and p["decision"] not in SILENT]
    rows += [(q["decided_at"], ("деньги" if q["kind"] == "payment" else q["kind"], q["order_id"]), of_question(q, orders))
             for q in questions if q["decision"] and q["decision"] not in SILENT
             and not (q["kind"] == "failed" and q["decision"] == "self")]
    rows = sorted((r for r in rows if r[2].fact not in news_now), key=lambda r: r[0] or "")
    newest = {(about[0], order): n for n, (_, about, _) in enumerate(rows) for order in about[1:]}
    closed = {o["order_id"] for o in orders if o.get("status") in agent._CLOSED_STATUSES}
    lines = []
    for n, (when, about, outcome) in enumerate(rows):
        lasting = outcome.later and any(newest[about[0], order] == n and order not in closed for order in about[1:])
        lines.append(f"- {agent._human_date((when or '')[:10]) or 'раньше'}: {outcome.fact}" + (f" {outcome.later}" if lasting else ""))
    return lines[-REMEMBERED:]
