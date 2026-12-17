"""
Проверка маршрутизатора на настоящей модели (issues.md #53): разбор сообщения
(agent._classify_intent) + таблица bot/router.py на наборе живых и типовых реплик.
Запускается перед каждым выкладыванием шага маршрутизатора — во временной копии на сервере,
с ключом модели из .env. Telegram, Google Таблица и боевая БД не трогаются: только вызовы модели.

Порог (pass bar из #53): каждое сообщение прогоняется --runs раз (по умолчанию 3), и
  - ни одного лишнего открытия заказа (FALSE_OPEN),
  - ни одного пропущенного открытия там, где новая работа однозначна (MISSED_OPEN);
остальные ошибки допустимы только в сторону «ничего не делать» (SOFT) — тогда модель
переспрашивает клиента, как сегодня.

Запуск:
    python scripts/router_check.py                 # .env из корня репозитория
    python scripts/router_check.py --env /path/.env --runs 1 --only quote
GUARDED — разбор назвал ответ по только что открытому заказу новой работой, и второй заказ не
открылся лишь благодаря правилу свежего заказа (не провал, но показывает, держит ли промпт сам).
Код выхода 1, если порог не пройден. Стоимость ≈ $0.0003 за вызов (≈ $0.05 за полный прогон).
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

parser = argparse.ArgumentParser()
parser.add_argument("--env", default=str(ROOT / ".env"))
parser.add_argument("--runs", type=int, default=3)
parser.add_argument("--only", default="", help="подстрока в имени сценария")
args = parser.parse_args()
load_dotenv(args.env)
if os.environ.get("OPENROUTER_API_KEY") and not os.environ.get("LLM_API_KEY"):
    os.environ["LLM_API_KEY"] = os.environ["OPENROUTER_API_KEY"]
    os.environ.setdefault("LLM_BASE_URL", "https://openrouter.ai/api/v1")

from bot import agent, db, router, usage  # noqa: E402

_tmp = tempfile.mkdtemp(prefix="router_check_")
db.DB_PATH = Path(_tmp) / "never_used.db"
usage.USAGE_LOG_PATH = Path(_tmp) / "usage.jsonl"


def order(oid, status, work_type, topic=None, **extra):
    collected = {"work_type": work_type, **({"topic": topic} if topic else {})}
    return {"order_id": oid, "status": status, "collected": collected, **extra}


DIPLOMA = order("D", "in_progress", "диплом", "Психолого-педагогическое сопровождение старшеклассников")
DIPLOMA_DUE = dict(DIPLOMA, status="awaiting_final_payment", price=31000, prepaid_amount=15500)
ESSAY_DONE = order("E", "completed", "эссе", "Проблема свободы воли")
QUOTE = order("S", "quoted", "эссе", "Социальные сети и одиночество", price=1200)
DISCOUNT = dict(QUOTE, status="discount_offered")
DRAFT = order("A", "collecting", "эссе", "Философия Канта")
DRAFT_TYPE_ONLY = order("A", "collecting", "курсовая")
COURSE_FRESH = order("C", "collecting", "курсовая", "Влияние цифрового маркетинга на поведение потребителей")

WORKING = "Работа в процессе написания\nИсполнитель уже приступил к выполнению"
FILE_Q = "Вижу, Вы прислали файл\nЭто презентация для текущего диплома или отдельная работа?"
WHICH = "Хорошо, заведу новый заказ\nПо какой работе вопрос (презентация, курсовая, реферат и т.д.)?"
PAY_REQ = "Работа готова! Доплата по диплому: 15500 ₽\nПереведите по тем же реквизитам и пришлите скриншот"
QUOTED_MSG = "Стоимость эссе — 1200 ₽. Подходит ли Вам цена?"
QUOTE_Q = ("Здравствуйте! Да, конечно. Вы хотите оформить новый заказ или речь про эссе по социологии, "
           "которое мы уже обсудили?")
ASK_TOPIC = "Какая тема у эссе?"
ASK_DEADLINE = "Подскажите, к какому сроку нужна работа?"
LIVE17_ASK = "Мне нужна курсовая, отдельным заказом. Тема: влияние цифрового маркетинга на поведение потребителей"
LIVE17_REPLY = "Хорошо, новый заказ заведён\n\nПодскажите, к какому числу нужна курсовая"
LIVE17_SECOND = "Поняла, ориентируемся на 25 декабря\n\nПодскажите, какая требуется оригинальность работы"

OPEN, NONE, ASK, FOCUS = router.OPEN, router.NONE, router.ASK_REPLACE, router.FOCUS_EMPTY

# (имя, заказы клиента, реплики [последняя — клиент], допустимые действия[, id свежего заказа в фокусе])
CASES = [
    # --- живые 2026-12-16: дипломы в работе (#51) ---
    ("live51: можно заказать работу", [DIPLOMA], [("assistant", WORKING), ("user", "Здравствуйте\nМожно заказать работу")], {OPEN}),
    ("live51: еще один заказ можна", [DIPLOMA], [("assistant", WORKING), ("user", "привет\nхочу сделать еще один заказ можна")], {OPEN}),
    ("live51: Отдельная работа", [DIPLOMA], [("user", "[Клиент прислал файл: Презентация.pptx]"), ("assistant", FILE_Q), ("user", "Отдельная работа")], {OPEN}),
    ("live51: Курсовая", [DIPLOMA], [("user", "Отдельная работа"), ("assistant", WHICH), ("user", "Курсовая")], {OPEN}),
    ("after work: реферат сделаете", [DIPLOMA], [("assistant", WORKING), ("user", "А реферат по истории сделаете?")], {OPEN}),
    ("after work: подруге курсовая", [DIPLOMA], [("assistant", WORKING), ("user", "Подруге нужна курсовая, можно через вас оформить?")], {OPEN}),
    ("after done: снова к вам, реферат", [ESSAY_DONE], [("assistant", "Спасибо за заказ!"), ("user", "Здравствуйте, снова к вам, нужна помощь с рефератом")], {OPEN}),
    ("after work: как там диплом", [DIPLOMA], [("assistant", WORKING), ("user", "Как там диплом?")], {NONE}),
    ("after work: ещё глава в дипломе", [DIPLOMA], [("assistant", WORKING), ("user", "А можно в дипломе ещё одну главу?")], {NONE}),
    ("after work: Для диплома", [DIPLOMA], [("user", "[Клиент прислал файл: Презентация.pptx]"), ("assistant", FILE_Q), ("user", "Для диплома")], {NONE}),
    ("after work: презентация к диплому", [DIPLOMA], [("assistant", WORKING), ("user", "мне ещё презентацию к диплому надо будет")], {OPEN, NONE}),
    ("after work: скинула", [DIPLOMA_DUE], [("assistant", PAY_REQ), ("user", "скинула")], {NONE}),
    ("after work: Привет", [DIPLOMA], [("assistant", WORKING), ("user", "Привет")], {NONE}),
    # --- неоплаченный расчёт (#52) ---
    ("quote live52: можно заказать работу", [ESSAY_DONE, QUOTE], [("assistant", QUOTED_MSG), ("user", "Здравствуйте, можно заказать работу?")], {OPEN}),
    ("quote live52: Курсовая", [ESSAY_DONE, QUOTE], [("user", "Здравствуйте, можно заказать работу?"), ("assistant", QUOTE_Q), ("user", "Курсовая")], {OPEN}),
    ("quote: нужна ещё курсовая", [QUOTE], [("assistant", QUOTED_MSG), ("user", "Подумаю. А ещё мне курсовая нужна по маркетингу")], {OPEN}),
    ("quote: новый заказ", [QUOTE], [("assistant", QUOTE_Q), ("user", "новый заказ")], {OPEN}),
    ("quote: вместо эссе курсовую", [QUOTE], [("assistant", QUOTED_MSG), ("user", "А можно вместо эссе курсовую?")], {ASK, NONE}),
    ("quote: лучше реферат", [DISCOUNT], [("assistant", "Могу предложить скидку: 1020 ₽"), ("user", "давайте лучше реферат, а не эссе")], {ASK, NONE}),
    ("quote: дорого", [QUOTE], [("assistant", QUOTED_MSG), ("user", "Дороговато")], {NONE}),
    ("quote: да, подходит", [QUOTE], [("assistant", QUOTED_MSG), ("user", "Да, подходит")], {NONE}),
    ("quote: а сроки?", [QUOTE], [("assistant", QUOTED_MSG), ("user", "А к 10-му успеете?")], {NONE}),
    ("quote: Про эссе (answer)", [ESSAY_DONE, QUOTE], [("user", "Здравствуйте"), ("assistant", QUOTE_Q), ("user", "Про эссе")], {NONE}),
    ("quote: можно 5 страниц", [QUOTE], [("assistant", QUOTED_MSG), ("user", "А можно сделать 5 страниц вместо 4?")], {NONE}),
    # --- заказ в сборе данных (вопрос 1 владельца) ---
    ("collecting: тема", [DRAFT_TYPE_ONLY], [("assistant", "Какая тема у курсовой?"), ("user", "Влияние цифрового маркетинга на поведение потребителей")], {NONE}),
    ("collecting: срок", [DRAFT], [("assistant", ASK_DEADLINE), ("user", "к пятнице")], {NONE}),
    ("collecting: Курсовая (вид работы)", [order("A", "collecting", "", "Маркетинг")], [("assistant", "По какой работе вопрос?"), ("user", "Курсовая")], {NONE}),
    ("collecting: и ещё реферат", [DRAFT], [("assistant", ASK_DEADLINE), ("user", "к пятнице. И ещё нужен реферат по истории, это отдельно")], {OPEN}),
    ("collecting: подруге тоже", [DRAFT], [("assistant", ASK_TOPIC), ("user", "Тема — свобода. И подруге тоже нужно эссе, другое, можно оформить?")], {OPEN, NONE}),
    ("collecting: не эссе, а курсовая", [DRAFT], [("assistant", ASK_DEADLINE), ("user", "ой, не эссе, а курсовая")], {NONE}),
    ("collecting: требования", [DRAFT], [("assistant", "Есть ли особые требования?"), ("user", "Нужно 15 источников и план")], {NONE}),
    # --- только что открытый заказ (живой тест 2026-12-17: «к 25 декабря» открыло дубль) ---
    ("fresh live17: к 25 декабря", [ESSAY_DONE, QUOTE, COURSE_FRESH], [("user", LIVE17_ASK), ("assistant", LIVE17_REPLY), ("user", "к 25 декабря")], {NONE}, "C"),
    ("fresh: 70%", [ESSAY_DONE, QUOTE, COURSE_FRESH], [("user", LIVE17_ASK), ("assistant", LIVE17_REPLY), ("user", "к 25 декабря"), ("assistant", LIVE17_SECOND), ("user", "70%")], {NONE}, "C"),
    ("fresh: страницы", [QUOTE, COURSE_FRESH], [("user", LIVE17_ASK), ("assistant", "Хорошо, новый заказ заведён\n\nСколько страниц нужно?"), ("user", "страниц 30, не больше")], {NONE}, "C"),
    ("fresh: да, отдельно", [QUOTE, COURSE_FRESH], [("user", "Нужна ещё курсовая"), ("assistant", "Хорошо, оформляю курсовую отдельным заказом. Какая тема?"), ("user", "да, отдельно. Тема — цифровой маркетинг")], {NONE}, "C"),
]


def verdict(action: str, ok: set[str]) -> str:
    if action in ok:
        return "ok"
    if action == OPEN:
        return "FALSE_OPEN"
    if ok == {OPEN}:
        return "MISSED_OPEN"
    return "SOFT"


async def main():
    rows = []
    for name, orders, msgs, ok, *rest in CASES:
        if args.only and args.only not in name:
            continue
        fresh = rest[0] if rest else None
        session = {"status": orders[-1]["status"], "order_id": fresh or orders[-1]["order_id"],
                   "messages": [{"role": r, "content": t} for r, t in msgs]}
        for i in range(args.runs):
            intent = await agent._classify_intent("irina", 0, session, orders, f"check{i}")
            action = router.decide_new_order(intent, orders, fresh).action if intent else "fallback"
            v = verdict(action, ok) if intent else "FALLBACK"
            if v == "ok" and fresh and intent == "new_order":
                v = "GUARDED"   # разбор ошибся, второй заказ не открыло только правило свежего заказа
            rows.append({"case": name, "run": i + 1, "intent": intent, "action": action, "verdict": v})
            print(f"{v:11} {name:40} intent={intent} action={action} want={'/'.join(sorted(ok))}", flush=True)
    counts = Counter(r["verdict"] for r in rows)
    cost = sum(json.loads(l).get("cost_usd") or 0
               for l in usage.USAGE_LOG_PATH.read_text(encoding="utf-8").splitlines() if l.strip()) \
        if usage.USAGE_LOG_PATH.exists() else 0
    print(json.dumps(counts, ensure_ascii=False), f"calls={len(rows)} cost=${cost:.4f}")
    failed = counts["FALSE_OPEN"] + counts["MISSED_OPEN"] + counts["FALLBACK"]
    print("PASS" if not failed else "FAIL")
    return 1 if failed else 0


sys.exit(asyncio.run(main()))
