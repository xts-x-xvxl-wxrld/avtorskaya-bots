"""Офлайн-тесты: служебное в ответе клиенту из живого теста 2026-12-15 (issues.md #48, #49).

#48 — пометка заказа из истории («[эссе по социологии] Принято») попала клиенту.
#49 — речь про инструменты («Вызываю подтверждение оплаты») попала клиенту.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent  # noqa: E402
from test_tool_skip_guards import GuardHarness, text_resp  # noqa: E402

LIVE_49 = "Хорошо, поняла.\nВызываю подтверждение оплаты"   # дословно, 23:22


class StripOrderLabels(unittest.TestCase):
    def test_leading_labels_are_removed(self):
        cases = {
            "[эссе по социологии] Принято. Пришлите, пожалуйста, скриншот": "Принято. Пришлите, пожалуйста, скриншот",
            "[курсовая: маркетинг в соцсетях] Работа у исполнителя": "Работа у исполнителя",
            "Здравствуйте!\n[эссе] Предоплата за эссе: 600 ₽": "Здравствуйте!\nПредоплата за эссе: 600 ₽",
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(agent._strip_order_labels(text), expected)

    def test_brackets_inside_a_sentence_stay(self):
        for text in ["Тема: «Социология [города]» — верно?", "Пришлите файл [Word или PDF]", "Без пометок"]:
            with self.subTest(text):
                self.assertEqual(agent._strip_order_labels(text), text)


class StripToolTalk(unittest.TestCase):
    def test_tool_talk_sentences_are_removed(self):
        cases = {
            LIVE_49: "Хорошо, поняла.",
            "Поняла. Сейчас вызову calculate_price. Минутку!": "Поняла. Минутку!",
            "Спасибо! Вызываю confirm_payment_sent": "Спасибо!",
            "Вызываю подтверждение оплаты": "",
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(agent._strip_tool_talk(text), expected)

    def test_normal_replies_are_untouched(self):
        for text in ["Здравствуйте!\n\nСтоимость — 1200 ₽. Подходит?",
                     "Работа у исполнителя, всё идёт по плану. Ориентируемся на 20 октября",
                     "Тема вызывает вопросы у научного руководителя? Пришлите замечания"]:
            with self.subTest(text):
                self.assertEqual(agent._strip_tool_talk(text), text)

    def test_narration_regex_catches_the_live_reply(self):
        self.assertRegex(LIVE_49, agent._ACTION_NARRATION_RE)


class ReplyLeaksFlow(GuardHarness):
    async def test_leaked_label_is_not_sent_and_not_stored(self):
        self.seed("in_progress")
        event, session = await self.run_turn(
            "Как там моя работа?", text_resp("[курсовая] Работа у исполнителя, всё идёт по плану"))
        self.assertEqual(event.sent, ["Работа у исполнителя, всё идёт по плану"])
        self.assertEqual(session["messages"][-1]["content"], "Работа у исполнителя, всё идёт по плану")

    async def test_live_narration_reply_is_retried_then_cleaned(self):
        self.seed("in_progress")
        event, session = await self.run_turn("Хорошо", text_resp(LIVE_49), text_resp(LIVE_49))
        self.assertEqual(self.calls[1]["tool_choice"], "required", "сначала просим реально вызвать инструмент")
        self.assertEqual(event.sent, ["Хорошо, поняла."])

    async def test_reply_that_is_only_tool_talk_becomes_a_neutral_phrase(self):
        self.seed("in_progress")
        event, _ = await self.run_turn("Хорошо", text_resp("Вызываю подтверждение оплаты"),
                                       text_resp("Вызываю подтверждение оплаты"))
        self.assertEqual(event.sent, ["Секунду, уточню детали и вернусь с ответом."])


if __name__ == "__main__":
    unittest.main()
