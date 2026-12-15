"""Офлайн-тесты issues.md #35.

1) После предоплаты клиент просит показать черновик/часть работы («скиньте что-нибудь, научруку
   показать»). По правилам это escalate_to_admin, а модель в живом чате дважды отказала и придумала
   «условия сервиса не предусматривают показ черновиков». Теперь: один повтор с подсказкой, затем
   эскалация кодом (bot/agent.py: _DRAFT_REQUEST_RE, цикл _process_message).
2) Дата в ответе клиенту была в формате ГГГГ-ММ-ДД: «Значит, ориентируемся на 2026-12-12, верно?».
   Теперь код переписывает её словами (_humanize_iso_dates), а [Состояние заказа] показывает обе формы.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from test_tool_skip_guards import FULL, SAFE, FakeEvent, GuardHarness, text_resp, tool_resp  # noqa: E402

LIVE_REQUEST = "Можете скинуть хоть что-нибудь? Научруку показать надо"
LIVE_REFUSAL = "К сожалению, условия сервиса не предусматривают показ черновиков до завершения работы"
YEAR = time.localtime().tm_year


class DraftRequestRegex(unittest.TestCase):
    def test_draft_requests_match(self):
        for text in (LIVE_REQUEST, "Когда будет черновик?", "Пришлите первую главу, пожалуйста",
                     "мне надо показать научному руководителю", "Можно фрагмент посмотреть?",
                     "Отправьте введение, хочу глянуть", "скиньте наработки",
                     "Не хочу ждать до конца, пришлите что-нибудь",
                     "Черновик не нужен. А первую главу можете прислать?",
                     "Пришлёте часть работы до доплаты?"):
            with self.subTest(text):
                self.assertTrue(agent._is_draft_request(text))

    def test_ordinary_messages_do_not_match(self):
        for text in ("Почему", "Как продвигается?", "Отправил оплату, что-то не так?",
                     "можно добавить показатели рентабельности во второй главе",
                     "Научрук просит поправить введение", "Когда будет готово?", ""):
            with self.subTest(text):
                self.assertFalse(agent._is_draft_request(text))

    def test_negations_and_own_material_do_not_match(self):
        # Ложное срабатывание ставит живой чат на паузу до админа (ревью PR #4).
        for text in ("черновик не нужен, просто к сроку", "Черновик не надо, сразу готовую",
                     "можно без черновика", "могу отправить главу из прошлой работы",
                     "хочу посмотреть, какая часть оплачена", "у меня есть наработки, скину сегодня",
                     "Прикладываю свой черновик", "Мой черновик в файле выше", "Можно я скину введение?"):
            with self.subTest(text):
                self.assertFalse(agent._is_draft_request(text))


class DraftRequestFlow(GuardHarness):
    async def test_refusal_is_retried_then_escalated_by_code(self):
        self.seed("in_progress")
        event, session = await self.run_turn(LIVE_REQUEST, text_resp(LIVE_REFUSAL), text_resp(LIVE_REFUSAL))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertIn("escalate_to_admin", self.calls[1]["last_user"])
        self.assertEqual(event.sent, [SAFE], "выдуманный отказ клиенту не уходит")
        self.assertTrue(session["paused"])
        self.assertTrue(session["escalation_reason"].startswith("Автоэскалация"))
        self.assertIn(LIVE_REQUEST, session["escalation_reason"])
        self.assertIn(LIVE_REFUSAL, session["escalation_reason"], "админ видит, что ответила модель")
        self.assertEqual([e["event"] for e in self.events()], ["draft_nudge", "draft_escalation"])

    async def test_retry_that_escalates_goes_through(self):
        self.seed("awaiting_final_payment")
        reply = "Сейчас уточню этот момент и вернусь к Вам"
        event, session = await self.run_turn(
            LIVE_REQUEST, text_resp(LIVE_REFUSAL),
            tool_resp("escalate_to_admin", {"reason": "просит черновик для научрука"}), text_resp(reply))
        self.assertEqual(event.sent, [reply])
        self.assertTrue(session["paused"])
        self.assertEqual(session["escalation_reason"], "просит черновик для научрука")
        self.assertEqual([e["event"] for e in self.events()], ["draft_nudge"])

    async def test_no_guard_when_model_escalates_right_away(self):
        self.seed("in_progress")
        reply = "Сейчас уточню этот момент и вернусь к Вам"
        event, session = await self.run_turn(
            LIVE_REQUEST, tool_resp("escalate_to_admin", {"reason": "черновик"}), text_resp(reply))
        self.assertEqual(event.sent, [reply])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.events(), [])

    async def test_no_guard_while_collecting(self):
        # на сборе данных «черновик» — часть заказа («нужен черновик к 10-му»), не просьба показать работу
        self.seed("collecting", price=None, prepaid_amount=None)
        reply = "Поняла. Какая нужна оригинальность?"
        event, session = await self.run_turn("Нужен сначала черновик, потом готовая работа", text_resp(reply))
        self.assertEqual(event.sent, [reply])
        self.assertFalse(session["paused"])
        self.assertEqual(self.events(), [])

    async def test_no_guard_when_client_declines_a_draft(self):
        # раньше одно слово «черновик» ставило чат на паузу (ревью PR #4)
        self.seed("in_progress")
        reply = "Хорошо, пришлём сразу готовую работу к сроку."
        event, session = await self.run_turn("Черновик не нужен, просто к сроку", text_resp(reply))
        self.assertEqual(event.sent, [reply])
        self.assertEqual(len(self.calls), 1, "без лишнего повтора")
        self.assertFalse(session["paused"])
        self.assertEqual(self.events(), [])


class HumanDates(unittest.TestCase):
    def test_human_date(self):
        self.assertEqual(agent._human_date(f"{YEAR}-12-12"), "12 декабря")
        self.assertEqual(agent._human_date(f"{YEAR}-03-01"), "1 марта")
        self.assertEqual(agent._human_date(f"{YEAR + 1}-01-05"), f"5 января {YEAR + 1} года")
        self.assertIsNone(agent._human_date("2026-13-45"))
        self.assertIsNone(agent._human_date("не дата"))

    def test_humanize_reply(self):
        self.assertEqual(agent._humanize_iso_dates(f"Значит, ориентируемся на {YEAR}-12-12, верно?"),
                         "Значит, ориентируемся на 12 декабря, верно?")
        for untouched in ("Заказ 2026-13-45", "Телефон 8-800-555-35-35", "Без дат"):
            self.assertEqual(agent._humanize_iso_dates(untouched), untouched)

    def test_prompt_rule(self):
        self.assertIn("Клиенту же дату всегда пиши словами", agent._static_system_prompt())
        self.assertNotIn("2026-12-12", agent._EXTRACTOR_SYSTEM)


class HumanDatesInReply(GuardHarness):
    # GuardHarness направляет db.DB_PATH во временную папку: _state_block читает прошлые заказы из БД
    def test_state_block_gives_the_model_the_client_form(self):
        block = agent._state_block("Ирина", True, {**FULL, "deadline": f"{YEAR}-12-12"}, "collecting", "irina", 1)
        self.assertIn(f"{YEAR}-12-12 (клиенту: «12 декабря»)", block)

    async def test_iso_date_in_reply_is_rewritten_and_stored_rewritten(self):
        self.seed("collecting", price=None, prepaid_amount=None)
        event, session = await self.run_turn(
            "Нужна к 12 декабря", text_resp(f"Значит, ориентируемся на {YEAR}-12-12, верно?"))
        self.assertEqual(event.sent, ["Значит, ориентируемся на 12 декабря, верно?"])
        self.assertEqual(session["messages"][-1]["content"], "Значит, ориентируемся на 12 декабря, верно?",
                         "в истории — то же, что видел клиент")


if __name__ == "__main__":
    unittest.main()
