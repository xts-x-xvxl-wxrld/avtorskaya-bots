"""Офлайн-тесты: новый заказ открывает код, когда клиент явно просит новую работу, а все его заказы
уже дальше сбора данных (issues.md #46, #47 — живой тест 2026-12-15).

В живом тесте прошлое эссе было сдано, клиент написал «Нужно эссе по социологии, всё в файлах»,
модель переспрашивала, нужен ли новый заказ, а объём и оригинальность, названные до его открытия,
потерялись: захват полей работает только на заказе в стадии сбора.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, ESSAY, ESSAY_DRAFT, MultiHarness, hours_ago  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402

LIVE_FIRST = "Здравствуйте! (тестовый заказ) Нужно эссе по социологии, всё в файлах"   # дословно, 23:06
LIVE_DETAILS = "6–7 страниц, не ниже 70%"


class NewWorkRequestRegex(unittest.TestCase):
    def test_requests(self):
        for text in [LIVE_FIRST, "Нужна курсовая по маркетингу", "Хочу заказать реферат",
                     "Можно ещё одну работу?", "У меня новый заказ", "Напишите, пожалуйста, доклад по истории",
                     "Нужен отчёт по практике"]:
            with self.subTest(text):
                self.assertRegex(text, agent._NEW_WORK_REQUEST_RE)

    def test_not_requests(self):
        for text in ["Как там моя курсовая?", "Спасибо, всё получил", "Эссе понравилось преподавателю",
                     "Нужно ли что-то ещё от меня?", "А эссе по истории возьмёте?"]:
            with self.subTest(text):
                self.assertNotRegex(text, agent._NEW_WORK_REQUEST_RE)

    def test_correction_requests_are_not_new_orders(self):
        session = {"order_id": "P", "paused": False}
        orders = [{"order_id": "P", "status": "completed"}]
        self.assertTrue(agent._wants_new_order(LIVE_FIRST, session, orders))
        self.assertFalse(agent._wants_new_order("Нужно исправить эссе, есть замечания", session, orders))
        self.assertFalse(agent._wants_new_order("Нужна правка в курсовой", session, orders))


class AutoNewOrderFlow(MultiHarness):
    def delivered_essay(self):
        self.order("P", ESSAY, "completed", focus="P", price=1000, prepaid_amount=500, claimed_by=11,
                   delivered_at=hours_ago(4))

    async def test_live_first_message_opens_the_new_order_before_the_model(self):
        self.delivered_essay()
        event, session = await self.run_turn(LIVE_FIRST, text_resp("Здравствуйте! Подскажите срок сдачи"))
        new_id = session["order_id"]
        self.assertNotEqual(new_id, "P")
        self.assertEqual(session["status"], "collecting")
        # #46 (вариант B): сданное эссе на гарантии — одной строкой, новый заказ — просто заказ в фокусе
        state = self.state_text()
        self.assertNotIn("[Открытые заказы клиента]", state)
        self.assertIn("- id=P, «эссе» — сдан, на гарантии", state)
        self.assertNotIn("← в фокусе", state, "в фокусе новый заказ, а не сданное эссе")
        self.assertEqual(db.get_session("irina", CHAT)["focus_order_id"], new_id)
        self.assertEqual(session["messages"][-2]["order"], new_id, "сообщение клиента — к новому заказу")
        self.assertEqual(db.get_order("P")["status"], "completed", "сданный заказ не тронут (гарантия)")
        self.assertIn("auto_new_order", [e["event"] for e in self.events()])

    async def test_details_after_the_request_land_in_the_new_order(self):
        # #47: объём и оригинальность во втором сообщении записываются захватом полей в новый заказ
        self.delivered_essay()
        agent.FIELD_EXTRACTION = True
        await self.run_turn(LIVE_FIRST,
                            tool_resp("update_order", {"work_type": "Эссе", "topic": "Социология"}),
                            text_resp("Здравствуйте! Подскажите объём и оригинальность"))
        event, session = await self.run_turn(
            LIVE_DETAILS, tool_resp("update_order", {"page_count": 7, "originality": "70%"}),
            text_resp("Поняла. Какой срок сдачи?"))
        self.assertNotEqual(session["order_id"], "P")
        self.assertEqual(session["collected"].get("originality"), "70%")
        self.assertEqual(session["collected"].get("work_type"), "Эссе")
        self.assertEqual(db.get_order("P")["collected"]["originality"], ESSAY["originality"], "старый заказ не тронут")

    async def test_model_calling_start_new_order_again_is_harmless(self):
        self.delivered_essay()
        event, session = await self.run_turn(LIVE_FIRST, tool_resp("start_new_order"), text_resp("Какая тема?"))
        self.assertNotIn("error", self.calls[1]["last_tool"])
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2, "второй пустой заказ не создан")

    async def test_no_auto_order_while_an_order_is_still_being_collected_or_quoted(self):
        for status in ("collecting", "quoted"):
            with self.subTest(status):
                self.setUp_clean()
                draft = status == "collecting"   # сбор ещё идёт — цену модель не обязана считать
                self.order("A", ESSAY_DRAFT if draft else COURSE, status, focus="A", price=None if draft else 10000)
                event, session = await self.run_turn("Нужна курсовая по маркетингу", text_resp("Конечно"))
                self.assertEqual(event.sent, ["Конечно"])
                self.assertEqual(session["order_id"], "A")
                self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)

    async def test_correction_request_on_delivered_order_is_not_a_new_order(self):
        self.delivered_essay()
        event, session = await self.run_turn("Нужно исправить эссе, преподаватель сделал замечания",
                                             text_resp("Поняла, пришлите замечания"))
        self.assertEqual(session["order_id"], "P")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)

    async def test_paused_chat_gets_no_new_order(self):
        self.order("P", ESSAY, "completed", focus="P", price=1000, prepaid_amount=500, claimed_by=11,
                   delivered_at=hours_ago(4), paused=True)
        event, session = await self.run_turn(LIVE_FIRST)
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)

    def setUp_clean(self):
        for o in db.list_chat_orders("irina", CHAT):
            db.archive_order("irina", CHAT, db.get_session("irina", CHAT, o["order_id"]))


if __name__ == "__main__":
    unittest.main()
