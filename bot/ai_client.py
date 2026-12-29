import base64
import json
import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from openai import BadRequestError, NotFoundError, OpenAI

from . import health, usage

logger = logging.getLogger(__name__)

_client_cache: OpenAI | None = None
_client_lock = threading.Lock()   # chat() вызывается из потоков (см. agent._chat_with_rate_limit_retry)

DEFAULT_BASE_URL = "https://api.moonshot.ai/v1"
DEFAULT_MODEL = "kimi-k3"


def _setting(name: str, legacy: str | None = None, default: str | None = None) -> str | None:
    """LLM_* — общие имена настроек для любого OpenAI-совместимого провайдера (Moonshot
    напрямую, OpenRouter, DashScope); KIMI_* — прежние имена, продолжают работать, если
    LLM_* не заданы."""
    return os.environ.get(name) or (os.environ.get(legacy) if legacy else None) or default


def _base_url() -> str:
    return _setting("LLM_BASE_URL", "KIMI_BASE_URL", DEFAULT_BASE_URL)


def _model() -> str:
    return _setting("LLM_MODEL", "KIMI_MODEL", DEFAULT_MODEL)


def _is_openrouter() -> bool:
    return "openrouter.ai" in _base_url()


def get_client() -> OpenAI:
    global _client_cache
    with _client_lock:
        if _client_cache is None:
            api_key = _setting("LLM_API_KEY", "KIMI_API_KEY")
            if not api_key:
                raise KeyError("LLM_API_KEY")
            _client_cache = OpenAI(
                api_key=api_key,
                base_url=_base_url(),
                # SDK-шные авторетраи на 429 ждут доли секунды между попытками —
                # бесполезно против лимита вида "N запросов в минуту" (см. живой
                # тест issues.md #16, аккаунт упирался в лимит 3 RPM) и просто
                # сжигают попытки впустую. Ретраим сами, с паузами на уровне
                # реального окна лимита — см. bot/agent._chat_with_rate_limit_retry.
                max_retries=0,
            )
        return _client_cache


_REASONING_EFFORTS = ("low", "high", "max")
_OPENROUTER_REASONING = ("off", "low", "medium", "high")


def _extra_params(model: str, tool_choice: str | None = None, reasoning: str | None = None,
                  pin_provider: bool = True) -> dict:
    """Параметры запроса, которых нет в стандартном OpenAI API, — под конкретного провайдера.

    Moonshot напрямую, kimi-k3: всегда рассуждает; глубину задаёт top-level поле
    reasoning_effort (low/high/max, дефолт API — max). Задаём его явно, чтобы стоимость и кеш
    не зависели от того, что Moonshot сочтёт дефолтом в будущем. Выбрано max по A/B от
    2026-10-04 (13 сценариев: 12/13 против 11/13 у low) — переопределяется через
    KIMI_REASONING_EFFORT без правки кода. Поле есть только у kimi-k3 (у K2.x вместо него
    параметр thinking). Уровень входит в кешируемый префикс запроса сразу после tools: менять
    его надо везде и сразу, а не по ходу — иначе кеш системного промпта сбрасывается.

    OpenRouter (LLM_BASE_URL содержит openrouter.ai), любая модель:
    - reasoning: LLM_REASONING = off | low | medium | high (пусто — как решит провайдер).
      Для Qwen с tool_choice="required" нужно off: у ряда моделей «required» не работает в
      режиме рассуждения;
    - usage.include — в ответ приходит usage.cost (реальная стоимость вызова в $), см. usage.py;
    - provider: LLM_PROVIDER_ORDER (через запятую) закрепляет провайдера — у каждого свой кеш
      префикса, от скачков между провайдерами кеш не работает. require_parameters ставится
      только на вызов с tool_choice: иначе OpenRouter молча отбрасывает параметр, который
      провайдер не поддерживает, и принуждение к вызову инструмента просто не происходит."""
    body: dict = {}
    if _is_openrouter():
        reasoning = (reasoning or _setting("LLM_REASONING", default="") or "").lower()
        if reasoning == "off":
            body["reasoning"] = {"enabled": False}
        elif reasoning in _OPENROUTER_REASONING:
            body["reasoning"] = {"effort": reasoning}
        elif reasoning:
            logger.warning("LLM_REASONING=%r не из %s — игнорирую", reasoning, _OPENROUTER_REASONING)
        body["usage"] = {"include": True}
        provider: dict = {}
        order = [p.strip() for p in (_setting("LLM_PROVIDER_ORDER", default="") or "").split(",") if p.strip()]
        if order and pin_provider:
            provider["order"] = order
        if tool_choice is not None:
            provider["require_parameters"] = True
        if provider:
            body["provider"] = provider
    elif model.startswith("kimi-k3"):
        effort = os.environ.get("KIMI_REASONING_EFFORT", "max")
        if effort not in _REASONING_EFFORTS:
            logger.warning("KIMI_REASONING_EFFORT=%r не из %s — использую max", effort, _REASONING_EFFORTS)
            effort = "max"
        body["reasoning_effort"] = effort
    return {"extra_body": body} if body else {}


def chat(*args, **kwargs):
    """Вызов модели (см. _chat); удачу и сбой видит сторож (bot/watchdog.py, issues.md #129)."""
    try:
        response = _chat(*args, **kwargs)
    except Exception as exc:
        health.model_failed(exc)
        raise
    health.model_ok()
    return response


def _chat(messages: list[dict], tools: list[dict], tool_choice: str | None = None, meta: dict | None = None,
          purpose: str = "chat", model: str | None = None, reasoning: str | None = None):
    """meta — контекст вызова для учёта токенов (persona, chat_id, turn, ...),
    уходит в строку data/usage.jsonl как есть, см. bot/usage.py. purpose — метка вызова в
    этой строке: "chat" — ответ клиенту, "extract" — фиксация полей заказа (agent._capture_fields).

    tool_choice="required" заставляет модель вызвать какой-нибудь инструмент
    этим же ходом вместо обычного текстового ответа (используется в agent.py,
    когда серверное состояние однозначно говорит, что инструмент нужен — см.
    issues.md #16). Поддерживается не всеми моделями (например, kimi-k2.6 и
    kimi-k2.7-code отвечают ошибкой на "required" — только kimi-k3 её понимает; у
    OpenRouter при require_parameters — 404 «нет провайдера, поддерживающего параметр»),
    поэтому при отказе API тихо повторяем запрос без tool_choice, чтобы бот не падал
    из-за смены модели.

    model / reasoning — другая модель для этого вызова (общий цикл, AGENT_LOOP_MODEL; issues.md #87). Провайдер
    из LLM_PROVIDER_ORDER выбран для основной модели, к другой его не применяем."""
    client = get_client()
    own = model is None
    model = model or _model()
    kwargs = {"model": model, "messages": messages, "tools": tools,
              **_extra_params(model, tool_choice, reasoning, pin_provider=own)}
    if tool_choice is not None:
        kwargs["tool_choice"] = tool_choice
    started = time.monotonic()
    try:
        response = client.chat.completions.create(**kwargs)
    except (BadRequestError, NotFoundError):
        if tool_choice is None:
            raise
        logger.warning(
            "tool_choice=%r отклонён API для модели %s — повторяю запрос без него",
            tool_choice, model,
        )
        del kwargs["tool_choice"]
        kwargs.pop("extra_body", None)
        kwargs.update(_extra_params(model, None, reasoning, pin_provider=own))
        response = client.chat.completions.create(**kwargs)
    usage.record(response, purpose, model, started, meta)
    return response


VOICE_MODEL = "openai/gpt-transcribe"      # из шести проверенных одна не ошиблась в числах и не выдумала слов в шуме (issues.md #132)
VOICE_HINT = "Студент заказывает учебную работу: курсач, курсовая, ВКР, диплом, реферат, методичка, антиплагиат, оригинальность."


def voice_model() -> str:
    """Модель, которая слушает голосовые; "" — выключено. Сама включается только на OpenRouter: у других такой модели нет."""
    model = _setting("LLM_VOICE_MODEL", default=VOICE_MODEL if _is_openrouter() else "").strip()
    return "" if model.lower() == "off" else model


def transcribe(path: str, kind: str, meta: dict | None = None) -> str:
    """Речь в текст. Ошибку отдаёт наверх (bot/voice.py)."""
    model, started = voice_model(), time.monotonic()
    response = get_client().audio.transcriptions.create(
        model=model, file=(f"voice.{kind}", Path(path).read_bytes(), f"audio/{kind}"), language="ru", prompt=VOICE_HINT, timeout=60)
    spent = response.model_dump().get("usage") or {}
    usage.record(SimpleNamespace(usage=SimpleNamespace(model_dump=lambda: spent)), "voice", model, started, meta)
    return response.text


def analyze_payment_screenshot(image_path: str, expected_amount: int, expected_recipient: str) -> dict:
    """Просит модель посмотреть на присланный клиентом скриншот перевода и сверить
    сумму/получателя с ожидаемыми. Это ДОПОЛНИТЕЛЬНАЯ подсказка для админа —
    ничего не блокирует и не подтверждает оплату сама по себе, админ всё равно
    проверяет перевод в банковском приложении (см. control_bot._notify_payment_reviews).
    Нужна модель с картинками на входе (kimi-k3, qwen3.7-plus и др.; LLM_VISION_MODEL
    задаёт для этого отдельную модель) — если модель без vision или запрос не удался,
    возвращает {"error": ...} и остальной флоу продолжается как обычно."""
    try:
        with open(image_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
    except OSError:
        logger.exception("Could not read payment screenshot %s", image_path)
        return {"error": "не удалось прочитать файл скриншота"}

    ext = Path(image_path).suffix.lstrip(".").lower() or "png"
    if ext == "jpg":
        ext = "jpeg"

    prompt = (
        f"Клиент прислал это изображение как подтверждение оплаты. Сегодня {time.strftime('%d.%m.%Y')}. "
        f"Ожидается перевод на сумму {expected_amount} ₽ получателю «{expected_recipient}». "
        "looks_valid = true, если это чек или скриншот завершённого перевода этому получателю. Другая сумма, "
        "незнакомый банк и простое оформление — не причина для false: сумму сверят отдельно. "
        "Посмотри на скриншот и ответь СТРОГО в виде JSON-объекта, без текста вокруг, в формате: "
        '{"amount_seen": <число или null>, "recipient_seen": "<строка или null>", '
        '"looks_valid": <true/false>, "note": "<кратко по-русски, что смущает или подтверждает, если есть>"}'
    )

    raw = ""
    try:
        client = get_client()
        model = _setting("LLM_VISION_MODEL", default=_model())
        started = time.monotonic()
        response = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/{ext};base64,{b64}"}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            **_extra_params(model),
        )
        usage.record(response, "payment_vision", model, started)
        raw = response.choices[0].message.content or "{}"
        # модель часто оборачивает JSON в ```json … ``` (issues.md #100)
        return json.loads(raw[raw.find("{"):raw.rfind("}") + 1] or raw)
    except json.JSONDecodeError:
        logger.warning("Payment screenshot vision reply wasn't valid JSON: %r", raw)
        return {"error": "не удалось разобрать ответ модели по скриншоту"}
    except Exception:
        logger.exception("Payment screenshot vision check failed for %s", image_path)
        return {"error": "автопроверка скриншота не удалась (см. логи)"}
