"""Офлайн-тесты выбора параметров запроса к модели под провайдера (bot/ai_client.py).

Провайдер задаётся настройками LLM_* (KIMI_* — прежние имена, работают как запасные):
Moonshot напрямую, OpenRouter, DashScope. Сети нет — клиент OpenAI подменён.

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from openai import BadRequestError, NotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import ai_client, health, usage  # noqa: E402

OPENROUTER = "https://openrouter.ai/api/v1"
MOONSHOT = "https://api.moonshot.ai/v1"

_LLM_VARS = ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_REASONING", "LLM_PROVIDER_ORDER", "LLM_VISION_MODEL",
             "KIMI_API_KEY", "KIMI_BASE_URL", "KIMI_MODEL", "KIMI_REASONING_EFFORT")


def clean_env(**values):
    """Только заданные LLM_*/KIMI_*, остальное из окружения (в том числе из .env) вычищено."""
    env = {k: v for k, v in os.environ.items() if k not in _LLM_VARS}
    env.update(values)
    return mock.patch.dict(os.environ, env, clear=True)


def api_error(cls, status):
    request = httpx.Request("POST", "http://example.invalid/v1/chat/completions")
    return cls("nope", response=httpx.Response(status, request=request), body=None)


class ExtraParams(unittest.TestCase):
    def test_moonshot_kimi_k3_keeps_reasoning_effort_and_defaults_to_max(self):
        with clean_env(LLM_BASE_URL=MOONSHOT):
            self.assertEqual(ai_client._extra_params("kimi-k3"), {"extra_body": {"reasoning_effort": "max"}})
        with clean_env(KIMI_BASE_URL=MOONSHOT, KIMI_REASONING_EFFORT="low"):
            self.assertEqual(ai_client._extra_params("kimi-k3"), {"extra_body": {"reasoning_effort": "low"}})

    def test_moonshot_other_models_get_no_extra_params(self):
        with clean_env(LLM_BASE_URL=MOONSHOT):
            self.assertEqual(ai_client._extra_params("kimi-k2.6"), {})

    def test_openrouter_reports_cost_and_turns_reasoning_off(self):
        with clean_env(LLM_BASE_URL=OPENROUTER, LLM_REASONING="off"):
            self.assertEqual(
                ai_client._extra_params("qwen/qwen3.7-plus"),
                {"extra_body": {"reasoning": {"enabled": False}, "usage": {"include": True}}},
            )

    def test_openrouter_effort_levels_and_unset(self):
        with clean_env(LLM_BASE_URL=OPENROUTER, LLM_REASONING="HIGH"):
            self.assertEqual(ai_client._extra_params("m")["extra_body"]["reasoning"], {"effort": "high"})
        with clean_env(LLM_BASE_URL=OPENROUTER):
            self.assertNotIn("reasoning", ai_client._extra_params("m")["extra_body"])
        with clean_env(LLM_BASE_URL=OPENROUTER, LLM_REASONING="bogus"):
            self.assertNotIn("reasoning", ai_client._extra_params("m")["extra_body"])

    def test_openrouter_require_parameters_only_when_a_tool_is_forced(self):
        with clean_env(LLM_BASE_URL=OPENROUTER):
            self.assertNotIn("provider", ai_client._extra_params("m")["extra_body"])
            self.assertEqual(ai_client._extra_params("m", "required")["extra_body"]["provider"],
                             {"require_parameters": True})

    def test_openrouter_provider_order_is_pinned(self):
        with clean_env(LLM_BASE_URL=OPENROUTER, LLM_PROVIDER_ORDER="alibaba, together"):
            self.assertEqual(ai_client._extra_params("m")["extra_body"]["provider"],
                             {"order": ["alibaba", "together"]})
            self.assertEqual(ai_client._extra_params("m", "required")["extra_body"]["provider"],
                             {"order": ["alibaba", "together"], "require_parameters": True})

    def test_legacy_kimi_names_still_select_provider_and_model(self):
        with clean_env(KIMI_BASE_URL=OPENROUTER, KIMI_MODEL="moonshotai/kimi-k3", KIMI_API_KEY="k"):
            self.assertTrue(ai_client._is_openrouter())
            self.assertEqual(ai_client._model(), "moonshotai/kimi-k3")
        with clean_env(KIMI_MODEL="old", LLM_MODEL="new"):
            self.assertEqual(ai_client._model(), "new", "LLM_* важнее KIMI_*")
        with clean_env():
            self.assertEqual((ai_client._base_url(), ai_client._model()), (ai_client.DEFAULT_BASE_URL, ai_client.DEFAULT_MODEL))


class ChatFallback(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._orig_client, self._orig_record = ai_client._client_cache, usage.record
        usage.record = lambda *a, **k: None
        self.outcomes = []

        def create(**kwargs):
            self.calls.append(kwargs)
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        ai_client._client_cache = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        signs = mock.patch.object(health, "_write")        # признаки жизни для сторожа — не в настоящую папку data
        signs.start()
        self.addCleanup(signs.stop)

    def tearDown(self):
        ai_client._client_cache, usage.record = self._orig_client, self._orig_record

    def test_openrouter_404_on_required_retries_without_tool_choice_and_require_parameters(self):
        self.outcomes = [api_error(NotFoundError, 404), "ok-response"]
        with clean_env(LLM_BASE_URL=OPENROUTER, LLM_MODEL="qwen/qwen3.7-plus", LLM_REASONING="off"):
            result = ai_client.chat([{"role": "user", "content": "hi"}], [], tool_choice="required")
        self.assertEqual(result, "ok-response")
        first, second = self.calls
        self.assertEqual(first["tool_choice"], "required")
        self.assertTrue(first["extra_body"]["provider"]["require_parameters"])
        self.assertNotIn("tool_choice", second)
        self.assertNotIn("provider", second["extra_body"])
        self.assertEqual(second["extra_body"]["reasoning"], {"enabled": False}, "остальные параметры сохраняются")

    def test_bad_request_on_required_retries_once(self):
        self.outcomes = [api_error(BadRequestError, 400), "ok-response"]
        with clean_env(LLM_BASE_URL=MOONSHOT, LLM_MODEL="kimi-k2.6"):
            self.assertEqual(ai_client.chat([], [], tool_choice="required"), "ok-response")
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("tool_choice", self.calls[1])

    def test_purpose_label_reaches_the_usage_log(self):
        seen = []
        usage.record = lambda response, purpose, *a, **k: seen.append(purpose)
        self.outcomes = ["r1", "r2"]
        with clean_env(LLM_BASE_URL=MOONSHOT, LLM_MODEL="kimi-k3"):
            ai_client.chat([], [])
            ai_client.chat([], [], purpose="extract")
        self.assertEqual(seen, ["chat", "extract"], "по умолчанию — прежняя метка chat")

    def test_error_without_forced_tool_is_not_swallowed(self):
        self.outcomes = [api_error(NotFoundError, 404)]
        with clean_env(LLM_BASE_URL=OPENROUTER, LLM_MODEL="m"):
            with self.assertRaises(NotFoundError):
                ai_client.chat([], [])
        self.assertEqual(len(self.calls), 1)

    def test_missing_key_raises_keyerror_naming_the_new_setting(self):
        ai_client._client_cache = None
        with clean_env():
            with self.assertRaises(KeyError) as ctx:
                ai_client.get_client()
        self.assertIn("LLM_API_KEY", str(ctx.exception))


class ReportedCost(unittest.TestCase):
    def test_openrouter_cost_wins_over_own_estimate(self):
        import json
        import tempfile
        orig = usage.USAGE_LOG_PATH
        with tempfile.TemporaryDirectory() as tmp:
            usage.USAGE_LOG_PATH = Path(tmp) / "usage.jsonl"
            try:
                raw = {"prompt_tokens": 1000, "completion_tokens": 200, "cost": 0.00123}
                response = SimpleNamespace(usage=SimpleNamespace(model_dump=lambda: raw), choices=[])
                usage.record(response, "chat", "qwen/qwen3.7-plus", 0.0)
                with_cost = json.loads(usage.USAGE_LOG_PATH.read_text(encoding="utf-8").splitlines()[0])
                raw2 = {"prompt_tokens": 1000, "completion_tokens": 200}
                response2 = SimpleNamespace(usage=SimpleNamespace(model_dump=lambda: raw2), choices=[])
                usage.record(response2, "chat", "kimi-k3", 0.0)
                estimated = json.loads(usage.USAGE_LOG_PATH.read_text(encoding="utf-8").splitlines()[1])
            finally:
                usage.USAGE_LOG_PATH = orig
        self.assertEqual(with_cost["cost_usd"], 0.00123)
        self.assertGreater(estimated["cost_usd"], 0, "без usage.cost — прежняя оценка по таблице цен kimi-k3")


if __name__ == "__main__":
    unittest.main()
