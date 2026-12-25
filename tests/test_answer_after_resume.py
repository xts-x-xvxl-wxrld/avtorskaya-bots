"""После живой проверки 2026-12-25: обещанный ответ после «▶️ Включить бота» (#89), сумма предоплаты один раз (#90),
отмена заказа, который ждёт предоплату (#91). «Модель» — скрипт ответов.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db, reader, scheduler, turn_loop  # noqa: E402
from test_collect_turn import CollectHarness, read  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, REQUISITES  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402
from test_turn_loop import LoopHarness, act, claims, person  # noqa: E402

PROMISE = agent._ESCALATION_REPLY_VARIANTS[0]


class Client:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        return SimpleNamespace(id=500 + len(self.sent))


class AnswerAfterResume(LoopHarness):
    async def haggle(self):
        self.quoted("discount_offered")
        await self.run_turn("Давайте за 4000 и по рукам", person("клиент торгуется"))
        self.client = Client()

    async def resume(self):
        self.assertTrue(await control_bot._apply_resume_generic(Client(), "irina", CHAT))

    async def tick(self, *responses):
        self.script[:] = responses
        await scheduler.check_resumed_chats(self.client, "irina", "Ирина")
        return db.get_session("irina", CHAT)

    async def test_client_gets_the_promised_answer_once(self):
        await self.haggle()
        await self.resume()
        answer = f"Дешевле сделать не получится, стоимость {self.price} ₽"
        session = await self.tick(text_resp(answer), claims())
        self.assertEqual(self.client.sent, [(CHAT, answer)])
        self.assertEqual(session["messages"][-1]["content"], answer)
        self.assertFalse(session["paused"])
        await self.tick()
        self.assertEqual(len(self.client.sent), 1, "второй раз не пишем")

    async def test_no_action_can_be_taken_on_the_old_message(self):
        await self.haggle()
        await self.resume()
        session = await self.tick(act(turn_loop.REQUEST_PREPAYMENT, "по рукам", also_asked=""),
                                  text_resp(f"Стоимость {self.price} ₽"), claims())
        self.assertEqual(session["status"], "discount_offered")
        self.assertNotIn(REQUISITES["phone"], self.client.sent[0][1])

    async def test_admin_already_answered(self):
        await self.haggle()
        await agent.handle_manual_admin_message("irina", "Ирина", SimpleNamespace(
            chat_id=CHAT, raw_text="Можем сделать за 6500", id=77))
        await self.resume()
        session = await self.tick()
        self.assertEqual(self.client.sent, [])
        self.assertEqual(session["messages"][-1]["content"], "Можем сделать за 6500", "бот видит слова админа")
        self.assertIsNone(session["escalation_source"])

    async def test_cannot_answer_calls_the_person_again_without_a_second_promise(self):
        await self.haggle()
        await self.resume()
        session = await self.tick(person("вопрос о возврате"))
        self.assertEqual(self.client.sent, [])
        self.assertTrue(session["paused"])
        self.assertIn("напишите клиенту", session["escalation_reason"])
        self.assertEqual(len(db.list_pending_escalations()), 1, "админы снова получат карточку")

    async def test_message_written_during_the_pause_is_an_ordinary_turn(self):
        await self.haggle()
        await self.run_turn(f"Ладно, согласна на {self.price}")
        await self.resume()
        session = await self.tick(act(turn_loop.REQUEST_PREPAYMENT, "согласна", also_asked=""))
        self.assertEqual(session["status"], "awaiting_prepayment")
        self.assertIn(REQUISITES["phone"], self.client.sent[0][1])

    async def test_client_who_writes_first_is_answered_once(self):
        await self.haggle()
        await self.resume()
        event, session = await self.run_turn("Ну что?", text_resp(f"Стоимость {self.price} ₽"), claims())
        self.assertEqual(len(event.sent), 1)
        await self.tick()
        self.assertEqual(self.client.sent, [])

    async def test_nothing_is_sent_where_nothing_was_promised(self):
        for source, reason in (("manual", "админ написал сам"), (None, control_bot.MANUAL_PAUSE_REASON)):
            with self.subTest(source=source):
                self.quoted(history=[{"role": "user", "content": "подумаю"}])
                session = db.get_session("irina", CHAT)
                session.update(paused=True, escalation_source=source, escalation_reason=reason, escalated_at=agent._now())
                agent._persist("irina", CHAT, session)
                await self.resume()
                self.assertEqual(db.list_resumed_chats("irina"), [])

    async def test_loop_switched_off_keeps_the_old_behaviour(self):
        await self.haggle()
        await self.resume()
        agent.AGENT_LOOP = "off"
        await self.tick()
        self.assertEqual(self.client.sent, [])
        self.assertEqual(db.list_resumed_chats("irina"), [])

    async def test_card_tells_the_admin_what_the_button_does(self):
        await self.haggle()
        session = db.get_session("irina", CHAT) | {"persona": "irina", "chat_id": CHAT}
        self.assertIn("сам ответит клиенту", control_bot._escalation_card(session)[0])
        agent.AGENT_LOOP = "off"
        self.assertNotIn("сам ответит клиенту", control_bot._escalation_card(session)[0])


class PrepaymentOnce(LoopHarness):
    async def test_payment_question_does_not_repeat_the_amount(self):
        self.quoted()
        half = round(self.price / 2)
        event, _ = await self.run_turn(
            "Хорошо, куда переводить?", act(turn_loop.REQUEST_PREPAYMENT, "куда переводить", also_asked=""),
            text_resp(f"Предоплата — {half} ₽, остаток — когда работа будет готова"), claims())
        self.assertEqual(event.sent[0].count(str(half)), 1)
        self.assertTrue(event.sent[0].startswith("Остаток — когда работа будет готова\n\nПредоплата"), event.sent[0])

    async def test_another_question_is_still_answered(self):
        self.quoted()
        half = round(self.price / 2)
        answer = f"Остаток {half} ₽ — когда работа будет готова"
        event, _ = await self.run_turn(
            "Хорошо, куда переводить? А остаток когда?",
            act(turn_loop.REQUEST_PREPAYMENT, "куда переводить", also_asked="когда остаток"), text_resp(answer), claims())
        self.assertTrue(event.sent[0].startswith(answer))

    def test_only_the_repeating_part_goes(self):
        for text, left in (("Предоплата 500 ₽. Правки бесплатны", "Правки бесплатны"),
                           ("Предоплата — 500 ₽", ""),
                           ("Предоплата — 500 ₽, а остаток 500 ₽ — когда всё готово", "Остаток 500 ₽ — когда всё готово"),
                           ("Правки, как и план, бесплатны", "Правки, как и план, бесплатны")):
            with self.subTest(text):
                self.assertEqual(turn_loop.without_prepayment(text, 500), left)


class CancelBeforePayment(CollectHarness):
    ASK = "Отменяем расчёт по заказу «курсовая»?"

    def waiting(self, asked=False, **extra):
        history = [{"role": "user", "content": "Отмените", "order": "A"},
                   {"role": "assistant", "content": self.ASK, "order": "A", "cancel_confirm": ["A"]}] if asked else None
        self.order("A", COURSE, "awaiting_prepayment", focus="A", price=7000, prepaid_amount=3500, history=history, **extra)

    async def test_asks_first_and_mentions_a_transfer(self):
        self.waiting()
        event, _ = await self.run_turn("Отмените, пожалуйста, курсовую", read(reader.CANCEL, order_id="A", cancel=["A"]))
        self.assertIn(self.ASK, event.sent[0])
        self.assertIn("Если уже перевели предоплату", event.sent[0])
        self.assertEqual(db.get_order("A")["status"], "awaiting_prepayment")

    async def test_yes_really_cancels(self):
        self.waiting(asked=True)
        event, _ = await self.run_turn("Да", read(reader.OTHER))
        self.assertIn("отменила", event.sent[0])
        order = db.get_order("A")
        self.assertEqual((order["status"], order["prepaid_amount"]), ("cancelled", None))
        self.assertEqual(db.list_sessions_by_status("irina", ["awaiting_prepayment"]), [], "об оплате больше не напоминаем")

    async def test_money_on_the_way_goes_to_a_person(self):
        self.waiting(asked=True)
        _, session = await self.run_turn("Да, отменяйте, но я уже перевела", read(reader.CANCEL, order_id="A", cancel=["A"]))
        self.assertTrue(session["paused"])
        self.assertEqual(db.get_order("A")["status"], "awaiting_prepayment")

    async def test_receipt_goes_to_a_person(self):
        self.waiting(payment_proof_paths=["check.jpg"])
        _, session = await self.run_turn("Отмените", read(reader.CANCEL, order_id="A", cancel=["A"]))
        self.assertTrue(session["paused"])
        self.assertEqual(db.get_order("A")["status"], "awaiting_prepayment")

    async def test_work_in_progress_is_never_cancelled_by_code(self):
        self.order("A", COURSE, "in_progress", focus="A", price=7000, prepaid_amount=3500)
        self.assertEqual(agent._cancel_quotes("irina", "Ирина", CHAT, None, db.get_order("A"), ["A"]), [])


if __name__ == "__main__":
    unittest.main()
