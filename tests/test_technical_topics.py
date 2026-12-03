"""Офлайн-тесты отказа по технической теме (bot/pricing.py, bot/agent.py, bot/control_bot.py).

Технические работы не принимаются: персона сама вежливо отказывает клиенту (инструмент
decline_order, статус declined), чат не встаёт на паузу, а админы получают уведомление.
Примеры тем — от заказчика (2026-11): техническими считаются математика, физика, химия,
программирование/IT, инженерия, смета на ремонт здания, информационные системы, защита
информации, электрические цепи, биомеханика; экономика, бизнес-план, эконометрика и
цифровой маркетинг (SEO) — нет.

Запуск:  python -m unittest discover -s tests -v
"""
import os
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, control_bot, db  # noqa: E402
from bot.pricing import calculate_price  # noqa: E402
from test_tool_skip_guards import GuardHarness, FakeEvent, text_resp, tool_resp  # noqa: E402

TECHNICAL_TOPICS = [
    # из ответов заказчика
    "Смета на ремонт здания", "Информационные системы в менеджменте", "Защита информации на предприятии",
    "Расчёт электрической цепи", "Биомеханика в спорте",
    # то же по смыслу: программирование, инженерия, точные науки
    "Разработка веб-приложения на Django", "Телеграм-бот на Python", "Расчёт редуктора", "Анализ данных в SQL",
    "Решение дифференциальных уравнений", "Органическая химия", "Теоретическая механика", "Квантовая физика",
    "Линейная алгебра", "Нейросеть для распознавания изображений", "Проектирование базы данных для склада",
    "Мобильное приложение для доставки", "Сопротивление материалов",
]
NOT_TECHNICAL_TOPICS = [
    # из ответов заказчика
    "Разработка бизнес-плана кофейни", "Эконометрика, регрессия в Excel", "Цифровой маркетинг, SEO",
    # прочие нетехнические, часть — со словами, похожими на технические
    "Маркетинговая стратегия компании", "Анализ финансового состояния предприятия", "Электронная коммерция",
    "Информационное право", "Физическая культура и спорт", "Управление персоналом", "Программа лояльности клиентов",
    "Мотивация сотрудников", "Психология личности", "Оптимизация налогообложения",
]

TECH_COLLECTED = {"work_type": "курсовая", "topic": "Разработка веб-приложения на Django",
                  "deadline": "2099-01-01", "originality": "70%", "wishes": "нет"}
FAR_FUTURE = "2099-01-01"


class TechnicalDetection(unittest.TestCase):
    def test_technical_topics_are_flagged_and_never_priced(self):
        for topic in TECHNICAL_TOPICS:
            with self.subTest(topic):
                result = calculate_price(work_type="курсовая", topic=topic, originality="70%", deadline=FAR_FUTURE)
                self.assertTrue(result.get("technical"))
                self.assertIsNone(result["price"])

    def test_non_technical_topics_are_priced(self):
        for topic in NOT_TECHNICAL_TOPICS:
            with self.subTest(topic):
                result = calculate_price(work_type="курсовая", topic=topic, originality="70%", deadline=FAR_FUTURE)
                self.assertFalse(result.get("technical"))
                self.assertIsNotNone(result["price"])

    def test_technical_word_in_work_type_is_enough(self):
        result = calculate_price(work_type="курсовая по программированию", topic="Тема", originality="70%",
                                 deadline=FAR_FUTURE)
        self.assertTrue(result.get("technical"))

    def test_unrecognized_work_type_stays_a_manual_price_not_a_decline(self):
        result = calculate_price(work_type="нечто непонятное", topic="Маркетинг", originality="70%",
                                 deadline=FAR_FUTURE)
        self.assertIsNone(result["price"])
        self.assertTrue(result["manual_reason"])
        self.assertFalse(result.get("technical"), "это ручная цена через escalate_to_admin, а не отказ")


class DeclineWording(unittest.TestCase):

    def setUp(self):
        # _state_block читает историю заказов из БД — не трогаем data/bot.db
        import tempfile
        self._db_tmp = tempfile.TemporaryDirectory()
        self._db_orig = db.DB_PATH
        db.DB_PATH = Path(self._db_tmp.name) / "bot.db"

    def tearDown(self):
        db.DB_PATH = self._db_orig
        self._db_tmp.cleanup()
    def test_every_variant_is_safe_for_the_client(self):
        for variant in agent._DECLINE_REPLY_VARIANTS:
            with self.subTest(variant):
                self.assertNotRegex(variant, agent._ADMIN_WORD_RE)
                self.assertFalse(re.search(r"\d|₽|руб", variant), "цен и цифр в отказе нет")
                self.assertFalse(re.search(r"систем|правил|бот\b|автоответ", variant, re.IGNORECASE))
                self.assertFalse(re.search(r"\bрад[аы]?\b", variant, re.IGNORECASE), "без родовых форм: один промпт на двух персон")
                self.assertFalse(variant.rstrip().endswith("."), "тон-гайд: точки в конце сообщения нет")
                self.assertLess(len(variant), 140)

    def test_hint_carries_one_variant_and_forbids_admin_talk(self):
        hint = agent._decline_reply_hint(random.Random(3))
        quoted = hint.split("«")[1].split("»")[0]
        self.assertIn(quoted, agent._DECLINE_REPLY_VARIANTS)
        self.assertIn("не упоминай", hint)

    def test_variants_are_all_reachable(self):
        rng = random.Random(0)
        seen = {agent._decline_reply_hint(rng).split("«")[1].split("»")[0] for _ in range(300)}
        self.assertEqual(seen, set(agent._DECLINE_REPLY_VARIANTS))

    def test_prompt_and_tools_know_about_declines(self):
        prompt = agent._static_system_prompt()
        self.assertIn("decline_order", prompt)
        self.assertIn("НЕ технические", prompt)
        self.assertIn("decline_order", [t["function"]["name"] for t in agent.TOOLS])
        self.assertIn("start_new_order", agent._state_block("Ирина", True, {}, "declined", "irina", 1))


class DeclineFlow(GuardHarness):
    async def test_decline_order_declines_without_pausing_and_queues_the_admin_notice(self):
        self.seed("collecting", collected=TECH_COLLECTED, price=None, prepaid_amount=None)
        reply = "К сожалению, технические работы мы не берём, по такой теме помочь не сможем"
        event, session = await self.run_turn(
            "Нужна курсовая, тема: разработка веб-приложения на Django",
            tool_resp("decline_order", {"reason": "курсовая по веб-разработке"}), text_resp(reply))
        self.assertEqual(session["status"], "declined")
        self.assertFalse(session["paused"], "отказ — не эскалация: чат не на паузе")
        self.assertEqual(session["decline_reason"], "курсовая по веб-разработке")
        self.assertFalse(session["decline_notified"], "админам ещё не сообщили — это сделает control-бот")
        self.assertEqual(event.sent, [reply])
        self.assertTrue(any(v in self.calls[1]["last_tool"] for v in agent._DECLINE_REPLY_VARIANTS),
                        "модель получила подсказку с готовой фразой")

    async def test_calculate_price_on_a_technical_topic_points_to_decline(self):
        self.seed("collecting", collected=TECH_COLLECTED, price=None, prepaid_amount=None)
        event, session = await self.run_turn(
            "Всё, что нужно, написал",
            tool_resp("calculate_price"), tool_resp("decline_order", {"reason": "веб-разработка"}),
            text_resp("Извините, работы технической направленности мы не принимаем — по этой теме помочь не получится"))
        self.assertIn('"technical": true', self.calls[1]["last_tool"])
        self.assertIn("decline_order", self.calls[1]["last_tool"])
        self.assertEqual(session["status"], "declined")
        self.assertIsNone(session["price"])

    async def test_save_order_refuses_a_technical_topic(self):
        self.seed("collecting", collected=TECH_COLLECTED, price=None, prepaid_amount=None)
        event, session = await self.run_turn(
            "Оформляйте",
            tool_resp("save_order"), tool_resp("decline_order", {"reason": "веб-разработка"}),
            text_resp("Увы, такие работы мы не выполняем. С экономическими и гуманитарными темами помогаем с удовольствием"))
        self.assertIn("decline_order", self.calls[1]["last_tool"])
        self.assertIn("error", self.calls[1]["last_tool"])
        self.assertFalse(session["saved"], "заказ по технической теме не оформлен")
        self.assertEqual(session["status"], "declined")

    async def test_client_can_start_a_new_non_technical_order_after_a_decline(self):
        self.seed("declined", collected=TECH_COLLECTED, price=None, prepaid_amount=None,
                  )
        db.save_session("irina", FakeEvent.chat_id, messages=[], collected=TECH_COLLECTED, greeted=True, done=False,
                        status="declined", decline_reason="веб-разработка", declined_at="2026-11-18 10:00:00",
                        decline_notified=True)
        event, session = await self.run_turn(
            "А курсовую по маркетингу возьмёте?",
            tool_resp("start_new_order"), text_resp("Конечно. Подскажите, какая тема работы?"))
        self.assertEqual(session["status"], "collecting")
        self.assertEqual(session["collected"], {})
        self.assertIsNone(session["decline_reason"])
        self.assertFalse(session["decline_notified"])
        self.assertTrue(db.list_past_orders("irina", FakeEvent.chat_id), "отказанный заказ ушёл в архив")


class DeclineNotification(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_path = db.DB_PATH
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        self._env = mock.patch.dict(os.environ, {"ADMIN_TELEGRAM_IDS": "111,222"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        db.DB_PATH = self._orig_path
        self._tmp.cleanup()

    async def test_every_admin_gets_one_card_and_the_session_is_marked_notified(self):
        db.save_session("irina", 7, messages=[], collected=TECH_COLLECTED, greeted=True, done=False,
                        status="declined", decline_reason="веб-разработка", declined_at="2026-11-18 10:00:00",
                        decline_notified=False, client_username="client")
        sent = []

        class FakeClient:
            async def send_message(self, to, text):
                sent.append((to, text))

        await control_bot._notify_declines(FakeClient())

        self.assertCountEqual([to for to, _ in sent], [111, 222])  # _admin_ids() — set, порядок не задан
        card = sent[0][1]
        for expected in ("irina", "Django", "веб-разработка", "chat_id 7", "не на паузе"):
            self.assertIn(expected, card)
        self.assertTrue(db.get_session("irina", 7)["decline_notified"])
        self.assertFalse(db.get_session("irina", 7)["paused"], "уведомление чат не останавливает")

        sent.clear()
        await control_bot._notify_declines(FakeClient())
        self.assertEqual(sent, [], "повторно не уведомляем")

    async def test_declined_status_has_a_dashboard_label(self):
        self.assertIn("declined", control_bot.STATUS_LABELS)


if __name__ == "__main__":
    unittest.main()
