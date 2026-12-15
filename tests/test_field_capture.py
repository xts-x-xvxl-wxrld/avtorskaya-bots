"""Офлайн-тесты фиксации полей заказа кодом (bot/agent.py: _capture_fields, _sanitize_extracted,
_extraction_messages и их место в _process_message).

Зачем: живой тест 2026-11-18 — qwen/qwen3.7-plus на 11 ходах подряд не вызвал update_order, collected
оставался пустым (см. комментарий у FIELD_EXTRACTION). Здесь «модель» — скрипт ответов, БД — временная,
сети нет. Первый вызов модели в ходе — это экстрактор (purpose="extract"), второй и дальше — ответ клиенту.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import time
import unittest
from pathlib import Path

import httpx
from openai import RateLimitError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, db  # noqa: E402
from test_tool_skip_guards import FULL, FakeEvent, GuardHarness, text_resp, tool_resp  # noqa: E402


def extract_resp(**fields):
    return tool_resp("update_order", fields)


def future_date(days=30):
    return time.strftime("%Y-%m-%d", time.localtime(time.time() + days * 86400))


class CaptureHarness(GuardHarness):
    def setUp(self):
        super().setUp()
        agent.FIELD_EXTRACTION = True       # GuardHarness выключает захват, tearDown вернёт прежнее значение
        self.log = []                       # по записи на каждый вызов модели

        def fake_chat(messages, tools, tool_choice=None, meta=None, purpose="chat"):
            self.log.append({"purpose": purpose, "tool_choice": tool_choice, "meta": meta, "messages": messages,
                             "tools": [t["function"]["name"] for t in tools]})
            if not self.script:
                raise AssertionError("модель вызвана больше раз, чем в сценарии")
            nxt = self.script.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        ai_client.chat = fake_chat

    def seed_collecting(self, collected, history=None, **fields):
        db.save_session("irina", FakeEvent.chat_id, messages=history or [], collected=collected, greeted=True,
                        done=False, status="collecting", **fields)

    def purposes(self):
        return [c["purpose"] for c in self.log]


class CaptureFlow(CaptureHarness):
    async def test_field_is_recorded_even_though_chat_model_calls_no_tool(self):
        # дословно ход из живого теста: клиент назвал тип работы, модель ответила текстом с вопросом
        self.seed_collecting({})
        event, session = await self.run_turn(
            "Хочу заказать диплом", extract_resp(work_type="диплом"), text_resp("Хорошо, диплом\nКакая тема работы?"))
        self.assertEqual(session["collected"], {"work_type": "диплом"})
        self.assertEqual(self.purposes(), ["extract", "chat"])
        self.assertEqual(event.sent, ["Хорошо, диплом\nКакая тема работы?"])

    async def test_chat_model_sees_the_recorded_field_in_its_state_block(self):
        self.seed_collecting({})
        await self.run_turn("Хочу заказать диплом", extract_resp(work_type="диплом"), text_resp("Какая тема работы?"))
        state_and_message = self.log[1]["messages"][-1]["content"]
        self.assertIn("тип работы: диплом", state_and_message)
        self.assertIn("Хочу заказать диплом", state_and_message)

    async def test_extractor_gets_only_the_update_order_tool_forced_and_its_own_purpose(self):
        self.seed_collecting({})
        await self.run_turn("Хочу заказать диплом", extract_resp(work_type="диплом"), text_resp("Какая тема?"))
        first, second = self.log
        self.assertEqual((first["purpose"], first["tool_choice"], first["tools"]), ("extract", "required", ["update_order"]))
        self.assertEqual(first["meta"]["status"], "collecting")
        self.assertIn("calculate_price", second["tools"], "ответ клиенту идёт со всем набором инструментов")

    async def test_extractor_sees_date_known_fields_and_recent_dialog(self):
        history = [{"role": "user", "content": "Хочу диплом"}, {"role": "assistant", "content": "Какая тема работы?"}]
        self.seed_collecting({"work_type": "диплом"}, history=history)
        await self.run_turn("Психология старшеклассников", extract_resp(topic="Психология старшеклассников"),
                            text_resp("К какому числу нужна работа?"))
        system, user = self.log[0]["messages"]
        self.assertEqual(system, {"role": "system", "content": agent._EXTRACTOR_SYSTEM})
        for expected in (agent._today_human(), "work_type = диплом", "Клиент: Хочу диплом",
                         "Менеджер: Какая тема работы?", "Клиент: Психология старшеклассников"):
            self.assertIn(expected, user["content"])

    async def test_short_confirmation_is_resolved_against_the_managers_question(self):
        # «да» в ответ на «Значит, ориентируемся на 2026-12-12, верно?» — контекст отдан экстрактору,
        # а само значение возвращает модель; код его принимает
        history = [{"role": "assistant", "content": "Значит, ориентируемся на 2099-12-12, верно?"}]
        self.seed_collecting({"work_type": "диплом", "topic": "Тема"}, history=history)
        event, session = await self.run_turn("да", extract_resp(deadline="2099-12-12"), text_resp("Какая оригинальность?"))
        self.assertEqual(session["collected"]["deadline"], "2099-12-12")
        self.assertIn("Менеджер: Значит, ориентируемся на 2099-12-12, верно?", self.log[0]["messages"][1]["content"])

    async def test_yes_to_a_two_question_message_does_not_become_the_originality(self):
        # найдено на живой модели: «да» подтвердило срок, а легло ещё и в originality — и цена
        # посчиталась раньше времени. Код отбрасывает «да» как значение, как бы ни ответил экстрактор.
        history = [{"role": "assistant",
                    "content": "Значит, ориентируемся на 2099-12-12, верно?\nКакая требуется оригинальность работы?"}]
        self.seed_collecting({"work_type": "диплом", "topic": "Тема"}, history=history)
        event, session = await self.run_turn(
            "да", extract_resp(deadline="2099-12-12", originality="да"), text_resp("Какой процент оригинальности нужен?"))
        self.assertEqual(session["collected"], {"work_type": "диплом", "topic": "Тема", "deadline": "2099-12-12"})
        self.assertEqual(session["status"], "collecting", "четвёртое обязательное поле не появилось — цену не считаем")
        self.assertEqual(self.log[1]["tool_choice"], None, "price_pending не должен сработать")

    async def test_extractor_instruction_covers_multi_question_messages(self):
        for phrase in ("несколько вопросов", "сами никогда не бывают"):
            self.assertIn(phrase, agent._EXTRACTOR_SYSTEM)

    async def test_nothing_new_changes_nothing_and_logs_no_event(self):
        self.seed_collecting({"work_type": "диплом"})
        _, session = await self.run_turn("что такое антиплагиат", tool_resp("update_order", {}), text_resp("Это проверка текста"))
        self.assertEqual(session["collected"], {"work_type": "диплом"})
        self.assertEqual(self.events(), [])

    async def test_extractor_answering_with_plain_text_is_ignored(self):
        # провайдер не принял tool_choice, и модель ответила словами — ход идёт как раньше
        self.seed_collecting({})
        event, session = await self.run_turn("Хочу диплом", text_resp("work_type: диплом"), text_resp("Какая тема?"))
        self.assertEqual(session["collected"], {})
        self.assertEqual(event.sent, ["Какая тема?"])

    async def test_another_tool_or_broken_arguments_from_extractor_are_ignored(self):
        self.seed_collecting({})
        _, session = await self.run_turn("Хочу диплом", tool_resp("calculate_price", {}), text_resp("Какая тема?"))
        self.assertEqual(session["collected"], {})
        broken = tool_resp("update_order")
        broken.choices[0].message.tool_calls[0].function.arguments = "{not json"
        _, session = await self.run_turn("Хочу диплом", broken, text_resp("Какая тема?"))
        self.assertEqual(session["collected"], {})

    async def test_event_is_logged_when_the_chat_model_skipped_update_order(self):
        self.seed_collecting({"work_type": "диплом"})
        await self.run_turn("Тема: психология", extract_resp(topic="психология"), text_resp("К какому числу нужна работа?"))
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["field_capture"])
        self.assertEqual(events[0]["fields"], ["topic"])
        self.assertEqual((events[0]["persona"], events[0]["status"]), ("irina", "collecting"))
        self.assertIn("Тема: психология", events[0]["snippet"])

    async def test_no_event_when_the_chat_model_called_update_order_itself(self):
        self.seed_collecting({"work_type": "диплом"})
        await self.run_turn(
            "Тема: психология", extract_resp(topic="психология"),
            tool_resp("update_order", {"topic": "психология"}), text_resp("К какому числу нужна работа?"))
        self.assertEqual(self.events(), [], "чат-модель справилась сама — пропуска не было")

    async def test_all_four_required_fields_force_the_price_as_designed(self):
        # захват не меняет логику issues.md #16: как только обязательные поля собраны — цена форсируется
        self.seed_collecting({"work_type": "курсовая", "topic": "Маркетинговая стратегия компании",
                              "deadline": future_date(40)})
        _, session = await self.run_turn(
            "оригинальность нужна 70%", extract_resp(originality="70%"),
            tool_resp("calculate_price"), tool_resp("save_order"), text_resp("Всё оформила, подходит Вам такой вариант?"))
        self.assertEqual(self.log[1]["tool_choice"], "required", "price_pending: первый вызов ответа уже форсирован")
        self.assertEqual(session["status"], "quoted")
        self.assertIsNotNone(session["price"])

    async def test_quote_turn_survives_the_repeated_tool_calls_seen_on_the_live_model(self):
        # цепочка из замера на qwen3.7-plus: повторный update_order и лишний calculate_price после
        # save_order — 5 вызовов инструментов и ответ, то есть 6 обращений к модели. При лимите 5 клиент
        # получал вместо цены заглушку «Секунду, уточню детали».
        self.seed_collecting({"work_type": "курсовая", "topic": "Маркетинговая стратегия компании",
                              "deadline": future_date(40)})
        event, session = await self.run_turn(
            "оригинальность нужна 70%", extract_resp(originality="70%"),
            tool_resp("update_order", {"originality": "70%"}), tool_resp("update_order", {"originality": "70%"}),
            tool_resp("calculate_price"), tool_resp("save_order"), tool_resp("calculate_price"),
            text_resp("Всё оформила, подходит Вам такой вариант?"))
        self.assertEqual(event.sent, ["Всё оформила, подходит Вам такой вариант?"])
        self.assertNotIn("Секунду, уточню детали", event.sent[0])
        self.assertEqual(session["status"], "quoted")
        self.assertGreaterEqual(agent.MAX_TOOL_ITERATIONS, 6, "цепочка выше — 6 обращений к модели")

    async def test_referral_negation_never_becomes_a_discount(self):
        self.seed_collecting({"work_type": "курсовая"})
        _, session = await self.run_turn("Нет, никто не рекомендовал, сам нашёл вас",
                                         extract_resp(referral="нет"), text_resp("Хорошо"))
        self.assertNotIn("referral", session["collected"])
        self.assertEqual(agent._resolve_discount_type(FakeEvent.chat_id, session), ("none", None))

    async def test_named_referrer_is_kept(self):
        self.seed_collecting({"work_type": "курсовая"})
        _, session = await self.run_turn("Меня привёл Дима", extract_resp(referral="Дима"), text_resp("Спасибо"))
        self.assertEqual(session["collected"]["referral"], "Дима")


class CaptureNeverBreaksTheTurn(CaptureHarness):
    async def test_model_error_in_extractor_still_answers_the_client(self):
        self.seed_collecting({"work_type": "диплом"})
        event, session = await self.run_turn("Тема: психология", RuntimeError("boom"), text_resp("К какому числу?"))
        self.assertEqual(event.sent, ["К какому числу?"])
        self.assertEqual(session["collected"], {"work_type": "диплом"})

    async def test_rate_limit_in_extractor_does_not_wait_for_backoff(self):
        limit = RateLimitError("limit", response=httpx.Response(429, request=httpx.Request("POST", "http://x.invalid")),
                               body=None)
        orig_backoff, agent._RATE_LIMIT_BACKOFF_SECONDS = agent._RATE_LIMIT_BACKOFF_SECONDS, 30
        try:
            started = time.monotonic()
            self.seed_collecting({})
            event, _ = await self.run_turn("Хочу диплом", limit, text_resp("Какая тема?"))
        finally:
            agent._RATE_LIMIT_BACKOFF_SECONDS = orig_backoff
        self.assertLess(time.monotonic() - started, 5, "страховка не должна задерживать ответ бэкоффом")
        self.assertEqual(event.sent, ["Какая тема?"])


class CaptureOnlyWhereItBelongs(CaptureHarness):
    async def test_no_extraction_after_the_collecting_stage(self):
        for status in ("quoted", "awaiting_prepayment", "in_progress"):
            with self.subTest(status=status):
                self.log.clear()
                self.seed(status)
                await self.run_turn("А можно подешевле?", text_resp("Давайте обсудим"))
                self.assertEqual(self.purposes(), ["chat"])

    async def test_kill_switch_turns_it_off(self):
        agent.FIELD_EXTRACTION = False
        self.seed_collecting({})
        _, session = await self.run_turn("Хочу диплом", text_resp("Какая тема?"))
        self.assertEqual(self.purposes(), ["chat"])
        self.assertEqual(session["collected"], {})

    async def test_blank_message_and_paused_chat_make_no_model_call(self):
        self.seed_collecting({})
        await self.run_turn("   ", text_resp("Да?"))
        self.assertEqual(self.purposes(), ["chat"], "пустой текст — экстрактор не нужен")
        self.log.clear()
        db.save_session("irina", FakeEvent.chat_id, messages=[], collected={}, greeted=True, done=False,
                        status="collecting", paused=True)
        await self.run_turn("Хочу диплом")          # на паузе бот молчит и модель не зовёт вовсе
        self.assertEqual(self.log, [])


class Sanitizing(unittest.TestCase):
    def test_deadline_must_be_a_real_future_date_and_is_normalised(self):
        s = agent._sanitize_extracted
        self.assertEqual(s({"deadline": "2099-1-5"}), {"deadline": "2099-01-05"})
        self.assertEqual(s({"deadline": "2020-01-01"}), {}, "прошедшая дата — это ошибка расчёта модели")
        for bad in ("12 декабря", "2026-13-40", "", "через две недели"):
            self.assertEqual(s({"deadline": bad}), {}, bad)

    def test_today_is_still_acceptable(self):
        today = time.strftime("%Y-%m-%d")
        self.assertEqual(agent._sanitize_extracted({"deadline": today}), {"deadline": today})

    def test_referral_negations_are_dropped_but_names_survive(self):
        s = agent._sanitize_extracted
        for negation in ("нет", "Нет, никто", "не приводили", "никто", "Никого", "сам нашёл", "Сама", "-", "none",
                         "отсутствует", "  нет  "):
            self.assertEqual(s({"referral": negation}), {}, negation)
        for name in ("Дима", "Нина", "Нетта", "Самир", "Никита", "@dima_k", "Нелли Петровна", "Сергей"):
            self.assertEqual(s({"referral": name}), {"referral": name}, name)

    def test_confirmation_words_are_never_a_value(self):
        s = agent._sanitize_extracted
        for word in ("да", "Да!", "ок", "хорошо", "Ну да", "да, конечно", "нет", "подойдёт", "  ", "?!", "супер"):
            for field in ("work_type", "topic", "originality"):
                self.assertEqual(s({field: word}), {}, f"{field}={word!r}")
        self.assertEqual(s({"wishes": "да"}), {}, "«да» без содержания — не пожелание")
        self.assertEqual(s({"methodics": "да"}), {}, "«да» без файла/текста — не методичка")
        self.assertEqual(s({"referral": "да"}), {})

    def test_real_values_that_merely_start_like_a_confirmation_survive(self):
        s = agent._sanitize_extracted
        self.assertEqual(s({"topic": "Да здравствует маркетинг"}), {"topic": "Да здравствует маркетинг"})
        self.assertEqual(s({"originality": "70% по Антиплагиат.ВУЗ"}), {"originality": "70% по Антиплагиат.ВУЗ"})
        self.assertEqual(s({"originality": "70"}), {"originality": "70"})
        self.assertEqual(s({"work_type": "Диплом"}), {"work_type": "Диплом"})
        self.assertEqual(s({"referral": "Дарья Петровна"}), {"referral": "Дарья Петровна"})
        self.assertEqual(s({"wishes": "нет"}), {"wishes": "нет"})
        self.assertEqual(s({"methodics": "Нет."}), {"methodics": "Нет."})

    def test_volume_must_be_a_sane_positive_integer(self):
        s = agent._sanitize_extracted
        self.assertEqual(s({"page_count": "12"}), {"page_count": 12})
        self.assertEqual(s({"slide_count": 15}), {"slide_count": 15})
        for bad in ("много", 0, -3, 99999, None):
            self.assertEqual(s({"page_count": bad}), {}, repr(bad))

    def test_unknown_empty_and_oversized_values(self):
        s = agent._sanitize_extracted
        self.assertEqual(s({"price": 1, "paused": True, "claimed_by": 5}), {}, "чужие поля в collected не попадают")
        self.assertEqual(s({"topic": "", "wishes": "   ", "originality": None}), {})
        self.assertEqual(len(s({"topic": "я" * 5000})["topic"]), agent._EXTRACT_VALUE_MAX_CHARS)
        self.assertEqual(s({"wishes": "нет"}), {"wishes": "нет"}, "«нет» в пожеланиях — законный ответ")
        # голое имя файла — не ответ клиента про методичку (issues.md #34, tests/test_methodics_for_pricing.py)
        self.assertEqual(s({"methodics": " ВКР.docx "}), {})
        self.assertEqual(s({"methodics": " в файле ВКР.docx "}), {"methodics": "в файле ВКР.docx"})


class UpdateOrderToolIsHardenedToo(unittest.TestCase):
    """update_order, который вызывает сама чат-модель, проходит те же проверки значений."""

    def test_good_values_are_saved_as_before(self):
        collected = {}
        result = agent._tool_update_order(collected, {"work_type": "диплом", "originality": "70%", "wishes": "нет"})
        self.assertEqual(collected, {"work_type": "диплом", "originality": "70%", "wishes": "нет"})
        self.assertEqual(result, {"ok": True, "collected": collected})

    def test_confirmation_word_is_not_saved_and_the_model_is_told(self):
        collected = {"work_type": "диплом"}
        result = agent._tool_update_order(collected, {"originality": "да", "topic": "Маркетинг"})
        self.assertEqual(collected, {"work_type": "диплом", "topic": "Маркетинг"})
        self.assertEqual(list(result["not_saved"]), ["originality"])
        self.assertIn("НЕ записаны", result["note"])
        self.assertIn("требуемая оригинальность", result["note"])

    def test_negation_is_not_saved_as_referral(self):
        collected = {}
        result = agent._tool_update_order(collected, {"referral": "нет", "wishes": "нет"})
        self.assertEqual(collected, {"wishes": "нет"})
        self.assertIn("referral", result["not_saved"])

    def test_past_deadline_is_an_error_and_nothing_is_saved(self):
        collected = {}
        result = agent._tool_update_order(collected, {"deadline": "2020-01-01", "topic": "Маркетинг"})
        self.assertIn("уже прошла", result["error"])
        self.assertEqual(collected, {}, "как и при неверном формате даты, ошибка отменяет всю запись")

    def test_today_and_future_deadlines_are_fine_and_bad_format_still_errors(self):
        collected = {}
        today = time.strftime("%Y-%m-%d")
        self.assertEqual(agent._tool_update_order(collected, {"deadline": today})["ok"], True)
        self.assertEqual(agent._tool_update_order(collected, {"deadline": "2099-12-12"})["ok"], True)
        self.assertIn("не похоже на дату", agent._tool_update_order(collected, {"deadline": "12 декабря"})["error"])


class ExtractionPrompt(unittest.TestCase):
    def test_only_the_last_messages_and_only_dialog_roles_are_shown(self):
        history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"реплика-{i}"} for i in range(10)]
        history.insert(3, {"role": "tool", "content": "не показывать"})
        history.insert(4, {"role": "assistant", "content": None})
        text = agent._extraction_messages({}, history)[1]["content"]
        for i in range(4):
            self.assertNotIn(f"реплика-{i}", text)
        for i in range(4, 10):
            self.assertIn(f"реплика-{i}", text)
        self.assertNotIn("не показывать", text)
        self.assertIn("пока ничего", text)

    def test_long_messages_are_truncated(self):
        text = agent._extraction_messages({}, [{"role": "user", "content": "ы" * 5000}])[1]["content"]
        self.assertLess(len(text), 5000)

    def test_instruction_is_static_so_the_prompt_cache_can_work(self):
        for bad in ("Сегодня", "{", "}"):
            self.assertNotIn(bad, agent._EXTRACTOR_SYSTEM)
        self.assertEqual([t["function"]["name"] for t in agent._extractor_tools()], ["update_order"])


if __name__ == "__main__":
    unittest.main()
