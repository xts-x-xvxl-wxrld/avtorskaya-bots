"""Кодовые подстраховки правил привязки при нескольких открытых заказах (issues.md #37):

- замечания сразу после сдачи одной из работ, а request_correction не вызван — один повтор
  с подсказкой, на какой заказ (correction_nudge);
- фокус устарел, клиент задал вопрос, не назвав работу, а ответ не уточняет, о какой
  работе речь — один повтор, потом вопрос задаёт код (stale_focus_nudge / stale_focus_question).

Модель подменена скриптом ответов, БД — временный SQLite (стенд из test_multi_order_agent).

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, ESSAY, MultiHarness, hours_ago  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

DELIVERED_B = {"claimed_by": 22, "delivered_at": hours_ago(1), "price": 3000}


class RemarksAfterDelivery(MultiHarness):
    def setUp(self):
        super().setUp()
        # model_ab сценарий 17: B только что сдан, A в работе, фокус на B
        self.two_orders(focus="B", a_status="in_progress", b_status="completed", b_extra=DELIVERED_B)

    def event_names(self):
        return [e["event"] for e in self.events()]

    async def test_text_only_reply_gets_a_retry_and_the_correction_reaches_the_order(self):
        event, session = await self.run_turn(
            "Спасибо, но введение коротковато, можно расширить?",
            text_resp("Конечно, расширим введение"),
            tool_resp("request_correction", {"order_id": "B", "description": "Расширить введение"}),
            text_resp("Передала, исполнитель расширит введение"))
        self.assertEqual(len(self.calls), 3)
        self.assertIn("request_correction", self.calls[1]["last_user"])
        self.assertIn("id=B", self.calls[1]["last_user"])
        self.assertEqual(db.get_order("B")["status"], "revision_requested")
        self.assertEqual(db.get_order("B")["correction_text"], "Расширить введение")
        self.assertEqual(db.get_order("A")["status"], "in_progress")
        self.assertEqual(event.sent, ["Передала, исполнитель расширит введение"])
        self.assertIn("correction_nudge", self.event_names())

    async def test_retry_is_sent_once_and_logged_when_the_model_still_skips_the_tool(self):
        event, session = await self.run_turn(
            "Спасибо, но введение коротковато",
            text_resp("Конечно, посмотрим"), text_resp("Хорошо, посмотрим введение"))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(db.get_order("B")["status"], "completed")
        self.assertEqual(event.sent, ["Хорошо, посмотрим введение"])
        names = self.event_names()
        self.assertEqual(names.count("correction_nudge"), 1)
        self.assertEqual(names.count("correction_nudge_ignored"), 1)

    async def test_no_retry_when_the_tool_was_called(self):
        await self.run_turn(
            "Введение коротковато",
            tool_resp("request_correction", {"description": "Расширить введение"}), text_resp("Передала"))
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("correction_nudge", self.event_names())

    async def test_no_retry_when_the_client_names_the_other_work(self):
        await self.run_turn("В курсовую нужно будет добавить пару источников", text_resp("Хорошо, учтём"))
        self.assertEqual(len(self.calls), 1)

    async def test_no_retry_when_the_client_says_nothing_needs_fixing(self):
        await self.run_turn("Спасибо, всё отлично, ничего исправлять не надо", text_resp("Рада, что понравилось"))
        self.assertEqual(len(self.calls), 1)

    async def test_no_retry_for_a_plain_thank_you(self):
        await self.run_turn("Спасибо большое!", text_resp("Пожалуйста! Обращайтесь"))
        self.assertEqual(len(self.calls), 1)


class IgnoredRemarksReachTheWriter(MultiHarness):
    """Живая проверка 2026-12-23 (issues.md #67): курсовая на правках, эссе только что сдано, в фокусе
    реферат с названной ценой. Модель дважды ответила «Передала исполнителю запрос на правки» без
    request_correction — клиенту ушло неправдивое обещание, а исполнитель ничего не получил."""
    LIVE = "Научрук вернул, нужно срочно исправить: нет заключения и ссылки не в квадратных скобках"
    PASSED_ON = "Принято! Передала исполнителю запрос на правки: добавить заключение и оформить ссылки"

    def setUp(self):
        super().setUp()
        self.order("A", COURSE, "revision_in_progress", price=8190, prepaid_amount=8190, claimed_by=11,
                   correction_text="Замечания научрука")
        self.order("B", ESSAY, "completed", **DELIVERED_B)
        self.order("C", {"work_type": "Реферат", "topic": "История"}, "quoted", focus="C", price=4500)

    def event_names(self):
        return [e["event"] for e in self.events()]

    async def test_promise_after_an_ignored_nudge_is_kept_by_code(self):
        event, session = await self.run_turn(self.LIVE, text_resp(self.PASSED_ON), text_resp(self.PASSED_ON))
        essay = db.get_order("B")
        self.assertEqual(essay["status"], "revision_requested", "замечания дошли до исполнителя эссе")
        self.assertEqual(essay["correction_text"], self.LIVE)
        self.assertTrue(essay["correction_urgent"], "«срочно» в сообщении клиента")
        self.assertEqual(db.get_order("C")["status"], "quoted")
        self.assertEqual(db.get_order("A")["correction_text"], "Замечания научрука", "курсовую не тронули")
        self.assertEqual(event.sent, [self.PASSED_ON])
        self.assertIn("correction_by_code", self.event_names())

    async def test_reply_without_a_promise_is_left_as_it_was(self):
        reply = "Подскажите, это замечания к эссе или к курсовой?"
        event, session = await self.run_turn(self.LIVE, text_resp(reply), text_resp(reply))
        self.assertEqual(db.get_order("B")["status"], "completed")
        self.assertEqual(event.sent, [reply])
        self.assertNotIn("correction_by_code", self.event_names())

    async def test_failed_correction_is_replaced_and_escalated(self):
        db.save_order_state("B", claimed_by=None)   # исполнителя нет — request_correction вернёт ошибку
        event, session = await self.run_turn(self.LIVE, text_resp(self.PASSED_ON), text_resp(self.PASSED_ON))
        self.assertEqual(event.sent, [agent._SAFE_HANDOFF_REPLY])
        self.assertTrue(db.get_session("irina", CHAT)["paused"])
        self.assertIn("correction_by_code_failed", self.event_names())

    def test_passed_on_claims(self):
        for text in [self.PASSED_ON, "Принято! Передала замечания исполнителю", "Передам исполнителю",
                     "Отправила правки исполнителю"]:
            with self.subTest(text):
                self.assertRegex(text, agent._PASSED_ON_CLAIM_RE)
        for text in ["Это замечания к эссе?", "Исполнитель посмотрит, когда Вы пришлёте замечания?"]:
            with self.subTest(text):
                self.assertNotRegex(text, agent._PASSED_ON_CLAIM_RE)


class RemarksSingleOrder(MultiHarness):
    async def test_single_order_is_not_affected(self):
        self.order("B", COURSE, "completed", focus="B", **DELIVERED_B)
        await self.run_turn("Введение коротковато", text_resp("Хорошо, посмотрим"))
        self.assertEqual(len(self.calls), 1, "одиночный заказ — поведение прежнее")


class StaleFocus(MultiHarness):
    STALE = hours_ago(30)

    def stale_two(self, focus_set_at=None):
        # model_ab сценарий 19: обе работы в работе, о фокусе говорили 30 ч назад
        self.two_orders(focus="B", focus_set_at=focus_set_at or self.STALE, a_status="in_progress",
                        b_status="in_progress", b_extra={"claimed_by": 22, "price": 3000})

    async def test_answer_without_asking_gets_a_retry(self):
        self.stale_two()
        event, session = await self.run_turn(
            "Подскажите, когда будет готово?",
            text_resp("Работа в процессе, скоро будет готова"),
            text_resp("Это по курсовой или по эссе?"))
        self.assertEqual(len(self.calls), 2)
        self.assertIn("уточни, о какой работе речь", self.calls[1]["last_user"])
        self.assertEqual(event.sent, ["Это по курсовой или по эссе?"])
        self.assertIn("stale_focus_nudge", [e["event"] for e in self.events()])

    async def test_code_asks_when_the_model_does_not_and_the_handoff_reply_is_not_sent(self):
        self.stale_two()
        handoff = "Уточню у исполнителя и вернусь к Вам с ответом"   # ответ из живого прогона model_ab
        event, session = await self.run_turn("Подскажите, когда будет готово?", text_resp(handoff), text_resp(handoff))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(event.sent), 1)
        question = event.sent[0]
        self.assertTrue(question.endswith("?"))
        self.assertIn("курсовая «Маркетинг в соцсетях»", question)
        self.assertIn("эссе «Философия Канта»", question)
        self.assertFalse(session["paused"], "вопрос клиенту — не повод для эскалации")
        self.assertIn("stale_focus_question", [e["event"] for e in self.events()])

    async def test_no_retry_when_the_model_asks(self):
        self.stale_two()
        await self.run_turn("Подскажите, когда будет готово?", text_resp("Это по курсовой или по эссе?"))
        self.assertEqual(len(self.calls), 1)

    async def test_no_retry_when_the_client_names_the_work(self):
        self.stale_two()
        await self.run_turn("Когда будет готова курсовая?", text_resp("Ориентируемся на 20 января"))
        self.assertEqual(len(self.calls), 1)

    async def test_no_retry_when_focus_is_fresh(self):
        self.stale_two(focus_set_at=hours_ago(1))
        await self.run_turn("Подскажите, когда будет готово?", text_resp("Ориентируемся на 10 января"))
        self.assertEqual(len(self.calls), 1)

    async def test_no_retry_when_the_client_does_not_ask_anything(self):
        self.stale_two()
        await self.run_turn("Добрый день", text_resp("Добрый день! Чем могу помочь"))
        self.assertEqual(len(self.calls), 1)

    async def test_no_retry_when_the_model_picked_an_order_with_a_tool(self):
        self.stale_two()
        await self.run_turn("Подскажите, когда будет готово?",
                            tool_resp("switch_order", {"order_id": "A"}), text_resp("Ориентируемся на 20 января"))
        self.assertEqual(len(self.calls), 2)


class Helpers(unittest.TestCase):
    def test_which_order_question_lists_every_work(self):
        orders = [{"collected": {"work_type": "Курсовая", "topic": "Маркетинг"}},
                  {"collected": {"work_type": "Эссе"}},
                  {"collected": {"work_type": "Реферат", "topic": "История"}}]
        self.assertEqual(agent._which_order_question(orders),
                         "Подскажите, это по какой работе: курсовая «Маркетинг», эссе или реферат «История»?")

    def test_remarks_regex(self):
        for text in ("Введение коротковато", "Можно исправить список литературы?", "Нужно доработать вторую главу",
                     "Уберите, пожалуйста, таблицу", "Не хватает выводов"):
            with self.subTest(text=text):
                self.assertRegex(text, agent._REMARKS_RE)
        for text in ("Спасибо!", "Когда будет готово?", "Оплатил"):
            with self.subTest(text=text):
                self.assertNotRegex(text, agent._REMARKS_RE)


if __name__ == "__main__":
    unittest.main()
