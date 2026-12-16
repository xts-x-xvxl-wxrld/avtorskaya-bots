"""Кодовый маршрутизатор (issues.md #53): что сделать с заказами на этом ходу, решает код по метке
разбора сообщения (agent._classify_intent) и стадиям заказов клиента, а модель только пишет ответ.

Шаг 1 — новые заказы. Таблица ниже — единственное место, где записано, когда код открывает новый
заказ; модель свой start_new_order на таких ходах не выполняет (agent._process_message).

| Метка разбора | Заказы клиента                              | Действие                                   |
|---------------|---------------------------------------------|--------------------------------------------|
| new_order     | есть пустой заказ в сборе данных            | focus_empty: перейти на него, новый не нужен |
| new_order     | любые другие                                | open: открыть новый заказ; ответ говорит, что |
|               |                                             | прежний в сборе остаётся (вопрос 1 владельца) |
|               |                                             | и спрашивает, нужен ли неоплаченный расчёт   |
|               |                                             | (вопрос 5)                                   |
| replace_work  | есть заказ с названной ценой                | ask_replace: ничего не менять, спросить —     |
|               |                                             | изменить заказ или отдельный (вопрос 2)       |
| всё остальное | —                                           | none: как сегодня                            |

Модуль без зависимостей от agent.py: на вход — метка и список заказов (dict'ы из
agent._chat_orders), на выход — Decision. Так таблицу проще читать и проверять по строкам
(tests/test_router.py).
"""
from dataclasses import dataclass, field

COLLECTING = "collecting"
QUOTE_STATUSES = ("quoted", "discount_offered")

OPEN = "open"
FOCUS_EMPTY = "focus_empty"
ASK_REPLACE = "ask_replace"
NONE = "none"


@dataclass
class Decision:
    action: str
    target: str | None = None                                # focus_empty: id пустого заказа
    unpaid_quotes: list[str] = field(default_factory=list)   # заказы с названной, но не оплаченной ценой
    in_collecting: list[str] = field(default_factory=list)   # заказы в сборе данных, где уже что-то есть


def _is_empty(order: dict) -> bool:
    return order.get("status") == COLLECTING and not any((order.get("collected") or {}).values())


def decide_new_order(intent: str | None, orders: list[dict]) -> Decision:
    """Строка таблицы для метки разбора и заказов клиента (см. docstring модуля)."""
    ids = [o.get("order_id") for o in orders]
    quotes = [oid for o, oid in zip(orders, ids) if oid and o.get("status") in QUOTE_STATUSES]
    if intent == "new_order":
        empty = next((oid for o, oid in zip(orders, ids) if oid and _is_empty(o)), None)
        if empty:
            return Decision(FOCUS_EMPTY, target=empty)
        building = [oid for o, oid in zip(orders, ids)
                    if oid and o.get("status") == COLLECTING and not _is_empty(o)]
        return Decision(OPEN, unpaid_quotes=quotes, in_collecting=building)
    if intent == "replace_work" and quotes:
        return Decision(ASK_REPLACE, unpaid_quotes=quotes)
    return Decision(NONE)
