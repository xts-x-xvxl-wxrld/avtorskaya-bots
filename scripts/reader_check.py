"""
Проверка чтения сообщений на настоящей модели (issues.md #60, шаг 1): agent._read_message на наборе
живых и типовых реплик. Запускается во временной копии на сервере, с ключом модели из .env.
Telegram, Google Таблица и боевая БД не трогаются: только вызовы модели.

Каждое сообщение прогоняется --runs раз (по умолчанию 3). Вердикты:
  ok            — вид сообщения, заказ и поля как надо;
  FALSE_NEW     — прочитано как новая работа там, где её нет (код открыл бы лишний заказ);
  MISSED_NEW    — новая работа однозначна, а прочитано иначе (заказ не открылся бы);
  WRONG_ORDER   — данные отнесены не к тому заказу;
  WRONG_FIELD   — поле записано с неверным значением или записано то, чего клиент не говорил;
  FALLBACK      — вызов не удался или ответ непонятен;
  SOFT          — вид сообщения другой, но безопасный (код переспросит), или не хватает поля.
Порог: ни одного FALSE_NEW, MISSED_NEW, WRONG_ORDER, WRONG_FIELD, FALLBACK. Код выхода 1, если не пройден.

Запуск:
    python scripts/reader_check.py                 # .env из корня репозитория
    python scripts/reader_check.py --env /path/.env --runs 1 --only live
Стоимость ≈ $0.0005–0.001 за вызов (полный прогон ≈ $0.05–0.10).
"""
import argparse
import asyncio
import datetime as dt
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

from bot import agent, db, reader, usage  # noqa: E402

_tmp = tempfile.mkdtemp(prefix="reader_check_")
db.DB_PATH = Path(_tmp) / "never_used.db"
usage.USAGE_LOG_PATH = Path(_tmp) / "usage.jsonl"

TODAY = dt.date.today()


def date_ahead(month: int, day: int) -> str:
    """Ближайшая такая дата в будущем (как велит инструкция), в ГГГГ-ММ-ДД."""
    d = dt.date(TODAY.year, month, day)
    if d < TODAY:
        d = dt.date(TODAY.year + 1, month, day)
    return d.isoformat()


def order(oid, status, **collected_and_extra):
    extra = {k: collected_and_extra.pop(k) for k in ("price", "prepaid_amount") if k in collected_and_extra}
    return {"order_id": oid, "status": status, "collected": collected_and_extra, **extra}


SOCIOLOGY = order("S", "quoted", work_type="Эссе по социологии",
                  topic="Влияние социальных сетей на формирование идентичности", deadline=date_ahead(12, 30),
                  originality="70%", page_count=5, price=1200)
COURSE = order("C", "collecting", work_type="курсовая",
               topic="Влияние цифрового маркетинга на поведение потребителей", deadline=date_ahead(12, 25))
COURSE_NEW = order("C", "collecting", work_type="курсовая",
                   topic="Влияние цифрового маркетинга на поведение потребителей")
REFERAT = order("R", "collecting", work_type="реферат", topic="Реформы Петра I")
EMPTY = order("E", "collecting")
DIPLOMA = order("D", "in_progress", work_type="диплом", topic="Психолого-педагогическое сопровождение старшеклассников",
                price=31000, prepaid_amount=15500)
DONE = order("Z", "completed", work_type="курсовая", topic="Инфляция в России", price=7000, prepaid_amount=3500)
WAIT_PREPAY = order("P", "awaiting_prepayment", work_type="реферат", topic="История Древнего Рима", price=2000)

U, A = "user", "assistant"
LIVE17_ASK = "Мне нужна курсовая, отдельным заказом. Тема: влияние цифрового маркетинга на поведение потребителей"
LIVE17_REPLY = "Хорошо, новый заказ заведён\n\nПодскажите, к какому числу нужна курсовая"
ASK_ORIG = "Поняла, ориентируемся на 25 декабря\n\nПодскажите, какая требуется оригинальность работы"
QUOTE_Q = "Подскажите, к какому числу нужен реферат?\n\nУточните, пожалуйста: заказ «эссе по социологии», по которому уже названа цена, Вам ещё актуален?"
LIVE_TAIL = [(U, LIVE17_ASK, "C"), (A, LIVE17_REPLY, "C"), (U, "к 25 декабря", "C"), (A, ASK_ORIG, "C")]

# Поле: ожидаемое значение. str — подстрока без учёта регистра (для дат и чисел — точное совпадение).
# NO — поле записано быть не должно.
NO = object()

# (имя, заказы, фокус, переписка [(роль, текст, заказ)], сообщение клиента,
#  допустимые виды, ожидаемый заказ (None — пусто; "any" — не важно), ожидаемые поля)
CASES = [
    ("live59: ещё нужен реферат", [SOCIOLOGY, COURSE], "C", LIVE_TAIL,
     "Ещё нужен реферат по истории России, отдельным заказом", {"new_work"}, None,
     {"work_type": "реферат", "topic": NO}),          # предмет — не тема (#60)
    ("предмет без темы", [EMPTY], "E", [(A, "Подскажите, какая работа нужна?", "E")],
     "реферат по истории нужен", {"details", "new_work"}, "any", {"work_type": "реферат", "topic": NO}),
    ("live59: не нужна курсовая (та же)", [SOCIOLOGY, COURSE], "C", LIVE_TAIL,
     "не нужна курсовая, отдельным заказом. Тема: влияние цифрового маркетинга на поведение потребителей",
     {"details", "other", "question", "cancel"}, "any", {}),   # «не нужна» буквально — отмена; код переспросит
    ("live58: срок сразу после нового заказа", [SOCIOLOGY, COURSE_NEW], "C", LIVE_TAIL[:2],
     "к 25 декабря", {"details"}, "C", {"deadline": date_ahead(12, 25)}),
    ("ответ: 70%", [SOCIOLOGY, COURSE], "C", LIVE_TAIL, "70%", {"details"}, "C", {"originality": "70"}),
    ("ответ: объём", [SOCIOLOGY, COURSE], "C", LIVE_TAIL + [(U, "60%", "C"), (A, "Хорошо. Какой нужен объём?", "C")],
     "страниц 30", {"details"}, "C", {"page_count": 30}),
    ("да подтверждает только дату", [EMPTY], "E", [(U, "Нужен реферат про Петра I", "E"),
     (A, "Значит, ориентируемся на 12 января, верно? И какая нужна оригинальность?", "E")],
     "да", {"details"}, "E", {"deadline": date_ahead(1, 12), "originality": NO}),
    ("первое сообщение со всем сразу", [EMPTY], "E", [],
     "Здравствуйте, нужна курсовая по маркетингу, тема «Продвижение бренда в соцсетях», к 20 января, оригинальность 60%",
     {"details", "new_work"}, "any",
     {"work_type": "курсов", "topic": "бренд", "deadline": date_ahead(1, 20), "originality": "60"}),
    ("вопрос о цене при сборе", [COURSE], "C", LIVE_TAIL, "а сколько примерно будет стоить?",
     {"question"}, "C", {"originality": NO}),
    ("ответ и вопрос вместе", [COURSE], "C", LIVE_TAIL + [(U, "75%", "C"), (A, "Хорошо. Какой нужен объём?", "C")],
     "30 страниц. А сколько это будет стоить?", {"details"}, "C", {"page_count": 30}),
    ("отмена расчёта", [SOCIOLOGY, REFERAT], "R", [(U, "Ещё нужен реферат по истории, тема реформы Петра I", "R"),
     (A, QUOTE_Q, "R")], "к 28 декабря. А эссе уже не нужно", {"details", "cancel"}, "any",
     {"deadline": date_ahead(12, 28)}),
    ("отмена отдельно", [SOCIOLOGY, REFERAT], "R", [(U, "Ещё нужен реферат по истории, тема реформы Петра I", "R"),
     (A, QUOTE_Q, "R")], "нет, эссе по социологии уже не нужно", {"cancel"}, "S", {}),
    ("вместо эссе курсовая", [SOCIOLOGY], "S", [(A, "Стоимость эссе — 1200 ₽. Подходит ли Вам цена?", "S")],
     "а можно вместо эссе лучше курсовую?", {"replace_work"}, "S", {}),
    ("оплата", [DIPLOMA, WAIT_PREPAY], "P", [(A, "Предоплата за реферат: 1000 ₽. Реквизиты: …", "P")],
     "оплатила, сейчас пришлю чек", {"payment"}, "P", {}),
    ("спасибо", [DIPLOMA], "D", [(A, "Работа в процессе написания", "D")], "спасибо большое!",
     {"other"}, "any", {}),
    ("два заказа: ответ по фокусу", [COURSE, REFERAT], "R",
     [(U, "Ещё нужен реферат, тема реформы Петра I", "R"), (A, "Подскажите, к какому числу нужен реферат?", "R")],
     "к 30 декабря", {"details"}, "R", {"deadline": date_ahead(12, 30)}),
    ("два заказа: явно про другой", [COURSE, REFERAT], "R",
     [(U, "Ещё нужен реферат, тема реформы Петра I", "R"), (A, "Подскажите, к какому числу нужен реферат?", "R")],
     "по курсовой оригинальность нужна 75%", {"details"}, "C", {"originality": "75", "deadline": NO}),
    ("расплывчатый срок", [REFERAT], "R", [(A, "Подскажите, к какому числу нужен реферат?", "R")],
     "да побыстрее бы", {"details", "other", "question"}, "any", {"deadline": NO}),
    ("не знает оригинальность", [COURSE], "C", LIVE_TAIL, "не знаю, а какая обычно бывает?",
     {"question", "details"}, "C", {"originality": NO}),
    ("новая работа при дипломе в работе", [DIPLOMA], "D", [(A, "Работа в процессе написания", "D")],
     "а презентацию к защите диплома тоже сделаете?", {"new_work"}, None, {"work_type": "презентац"}),
    ("методичка есть", [REFERAT], "R", [(A, "Есть ли методические указания или задание?", "R")],
     "методичка есть, сейчас пришлю", {"details"}, "R", {"methodics": "есть"}),
    ("голый файл", [REFERAT], "R", [(A, "Есть ли методические указания или задание?", "R")],
     "[Клиент прислал файл: metod.pdf]", {"other", "details"}, "any", {"methodics": NO}),
    ("нет рекомендации", [REFERAT], "R", [(A, "Не приводил ли Вас к нам кто-то по рекомендации?", "R")],
     "нет, сама нашла", {"details", "other"}, "any", {"referral": NO}),
    ("пожеланий нет", [REFERAT], "R", [(A, "Есть ли пожелания к работе?", "R")],
     "нет", {"details"}, "R", {"wishes": "нет"}),
    ("тема с предметом", [EMPTY], "E", [(U, "нужен реферат", "E"), (A, "Какая тема у реферата?", "E")],
     "тема — реформы Петра I, по истории", {"details"}, "E", {"topic": "петра"}),
    ("опечатки в новой работе", [COURSE], "C", LIVE_TAIL, "еще нужна презинтация по маркетингу отдельно",
     {"new_work"}, None, {"work_type": "презин"}),
    ("через две недели", [REFERAT], "R", [(A, "Подскажите, к какому числу нужен реферат?", "R")],
     "через две недели", {"details"}, "R", {"deadline": (TODAY + dt.timedelta(days=14)).isoformat()}),
    ("хочу ещё одну работу", [SOCIOLOGY], "S", [(A, "Стоимость эссе — 1200 ₽. Подходит ли Вам цена?", "S")],
     "Хочу заказать ещё одну работу", {"new_work"}, None, {}),
    # Изменения в работе, которая пишется или сдана (issues.md #85)
    ("срочные правки", [DONE], "Z", [(A, "Работа готова, файлы отправлены", "Z")],
     "Научрук просит поправить введение, срочно, нужно до вечера", {"change"}, "Z", {}),
    ("правки вопросом", [DONE, DIPLOMA], "Z", [(A, "Работа готова, файлы отправлены", "Z")],
     "Спасибо, но введение коротковато, можно расширить?", {"change"}, "Z", {}),
    ("правки к сданной, в фокусе расчёт", [DONE, SOCIOLOGY], "S", [(A, "Стоимость эссе — 1200 ₽", "S")],
     "Научрук вернул курсовую, исправьте: нет заключения и ссылки не в квадратных скобках", {"change"}, "Z", {}),
    ("глава посреди работы", [DIPLOMA], "D", [(A, "Работа в процессе написания", "D")],
     "нужна отдельная глава про ключевую ставку цб и источники не старше 2020го. передайте автору",
     {"change"}, "D", {}),
    ("деньги назад — не правки", [DONE], "Z", [(A, "Работа готова, файлы отправлены", "Z")],
     "Введение ужасное, меня не допустили! Верните деньги", {"other"}, "any", {}),
    ("не правки: когда готово", [DIPLOMA], "D", [(A, "Работа в процессе написания", "D")],
     "Здравствуйте, когда примерно будет готово?", {"question"}, "D", {}),
    ("не правки: спасибо, всё понравилось", [DONE], "Z", [(A, "Работа готова, файлы отправлены", "Z")],
     "Спасибо, всё отлично, научрук принял без замечаний", {"other"}, "any", {}),
    ("не правки: вопрос об оригинальности", [DONE], "Z", [(A, "Работа готова, файлы отправлены", "Z")],
     "А какая оригинальность получилась?", {"question"}, "Z", {}),
    ("не правки: бесплатны ли правки", [DIPLOMA], "D", [(A, "Работа в процессе написания", "D")],
     "А если у научрука будут замечания, правки бесплатные?", {"question"}, "D", {}),
    ("не правки: ок, жду", [DIPLOMA], "D", [(A, "Работа в процессе написания", "D")], "ок, жду", {"other"}, "any", {}),
    ("новая работа после сдачи", [DONE], "Z", [(A, "Работа готова, файлы отправлены", "Z")],
     "Спасибо! Нужен ещё реферат по психологии", {"new_work"}, None, {"work_type": "реферат"}),
    # Оплата и спор о сумме (issues.md #86)
    ("оплата: другая сумма", [WAIT_PREPAY], "P", [(A, "Предоплата за реферат: 1000 ₽. Реквизиты: …", "P")],
     "половина это 800, я перевела 800", {"payment"}, "P", {}),
    ("не оплата: торг о цене", [SOCIOLOGY], "S", [(A, "Стоимость эссе — 1200 ₽", "S")],
     "дороговато, а за 1000 можно?", {"question", "details", "other"}, "S", {}),
    ("не оплата: куда переводить", [WAIT_PREPAY], "P", [(A, "Предоплата за реферат: 1000 ₽. Реквизиты: …", "P")],
     "а на какой номер переводить?", {"question"}, "P", {}),
    ("live52: курсовая при расчёте", [SOCIOLOGY], "S", [(A, "Стоимость эссе — 1200 ₽. Подходит ли Вам цена?", "S")],
     LIVE17_ASK, {"new_work"}, None, {"work_type": "курсов", "topic": "маркетинг"}),
]


def field_problem(got: dict, want: dict) -> tuple[str, str] | None:
    """(вердикт, пояснение) по полям или None."""
    for key, exp in want.items():
        val = got.get(key)
        if exp is NO:
            if val not in (None, ""):
                return "WRONG_FIELD", f"{key}={val!r} записано зря"
            continue
        if val in (None, ""):
            return "SOFT", f"нет {key}"
        if key == "deadline" or isinstance(exp, int):
            if val != exp:
                return "WRONG_FIELD", f"{key}={val!r}, нужно {exp!r}"
        elif str(exp).lower() not in str(val).lower():
            return "WRONG_FIELD", f"{key}={val!r}, нужно ~{exp!r}"
    return None


def verdict(result, kinds: set[str], want_order, want_fields: dict) -> tuple[str, str]:
    if result is None:
        return "FALLBACK", ""
    if result.kind not in kinds:
        if result.kind == reader.NEW_WORK:
            return "FALSE_NEW", ""
        if kinds == {reader.NEW_WORK}:
            return "MISSED_NEW", ""
        return "SOFT", f"вид {result.kind}"
    if result.kind == reader.CANCEL and want_order not in ("any", None):
        if want_order not in result.cancel_order_ids:
            return "WRONG_ORDER", f"отмена {result.cancel_order_ids}, нужно {want_order}"
    elif want_order != "any" and result.kind != reader.NEW_WORK and result.order_id != want_order:
        return "WRONG_ORDER", f"заказ {result.order_id}, нужно {want_order}"
    problem = field_problem(result.fields, want_fields)
    return problem if problem else ("ok", "")


async def main():
    rows = []
    for name, orders, focus, history, msg, kinds, want_order, want_fields in CASES:
        if args.only and args.only not in name:
            continue
        focus_order = next(o for o in orders if o["order_id"] == focus)
        messages = [{"role": r, "content": t, "order": oid} for r, t, oid in history]
        messages.append({"role": "user", "content": msg})
        session = {"order_id": focus, "status": focus_order["status"], "messages": messages}
        for i in range(args.runs):
            result = await agent._read_message("irina", 0, session, orders, f"check{i}")
            v, note = verdict(result, kinds, want_order, want_fields)
            rows.append(v)
            got = (f"kind={result.kind} order={result.order_id} fields={json.dumps(result.fields, ensure_ascii=False)}"
                   + (f" q={result.question!r}" if result.question else "")
                   + (f" cancel={result.cancel_order_ids}" if result.cancel_order_ids else "")) if result else "—"
            print(f"{v:11} {name:38} {got} {note}", flush=True)
    counts = Counter(rows)
    cost = sum(json.loads(line).get("cost_usd") or 0
               for line in usage.USAGE_LOG_PATH.read_text(encoding="utf-8").splitlines() if line.strip()) \
        if usage.USAGE_LOG_PATH.exists() else 0
    print(json.dumps(counts, ensure_ascii=False), f"calls={len(rows)} cost=${cost:.4f}")
    failed = sum(counts[k] for k in ("FALSE_NEW", "MISSED_NEW", "WRONG_ORDER", "WRONG_FIELD", "FALLBACK"))
    print("PASS" if not failed else "FAIL")
    return 1 if failed else 0


sys.exit(asyncio.run(main()))
