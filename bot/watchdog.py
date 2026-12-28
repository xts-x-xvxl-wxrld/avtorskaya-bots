"""Сторож (issues.md #129): раз в минуту смотрит, всё ли работает, и срочно пишет админам, если нет.

Отдельный короткий запуск по таймеру systemd (deploy/bots-watchdog.timer), а не часть бота: предупредит, и когда оба бота лежат.
Пишет от имени бота команды прямо через Bot API. Сам ничего не чинит и базу только читает. Весь сервер лёг — сторож лёг
вместе с ним: для этого он каждую минуту отмечается по адресу WATCHDOG_PING_URL, и внешний сервис поднимет тревогу, когда отметки
прекратятся.
"""
import http.client
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from . import db, health

logger = logging.getLogger(__name__)

UNITS = {"irina": "Ирина", "albert": "Альберт", "control": "Бот команды"}
CONFIRM_RUNS = 2                    # бот лежит две проверки подряд: обычный перезапуск не тревога
SILENT_SECONDS = 600                # процесс жив, но столько не закончил ни одного круга без ошибок
CRASH_MEMORY_SECONDS = 1800         # падение забыто, если столько не повторялось
STUCK_SECONDS = 1200                # клиент столько ждёт ответа, а чат не на паузе
STUCK_MAX_SECONDS = 86400
MODEL_FAILURES = 5                  # сбоев модели подряд, и не меньше MODEL_FAILING_SECONDS
MODEL_FAILING_SECONDS = 300
MODEL_MEMORY_SECONDS = 1800         # после сбоя модель столько не звали: сломана ли она сейчас, неизвестно
NO_MONEY, BAD_KEY = 402, 401        # ответы модели, после которых ждать нечего
BALANCE_EVERY_SECONDS = 600
BALANCE_EMPTY_USD = 0.1
DISK_FREE_BYTES = 1024 ** 3
BACKUP_LATE_SECONDS = {"db/bot-*.db.gz": 3600, "bots-*.tar.gz": 30 * 3600}      # каждые 15 минут и каждую ночь (issues.md #130)
DOWNTIME_SECONDS = 300
REPEAT_SECONDS = (900, 3600, 10800)     # напоминания: через 15 минут, час, дальше каждые 3 часа
REPEAT_CALM_SECONDS = 86400             # деньги кончаются, но ещё есть: раз в сутки
TIMEOUT = 8


def _get(url: str, headers: dict | None = None, data: bytes | None = None) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers or {}), timeout=TIMEOUT) as response:
        body = response.read()
    try:
        return json.loads(body)
    except ValueError:
        return {}


def _read(name: str) -> dict:
    try:
        return json.loads((health.folder() / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def unit_states() -> dict[str, dict]:
    """Только включённые сервисы: выключенный Альберт — не беда."""
    states = {}
    for name in UNITS:
        out = subprocess.run(["systemctl", "show", f"bots@{name}", "-p", "ActiveState,NRestarts,UnitFileState"],
                             capture_output=True, text=True, timeout=TIMEOUT, check=True).stdout
        state = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if state.get("UnitFileState") == "enabled":
            states[name] = {"active": state.get("ActiveState") == "active", "restarts": int(state.get("NRestarts") or 0)}
    return states


def check_units(state: dict, now: float) -> dict[str, str]:
    problems, memory = {}, state.setdefault("units", {})
    for name, unit in unit_states().items():
        seen, title = memory.setdefault(name, {"since": now, "restarts": unit["restarts"]}), UNITS[name]
        if unit["restarts"] > seen["restarts"]:
            seen["crashed_at"] = now
        seen["restarts"] = unit["restarts"]
        beat = max(_read(name).get("at") or 0, seen["since"])
        bad = "down" if not unit["active"] else "silent" if now - beat > SILENT_SECONDS else ""
        seen["bad"] = seen.get("bad", 0) + 1 if bad else 0
        if seen["bad"] >= CONFIRM_RUNS:
            effect = "Команда не получает карточки, кнопки не работают." if name == "control" else "Клиенты не получают ответов."
            problems[f"unit:{name}"] = (
                f"{title}: бот не запущен. {effect}\nНа сервере: systemctl restart bots@{name}" if bad == "down" else
                f"{title}: бот запущен, но уже {round((now - beat) / 60)} мин. не работает как надо: нет связи с Telegram или "
                f"повторяется ошибка. {effect}\nНа сервере: journalctl -u bots@{name} -n 100")
        elif now - seen.get("crashed_at", 0) < CRASH_MEMORY_SECONDS and "crashed_at" in seen:
            problems[f"crash:{name}"] = (f"{title}: бот упал и перезапустился сам. Если повторится, нужна помощь разработчика.\n"
                                         f"На сервере: journalctl -u bots@{name} -n 100")
    return problems


def _low_usd() -> float:
    return float(os.environ.get("BALANCE_ALERT_USD") or 2)


def check_model(state: dict, now: float) -> dict[str, str]:
    model = _read("model")
    failures, code = model.get("failures") or 0, model.get("code")
    if not failures or now - model["at"] > MODEL_MEMORY_SECONDS:
        return {}
    if code == NO_MONEY:
        balance = state.get("balance") or {}
        if balance.get("at", 0) > model["at"] and balance.get("left", 0) >= _low_usd():
            return {}           # баланс уже пополнили, а модель ещё не звали
        return {"money": "Закончились деньги на модели. Боты не могут отвечать клиентам, пока баланс не пополнен."}
    if code == BAD_KEY:
        return {"model": "Модель не принимает ключ доступа. Боты не могут отвечать клиентам: проверьте LLM_API_KEY."}
    if failures >= MODEL_FAILURES and model["at"] - model["since"] >= MODEL_FAILING_SECONDS:
        return {"model": f"Модель не отвечает: {failures} ошибок подряд, последняя — {code or model.get('error')}. "
                         "Клиенты могут ждать ответа. Попытки продолжаются."}
    return {}


def check_balance(state: dict, now: float) -> dict[str, str]:
    base, key = os.environ.get("LLM_BASE_URL") or "", os.environ.get("LLM_API_KEY")
    if "openrouter.ai" not in base or not key:
        return {}
    memory = state.setdefault("balance", {})
    if now - memory.get("at", 0) >= BALANCE_EVERY_SECONDS:
        try:
            data = _get(base.rstrip("/") + "/credits", {"Authorization": f"Bearer {key}"})["data"]
            memory.update(at=now, left=data["total_credits"] - data["total_usage"])
        except Exception as exc:        # noqa: BLE001 — не узнали сейчас, узнаем через минуту; если модель и правда лежит, скажет check_model
            logger.warning("balance check failed: %s", type(exc).__name__)
    left = memory.get("left")
    if left is None:
        return {}
    if left <= BALANCE_EMPTY_USD:
        return {"money": f"Закончились деньги на модели: осталось ${max(left, 0):.2f}. Боты вот-вот перестанут отвечать клиентам "
                         "или уже перестали. Пополните баланс OpenRouter."}
    if left < _low_usd():
        return {"money_low": f"Заканчиваются деньги на модели: осталось ${left:.2f}. Пополните баланс OpenRouter."}
    return {}


def check_database(personas: list[str], now: float) -> dict[str, str]:
    """База читается, и клиенты не ждут ответа слишком долго. Кто именно ждёт, не пишем: это видно в карточках."""
    try:
        with closing(sqlite3.connect(f"{db.DB_PATH.resolve().as_uri()}?mode=ro", uri=True, timeout=TIMEOUT)) as conn:
            conn.execute("SELECT 1 FROM orders LIMIT 1").fetchall()
            waiting = 0
            for persona in personas:
                waiting += conn.execute(
                    "SELECT COUNT(DISTINCT w.chat_id) FROM ("
                    "SELECT chat_id, created_at FROM events WHERE persona=:persona AND closed_at IS NULL UNION ALL "
                    "SELECT chat_id, created_at FROM outgoing WHERE persona=:persona AND sent_at IS NULL AND dropped_at IS NULL) w "
                    "LEFT JOIN sessions s ON s.persona=:persona AND s.chat_id=w.chat_id "
                    "WHERE COALESCE(s.paused, 0)=0 AND w.created_at BETWEEN :oldest AND :newest",
                    {"persona": persona, "oldest": now - STUCK_MAX_SECONDS, "newest": now - STUCK_SECONDS}).fetchone()[0]
    except sqlite3.Error as exc:
        return {"database": f"База заказов не читается ({type(exc).__name__}). Боты не могут работать, нужна помощь разработчика."}
    if waiting:
        return {"stuck": f"Клиенты ждут ответа дольше {STUCK_SECONDS // 60} минут, чатов: {waiting}. "
                         "Проверьте переписку и при необходимости ответьте сами."}
    return {}


def check_disk() -> dict[str, str]:
    free = shutil.disk_usage(db.DB_PATH.parent).free
    if free >= DISK_FREE_BYTES:
        return {}
    return {"disk": f"На сервере заканчивается место: свободно {free // 1024 ** 2} МБ. Когда оно кончится, боты перестанут работать."}


def check_backups(state: dict, now: float) -> dict[str, str]:
    folder, since = Path(os.environ.get("BACKUP_DIR") or "/var/backups/avtorskaya-bots"), state.setdefault("backups_since", now)
    late = []
    for pattern, limit in BACKUP_LATE_SECONDS.items():
        newest = max((f.stat().st_mtime for f in folder.glob(pattern)), default=0)
        if now - max(newest, since) > limit:
            late.append("базы заказов" if pattern.startswith("db/") else "ночные полные")
    if not late:
        return {}
    return {"backup": f"Не делаются резервные копии: {', '.join(late)}. Боты работают, но при поломке сервера данные можно потерять.\n"
                      "На сервере: journalctl -u 'bots-backup@*' -n 50"}


def admin_ids() -> list[int]:
    ids = {int(x) for x in (os.environ.get("ADMIN_TELEGRAM_IDS") or "").split(",") if x.strip()}
    try:
        with closing(sqlite3.connect(f"{db.DB_PATH.resolve().as_uri()}?mode=ro", uri=True, timeout=TIMEOUT)) as conn:
            ids |= {r[0] for r in conn.execute("SELECT telegram_id FROM staff WHERE role='admin'")}
    except sqlite3.Error:
        pass        # база сломана: пишем хотя бы тем, кто в .env
    return sorted(ids)


def send(text: str) -> bool:
    """True — дошло хотя бы одному админу. Адрес содержит токен бота: в лог он попадать не должен."""
    url, sent = f"https://api.telegram.org/bot{os.environ['CONTROL_BOT_TOKEN']}/sendMessage", False
    for admin_id in admin_ids():
        try:
            _get(url, {"Content-Type": "application/json"}, json.dumps({"chat_id": admin_id, "text": text}).encode())
            sent = True
        except (OSError, ValueError, http.client.HTTPException) as exc:
            logger.warning("alert was not delivered to an admin: %s", getattr(exc, "code", None) or type(exc).__name__)
    return sent


def _clock(at: float) -> str:
    return time.strftime("%d.%m %H:%M", time.localtime(at))


def report(problems: dict[str, str], state: dict, now: float) -> bool:
    """Новая беда — сразу, дальше напоминания всё реже, починилось — тоже скажем. False — сообщение не ушло, повторим через минуту."""
    open_ = state.setdefault("open", {})
    for key, text in problems.items():
        known = open_.get(key)
        calm = key in ("money_low", "backup") or key.startswith("crash:")
        if known:
            gap = REPEAT_CALM_SECONDS if calm else REPEAT_SECONDS[min(known["sent"], len(REPEAT_SECONDS)) - 1]
            if now - known["last"] < gap:
                continue
        head = "⚠️ ВНИМАНИЕ" if calm else "🚨 СРОЧНО"
        tail = f"\n\nПроблема с {_clock(known['since'])}, напоминание #{known['sent']}." if known else ""
        if send(f"{head}\n{text}{tail}"):
            open_[key] = {"since": known["since"] if known else now, "last": now, "sent": (known["sent"] if known else 0) + 1,
                          "text": text}
        else:
            return False        # Telegram не отвечает: остальное тоже не дойдёт
    for key in [k for k in open_ if k not in problems]:
        quiet = key.startswith("crash:") or key == "money_low" and "money" in problems or (
            key == "model" and _read("model").get("failures"))      # падение просто забылось; стало хуже; удачного вызова не было
        if quiet or send(f"✅ Решено: {open_[key]['text'].splitlines()[0]}\nПроблема была с {_clock(open_[key]['since'])}."):
            del open_[key]
        else:
            return False
    return True


def run(now: float | None = None) -> bool:
    now, state = now or time.time(), _read("watchdog")
    problems, broken = {}, False
    last = state.get("ran")
    if last and now - last > DOWNTIME_SECONDS and not state.get("downtime"):
        state["downtime"] = [last, now]
        state["units"] = {}         # счёт заново: пока сервер лежал, боты и не могли отмечаться, а копии — делаться
        state.pop("backups_since", None)
    if state.get("downtime") and send("⚠️ ВНИМАНИЕ\nСервер не работал с {} до {}. Сейчас снова включён.".format(
            *map(_clock, state["downtime"]))):
        del state["downtime"]
    checks = (lambda: check_units(state, now), check_disk, lambda: check_backups(state, now), lambda: check_balance(state, now), lambda: check_model(state, now))
    for check in checks:
        try:
            problems = {**problems, **check()}
        except Exception:           # noqa: BLE001 — сломанная проверка не мешает остальным
            logger.exception("watchdog check failed")
            broken = True
    down = {key.split(":")[1] for key in problems if key.startswith("unit:")}
    problems.update(check_database([p for p in state.get("units", {}) if p != "control" and p not in down], now))
    if broken:
        problems["watchdog"] = "Сторож не смог проверить часть системы, другие тревоги могут не прийти. Нужна помощь разработчика."
    delivered = report(problems, state, now)
    state["ran"] = now
    health._write("watchdog", state)
    return delivered


def ping() -> None:
    """Отметка для внешнего сервиса. Ничего о заказах и клиентах не передаём."""
    url = os.environ.get("WATCHDOG_PING_URL")
    if url:
        try:
            _get(url)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            logger.warning("outside ping failed: %s", type(exc).__name__)


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if "--test" in sys.argv:
        return 0 if send("✅ Проверка связи: срочные сообщения о сбоях будут приходить сюда.") else 1
    delivered = run()
    if delivered:           # тревога не ушла — пусть её поднимет внешний сервис
        ping()
    return 0 if delivered else 1


if __name__ == "__main__":
    sys.exit(main())
