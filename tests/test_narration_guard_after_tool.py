"""Офлайн-тесты issues.md #42 (живой тестовый заказ 2026-12-15, лог bots@irina 20:59 MSK).

Клиент: «Доплатил 500». Модель вызвала confirm_payment_sent (успешно) и ответила
«Оплата зафиксирована…». Страховка _ACTION_NARRATION_RE сработала на «зафиксир», выбросила
верный ответ и подсказала «вызови calculate_price» — модель пересчитала цену и заново
предложила её клиенту.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.test_tool_skip_guards import GuardHarness, text_resp, tool_resp  # noqa: E402

PAID_REPLY = "Оплата зафиксирована\n\nФайлы с готовой работой отправятся Вам автоматически в течение нескольких минут"


class NarrationGuardAfterTool(GuardHarness):
    async def test_report_after_successful_tool_is_sent_as_is(self):
        self.seed("awaiting_final_payment", price=1000, prepaid_amount=500)
        event, session = await self.run_turn(
            "Доплатил 500", tool_resp("confirm_payment_sent"), text_resp(PAID_REPLY))
        self.assertEqual(event.sent, [PAID_REPLY], "верный ответ уходит клиенту, без повторной котировки")
        self.assertEqual(len(self.calls), 2, "без лишнего вызова модели")
        self.assertEqual(session["status"], "awaiting_final_release")
        self.assertNotIn("narration_nudge", [e["event"] for e in self.events()])

    async def test_failed_tool_does_not_switch_the_guard_off(self):
        # confirm_payment_sent вернул ошибку (оплата сейчас не ожидается) — «зафиксировано» в
        # тексте остаётся пустым обещанием, страховка срабатывает как раньше.
        self.seed("in_progress", price=1000, prepaid_amount=500)
        await self.run_turn(
            "Доплатил 500", tool_resp("confirm_payment_sent"), text_resp(PAID_REPLY), text_resp("Хорошо"))
        self.assertIn("narration_nudge", [e["event"] for e in self.events()])

    async def test_hint_does_not_ask_to_recalculate_an_existing_price(self):
        self.seed("in_progress", price=1000, prepaid_amount=500)
        await self.run_turn("Добавьте, пожалуйста, пару источников", text_resp("Учла Ваше пожелание"),
                            text_resp("Хорошо"))
        self.assertEqual([e["event"] for e in self.events()], ["narration_nudge"])
        hint = self.calls[1]["last_user"]
        self.assertNotIn("calculate_price", hint)
        self.assertIn("не пересчитывай", hint)

    async def test_hint_still_asks_for_price_when_none_yet(self):
        # Ветка без изменений: поля собраны, цены нет (price_pending форсирует и сам).
        self.seed("collecting", price=None, prepaid_amount=None)
        await self.run_turn("Да, всё верно", text_resp("Записала, сейчас посчитаю"), text_resp("Хорошо"))
        self.assertIn("calculate_price", self.calls[1]["last_user"])


if __name__ == "__main__":
    unittest.main()
