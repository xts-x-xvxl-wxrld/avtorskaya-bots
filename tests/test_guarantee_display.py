"""Офлайн-тесты: сданный и оплаченный заказ на гарантии не считается «текущим» (issues.md #46, вариант B).

Заказ со статусом completed остаётся в active_orders на guarantee_days, чтобы до него дошли
замечания (#36). Но рядом с новым заказом он не должен давать «Открытых заказов у клиента: 2»,
пометки «[эссе]» в истории и вопрос «по какой работе?». Маршрутизация (замечания, оплата) по-прежнему
видит его: _live_orders / _is_multi не менялись.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db  # noqa: E402
from test_multi_order_agent import COURSE, ESSAY, MultiHarness, hours_ago  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402


def o(order_id, work_type, status, topic=None):
    collected = {"work_type": work_type}
    if topic:
        collected["topic"] = topic
    return {"order_id": order_id, "status": status, "collected": collected}


COURSE_NOW = o("A", "Курсовая", "in_progress", "Маркетинг")
ESSAY_DONE = o("E", "Эссе", "completed", "Кант")
REPORT_NOW = o("R", "Реферат", "awaiting_prepayment", "Петр I")
OLD_ESSAY_DONE = o("F", "Курсовая", "completed", "История")


class DisplayOrders(unittest.TestCase):
    def test_delivered_order_is_not_shown_next_to_a_current_one(self):
        orders = [COURSE_NOW, ESSAY_DONE]
        self.assertEqual(agent._display_orders(orders), [COURSE_NOW])
        self.assertFalse(agent._shows_several(orders))
        self.assertTrue(agent._is_multi(orders), "для маршрутизации оба заказа по-прежнему живые")

    def test_only_delivered_orders_are_all_shown(self):
        orders = [ESSAY_DONE, OLD_ESSAY_DONE]
        self.assertEqual(agent._display_orders(orders), orders)
        self.assertTrue(agent._shows_several(orders))

    def test_declined_never_counts(self):
        orders = [COURSE_NOW, o("D", "Курсовая", "declined")]
        self.assertEqual(agent._display_orders(orders), [COURSE_NOW])

    def test_two_current_orders_still_several(self):
        self.assertTrue(agent._shows_several([COURSE_NOW, REPORT_NOW, ESSAY_DONE]))


class OrdersBlock(unittest.TestCase):
    def test_one_current_and_one_delivered_gives_a_short_line(self):
        block = agent._orders_block({"order_id": "A"}, [COURSE_NOW, ESSAY_DONE], {})
        self.assertIn("[Сданные работы клиента на гарантии]", block)
        self.assertIn("id=E, «эссе» — сдан, на гарантии", block)
        self.assertIn("switch_order", block, "модель знает, как направить замечания на сданную работу")
        self.assertNotIn("[Открытые заказы клиента]", block)
        self.assertNotIn("id=A", block)

    def test_two_current_orders_keep_the_full_block_with_the_delivered_one(self):
        orders = [COURSE_NOW, REPORT_NOW, ESSAY_DONE]
        block = agent._orders_block({"order_id": "A"}, orders, agent._order_labels(orders))
        self.assertIn("[Открытые заказы клиента]", block)
        for oid in ("A", "R", "E"):
            self.assertIn(f"id={oid}", block)

    def test_single_order_has_no_block(self):
        self.assertEqual(agent._orders_block({"order_id": "A"}, [COURSE_NOW], {}), "")


class WhichOrderQuestion(unittest.TestCase):
    def stale(self):
        return {"order_id": "A", "focus_set_at": hours_ago(30)}

    def test_no_question_with_one_current_and_one_delivered(self):
        self.assertEqual(agent._stale_focus_options(self.stale(), [COURSE_NOW, ESSAY_DONE], "А что со сроками?"), [])

    def test_still_asks_between_two_current_orders(self):
        options = agent._stale_focus_options(self.stale(), [COURSE_NOW, REPORT_NOW, ESSAY_DONE], "А что со сроками?")
        self.assertEqual([x["order_id"] for x in options], ["A", "R"])

    def test_still_asks_between_two_delivered_orders(self):
        options = agent._stale_focus_options({"order_id": "E", "focus_set_at": hours_ago(30)},
                                             [ESSAY_DONE, OLD_ESSAY_DONE], "А антиплагиат какой был?")
        self.assertEqual(len(options), 2)


class CorrectionsStillReachTheDeliveredOrder(unittest.TestCase):
    def test_remarks_go_to_the_delivered_order(self):
        target = agent._remarks_target("Нужно исправить введение", [COURSE_NOW, ESSAY_DONE])
        self.assertIs(target, ESSAY_DONE)


class TurnPrompt(MultiHarness):
    async def test_history_has_no_labels_and_prompt_has_the_short_line(self):
        history = [
            {"role": "user", "content": "Спасибо за эссе!", "order": "E"},
            {"role": "assistant", "content": "Рада помочь", "order": "E"},
        ]
        self.order("E", ESSAY, "completed", price=3000, prepaid_amount=3000, delivered_at=hours_ago(24))
        self.order("A", COURSE, "in_progress", price=10000, prepaid_amount=5000, claimed_by=11,
                   focus="A", history=history)
        await self.run_turn("А курсовая когда будет?", text_resp("Ориентируемся на 20 января"))
        earlier = [m["content"] for m in self.seen_messages[0][1:-1]]
        self.assertEqual(earlier, ["Спасибо за эссе!", "Рада помочь"], "без пометок «[эссе]»")
        state = self.state_text()
        self.assertNotIn("[Открытые заказы клиента]", state)
        self.assertIn("сдан, на гарантии", state)


class StaffCard(MultiHarness):
    def test_card_does_not_count_the_delivered_order_as_open(self):
        self.order("E", ESSAY, "completed", price=3000, prepaid_amount=3000, delivered_at=hours_ago(24))
        self.order("A", COURSE, "in_progress", price=10000, prepaid_amount=5000, claimed_by=11, focus="A")
        admin = control_bot._format_order(db.get_order("A"), "admin")
        self.assertNotIn("Открытых заказов у клиента", admin)
        self.assertIn("🗂 Другие заказы клиента:", admin)
        self.assertIn("• Эссе «Философия Канта» — ✅ Завершён", admin)
        worker = control_bot._format_order(db.get_order("A"), "worker")
        self.assertNotIn("🗂", worker)
        self.assertNotIn("Эссе", worker)

    def test_card_with_two_delivered_orders(self):
        self.order("E", ESSAY, "completed", price=3000, prepaid_amount=3000, delivered_at=hours_ago(24))
        self.order("A", COURSE, "completed", price=10000, prepaid_amount=10000, delivered_at=hours_ago(2), focus="A")
        admin = control_bot._format_order(db.get_order("A"), "admin")
        self.assertTrue(admin.startswith("📚 Курсовая «Маркетинг в соцсетях»"), admin)
        self.assertIn("🗂 Сданных заказов на гарантии у клиента: 2", admin)


if __name__ == "__main__":
    unittest.main()
