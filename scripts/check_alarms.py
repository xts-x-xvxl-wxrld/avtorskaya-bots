"""Проверка тревог после обновления сервера (issues.md #131): последний шаг каждого деплоя.

    sudo -u bots .venv/bin/python scripts/check_alarms.py

1. Учения: каждая беда из bot/watchdog.py разыгрывается во временной папке с установленным сейчас кодом. Боты не останавливаются,
   настоящая база не открывается, тревоги никому не уходят: проверяем, что нужная появилась, а потом пришло «Решено».
2. Настоящий сервер: сторож сам запускается по таймеру, видит ботов и баланс, внешний сервис принимает отметку.
3. Каждому админу одно сообщение без звука с итогом: заодно видно, что тревоги могут до них дойти.

Код выхода 0 — всё в порядке, 1 — что-то не прошло. Там, где нет systemd (компьютер разработчика), идут только учения.
"""
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from bot import db, health, watchdog  # noqa: E402

FAKE_ENV = {"ADMIN_TELEGRAM_IDS": "1", "CONTROL_BOT_TOKEN": "DRILL", "LLM_BASE_URL": "https://openrouter.ai/api/v1",
            "LLM_API_KEY": "DRILL", "WATCHDOG_PING_URL": "https://ping.invalid/drill", "BALANCE_ALERT_USD": ""}
WAIT_FOR_WATCHDOG = 130             # таймер запускает сторожа примерно раз в минуту
BALANCE_FRESH_SECONDS = 1800


class World:
    """Выдуманный исправный сервер. Время идёт только по команде, сеть, systemd и диск подменены, база временная."""

    def __init__(self, folder: Path):
        self.now, self.left, self.free, self.online = time.time(), 10.0, 10 * 1024 ** 3, True
        self.units = {name: {"active": True, "restarts": 0} for name in ("irina", "control")}
        self.alive, self.copying, self.model_error, self.sent, self.pings = set(self.units), True, None, [], 0
        self.backups = folder / "backups"
        (self.backups / "db").mkdir(parents=True)

    def get(self, url, headers=None, data=None):
        if "/credits" in url:
            return {"data": {"total_credits": 20, "total_usage": 20 - self.left}}
        if url == FAKE_ENV["WATCHDOG_PING_URL"]:
            self.pings += 1
            return {}
        if "/sendMessage" not in url:
            raise AssertionError("unexpected address in a drill")
        if not self.online:
            raise urllib.error.URLError("drill")
        self.sent.append(json.loads(data)["text"])
        return {"ok": True}

    def step(self, seconds: int = 60) -> list[str]:
        """Прошло seconds, сторож проверил один раз; возвращает его сообщения."""
        before = len(self.sent)
        self.now += seconds
        for name in self.alive:
            health.beat(name, SimpleNamespace(is_connected=lambda: True))
        if self.copying:
            for name in ("db/bot-drill.db.gz", "bots-drill.tar.gz"):
                (self.backups / name).touch()
                os.utime(self.backups / name, (self.now, self.now))
        if self.model_error:
            error = Exception("drill")
            error.status_code = self.model_error
            health.model_failed(error)
        watchdog.run(self.now)
        return self.sent[before:]

    def until(self, steps: int, seconds: int = 60) -> list[str]:
        for _ in range(steps):
            if texts := self.step(seconds):
                return texts
        return []


def _set(**values):
    return lambda world: vars(world).update(values)


def _unit(name: str, **values):
    return lambda world: world.units[name].update(values)


def _model(code: int | None):
    def change(world):
        world.model_error = code
        if code is None:
            health.model_ok()
    return change


def _client_waits(table: str):
    def change(world):
        columns, values = ("kind", "'message'") if table == "events" else ("text, send_id", "'x', 1")
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute(f"INSERT INTO {table} (persona, chat_id, {columns}, created_at) VALUES ('irina', 1, {values}, ?)", (world.now,))
    return change


def _answered(table: str, column: str):
    def change(world):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute(f"UPDATE {table} SET {column}=?", (world.now,))
    return change


def _break_database(_world):
    db.DB_PATH.rename(db.DB_PATH.with_suffix(".good"))
    db.DB_PATH.write_bytes(b"not a database " * 1000)


def _repair_database(_world):
    db.DB_PATH.with_suffix(".good").replace(db.DB_PATH)


# название, беда в watchdog, как сломать, как починить, что должно быть в тревоге, за сколько проверок и через сколько секунд каждая
DRILLS = (
    ("Ирина остановилась", "unit", _unit("irina", active=False), _unit("irina", active=True), "🚨 СРОЧНО\nИрина: бот не запущен", 3, 60),
    ("бот команды остановился", "unit", _unit("control", active=False), _unit("control", active=True),
     "🚨 СРОЧНО\nБот команды: бот не запущен", 3, 60),
    ("бот завис", "unit", _set(alive={"control"}), _set(alive={"irina", "control"}), "🚨 СРОЧНО\nИрина: бот запущен, но", 14, 60),
    ("бот упал и перезапустился", "crash", _unit("irina", restarts=1), None, "⚠️ ВНИМАНИЕ\nИрина: бот упал", 2, 60),
    ("деньги заканчиваются", "money_low", _set(left=1.5), _set(left=10.0), "⚠️ ВНИМАНИЕ\nЗаканчиваются деньги", 12, 60),
    ("деньги закончились", "money", _set(left=0.0), _set(left=10.0), "🚨 СРОЧНО\nЗакончились деньги", 12, 60),
    ("модель отказала из-за денег", "money", _model(402), _model(None), "🚨 СРОЧНО\nЗакончились деньги", 2, 60),
    ("модель не принимает ключ", "model", _model(401), _model(None), "🚨 СРОЧНО\nМодель не принимает ключ", 2, 60),
    ("модель не отвечает", "model", _model(503), _model(None), "🚨 СРОЧНО\nМодель не отвечает", 8, 60),
    ("клиент ждёт ответа", "stuck", _client_waits("events"), _answered("events", "closed_at"), "🚨 СРОЧНО\nКлиенты ждут ответа", 22, 60),
    ("ответ клиенту не отправляется", "stuck", _client_waits("outgoing"), _answered("outgoing", "sent_at"),
     "🚨 СРОЧНО\nКлиенты ждут ответа", 22, 60),
    ("база не читается", "database", _break_database, _repair_database, "🚨 СРОЧНО\nБаза заказов не читается", 2, 60),
    ("мало места на диске", "disk", _set(free=300 * 1024 ** 2), _set(free=10 * 1024 ** 3), "🚨 СРОЧНО\nНа сервере заканчивается место", 2, 60),
    ("не делаются копии базы", "backup", _set(copying=False), _set(copying=True), "Не делаются резервные копии: базы заказов.", 65, 60),
    ("сторож сломался", "watchdog", _set(units=None), None, "🚨 СРОЧНО\nСторож не смог проверить", 2, 60),
)


def _expect(condition: bool, what: str) -> None:
    if not condition:
        raise AssertionError(what)


def _drill(world: World, key: str, break_it, fix_it, expected: str, steps: int, seconds: int) -> None:
    _expect(not world.step() and not world.step(), "тревога на исправном сервере")
    break_it(world)
    texts = world.until(steps, seconds)
    _expect(bool(texts), "тревога не пришла")
    _expect(len(texts) == 1 and expected in texts[0], "пришла не та тревога")
    _expect([k.split(":")[0] for k in watchdog._read("watchdog")["open"]] == [key], "записана не та беда")
    if fix_it:
        fix_it(world)
        texts = world.until(12)
        _expect(len(texts) == 1 and texts[0].startswith("✅ Решено"), "не пришло «Решено»")


def _drill_night_backup(world: World) -> None:
    world.step()
    world.copying = False
    texts = []
    for _ in range(31 * 15):            # 31 час шагами по 4 минуты
        world.now += 180
        (world.backups / "db" / "bot-drill.db.gz").touch()
        os.utime(world.backups / "db" / "bot-drill.db.gz", (world.now + 60, world.now + 60))
        texts += world.step()
    _expect(len(texts) == 1 and "Не делаются резервные копии: ночные полные." in texts[0], "тревога не пришла")


def _drill_server_off(world: World) -> None:
    world.step()
    texts = world.step(3600)
    _expect(len(texts) == 1 and "Сервер не работал с" in texts[0], "сообщение не пришло")
    _expect(not world.until(5), "сообщение повторилось")


def _drill_telegram_off(world: World) -> None:
    """Тревога не дошла — отметки нет, и тревогу поднимет внешний сервис; связь вернулась — тревога доходит."""
    def main() -> int:
        world.now += 60
        with mock.patch.object(sys, "argv", ["watchdog"]), mock.patch("dotenv.load_dotenv"), \
                mock.patch.object(watchdog.time, "time", lambda: world.now):
            return watchdog.main()
    _expect((main(), world.pings) == (0, 1), "нет отметки, хотя всё исправно")
    world.left, world.online = 0.0, False
    world.now += watchdog.BALANCE_EVERY_SECONDS - 60
    with mock.patch.object(watchdog, "DOWNTIME_SECONDS", 10 ** 9):
        _expect((main(), world.pings) == (1, 1), "отметка ушла, хотя тревога не дошла")
        world.online = True
        _expect((main(), world.pings) == (0, 2) and len(world.sent) == 1, "тревога не дошла после возвращения связи")


SPECIAL_DRILLS = (("не делаются ночные копии", _drill_night_backup), ("сервер был выключен", _drill_server_off),
                  ("Telegram не принимает тревогу", _drill_telegram_off))


def _run_drill(action) -> str:
    """Пустая строка — прошло, иначе что не так."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        world = World(Path(temp))

        def unit_states():
            if world.units is None:
                raise OSError("drill")
            return {name: dict(unit) for name, unit in world.units.items()}
        patches = (mock.patch.object(db, "DB_PATH", Path(temp) / "bot.db"),
                   mock.patch.dict(os.environ, {**FAKE_ENV, "BACKUP_DIR": str(world.backups)}), mock.patch.dict(health._model, clear=True),
                   mock.patch.object(health, "time", SimpleNamespace(time=lambda: world.now)),
                   mock.patch.object(watchdog, "unit_states", unit_states), mock.patch.object(watchdog, "_get", world.get),
                   mock.patch.object(watchdog.shutil, "disk_usage", lambda _: SimpleNamespace(free=world.free)))
        started = []
        try:
            for patch in patches:
                patch.start()
                started.append(patch)
            db.list_staff()             # создаёт таблицы во временной базе
            action(world)
        except AssertionError as exc:
            return str(exc)
        except Exception as exc:        # noqa: BLE001 — сломанные учения это тоже непройденная проверка
            return f"ошибка {type(exc).__name__}"
        finally:
            for patch in reversed(started):
                patch.stop()
    return ""


def run_drills() -> dict[str, str]:
    """{название: что не так}, пустая строка — прошло."""
    results, disabled = {}, logging.root.manager.disable
    logging.disable(logging.CRITICAL)       # разыгранные сбои не должны выглядеть в журнале настоящими
    try:
        for name, *drill in DRILLS:
            results[f"тревога «{name}»"] = _run_drill(lambda world, drill=drill: _drill(world, *drill))
        for name, action in SPECIAL_DRILLS:
            results[f"тревога «{name}»"] = _run_drill(action)
    finally:
        logging.disable(disabled)
    return results


def _bots_running() -> str:
    states = watchdog.unit_states()
    stopped = [watchdog.UNITS[name] for name, unit in states.items() if not unit["active"]]
    return "не нашлось ни одного включённого бота" if not states else f"не запущены: {', '.join(stopped)}" if stopped else ""


def _watchdog_running() -> str:
    """Ждём, пока сторож сам запустится по таймеру уже с новым кодом."""
    started = time.time()
    while time.time() - started < WAIT_FOR_WATCHDOG:
        state = watchdog._read("watchdog")
        if state.get("ran", 0) > started:
            return "сторож не может проверить часть системы" if "watchdog" in state.get("open", {}) else ""
        time.sleep(3)
    return "сторож не запускается по таймеру (systemctl status bots-watchdog.timer)"


def _balance_known() -> str:
    if "openrouter.ai" not in (os.environ.get("LLM_BASE_URL") or ""):
        return ""
    fresh = time.time() - watchdog._read("watchdog").get("balance", {}).get("at", 0) < BALANCE_FRESH_SECONDS
    return "" if fresh else "сторож не может узнать баланс"


def _outside_ping() -> str:
    url = os.environ.get("WATCHDOG_PING_URL")
    if not url:
        return "не задан WATCHDOG_PING_URL: о выключенном сервере никто не узнает"
    try:
        with urllib.request.urlopen(url, timeout=watchdog.TIMEOUT) as response:
            answer = response.read(200).decode("utf-8", "replace").strip()
    except (OSError, ValueError) as exc:        # адрес — ключ к проверке, в вывод он попадать не должен
        return f"внешний сервис не принял отметку: {getattr(exc, 'code', None) or type(exc).__name__}"
    return "" if answer == "OK" else "внешний сервис не узнал адрес отметки"       # неизвестный адрес: «OK (not found)»


SERVER_CHECKS = (("боты запущены", _bots_running), ("сторож работает по таймеру", _watchdog_running),
                 ("баланс моделей виден", _balance_known), ("внешний сигнал", _outside_ping))


def run_server_checks() -> dict[str, str]:
    results = {}
    for name, check in SERVER_CHECKS:
        try:
            results[name] = check()
        except Exception as exc:        # noqa: BLE001
            results[name] = f"ошибка {type(exc).__name__}"
    return results


def tell_admins(results: dict[str, str]) -> str:
    """Каждому админу отдельно: watchdog.send доволен и одним доставленным, а здесь должны дойти все."""
    failed = [f"• {name}: {problem}" for name, problem in results.items() if problem]
    text = ("⚠️ ВНИМАНИЕ\nПосле обновления проверка тревог не прошла, часть сообщений о сбоях может не прийти:\n" + "\n".join(failed)
            if failed else "✅ Обновление установлено, тревоги проверены.")
    real_get, admins = watchdog._get, watchdog.admin_ids()

    def quiet_get(url, headers=None, data=None):
        return real_get(url, headers, json.dumps({**json.loads(data), "disable_notification": not failed}).encode())
    missed = 0
    for admin in admins:
        with mock.patch.object(watchdog, "admin_ids", lambda admin=admin: [admin]), mock.patch.object(watchdog, "_get", quiet_get):
            missed += not watchdog.send(text)
    return "нет ни одного админа" if not admins else f"не дошло до {missed} из {len(admins)}" if missed else ""


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
    results = run_drills()
    if shutil.which("systemctl"):
        results.update(run_server_checks())
        results["сообщение админам"] = tell_admins(results)
    else:
        print("systemd нет: только учения, админам ничего не отправлено")
    for name, problem in results.items():
        print(f"{'НЕ ПРОШЛО' if problem else 'ок':<10}{name}{': ' + problem if problem else ''}")
    failed = sum(map(bool, results.values()))
    print(f"\nПройдено {len(results) - failed} из {len(results)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
