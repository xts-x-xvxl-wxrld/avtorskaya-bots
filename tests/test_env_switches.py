"""Переключатели agent (COLLECT_HANDLER, MESSAGE_INTENT, ROUTER_NEW_ORDERS…) читаются при импорте agent,
поэтому .env должен загружаться раньше (issues.md #61): userbot и control_bot импортировали agent до
load_dotenv, и COLLECT_HANDLER=on в .env на сервере не действовал.

Проверка в отдельном процессе: load_dotenv подменён — «.env» выставляет переключатели, реального файла нет.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PROBE = """
import os, dotenv
def fake_load_dotenv(*a, **k):
    os.environ["COLLECT_HANDLER"] = "on"
    os.environ["MESSAGE_INTENT"] = "off"
    return True
dotenv.load_dotenv = fake_load_dotenv
import importlib
importlib.import_module("bot.{module}")
from bot import agent
print(agent.COLLECT_HANDLER, agent.MESSAGE_INTENT)
"""


class EnvLoadedBeforeAgent(unittest.TestCase):
    def probe(self, module: str) -> str:
        env = {k: v for k, v in os.environ.items()
               if k not in ("COLLECT_HANDLER", "MESSAGE_INTENT", "ROUTER_NEW_ORDERS")}
        out = subprocess.run([sys.executable, "-c", PROBE.format(module=module)], cwd=ROOT, env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return out.stdout.strip().splitlines()[-1]

    def test_userbot_switches_come_from_env(self):
        self.assertEqual(self.probe("userbot"), "True False")

    def test_control_bot_switches_come_from_env(self):
        self.assertEqual(self.probe("control_bot"), "True False")


if __name__ == "__main__":
    unittest.main()
