"""Признаки жизни для сторожа (bot/watchdog.py, issues.md #129): боты пишут их в data/health/, сторож читает.

Файлы, а не база: сторож должен заметить беду и тогда, когда сломалась сама база. Ошибка записи никогда не мешает боту.
"""
import json
import logging
import os
import threading
import time
from pathlib import Path

from . import db

logger = logging.getLogger(__name__)
_lock = threading.Lock()        # модель зовут из потоков
_model: dict = {}


def folder() -> Path:
    return db.DB_PATH.parent / "health"


def _write(name: str, data: dict) -> None:
    try:
        folder().mkdir(parents=True, exist_ok=True)
        temp = folder() / f".{name}.{os.getpid()}"
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, folder() / f"{name}.json")
    except OSError:
        logger.exception("Could not write health file %s", name)


def beat(name: str, client) -> None:
    """Круг работы прошёл без ошибок, и связь с Telegram есть."""
    if client.is_connected():
        _write(name, {"at": time.time()})


def model_ok() -> None:
    with _lock:
        if _model.get("failures") != 0:        # пишем только перемену: после сбоя или запуска
            _model.clear()
            _model["failures"] = 0
            _write("model", dict(_model))


def model_failed(exc: Exception) -> None:
    with _lock:
        if not _model.get("failures"):
            _model.update(failures=0, since=time.time())
        _model.update(failures=_model["failures"] + 1, at=time.time(), code=getattr(exc, "status_code", None),
                      error=type(exc).__name__)
        _write("model", dict(_model))
