"""Офлайн-тесты учёта: bot/usage.record_event и раздел страховок в scripts/usage_report.py.

Запуск:  python -m unittest discover -s tests -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot import usage  # noqa: E402


def call_row(turn, iteration, cached, prompt=7300, completion=200, persona="irina", chat_id=1, status="collecting"):
    return {"ts": "2026-10-04 12:00:00", "purpose": "chat", "model": "kimi-k3", "persona": persona, "chat_id": chat_id,
            "turn": turn, "iteration": iteration, "status": status, "prompt_tokens": prompt, "cached_tokens": cached,
            "cache_write_tokens": 0, "completion_tokens": completion, "reasoning_tokens": 100, "cost_usd": 0.01,
            "latency_s": 5.0, "finish_reason": "stop", "tool_choice": None, "nudge": False}


def guard_row(event, **kw):
    return {"ts": "2026-10-04 12:00:05", "purpose": "guard", "event": event, "persona": "irina", "chat_id": 1,
            "turn": "t1", "status": "collecting", "snippet": "Передаю ситуацию администратору", **kw}


def run_report(rows, *extra_args):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "usage.jsonl"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "usage_report.py"), "--path", str(path), *extra_args],
                              capture_output=True, text=True, encoding="utf-8", env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
    return proc


class RecordEvent(unittest.TestCase):
    def setUp(self):
        self._orig = usage.USAGE_LOG_PATH
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        usage.USAGE_LOG_PATH = self._orig
        self._tmp.cleanup()

    def test_writes_parsable_guard_row_with_meta(self):
        usage.USAGE_LOG_PATH = Path(self._tmp.name) / "u.jsonl"
        usage.record_event("auto_escalation", {"persona": "irina", "chat_id": 5, "turn": "abc", "status": "quoted"},
                           replaced=True, snippet="текст")
        row = json.loads(usage.USAGE_LOG_PATH.read_text(encoding="utf-8"))
        self.assertEqual((row["purpose"], row["event"], row["persona"], row["chat_id"], row["replaced"], row["snippet"]),
                         ("guard", "auto_escalation", "irina", 5, True, "текст"))

    def test_never_raises_even_if_log_is_unwritable(self):
        usage.USAGE_LOG_PATH = Path(self._tmp.name)       # каталог вместо файла: open() упадёт
        usage.record_event("payment_nudge", {"persona": "irina"})   # не должно бросить

    def test_concurrent_writers_do_not_interleave_lines(self):
        import threading
        usage.USAGE_LOG_PATH = Path(self._tmp.name) / "u.jsonl"
        big = "я" * 2000
        threads = [threading.Thread(target=lambda i=i: [usage.record_event("e", {"n": i}, snippet=big) for _ in range(50)])
                   for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        lines = usage.USAGE_LOG_PATH.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 400)
        for line in lines:
            json.loads(line)       # каждая строка — целый JSON


class ReportGuardSection(unittest.TestCase):
    def test_guard_rows_do_not_pollute_token_totals_and_are_counted_per_100_turns(self):
        rows = [call_row("t1", 0, 0), call_row("t1", 1, 7168), call_row("t2", 0, 7168),
                guard_row("auto_escalation", replaced=True), guard_row("admin_word_replaced"), guard_row("auto_escalation", replaced=False)]
        proc = run_report(rows)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertIn("calls=   3", out.split("\n")[2], "в токенах только 3 вызова модели, guard-строки не считаются")
        self.assertIn("Срабатывания страховок (ходов с вызовом модели за период: 2)", out)
        self.assertRegex(out, r"auto_escalation\s+2\s+\(100\.0 на 100 ходов\)")
        self.assertRegex(out, r"admin_word_replaced\s+1\s+\(50\.0 на 100 ходов\)")
        self.assertIn("Последние срабатывания", out)

    def test_report_with_only_guard_rows_does_not_crash(self):
        proc = run_report([guard_row("payment_nudge")])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Вызовов модели с учётом токенов за период нет", proc.stdout)
        self.assertIn("payment_nudge", proc.stdout)

    def test_report_without_guard_rows_says_so(self):
        proc = run_report([call_row("t1", 0, 0)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Срабатываний кодовых страховок за период нет", proc.stdout)


if __name__ == "__main__":
    unittest.main()
