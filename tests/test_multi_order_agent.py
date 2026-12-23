"""Офлайн-тесты агента с несколькими открытыми заказами одного клиента (issues.md #36):
start_new_order рядом с открытым заказом, switch_order, неявная привязка сообщения к заказу
(фокус, совпадение по стадии, устаревший фокус, поправка «нет, я про другую», reply),
пометки заказа на сообщениях и файлах, оплата при одном и двух заказах, ждущих оплаты.

Модель подменена скриптом ответов, БД — временный SQLite (стенд из test_tool_skip_guards).

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, db  # noqa: E402
from test_tool_skip_guards import FakeEvent, GuardHarness, text_resp, tool_resp  # noqa: E402

CHAT = FakeEvent.chat_id
COURSE = {"work_type": "Курсовая", "topic": "Маркетинг в соцсетях", "deadline": "2027-01-20", "originality": "70%"}
ESSAY = {"work_type": "Эссе", "topic": "Философия Канта", "deadline": "2027-01-10", "originality": "60%",
         "page_count": 5, "wishes": "нет"}
ESSAY_DRAFT = {"work_type": "Эссе", "topic": "Философия Канта"}   # сбор данных ещё идёт
REQUISITES = {"phone": "+7", "recipient": "Ирина И.", "bank": "Банк"}


def hours_ago(h: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - h * 3600))


class MultiHarness(GuardHarness):
    def setUp(self):
        super().setUp()
        self.seen_messages = []          # полные запросы к «модели» — проверяем промпт и пометки
        inner = ai_client.chat

        def recording_chat(messages, tools, tool_choice=None, meta=None, **kw):
            self.seen_messages.append(messages)
            return inner(messages, tools, tool_choice=tool_choice, meta=meta)

        ai_client.chat = recording_chat
        patcher = mock.patch.object(agent, "_payment_requisites", return_value=REQUISITES)
        patcher.start()
        self.addCleanup(patcher.stop)

    def order(self, order_id, collected, status, focus=None, focus_set_at=None, history=None, **extra):
        fields = dict(status=status, order_id=order_id, saved=status != "collecting", **extra)
        if focus:
            fields.update(focus_order_id=focus, focus_set_at=focus_set_at or hours_ago(0.1))
        db.save_session("irina", CHAT, messages=history or [], collected=collected, greeted=True, done=False, **fields)

    def two_orders(self, focus="A", focus_set_at=None, a_status="in_progress", b_status="collecting",
                   a_extra=None, b_extra=None, history=None):
        self.order("A", COURSE, a_status, price=10000, prepaid_amount=5000, claimed_by=11, **(a_extra or {}))
        self.order("B", ESSAY_DRAFT if b_status == "collecting" else ESSAY, b_status, focus=focus, focus_set_at=focus_set_at, history=history,
                   **(b_extra or {}))

    def state_text(self, call=0) -> str:
        return self.seen_messages[call][-1]["content"]


class NewOrderAlongsideOpenOne(MultiHarness):
    async def test_start_new_order_does_not_refuse_and_keeps_the_first_order(self):
        self.order("A", COURSE, "in_progress", price=10000, prepaid_amount=5000, claimed_by=11)
        event, session = await self.run_turn(
            "И ещё нужно эссе по философии",
            tool_resp("start_new_order"), text_resp("Хорошо! Подскажите тему эссе"))
        self.assertNotIn("error", self.calls[1]["last_tool"])
        self.assertNotEqual(session["order_id"], "A")
        self.assertEqual(session["status"], "collecting")
        self.assertEqual(session["collected"], {})
        self.assertEqual(session["focus_order_id"], session["order_id"])
        a = db.get_order("A")
        self.assertEqual((a["status"], a["claimed_by"], a["price"]), ("in_progress", 11, 10000), "первый заказ не тронут")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 2)
        self.assertEqual(session["messages"][-2]["order"], session["order_id"], "сообщение отнесено к новому заказу")

    def test_prompt_no_longer_says_to_escalate_a_parallel_order(self):
        prompt = agent._static_system_prompt()
        self.assertNotIn("не пытайся\n  вести два заказа сразу", prompt)
        self.assertIn("switch_order", prompt)
        start = next(t for t in agent.TOOLS if t["function"]["name"] == "start_new_order")
        self.assertNotIn("escalate_to_admin", start["function"]["description"])
        escalate = next(t for t in agent.TOOLS if t["function"]["name"] == "escalate_to_admin")
        self.assertNotIn("НЕСКОЛЬКО", escalate["function"]["description"])

    async def test_finished_declined_order_goes_to_history(self):
        self.order("D", {"work_type": "Курсовая", "topic": "Веб-приложение"}, "declined", focus="D",
                   decline_reason="тех")
        event, session = await self.run_turn("А эссе по истории возьмёте?",
                                             tool_resp("start_new_order"), text_resp("Конечно! Какая тема?"))
        self.assertIsNone(db.get_order("D"))
        self.assertEqual([o["order_id"] for o in db.list_past_orders("irina", CHAT)], ["D"])
        self.assertEqual([o["order_id"] for o in db.list_chat_orders("irina", CHAT)], [session["order_id"]])


class ImplicitAttribution(MultiHarness):
    async def test_follow_up_without_clue_stays_on_the_focused_order(self):
        history = [
            {"role": "user", "content": "Как там курсовая?", "order": "A"},
            {"role": "assistant", "content": "Работа у исполнителя, всё по плану", "order": "A"},
        ]
        self.two_orders(focus="A", history=history)
        event, session = await self.run_turn("А к какому числу будет готово?", text_resp("Ориентируемся на 20 января"))
        self.assertEqual(session["order_id"], "A")
        self.assertEqual(session["messages"][-2]["order"], "A")
        self.assertEqual(session["messages"][-1]["order"], "A")
        state = self.state_text()
        self.assertIn("[Открытые заказы клиента]", state)
        self.assertIn("id=A", state)
        self.assertIn("id=B", state)
        self.assertIn("«курсовая»", state)
        self.assertNotIn("Фокус устарел", state)
        earlier = [m["content"] for m in self.seen_messages[0][1:-1]]
        self.assertEqual(earlier, ["[курсовая] Как там курсовая?", "[курсовая] Работа у исполнителя, всё по плану"])
        self.assertFalse(any("order" in m or "tg_id" in m for m in self.seen_messages[0]), "служебные ключи модели не уходят")

    async def test_single_order_prompt_has_no_orders_block_and_no_markers(self):
        self.order("A", COURSE, "in_progress", focus="A", history=[{"role": "user", "content": "Привет", "order": "A"}])
        await self.run_turn("Как дела с работой?", text_resp("Всё по плану"))
        self.assertNotIn("[Открытые заказы клиента]", self.state_text())
        self.assertEqual(self.seen_messages[0][1]["content"], "Привет")

    async def test_stale_focus_tells_the_model_to_ask(self):
        self.two_orders(focus="A", focus_set_at=hours_ago(30))
        await self.run_turn("Подскажите, а что со сроками?", text_resp("Это по курсовой или по эссе?"))
        self.assertIn("Фокус устарел", self.state_text())

    async def test_remarks_land_on_the_delivered_order_even_when_focus_is_elsewhere(self):
        self.two_orders(focus="A", a_status="in_progress", b_status="completed",
                        b_extra={"claimed_by": 22, "delivered_at": hours_ago(1), "price": 3000})
        event, session = await self.run_turn(
            "Спасибо, но введение коротковато",
            tool_resp("request_correction", {"description": "Расширить введение"}), text_resp("Передала исполнителю"))
        self.assertEqual(session["order_id"], "B")
        self.assertEqual(session["status"], "revision_requested")
        self.assertEqual(db.get_order("A")["status"], "in_progress")
        self.assertEqual(session["messages"][-2]["order"], "B")

    async def test_remarks_with_two_delivered_orders_ask_instead_of_guessing(self):
        self.two_orders(focus=None, a_status="completed", b_status="completed",
                        a_extra={"delivered_at": hours_ago(1)},
                        b_extra={"claimed_by": 22, "delivered_at": hours_ago(1)})
        db.save_session("irina", CHAT, messages=[], collected={}, greeted=True, done=False, order_id="new",
                        status="collecting", saved=False, focus_order_id="new")
        event, session = await self.run_turn(
            "Там нужно поправить список литературы",
            tool_resp("request_correction", {"description": "Список литературы"}),
            text_resp("Это по курсовой или по эссе?"))
        self.assertIn("подходит к нескольким заказам", self.calls[1]["last_tool"])
        self.assertEqual(db.get_order("A")["status"], "completed")
        self.assertEqual(db.get_order("B")["status"], "completed")

    async def test_client_correction_reattributes_the_previous_exchange(self):
        history = [
            {"role": "user", "content": "Можно добавить пару источников?", "order": "A"},
            {"role": "assistant", "content": "Передам исполнителю курсовой", "order": "A"},
        ]
        self.two_orders(focus="A", history=history)
        event, session = await self.run_turn(
            "Нет, я про эссе",
            tool_resp("switch_order", {"order_id": "B", "reattribute_previous": True}),
            text_resp("Поняла, по эссе. Запишу в пожелания"))
        self.assertEqual(session["focus_order_id"], "B")
        self.assertEqual([m["order"] for m in session["messages"]], ["B", "B", "B", "B"])
        self.assertIn('"order_id": "B"', self.calls[1]["last_tool"])

    async def test_explicit_order_id_on_a_tool_moves_focus(self):
        self.two_orders(focus="A")
        event, session = await self.run_turn(
            "По эссе: пожеланий нет",
            tool_resp("update_order", {"order_id": "B", "wishes": "нет, всё стандартно"}), text_resp("Принято"))
        self.assertEqual(session["order_id"], "B")
        self.assertEqual(session["collected"]["wishes"], "нет, всё стандартно")
        self.assertNotIn("wishes", db.get_order("A")["collected"])

    async def test_update_order_on_a_paid_order_is_refused_with_a_hint(self):
        self.order("A", COURSE, "in_progress", focus="A")
        event, session = await self.run_turn(
            "Поменяйте тему на другую",
            tool_resp("update_order", {"topic": "Новая тема"}), text_resp("Сейчас разберусь и вернусь к Вам"))
        self.assertIn("start_new_order", self.calls[1]["last_tool"])
        self.assertEqual(db.get_order("A")["collected"]["topic"], COURSE["topic"])

    async def test_reply_to_a_tagged_message_moves_focus_before_the_model(self):
        history = [{"role": "assistant", "content": "Эссе готово", "order": "B", "tg_id": 555}]
        self.two_orders(focus="A", history=history)
        event = FakeEvent()
        event.message = SimpleNamespace(reply_to_msg_id=555, file=None)
        self.script = [text_resp("Поняла")]
        await agent._process_message("irina", "Ирина", event, "А можно чуть подробнее?")
        session = db.get_session("irina", CHAT)
        self.assertEqual(session["focus_order_id"], "B")
        self.assertIn("В фокусе — «эссе»", self.state_text())

    async def test_uploaded_files_are_tagged_with_the_attributed_order(self):
        self.two_orders(focus="B")
        upload = Path(self._tmp.name) / "metodichka.pdf"
        upload.write_bytes(b"%PDF")
        self.script = [text_resp("Спасибо, получила")]
        await agent._process_message("irina", "Ирина", FakeEvent(), "Вот методичка", [str(upload)])
        self.assertEqual(db.file_order_tags("irina", CHAT), {str(upload): "B"})

    def test_staff_get_only_the_files_of_their_order(self):
        from bot import control_bot
        upload_dir = Path(self._tmp.name) / "uploads"
        chat_dir = upload_dir / "irina" / str(CHAT)
        chat_dir.mkdir(parents=True)
        for name, order in (("a.pdf", "A"), ("b.pdf", "B"), ("old.pdf", None)):
            (chat_dir / name).write_bytes(b"x")
            if order:
                db.tag_uploaded_file(str(chat_dir / name), order, "irina", CHAT)
        with mock.patch.object(agent, "UPLOADS_DIR", upload_dir):
            files_a = {Path(f).name for f in control_bot._uploaded_files("irina", CHAT, None, "A")}
            files_b = {Path(f).name for f in control_bot._uploaded_files("irina", CHAT, None, "B")}
        self.assertEqual(files_a, {"a.pdf", "old.pdf"}, "непомеченный старый файл — по прежнему правилу")
        self.assertEqual(files_b, {"b.pdf", "old.pdf"})


class Payments(MultiHarness):
    def confirm_turn(self, *responses):
        return self.run_turn("Оплатил", tool_resp("confirm_payment_sent"), *responses)

    async def test_one_order_awaiting_payment_gets_it_even_if_not_in_focus(self):
        self.two_orders(focus="B", a_status="awaiting_prepayment", b_status="collecting")
        event, session = await self.confirm_turn(text_resp("Спасибо! Передала исполнителю"))
        self.assertEqual(db.get_order("A")["status"], "in_progress")
        self.assertEqual(session["focus_order_id"], "A")
        self.assertEqual(db.get_order("B")["status"], "collecting")

    async def seed_two_awaiting(self, proof_on="A"):
        self.order("A", COURSE, "awaiting_prepayment", price=10000, prepaid_amount=5000,
                   payment_proof_paths=["/proofs/chek.jpg"] if proof_on == "A" else [])
        self.order("B", ESSAY, "awaiting_prepayment", price=3000, prepaid_amount=1500, focus="A",
                   payment_proof_paths=["/proofs/chek.jpg"] if proof_on == "B" else [])

    async def test_two_awaiting_amount_on_receipt_picks_the_order(self):
        await self.seed_two_awaiting(proof_on="A")
        vision = {"amount_seen": "1 500", "recipient_seen": "Ирина И.", "looks_valid": True}
        with mock.patch.object(ai_client, "analyze_payment_screenshot", return_value=vision) as m:
            event, session = await self.confirm_turn(text_resp("Спасибо! Эссе передала исполнителю"))
        self.assertEqual(m.call_count, 1, "скриншот проверяется один раз")
        b, a = db.get_order("B"), db.get_order("A")
        self.assertEqual((b["status"], a["status"]), ("in_progress", "awaiting_prepayment"))
        self.assertEqual(b["payment_proof_paths"], ["/proofs/chek.jpg"], "скриншот переехал к оплаченному заказу")
        self.assertEqual(a["payment_proof_paths"], [])
        self.assertIn("1500", b["payment_claim_note"])

    async def test_two_awaiting_and_no_matching_amount_asks(self):
        await self.seed_two_awaiting()
        vision = {"amount_seen": 777, "recipient_seen": "Ирина И.", "looks_valid": True}
        with mock.patch.object(ai_client, "analyze_payment_screenshot", return_value=vision):
            event, session = await self.confirm_turn(text_resp("Подскажите, это за курсовую или за эссе?"))
        self.assertIn("оплата НЕ записана", self.calls[1]["last_tool"])
        self.assertEqual({db.get_order(i)["status"] for i in "AB"}, {"awaiting_prepayment"})

    async def test_two_awaiting_without_receipt_asks(self):
        await self.seed_two_awaiting(proof_on=None)
        event, session = await self.confirm_turn(text_resp("Подскажите, за какую работу перевод?"))
        self.assertIn("за какую работу", self.calls[1]["last_tool"])
        self.assertEqual({db.get_order(i)["status"] for i in "AB"}, {"awaiting_prepayment"})

    async def test_explicit_order_id_after_asking(self):
        await self.seed_two_awaiting(proof_on=None)
        event, session = await self.run_turn(
            "За эссе", tool_resp("confirm_payment_sent", {"order_id": "B"}), text_resp("Спасибо!"))
        self.assertEqual(db.get_order("B")["status"], "in_progress")
        self.assertEqual(db.get_order("A")["status"], "awaiting_prepayment")

    async def test_payment_request_names_the_work_when_several_orders_are_open(self):
        self.two_orders(focus="B", a_status="in_progress", b_status="quoted", b_extra={"price": 3000})
        event, session = await self.run_turn(
            "Да, подходит", tool_resp("request_prepayment"), text_resp("Предоплата за эссе: 1500 ₽"))
        self.assertIn("how_to_name", self.calls[1]["last_tool"])
        self.assertIn("эссе", self.calls[1]["last_tool"])

    async def test_price_guard_knows_amounts_of_the_other_order(self):
        self.two_orders(focus="B", a_status="awaiting_prepayment", b_status="collecting")
        event, session = await self.run_turn("Сколько там по курсовой?", text_resp("По курсовой предоплата 5000 ₽"))
        self.assertEqual(event.sent, ["По курсовой предоплата 5000 ₽"], "сумма другого заказа — не выдуманная")

    async def test_receipt_image_goes_to_the_order_waiting_for_payment(self):
        self.two_orders(focus="B", a_status="awaiting_prepayment", b_status="collecting")
        img = Path(self._tmp.name) / "chek.png"
        img.write_bytes(b"png")
        proofs = Path(self._tmp.name) / "proofs"
        with mock.patch.object(agent, "PAYMENT_PROOFS_DIR", proofs):
            self.script = [text_resp("Спасибо, вижу чек")]
            await agent._process_message("irina", "Ирина", FakeEvent(), "Вот чек", [str(img)])
        self.assertEqual(len(db.get_order("A")["payment_proof_paths"]), 1)
        self.assertEqual(db.get_order("B")["payment_proof_paths"], [])


class ReferralAcrossOrders(MultiHarness):
    async def test_new_client_naming_a_referrer_gets_no_discount_on_either_order(self):
        # issues.md #63: скидка за рекомендацию — рекомендателю, а не новому клиенту
        self.order("A", {**ESSAY, "referral": "Маша"}, "collecting", focus="A")
        await self.run_turn("Оформляйте", tool_resp("save_order"), text_resp("Записала"))
        self.assertEqual(db.get_order("A")["discount_type"], "none")
        self.assertEqual(db.get_referral(CHAT)["referral_text"], "Маша")

    async def test_one_credit_goes_to_only_one_of_two_live_orders(self):
        db.save_session("irina", 500, messages=[], collected=dict(ESSAY), greeted=True, done=False,
                        status="in_progress", order_id="r500")
        db.record_referral(500, "r500", "@client", CHAT, "username", 1000)
        self.order("A", dict(ESSAY), "collecting", focus="A")
        await self.run_turn("Оформляйте", tool_resp("save_order"), text_resp("Записала"))
        self.assertEqual(db.get_order("A")["discount_type"], "referral_credit")
        self.order("B", dict(ESSAY), "collecting", focus="B")
        await self.run_turn("И второе тоже оформляйте", tool_resp("save_order"), text_resp("Записала"))
        self.assertEqual(db.get_order("B")["discount_type"], "none")
        self.assertEqual(db.get_order("B")["price"], db.get_order("A")["price"] + 1000)


if __name__ == "__main__":
    unittest.main()
