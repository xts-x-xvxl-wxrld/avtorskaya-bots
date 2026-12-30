"""Пояснения, которые Ирина читает по ходу дела, не спорят с её же правилами (issues.md #138).

Правила запрещают ей говорить об исполнителе и о том, что работу кому-то передали, а пояснения к действиям сами так говорили, и слово
уходило клиенту (#105, #127, #137). Здесь каждое пояснение проходит ту же проверку слов, что и её ответ, а каждое действие, которое
пояснение велит вызвать, должно быть в её списке.

Запуск:  python -m unittest discover -s tests -v
"""
import ast
import inspect
import re
import sys
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, client_files, one_loop, outcomes, turn_loop  # noqa: E402
from test_one_loop import COURSE, Harness, act, says  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402

RUSSIAN = re.compile(r"[а-яё]", re.IGNORECASE)
NAME = re.compile(r"\b[a-z]+(?:_[a-z]+)+\b")
# Проверка ответа сама называет запрещённое, чтобы запретить; второе — подпись для модели, которая читает ответ
ABOUT_THE_BAN = ("facts_problem", "text_hints", "check")
# Пояснения прежнего кода, которые доходят до неё через own_tools
OLD_CODE = (agent._loop_save_details, agent._loop_change_details, agent._tool_update_order, agent._tool_request_correction,
            agent._tool_request_prepayment, agent._value_problem)
NOT_FOR_HER = ("order_id", "how_to_name", "other_matter",     # до неё не доходят: заказ она называет номером, вид работы меняет сразу
               "assumed_pages")     # не действие, а поле в ответе


def texts(source: str, only_notes: bool = False):
    """Русские строки кода с именем функции; без описаний функций и записей в журнал."""
    tree = ast.parse(textwrap.dedent(source))
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        skip = {id(c) for n in ast.walk(fn) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) for c in [n.value]}
        skip |= {id(c) for n in ast.walk(fn) if isinstance(n, ast.Call) and "logger" in ast.unparse(n.func) for c in ast.walk(n)}
        for n in ast.walk(fn):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip and RUSSIAN.search(n.value):
                yield fn.name, n.value


def hers():
    for module in (one_loop.Turn, outcomes, client_files):
        for name, text in texts(inspect.getsource(module)):
            if name not in ABOUT_THE_BAN:
                yield f"{module.__name__}.{name}", text


class Words(unittest.TestCase):
    def test_no_note_uses_a_word_she_may_not_say(self):
        found = [f"{where}: {text}" for where, text in hers()
                 for banned in (one_loop._WRITER_RE, one_loop._HANDED_RE, one_loop._OTHER_PERSON_RE) if banned.search(text)]
        found += [f"{where}: {text}" for where, text in hers() if turn_loop._INTERNAL_RE.search(NAME.sub("", text))]
        self.assertEqual(found, [])

    def test_every_action_a_note_asks_for_exists(self):
        tools = one_loop._tools({})
        known = {t["function"]["name"] for t in tools} | {p for t in tools for p in t["function"]["parameters"]["properties"]}
        known |= set(one_loop.WHY) | set(one_loop.FIELDS)
        old = [(f.__name__, one_loop.own_tools({"error": " ".join(t for _, t in texts(inspect.getsource(f)))})["error"]) for f in OLD_CODE]
        for where, text in [*hers(), *old, ("SYSTEM", one_loop.SYSTEM), *(("tool", t["function"]["description"]) for t in tools)]:
            self.assertEqual(set(NAME.findall(text)) - known - set(NOT_FOR_HER), set(), f"{where}: {text[:200]}")

    def test_she_is_told_when_to_ask_in_one_place_and_the_other(self):
        """«ask_team только для…» и описание действия перечисляют одно и то же."""
        only = one_loop.SYSTEM.split("ask_team только для того")[1].split("\n")[0]
        for word in ("вернуть деньги", "показать часть", "велит инструмент", "жалоба", "после гарантии", "не из прайса"):
            self.assertIn(word, only)
        correction = next(t for t in one_loop._tools({}) if t["function"]["name"] == "request_correction")
        self.assertIn("присланной части", correction["function"]["description"])


class DeadEnds(Harness):
    async def test_a_quoted_order_becomes_technical(self):
        """Пояснение велело вызвать call_person: такого действия у неё нет."""
        self.course()
        _, session = await self.run_turn("а давайте лучше по высшей математике", act("save_details", "по высшей математике", topic="высшая математика, интегралы"),
                                     text_resp("К сожалению, математику не берём"), says())
        result = self.results(session)[0][1]
        self.assertIn("такие не берём", result["error"])
        self.assertEqual((session["collected"]["topic"], session["status"]), (COURSE["topic"], "quoted"))

    async def test_also_when_a_person_named_the_price(self):
        self.course(admin_price=7000)
        _, session = await self.run_turn("тема будет: высшая математика", act("save_details", "высшая математика", topic="высшая математика, интегралы"),
                                     text_resp("К сожалению, математику не берём"), says())
        self.assertIn("такие не берём", self.results(session)[0][1]["error"])

    async def test_a_wrong_date_names_her_own_action(self):
        self.course("in_progress", prepaid_amount=3500)
        _, session = await self.run_turn("сдвиньте на 1 января 2020", act("save_details", "на 1 января 2020", deadline="2020-01-01"),
                                     text_resp("Эта дата уже прошла"), says())
        error = self.results(session)[0][1]["error"]
        self.assertIn("save_details", error)
        self.assertNotIn("update_order", error)

    async def test_sent_to_ask_means_ask(self):
        """Одно пояснение велит спросить, следующее отказывало: «точно ли нужно?»."""
        long = {**COURSE, "page_count": "70"}
        self.order("A", long, "in_progress", focus="A", price=agent.calculate_price(**agent._price_kwargs(long))["price"], prepaid_amount=5000)
        await self.run_turn("сделайте 40 страниц вместо 70", act("save_details", "40 страниц", page_count=40),
                            act("ask_team", why="other", question="Клиент хочет 40 страниц вместо 70"), text_resp("Узнаю и напишу"), says(comes_back=True))
        self.assertEqual(self.asked(), ["other"])

    async def test_otherwise_she_is_still_asked_to_think(self):
        self.course("in_progress", prepaid_amount=3500)
        await self.run_turn("а скидку дадите за отзыв?", act("ask_team", why="other", question="Скидка за отзыв"), text_resp("К сожалению, нет"), says())
        self.assertEqual(self.asked(), [])


if __name__ == "__main__":
    unittest.main()
