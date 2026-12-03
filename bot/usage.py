"""Учёт токенов Kimi: каждый вызов модели — одна строка JSON в data/usage.jsonl.

Зачем: до этого response.usage нигде не читался, и было не видно ни сколько
токенов уходит на заказ, ни попадает ли промпт в кеш префикса (cached_tokens),
ни сколько уходит на рассуждения модели (kimi-k3 всегда «думает», а output
стоит в 5 раз дороже input). Отчёт по накопленному — scripts/usage_report.py.

Запись никогда не должна ронять ответ клиенту: любая ошибка здесь только
логируется (см. record).
"""
import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Вызовы модели идут из потоков (agent._chat_with_rate_limit_retry → asyncio.to_thread),
# так что две записи могут случиться одновременно — строки не должны перемешаться.
_write_lock = threading.Lock()


def _append_line(entry: dict) -> None:
    with _write_lock:
        USAGE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(USAGE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

# USAGE_LOG_PATH нужен тестам/экспериментам, чтобы не мешать их вызовы с живой статистикой
USAGE_LOG_PATH = Path(os.environ.get("USAGE_LOG_PATH") or Path(__file__).resolve().parent.parent / "data" / "usage.jsonl")

# Прайс kimi-k3, $ за 1 млн токенов (platform.kimi.ai/docs/pricing/chat, октябрь 2026):
# input — промах кеша, cached — попадание, output — включая рассуждения (по
# документации биллинг reasoning-токенов явно не описан; сверить с реальным
# списанием). Премию за запись в кеш с TTL=1h ($6 вместо $3) тут не учитываем.
PRICE_PER_MTOK = {
    "kimi-k3": {"input": 3.0, "cached": 0.30, "output": 15.0},
}


def _extract(raw: dict) -> dict:
    """Достаёт из сырого usage ключевые числа. Имена полей — по документации
    Kimi (prompt_tokens_details.cached_tokens / cache_write_tokens), плюс
    запасные варианты: у Moonshot исторически cached_tokens лежал на верхнем
    уровне, а reasoning_tokens бывает в completion_tokens_details."""
    prompt_details = raw.get("prompt_tokens_details") or {}
    completion_details = raw.get("completion_tokens_details") or {}
    return {
        "prompt_tokens": raw.get("prompt_tokens") or 0,
        "completion_tokens": raw.get("completion_tokens") or 0,
        "cached_tokens": prompt_details.get("cached_tokens") or raw.get("cached_tokens") or 0,
        "cache_write_tokens": prompt_details.get("cache_write_tokens") or 0,
        "reasoning_tokens": completion_details.get("reasoning_tokens"),
    }


def _cost_usd(model: str, nums: dict) -> float | None:
    price = PRICE_PER_MTOK.get(model)
    if price is None:
        return None
    miss = max(nums["prompt_tokens"] - nums["cached_tokens"], 0)
    return round(
        (miss * price["input"] + nums["cached_tokens"] * price["cached"]
         + nums["completion_tokens"] * price["output"]) / 1_000_000,
        6,
    )


def record_event(event: str, meta: dict | None = None, **fields) -> None:
    """Срабатывание кодовой страховки в agent.py (auto_escalation, admin_word_replaced,
    payment_nudge, narration_nudge, price_guard, ...) — строка с purpose="guard" в том же
    файле. Нужна, чтобы настоящую частоту «молчаливых» пропусков инструмента видеть по живому
    трафику (scripts/usage_report.py), а не гадать по пятёркам прогонов A/B. Как и record(),
    никогда не роняет ответ клиенту."""
    try:
        entry = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "purpose": "guard", "event": event,
                 **(meta or {}), **fields}
        _append_line(entry)
        logger.info("guard event=%s persona=%s chat=%s turn=%s status=%s", event, entry.get("persona"),
                    entry.get("chat_id"), entry.get("turn"), entry.get("status"))
    except Exception:
        logger.exception("Не удалось записать guard-событие (на работу бота это не влияет)")


def record(response, purpose: str, model: str, started_at: float, meta: dict | None = None) -> None:
    """started_at — time.monotonic() до запроса. meta — контекст вызова (persona,
    chat_id, turn, iteration, status, ...), пишется в строку как есть."""
    try:
        usage = getattr(response, "usage", None)
        raw = usage.model_dump() if usage is not None else {}
        nums = _extract(raw)
        finish = None
        choices = getattr(response, "choices", None)
        if choices:
            finish = choices[0].finish_reason
        # OpenRouter (usage.include) отдаёт реальную стоимость вызова в usage.cost — она точнее
        # собственной оценки по PRICE_PER_MTOK и работает для любой модели.
        reported_cost = raw.get("cost")
        entry = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "purpose": purpose,
            "model": model,
            **(meta or {}),
            **nums,
            "cost_usd": reported_cost if isinstance(reported_cost, (int, float)) else _cost_usd(model, nums),
            "latency_s": round(time.monotonic() - started_at, 2),
            "finish_reason": finish,
            # сырой usage целиком — чтобы не потерять поля, про которые мы пока не знаем
            "usage_raw": raw,
        }
        _append_line(entry)
        logger.info(
            "usage purpose=%s persona=%s chat=%s iter=%s prompt=%d cached=%d write=%d completion=%d "
            "reasoning=%s cost=$%s latency=%ss",
            purpose, entry.get("persona"), entry.get("chat_id"), entry.get("iteration"),
            nums["prompt_tokens"], nums["cached_tokens"], nums["cache_write_tokens"],
            nums["completion_tokens"], nums["reasoning_tokens"], entry["cost_usd"], entry["latency_s"],
        )
    except Exception:
        logger.exception("Не удалось записать usage (на работу бота это не влияет)")
