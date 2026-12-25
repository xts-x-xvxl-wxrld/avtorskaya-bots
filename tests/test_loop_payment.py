"""Стадия оплаты в общем цикле (issues.md #95): что решает код, что бы ни написала модель. «Модель» — скрипт ответов.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, phrases, reader, scheduler, turn_loop  # noqa: E402
from test_answer_after_resume import Client  # noqa: E402
from test_multi_order_agent import CHAT, COURSE, ESSAY, REQUISITES  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402
from test_turn_loop import LoopHarness, act, claims, person  # noqa: E402


def paid(verdict):
    return tool_resp("read_payment", {"paid": verdict})


def sent(words, also_asked=""):
    return act(turn_loop.PAYMENT_SENT, words, also_asked=also_asked)


class PayHarness(LoopHarness):
    """Курсовая 10000 ₽, предоплата 4000 (не половина — чтобы видеть, что суммы берутся из заказа)."""

    def course(self, status="awaiting_prepayment", **extra):
        self.order("A", COURSE, status, focus="A", price=10000, prepaid_amount=4000, claimed_by=11, **extra)

    def assertNotPaid(self, session, status="awaiting_prepayment"):
        self.assertEqual(session["status"], status)
        self.assertFalse(session.get("payment_claim_note"))


class Paid(PayHarness):
    async def test_prepayment(self):
        self.course()
        event, session = await self.run_turn("скинула денежку", sent("скинула денежку"), paid("all"))
        self.assertEqual(session["status"], "in_progress")
        self.assertIn("4000", session["payment_claim_note"])
        self.assertEqual(event.sent, [f"{phrases.payment_noted(False)}\n\n{phrases.ASK_RECEIPT}"])
        self.assertEqual(self.kinds(), ["chat", "chat"], "ответ пишет код — третьего вызова нет")

    async def test_balance_goes_through_the_release_window(self):
        self.course("awaiting_final_payment")
        event, session = await self.run_turn("Доплатила 6000, чек пришлю", sent("доплатила 6000"), paid("all"))
        self.assertEqual(session["status"], "awaiting_final_release")
        self.assertEqual(event.sent, [phrases.payment_noted(True)], "чек уже обещан — не просим")

    async def test_question_is_answered_after_the_note(self):
        self.course()
        event, _ = await self.run_turn("Перевела! А правки платные?", sent("перевела", "правки платные?"), paid("all"),
                                       text_resp("Правки в рамках темы бесплатны"), claims(money_received=True))
        self.assertEqual(event.sent[0].split("\n\n"),
                         [phrases.payment_noted(False), "Правки в рамках темы бесплатны", phrases.ASK_RECEIPT])

    async def test_no_second_thanks(self):
        for extra in ("Спасибо, оплату отметила", "—", "Поняла, спасибо!"):
            with self.subTest(extra):
                self.course()
                event, _ = await self.run_turn("перевела, гляньте", sent("перевела", "гляньте"), paid("all"), text_resp(extra))
                self.assertEqual(event.sent, [f"{phrases.payment_noted(False)}\n\n{phrases.ASK_RECEIPT}"])
        self.assertEqual(turn_loop.without_thanks("Спасибо, оплату отметила. Правки бесплатны"), "Правки бесплатны")

    async def test_paid_and_then_the_answer_fails(self):
        self.course()
        event, session = await self.run_turn("Перевела! А если?", sent("перевела", "а если?"), paid("all"),
                                             text_resp("Стоимость 9999 ₽"), text_resp("Стоимость 9999 ₽"))
        self.assertEqual(session["status"], "in_progress")
        self.assertTrue(session["paused"])
        self.assertTrue(event.sent[0].startswith(phrases.payment_noted(False)))
        self.assertIn("Оплата отмечена", session["escalation_reason"])


class NotPaid(PayHarness):
    async def test_two_readings_must_agree(self):
        for verdict in ("part", "dispute"):
            with self.subTest(verdict):
                self.course()
                event, session = await self.run_turn("ну я же перевела уже", sent("перевела"), paid(verdict))
                self.assertPerson(event, session)
                self.assertNotPaid(session)
                self.assertIn("К оплате: 4000 ₽. Оплата НЕ отмечена", session["escalation_reason"])

    async def test_not_yet_is_answered_in_words(self):
        for verdict in ("not_yet", "unclear"):
            with self.subTest(verdict):
                self.course()
                event, session = await self.run_turn("перевожу", sent("перевожу"), paid(verdict),
                                                     text_resp("Хорошо, жду"), claims())
                self.assertEqual(event.sent, ["Хорошо, жду"])
                self.assertNotPaid(session)

    async def test_another_amount_never_reaches_the_second_reading(self):
        for text in ("Перевела 3000", "Перевела 3 тысячи", "Перевела сразу 10000"):
            with self.subTest(text):
                self.course()
                event, session = await self.run_turn(text, sent("перевела"))
                self.assertPerson(event, session)
                self.assertNotPaid(session)
                self.assertIn("другую сумму", session["escalation_reason"])

    async def test_invented_client_words(self):
        self.course()
        event, session = await self.run_turn("завтра переведу", sent("я перевела"), text_resp("Хорошо, жду перевод"), claims())
        self.assertEqual(event.sent, ["Хорошо, жду перевод"])
        self.assertNotPaid(session)

    async def test_saying_paid_without_the_action_is_not_sent(self):
        self.course("awaiting_final_payment")
        event, session = await self.run_turn("скиньте файлы, завтра доплачу", text_resp("Оплату получила, отправляю файлы"),
                                             claims(money_received=True), text_resp("Файлы — после доплаты"), claims())
        self.assertEqual(event.sent, ["Файлы — после доплаты"])
        self.assertNotPaid(session, "awaiting_final_payment")

    async def test_failed_second_reading_gives_the_turn_to_the_old_code(self):
        self.course()
        _, session = await self.run_turn("перевела", sent("перевела"), text_resp("не вызвала"), tool_resp(reader.TOOL_NAME, {
            "kind": reader.PAYMENT, "order_id": "A", "fields": {}, "question": "", "payment_state": reader.SENT, "paid_amount": 0}))
        self.assertTrue(self.loop_event()["handed_over"])
        self.assertEqual(session["status"], "in_progress", "отметил прежний код")

    async def test_person(self):
        self.course()
        event, session = await self.run_turn("верните деньги", person("требует вернуть деньги"), paid("dispute"))
        self.assertPerson(event, session)
        self.assertNotPaid(session)

    async def test_topped_up_after_a_part_does_not_need_a_person(self):
        self.course()
        event, session = await self.run_turn("доплатила, всё перевела", person("неполная оплата"), paid("all"),
                                             sent("доплатила"), paid("all"))
        self.assertEqual(session["status"], "in_progress")
        self.assertFalse(session["paused"])

    async def test_model_may_insist_on_a_person(self):
        self.course()
        event, session = await self.run_turn("всё перевела, но вы ужасны", person("жалоба"), paid("all"), person("жалоба"))
        self.assertPerson(event, session)
        self.assertNotPaid(session)

    async def test_another_amount_goes_to_a_person_at_once(self):
        self.course()
        event, session = await self.run_turn("перевела 3000", person("другая сумма"))
        self.assertPerson(event, session)
        self.assertEqual(self.kinds(), ["chat"])

    async def test_prepayment_cannot_be_paid_in_the_turn_that_asked_for_it(self):
        self.quoted()
        event, session = await self.run_turn("Беру! а план будет?", act(turn_loop.REQUEST_PREPAYMENT, "беру", also_asked="план"),
                                             sent("беру"), text_resp("План согласуете с руководителем"), claims())
        self.assertNotPaid(session)
        self.assertIn(REQUISITES["phone"], event.sent[0])


class AfterResume(PayHarness):
    """Обещанный ответ после «▶️ Включить бота» на стадии оплаты (issues.md #89, #95)."""

    async def paused(self, text="скинула 200, остальное потом", *responses):
        await self.run_turn(text, *(responses or [person("часть предоплаты")]))
        self.client = Client()

    async def resume(self, *responses):
        await control_bot._apply_resume_generic(Client(), "irina", CHAT)
        self.script[:] = responses
        await scheduler.check_resumed_chats(self.client, "irina", "Ирина")
        return agent.db.get_session("irina", CHAT)

    def card(self):
        session = agent.db.get_session("irina", CHAT) | {"persona": "irina", "chat_id": CHAT}
        return control_bot._escalation_card(session)[0]

    async def test_client_is_told_the_amount_once(self):
        self.course()
        await self.paused()
        answer = phrases.whole_amount_needed(4000, False)
        session = await self.resume(paid("part"))
        self.assertIn("4000 ₽", answer)
        self.assertEqual(self.client.sent, [(CHAT, answer)])
        self.assertFalse(session["paused"])
        self.assertNotPaid(session)
        await scheduler.check_resumed_chats(self.client, "irina", "Ирина")
        self.assertEqual(len(self.client.sent), 1, "второй раз не пишем")

    async def test_old_message_never_marks_the_payment(self):
        for verdict in ("all", "not_yet", "dispute", "unclear", ""):
            with self.subTest(verdict):
                self.course()
                await self.paused()
                session = await self.resume(paid(verdict))
                self.assertNotPaid(session)
                self.assertEqual(self.client.sent, [])
                self.assertTrue(session["paused"])

    async def test_balance(self):
        self.course("awaiting_final_payment")
        await self.paused("доплатила 2000")
        await self.resume(paid("part"))
        self.assertIn("нужна вся доплата — 6000 ₽", self.client.sent[0][1])

    async def test_overpaid_is_never_asked_for_more(self):
        for text in ("оплатила сразу все 10000", "то ли 3900, то ли 4000 перевела"):
            with self.subTest(text):
                self.course()
                await self.paused(text)
                session = await self.resume()
                self.assertEqual(self.client.sent, [])
                self.assertTrue(session["paused"])

    async def test_calls_the_admin_again_when_it_cannot_answer(self):
        self.course()
        await self.paused("верните деньги", person("возврат"), paid("dispute"))
        session = await self.resume(paid("dispute"))
        self.assertEqual(self.client.sent, [], "клиенту «вернусь» уже обещано — второй раз не пишем")
        self.assertTrue(session["paused"])

    async def test_message_written_during_the_pause_is_a_normal_turn(self):
        self.course()
        await self.paused()
        await self.run_turn("докинула остальное")
        session = await self.resume(sent("докинула остальное"), paid("all"))
        self.assertEqual(session["status"], "in_progress")
        self.assertIn(phrases.payment_noted(False), self.client.sent[0][1])

    async def test_card_says_what_the_button_does(self):
        self.course()
        await self.paused()
        self.assertIn("нужна вся сумма — 4000 ₽", self.card())
        self.assertNotIn("цена прежняя", self.card())
        self.order("B", ESSAY, "awaiting_prepayment", price=2000, prepaid_amount=1000)
        self.assertNotIn("Если просто включить", self.card(), "ждут оплаты два заказа — сам не ответит")

    async def test_two_orders_waiting_nothing_is_sent(self):
        self.course()
        await self.paused()
        self.order("B", ESSAY, "awaiting_prepayment", price=2000, prepaid_amount=1000)
        await self.resume()
        self.assertEqual(self.client.sent, [])


class Requisites(PayHarness):
    async def test_written_by_code(self):
        for status, amount, word in (("awaiting_prepayment", 4000, "Предоплата"), ("awaiting_final_payment", 6000, "Доплата")):
            with self.subTest(status):
                self.course(status)
                event, session = await self.run_turn("куда переводить?", tool_resp(turn_loop.SEND_REQUISITES, {"also_asked": ""}))
                self.assertEqual(event.sent, [f"Конечно\n\n{phrases.requisites_again(None, amount, word == 'Доплата', REQUISITES)}"])
                self.assertIn(f"{word} — {amount} ₽", event.sent[0])
                self.assertNotPaid(session, status)

    async def test_model_cannot_write_them(self):
        self.course()
        with mock.patch.object(agent, "_payment_requisites", lambda p: {**REQUISITES, "phone": "+79990001122"}):
            event, _ = await self.run_turn("куда?", text_resp("Переводите на 89990001122"), text_resp("Жду перевод"), claims())
        self.assertEqual(event.sent, ["Жду перевод"])


class WhoTakesTheTurn(PayHarness):
    async def test_facts_name_the_amount_due(self):
        self.course("awaiting_final_payment")
        await self.run_turn("сколько осталось?", text_resp("Осталось 6000 ₽"), claims())
        self.assertIn("К оплате сейчас: 6000 ₽, предоплату 4000 ₽ клиент уже внёс", self.last_input(0))

    async def test_two_orders_waiting_go_to_the_old_code(self):
        self.course()
        self.order("B", ESSAY, "awaiting_prepayment", price=2000, prepaid_amount=1000)
        await self.run_turn("перевела", tool_resp(reader.TOOL_NAME, {
            "kind": reader.OTHER, "order_id": "A", "fields": {}, "question": ""}), text_resp("За какую работу?"))
        self.assertFalse([e for e in self.events() if e["event"] == "agent_loop"])

    async def test_paying_for_another_named_order_goes_to_the_old_code(self):
        self.course()
        self.order("B", ESSAY, "quoted", price=2000)
        _, session = await self.run_turn("за эссе перевела", sent("перевела"), paid("all"), tool_resp(reader.TOOL_NAME, {
            "kind": reader.OTHER, "order_id": "B", "fields": {}, "question": ""}), text_resp("Минутку"))
        self.assertTrue(self.loop_event()["handed_over"])
        course = next(o for o in agent.db.list_chat_orders("irina", CHAT) if o["order_id"] == "A")
        self.assertNotPaid(course)

    async def test_receipt_picture_and_off_switch_go_to_the_old_code(self):
        self.course()
        base = {"status": "awaiting_prepayment", "price": 100, "prepaid_amount": 50, "saved": True, "greeted": True, "messages": [{}]}
        self.assertTrue(agent._loop_takes(base, "вот чек", None))
        self.assertFalse(agent._loop_takes(base, "вот чек", ["a.jpg"]))
        with mock.patch.object(agent, "AGENT_LOOP", "off"):
            await self.run_turn("перевела", tool_resp(reader.TOOL_NAME, {
                "kind": reader.PAYMENT, "order_id": "A", "fields": {}, "question": "", "payment_state": reader.SENT, "paid_amount": 0}))
        self.assertFalse([e for e in self.events() if e["event"] == "agent_loop"])

    async def test_unclear_receipt_sent_earlier_is_asked_again(self):
        self.course(payment_proof_paths=["a.jpg"])
        with mock.patch.object(agent, "_run_tool", side_effect=lambda n, a, *r: (
                r[-1].update(payment_receipt_rerequested=True), {"error": "оплата НЕ записана"})[1]):
            event, session = await self.run_turn("перевела", sent("перевела"), paid("all"))
        self.assertEqual(event.sent, [phrases.receipt_unclear(4000)])
        self.assertNotPaid(session)


if __name__ == "__main__":
    unittest.main()
