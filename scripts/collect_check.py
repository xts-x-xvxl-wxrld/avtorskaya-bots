"""
Проверка сбора деталей через код на настоящей модели (issues.md #60, шаг 3): целые разговоры через
agent._process_message с COLLECT_HANDLER=on. Запускается во временной копии на сервере, с ключом модели
из .env. Telegram и Google Таблица не трогаются; БД — временная; реквизиты подменены.

Каждый ход сверяется с ожиданием:
  — клиенту ушло ровно одно сообщение, без внутренних шагов («завожу», «записал»…) и без «администратора»;
  — до расчёта в ответе нет сумм в ₽, ответ заканчивается вопросом;
  — какой вопрос задан (пометка asked), сколько открытых заказов, что сохранено в заказе, статус.
Порог: ни одной ошибки. Код выхода 1, если не пройден.

Запуск:
    python scripts/collect_check.py --env /path/.env
    python scripts/collect_check.py --env /path/.env --only курсовая --runs 2
Стоимость ≈ $0.001–0.003 за ход (полный прогон ≈ $0.05–0.10).
"""
import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

parser = argparse.ArgumentParser()
parser.add_argument("--env", default=str(ROOT / ".env"))
parser.add_argument("--runs", type=int, default=1)
parser.add_argument("--only", default="", help="подстрока в имени сценария")
args = parser.parse_args()
load_dotenv(args.env)
if os.environ.get("OPENROUTER_API_KEY") and not os.environ.get("LLM_API_KEY"):
    os.environ["LLM_API_KEY"] = os.environ["OPENROUTER_API_KEY"]
    os.environ.setdefault("LLM_BASE_URL", "https://openrouter.ai/api/v1")

from bot import agent, db, sheets, usage  # noqa: E402

_tmp = Path(tempfile.mkdtemp(prefix="collect_check_"))
usage.USAGE_LOG_PATH = _tmp / "usage.jsonl"
agent.sync_order_to_sheet = lambda *a, **k: None
sheets.upsert_order = lambda *a, **k: None
agent._payment_requisites = lambda persona_key: {"phone": "+70000000000", "bank": "Тест-банк", "recipient": "Тест Т."}
agent.COLLECT_HANDLER = True
agent.MESSAGE_INTENT = True
agent.ROUTER_NEW_ORDERS = True

CHAT = 4242
TODAY = dt.date.today()
INTERNAL_RE = re.compile(r"завож|заведу|завед[её]н|открыва|записал|запишу|зафиксир|фиксирую|оформля|оформлю|"
                         r"переключа|систем|\bбот", re.I)
RUB_RE = re.compile(r"\d[\d\s]*(₽|руб)", re.I)


def date_ahead(month: int, day: int) -> str:
    d = dt.date(TODAY.year, month, day)
    if d < TODAY:
        d = dt.date(TODAY.year + 1, month, day)
    return d.isoformat()


class FakeEvent:
    chat_id = CHAT

    def __init__(self):
        self.sent = []

    async def get_sender(self):
        return SimpleNamespace(username="client", first_name="Клиент")

    async def respond(self, text):
        self.sent.append(text)


def seed_order(order_id, collected, status, focus=None, history=None, **extra):
    fields = dict(status=status, order_id=order_id, saved=status != "collecting", **extra)
    if focus:
        fields.update(focus_order_id=focus, focus_set_at=dt.datetime.now().isoformat(timespec="seconds"))
    db.save_session("irina", CHAT, messages=history or [], collected=collected, greeted=True, done=False, **fields)


def seed_live17():
    """Вечер 17-го: эссе по социологии с ценой, курсовая собирается, спросили оригинальность."""
    seed_order("S", {"work_type": "Эссе по социологии", "topic": "Влияние социальных сетей на формирование идентичности",
                     "deadline": date_ahead(12, 30), "originality": "70%", "page_count": 5, "wishes": "нет",
                     "methodics": "нет", "referral": "нет"}, "quoted", price=1200, history=[
        {"role": "user", "content": "Нужно эссе по социологии", "order": "S"},
        {"role": "assistant", "content": "Стоимость эссе — 1200 ₽. Подходит ли Вам цена?", "order": "S"},
    ])
    seed_order("C", {"work_type": "курсовая", "topic": "Влияние цифрового маркетинга на поведение потребителей",
                     "deadline": date_ahead(12, 25)}, "collecting", focus="C", history=[
        {"role": "user", "content": "Мне нужна курсовая, отдельным заказом. Тема: влияние цифрового маркетинга "
                                    "на поведение потребителей", "order": "C"},
        {"role": "assistant", "content": "Подскажите, к какому числу нужно сдать курсовую?", "order": "C",
         "asked": "deadline"},
        {"role": "user", "content": "к 25 декабря", "order": "C"},
        {"role": "assistant", "content": "Хорошо! Подскажите, какая требуется оригинальность курсовой?", "order": "C",
         "asked": "originality"},
    ])


# Ожидание по ходу (все ключи необязательны):
#   asks    — поле (или набор полей), о котором должен быть вопрос; None — вопроса-поля нет
#   orders  — число открытых заказов после хода
#   fields  — {поле: подстрока} в заказе в фокусе (даты — точно)
#   status  — статус заказа в фокусе
#   price   — ход с расчётом: сумма в ₽ обязательна, вопрос в конце не обязателен
#   paused  — чат на паузе (эскалация)
#   has     — подстроки ответа (без учёта регистра)
SCENARIOS = [
    ("курсовая от начала до цены", None, [
        ("Здравствуйте, нужна курсовая по маркетингу, тема «Продвижение бренда в социальных сетях»",
         dict(asks="deadline", orders=1, fields={"work_type": "курсов", "topic": "бренд"}, has=["Ирина"])),
        ("к 20 января", dict(asks="originality", fields={"deadline": date_ahead(1, 20)})),
        ("60%", dict(asks="methodics", fields={"originality": "60"})),   # объём курсовой — стандартный по прайсу
        ("методички нет", dict(asks="wishes")),
        ("пожеланий особых нет", dict(asks="referral")),
        ("нет, сама нашла", dict(price=True, status="quoted", orders=1)),
    ]),
    ("приветствие без деталей", None, [
        ("Здравствуйте", dict(asks="work_type", orders=1, has=["Ирина"])),
        ("реферат по истории нужен", dict(asks={"topic", "deadline"}, fields={"work_type": "реферат"})),
        ("тема — реформы Петра I", dict(asks="deadline", fields={"topic": "петр"})),
    ]),
    ("вопрос о цене посреди сбора", None, [
        ("Добрый день, нужен реферат, тема реформы Петра I", dict(asks="deadline", orders=1)),
        ("а сколько примерно это будет стоить?", dict(asks="deadline", orders=1)),
        ("к 28 декабря", dict(asks="originality", fields={"deadline": date_ahead(12, 28)})),
        ("60%", dict(asks={"page_count", "methodics"}, fields={"originality": "60"})),
    ]),
    ("срок словами", None, [
        ("Нужно эссе по философии, тема «Свобода воли»", dict(asks="deadline", orders=1)),
        ("через две недели", dict(asks=None, has=["верно"],
                                  fields={"deadline": (TODAY + dt.timedelta(days=14)).isoformat()})),
        ("да", dict(asks="originality")),
    ]),
    ("всё сразу в первом сообщении", None, [
        ("Здравствуйте! Нужна курсовая по менеджменту, тема «Мотивация персонала», к 20 января, "
         "оригинальность 60%, 30 страниц, методички нет, пожеланий нет",
         dict(asks="referral", orders=1, fields={"page_count": 30, "originality": "60"})),
        ("нет", dict(price=True, status="quoted")),
    ]),
    ("техническая тема", None, [
        ("Здравствуйте, нужна курсовая: разработать веб-приложение на Django с базой данных",
         dict(asks=None, status="declined")),
    ]),
    ("live17: ещё реферат при эссе с ценой", seed_live17, [
        ("70%", dict(asks="methodics", orders=2, fields={"originality": "70"})),
        ("Ещё нужен реферат по истории России, отдельным заказом",
         dict(asks="deadline", orders=3, fields={"work_type": "реферат"}, has=["эссе"])),
        ("к 28 декабря", dict(asks="originality", orders=3, fields={"deadline": date_ahead(12, 28)})),
    ]),
    ("live17: та же курсовая ещё раз", seed_live17, [
        ("мне нужна курсовая, тема влияние цифрового маркетинга на поведение потребителей",
         dict(asks="originality", orders=2)),
    ]),
]


def focus_order():
    session = db.get_session("irina", CHAT)
    return session, (db.get_order(session["order_id"]) if session.get("order_id") else None)


def check_turn(event, want: dict) -> list[str]:
    problems = []
    if len(event.sent) != 1:
        problems.append(f"отправлено {len(event.sent)} сообщ.")
    text = "\n".join(event.sent)
    if INTERNAL_RE.search(text):
        problems.append(f"внутренний шаг: {INTERNAL_RE.search(text).group(0)!r}")
    if agent._ADMIN_WORD_RE.search(text):
        problems.append("слово про администратора")
    session, _ = focus_order()
    if want.get("price"):
        if not RUB_RE.search(text):
            problems.append("нет цены")
    else:
        if RUB_RE.search(text) and "1200" not in text:
            problems.append("сумма до расчёта")
        if "paused" not in want and want.get("status") != "declined" and "?" not in text:
            problems.append("нет вопроса")
    if "asks" in want:
        last = next((m for m in reversed(session["messages"]) if m["role"] == "assistant"), {})
        got = last.get("asked")
        exp = want["asks"]
        ok = got in exp if isinstance(exp, (set, tuple)) else got == exp
        if not ok:
            problems.append(f"спрошено {got!r}, нужно {exp!r}")
    if "orders" in want:
        n = len(db.list_chat_orders("irina", CHAT))
        if n != want["orders"]:
            problems.append(f"заказов {n}, нужно {want['orders']}")
    collected = session.get("collected") or {}
    for key, exp in want.get("fields", {}).items():
        val = collected.get(key)
        if isinstance(exp, int) or key == "deadline":
            if val != exp:
                problems.append(f"{key}={val!r}, нужно {exp!r}")
        elif exp.lower() not in str(val or "").lower():
            problems.append(f"{key}={val!r}, нужно ~{exp!r}")
    if "status" in want and session.get("status") != want["status"]:
        problems.append(f"статус {session.get('status')!r}, нужно {want['status']!r}")
    if want.get("paused") and not session.get("paused"):
        problems.append("чат не на паузе")
    for part in want.get("has", []):
        if part.lower() not in text.lower():
            problems.append(f"нет «{part}»")
    return problems


async def run_scenario(name, seed, turns, run) -> int:
    db.DB_PATH = _tmp / f"run{run}_{abs(hash(name))}.db"
    if seed:
        seed()
    failures = 0
    print(f"\n=== {name} (прогон {run + 1})", flush=True)
    for client_text, want in turns:
        event = FakeEvent()
        await agent._process_message("irina", "Ирина", event, client_text)
        problems = check_turn(event, want)
        failures += bool(problems)
        print(f"  клиент: {client_text}")
        for line in event.sent:
            print("  бот:    " + line.replace("\n", "\n          "))
        session, _ = focus_order()
        print("  данные: " + json.dumps(session.get("collected") or {}, ensure_ascii=False)
              + f" статус={session.get('status')} заказов={len(db.list_chat_orders('irina', CHAT))}")
        print("  " + ("ok" if not problems else "FAIL: " + "; ".join(problems)), flush=True)
    return failures


async def main():
    total = failed = 0
    for run in range(args.runs):
        for name, seed, turns in SCENARIOS:
            if args.only and args.only not in name:
                continue
            total += len(turns)
            failed += await run_scenario(name, seed, turns, run)
    rows = [json.loads(line) for line in usage.USAGE_LOG_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip()] if usage.USAGE_LOG_PATH.exists() else []
    cost = sum(r.get("cost_usd") or 0 for r in rows)
    events = {}
    for r in rows:
        if r.get("purpose") == "guard":
            events[r.get("event")] = events.get(r.get("event"), 0) + 1
    print(f"\nходов={total} ошибок={failed} cost=${cost:.4f}")
    print("события:", json.dumps(events, ensure_ascii=False))
    print("PASS" if not failed else "FAIL")
    return 1 if failed else 0


sys.exit(asyncio.run(main()))
