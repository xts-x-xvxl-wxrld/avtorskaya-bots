"""Какую скидку получает заказ (issues.md #62, #63).

Правила владельца (2026-12-22, по исходному скрипту продаж):
- новый клиент, назвавший, кто его порекомендовал, скидки не получает (прежние 1000 ₽ отменены);
- рекомендатель получает 1000 ₽ на следующий заказ за каждого приведённого клиента, по одному
  кредиту на заказ, остальные переходят на следующие; кредит заработан, когда приведённый клиент
  оплатил заказ (и оплата не помечена «⏸ Оплаты нет»);
- скидка за сомнение (10 %) — только на первый заказ клиента; скидки не складываются;
- заказ, рассчитанный до #63 со скидкой новому клиенту, сохраняет её до конца.

Живой тест 2026-12-18 (#62): у клиента с реферальной скидкой (9100 − 1000 = 8100) «дорого» подняло
цену до 8190 (скидка за сомнение заменила реферальную). Здесь же проверяется, что цена после
offer_decline_discount никогда не растёт.

Запуск:  python -m unittest discover -s tests -v
"""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from test_tool_skip_guards import FakeEvent, GuardHarness  # noqa: E402

CHAT = FakeEvent.chat_id
# Срок через 40 дней — без срочности: курсовая 7000; кредит −1000 = 6000; скидка за сомнение −10% = 6300.
ORDER = {"work_type": "курсовая", "topic": "Маркетинговая стратегия компании",
         "deadline": time.strftime("%Y-%m-%d", time.localtime(time.time() + 40 * 86400)),
         "originality": "70%", "wishes": "нет"}
REQUISITES = {"IRINA_PAYMENT_PHONE": "+70000000000", "IRINA_PAYMENT_BANK": "Тестбанк",
              "IRINA_PAYMENT_RECIPIENT": "Тест Т."}


def paid_order(chat_id: int, order_id: str, persona: str = "irina", status: str = "in_progress") -> None:
    db.save_session(persona, chat_id, messages=[], collected=dict(ORDER), greeted=True, done=False,
                    status=status, order_id=order_id, saved=True, price=7000)


def referred_client(chat_id: int, referrer: int = CHAT, paid: bool = True) -> None:
    """Клиент chat_id пришёл по рекомендации referrer (и оплатил заказ, если paid)."""
    db.save_session("irina", chat_id, messages=[], collected=dict(ORDER), greeted=True, done=False,
                    status="collecting", order_id=f"r{chat_id}")
    db.record_referral(chat_id, f"r{chat_id}", "@referrer", referrer, "username", 1000)
    if paid:
        paid_order(chat_id, f"r{chat_id}")


class Base(GuardHarness):
    def setUp(self):
        super().setUp()
        self._env = mock.patch.dict(os.environ, REQUISITES)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        super().tearDown()

    def quoted(self, order_id="cur", **collected):
        db.save_session("irina", CHAT, messages=[], collected={**ORDER, **collected}, greeted=True,
                        done=False, status="collecting", order_id=order_id)
        session = db.get_session("irina", CHAT, order_id=order_id)
        saved = agent._tool_save_order("Ирина", "irina", CHAT, None, session)
        db.persist_session("irina", CHAT, session, messages=[], greeted=True, done=False)
        return session, saved

    def hesitate_then_pay(self, session):
        offer = agent._tool_offer_decline_discount("Ирина", CHAT, None, session)
        pay = agent._tool_request_prepayment("Ирина", "irina", CHAT, None, session)
        return offer, pay


class NewClientWithReferrer(Base):
    def test_naming_a_referrer_gives_the_new_client_no_discount(self):
        session, saved = self.quoted(referral="Маша")
        self.assertEqual(saved["price"], 7000, "скидки новому клиенту за рекомендацию больше нет")
        self.assertEqual(session["discount_type"], "none")

    def test_calculate_price_ignores_a_discount_the_model_asks_for(self):
        db.save_session("irina", CHAT, messages=[], collected={**ORDER, "referral": "Маша"}, greeted=True,
                        done=False, status="collecting", order_id="cur")
        session = db.get_session("irina", CHAT, order_id="cur")
        result = agent._tool_calculate_price(session["collected"], {"discount_type": "referral"}, CHAT, session)
        self.assertEqual(result["price"], 7000)

    def test_new_client_still_gets_the_first_order_hesitation_discount(self):
        session, _ = self.quoted(referral="Маша")
        offer, pay = self.hesitate_then_pay(session)
        self.assertEqual(offer["price"], 6300)
        self.assertNotIn("note", offer)
        self.assertEqual(pay["amount"], 3150)
        self.assertEqual(session["discount_type"], "decline_offer")


class HesitationOnlyOnFirstOrder(Base):
    def test_repeat_client_keeps_the_price_and_is_told_why(self):
        paid_order(CHAT, "old")
        session, saved = self.quoted()
        self.assertEqual(saved["price"], 7000)
        offer, pay = self.hesitate_then_pay(session)
        self.assertEqual(offer["price"], 7000, "на повторный заказ скидки за сомнение нет")
        # issues.md #70: без причины («только на первый заказ») и без «не положена» — модель пересказывала это
        # клиенту, который скидку не просил
        self.assertIn("Если клиент сам не просил скидку — о скидке не упоминай вовсе", offer["note"])
        self.assertIn("на этот заказ скидку сделать не можем", offer["note"])
        self.assertNotIn("не положена", offer["note"])
        self.assertIn("escalate_to_admin", offer["note"])
        # issues.md #82: цена звучит утвердительно, без «подходит?»
        self.assertNotIn("спроси, подходит ли", offer["note"])
        self.assertIn("без вопроса «подходит?»", offer["note"])
        self.assertEqual(pay["amount"], 3500)
        self.assertEqual(session["status"], "awaiting_prepayment")
        self.assertEqual(session["discount_type"], "none")

    def test_paid_order_with_the_other_persona_counts_too(self):
        paid_order(CHAT, "old", persona="albert")
        session, _ = self.quoted()
        offer, _ = self.hesitate_then_pay(session)
        self.assertEqual(offer["price"], 7000)

    def test_unpaid_abandoned_order_in_history_does_not_use_it_up(self):
        db.save_session("irina", CHAT, messages=[], collected=dict(ORDER), greeted=True, done=False,
                        status="declined", order_id="gone", discount_type="decline_offer")
        db.archive_order("irina", CHAT, db.get_order("gone"))
        session, _ = self.quoted()
        offer, _ = self.hesitate_then_pay(session)
        self.assertEqual(offer["price"], 6300)

    def test_price_never_goes_up_after_a_hesitation(self):
        # #62: та же проверка для каждого случая — цена после offer_decline_discount не выше прежней
        for setup in (lambda: None, lambda: paid_order(CHAT, "old"), lambda: referred_client(500)):
            with self.subTest(setup=setup):
                self.tearDown()
                self.setUp()
                setup()
                session, saved = self.quoted()
                offer = agent._tool_offer_decline_discount("Ирина", CHAT, None, session)
                self.assertLessEqual(offer["price"], saved["price"])


class ReferrerCredit(Base):
    def test_earned_credit_takes_1000_off_the_next_order(self):
        referred_client(500)
        session, saved = self.quoted()
        self.assertEqual(saved["price"], 6000)
        self.assertEqual(session["discount_type"], "referral_credit")
        self.assertIn("1000 ₽ за рекомендацию", saved["note"])
        pay = agent._tool_request_prepayment("Ирина", "irina", CHAT, None, session)
        self.assertEqual(pay["amount"], 3000)
        self.assertEqual(db.referral_credit_on_order("cur"), 1000)
        self.assertEqual(db.get_referral(500)["state"], "used")

    def test_calculate_price_shows_the_credit_before_the_order_is_saved(self):
        referred_client(500)
        db.save_session("irina", CHAT, messages=[], collected=dict(ORDER), greeted=True, done=False,
                        status="collecting", order_id="cur")
        session = db.get_session("irina", CHAT, order_id="cur")
        result = agent._tool_calculate_price(session["collected"], {}, CHAT, session)
        self.assertEqual(result["price"], 6000)
        self.assertEqual(db.get_referral(500)["state"], "pending", "calculate_price ничего не списывает")

    def test_credit_is_not_earned_before_the_referred_client_pays(self):
        referred_client(500, paid=False)
        _, saved = self.quoted()
        self.assertEqual(saved["price"], 7000)
        self.assertEqual(db.get_referral(500)["state"], "pending")

    def test_credit_is_not_earned_while_the_payment_is_marked_not_found(self):
        referred_client(500)
        db.save_session("irina", 500, messages=[], collected=dict(ORDER), greeted=True, done=False,
                        order_id="r500", paused=True, escalation_reason=db.PAYMENT_NOT_FOUND_REASON)
        _, saved = self.quoted()
        self.assertEqual(saved["price"], 7000)

    def test_one_credit_per_order_and_the_rest_carry_over(self):
        referred_client(500)
        referred_client(501)
        _, first = self.quoted("A")
        self.assertEqual(first["price"], 6000, "два кредита на один заказ не складываются")
        _, second = self.quoted("B")
        self.assertEqual(second["price"], 6000, "второй кредит — на следующий заказ")
        _, third = self.quoted("C")
        self.assertEqual(third["price"], 7000, "кредиты кончились")

    def test_hesitation_does_not_stack_on_a_credit(self):
        referred_client(500)
        session, _ = self.quoted()
        offer, pay = self.hesitate_then_pay(session)
        self.assertEqual(offer["price"], 6000)
        self.assertIn("скидки не складываются", offer["note"])
        self.assertEqual(pay["amount"], 3000)
        self.assertEqual(session["discount_type"], "referral_credit")

    def test_credit_earned_after_the_quote_does_not_change_the_deposit(self):
        session, saved = self.quoted()
        self.assertEqual(saved["price"], 7000)
        referred_client(500)   # кредит заработан уже после того, как клиент услышал цену
        pay = agent._tool_request_prepayment("Ирина", "irina", CHAT, None, session)
        self.assertEqual(pay["amount"], 3500, "предоплата — от названной цены")
        self.assertEqual(db.get_referral(500)["state"], "pending", "кредит остаётся на следующий заказ")

    def test_manually_priced_order_does_not_take_the_credit(self):
        referred_client(500)
        _, saved = self.quoted(work_type="что-то странное")
        self.assertIsNone(saved["price"])
        self.assertEqual(db.get_referral(500)["state"], "pending", "кредит остаётся на заказ с ценой")

    def test_declined_order_gives_the_credit_back(self):
        referred_client(500)
        session, _ = self.quoted()
        agent._tool_decline_order("Ирина", CHAT, None, session, "техническая тема")
        self.assertEqual(db.get_referral(500)["state"], "pending")
        self.assertEqual(session["discount_type"], "none")


class OrdersQuotedBeforeTheChange(Base):
    def test_old_new_client_discount_is_kept_for_the_deposit(self):
        db.save_session("irina", CHAT, messages=[], collected={**ORDER, "referral": "Маша"}, greeted=True,
                        done=False, status="quoted", order_id="cur", saved=True, price=6000,
                        discount_type="referral")
        session = db.get_session("irina", CHAT, order_id="cur")
        pay = agent._tool_request_prepayment("Ирина", "irina", CHAT, None, session)
        self.assertEqual(pay["amount"], 3000, "иначе предоплата выросла бы на 500 ₽ от названной цены")
        self.assertEqual(session["discount_type"], "referral")


if __name__ == "__main__":
    unittest.main()
