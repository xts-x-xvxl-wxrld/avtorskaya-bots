"""Сбор данных заказа решает код (issues.md #60, шаг 2): bot/collect.py и bot/phrases.py. Всё офлайн."""
import re
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import collect, phrases  # noqa: E402
from bot.reader import ReadResult  # noqa: E402


def o(oid, status, **collected):
    extra = {k: collected.pop(k) for k in ("price",) if k in collected}
    return {"order_id": oid, "status": status, "collected": collected, **extra}


def r(kind, order_id=None, question="", cancel=None, **fields):
    return ReadResult(kind=kind, order_id=order_id, fields=fields, question=question, cancel_order_ids=cancel or [])


SOCIOLOGY = o("S", "quoted", work_type="Эссе по социологии", topic="Соцсети и идентичность", deadline="2099-12-30",
              originality="70%", page_count=5, price=1200)
COURSE = o("C", "collecting", work_type="курсовая", topic="Влияние цифрового маркетинга на поведение потребителей",
           deadline="2099-12-25")
REFERAT = o("R", "collecting", work_type="реферат", topic="Реформы Петра I")
EMPTY = o("E", "collecting")
DIPLOMA = o("D", "in_progress", work_type="диплом", topic="Сопровождение старшеклассников", price=31000)
FULL = dict(work_type="реферат", topic="Реформы Петра I", deadline="2099-12-28", originality="60%",
            methodics="нет", wishes="нет")


class Accept(unittest.TestCase):

    def test_empty_old_value_is_always_filled(self):
        self.assertTrue(collect.accept("topic", None, "История", "история"))

    def test_reworded_repeat_does_not_overwrite_a_known_topic(self):
        self.assertFalse(collect.accept("topic", "Реформы Петра I", "про Петра I", "методичка есть, сейчас пришлю"))

    def test_topic_the_client_restates_in_this_message_replaces(self):
        self.assertTrue(collect.accept("topic", "Реформы Петра I", "Внешняя политика Петра Первого",
                                       "нет, тема другая: внешняя политика Петра Первого"))

    def test_short_fields_take_the_correction(self):
        self.assertTrue(collect.accept("deadline", "2099-12-25", "2099-12-30", "нет, к 30-му"))
        self.assertTrue(collect.accept("page_count", 20, 30, "лучше 30"))

    def test_same_value_reworded_is_no_change(self):
        self.assertFalse(collect.accept("originality", "70%", "70 %", "70"))
        self.assertFalse(collect.accept("work_type", "Курсовая", "курсовая", "курсовая"))


class Fields(unittest.TestCase):

    def test_volume_needed_only_for_small_works_and_presentations(self):
        self.assertEqual(collect.volume_field("эссе"), "page_count")
        self.assertEqual(collect.volume_field("презентация"), "slide_count")
        self.assertIsNone(collect.volume_field("курсовая"))
        self.assertIsNone(collect.volume_field(None))

    def test_questions_follow_the_persona_order(self):
        seen = []
        collected = {}
        for value in ("эссе", "Тема", "2099-12-01", "70%", 5, "нет", "нет"):
            key = collect.next_field(collected, Counter())
            seen.append(key)
            collected[key] = value
        self.assertEqual(seen, ["work_type", "topic", "deadline", "originality", "page_count", "methodics", "wishes"])
        self.assertEqual(collect.next_field(collected, Counter()), "referral")
        self.assertIsNone(collect.next_field(collected, Counter(referral=1)), "рекомендацию спрашивают один раз")

    def test_asked_counts_reads_the_code_tags(self):
        msgs = [{"role": "assistant", "content": "?", "order": "C", "asked": "originality"},
                {"role": "user", "content": "не знаю", "order": "C"},
                {"role": "assistant", "content": "?", "order": "C", "asked": "originality"},
                {"role": "assistant", "content": "ответ старого цикла", "order": "C"}]
        self.assertEqual(collect.asked_counts(msgs), {"C": Counter(originality=2)})


class NewWork(unittest.TestCase):

    def test_live59_request_for_other_work_opens_an_order(self):
        plan = collect.decide(r("new_work", work_type="реферат", topic="История России"),
                              [SOCIOLOGY, COURSE], "C", "Ещё нужен реферат по истории России, отдельным заказом")
        self.assertEqual((plan.step, plan.order_id, plan.field), (collect.ASK_FIELD, collect.NEW_ORDER, "deadline"))
        self.assertEqual(plan.open_new, {"work_type": "реферат", "topic": "История России"})
        self.assertEqual(plan.unpaid_quotes, ["S"])
        self.assertEqual(plan.updates, {}, "курсовая не тронута")

    def test_same_work_again_stays_on_that_order(self):
        plan = collect.decide(r("new_work", work_type="курсовая",
                                topic="влияние цифрового маркетинга на поведение потребителей"),
                              [SOCIOLOGY, COURSE], "C", "нужна курсовая, тема влияние цифрового маркетинга")
        self.assertEqual((plan.step, plan.order_id, plan.field), (collect.ASK_FIELD, "C", "originality"))
        self.assertTrue(plan.same_work)
        self.assertIsNone(plan.open_new)

    def test_same_kind_other_topic_is_a_new_order(self):
        plan = collect.decide(r("new_work", work_type="курсовая", topic="Логистика в ритейле"),
                              [COURSE], "C", "и ещё одна курсовая, про логистику в ритейле")
        self.assertEqual(plan.order_id, collect.NEW_ORDER)

    def test_empty_order_is_used_instead_of_opening_another(self):
        plan = collect.decide(r("new_work", work_type="реферат"), [DIPLOMA, EMPTY], "E", "нужен реферат")
        self.assertEqual((plan.order_id, plan.updates, plan.field), ("E", {"E": {"work_type": "реферат"}}, "topic"))

    def test_new_work_while_diploma_in_progress(self):
        plan = collect.decide(r("new_work", work_type="презентация"), [DIPLOMA], "D", "а презентацию сделаете?")
        self.assertEqual((plan.order_id, plan.field, plan.unpaid_quotes), (collect.NEW_ORDER, "topic", []))


class Details(unittest.TestCase):

    def test_exact_deadline_is_saved_and_the_next_question_follows(self):
        plan = collect.decide(r("details", "R", deadline="2099-12-28"), [REFERAT], "R", "к 28 декабря")
        self.assertEqual((plan.step, plan.updates, plan.field, plan.saved),
                         (collect.ASK_FIELD, {"R": {"deadline": "2099-12-28"}}, "originality", True))

    def test_relative_deadline_is_confirmed_first(self):
        plan = collect.decide(r("details", "R", deadline="2099-12-31"), [REFERAT], "R", "через две недели")
        self.assertEqual(plan.step, collect.CONFIRM_DEADLINE)

    def test_weekday_counts_as_exact(self):
        plan = collect.decide(r("details", "R", deadline="2099-12-31"), [REFERAT], "R", "к пятнице")
        self.assertEqual(plan.step, collect.ASK_FIELD)

    def test_reworded_repeat_from_history_changes_nothing(self):
        plan = collect.decide(r("details", "R", topic="про Петра I", methodics="есть, пришлю"),
                              [REFERAT], "R", "методичка есть, сейчас пришлю")
        self.assertEqual(plan.updates, {"R": {"methodics": "есть, пришлю"}})

    def test_question_is_answered_then_the_next_field(self):
        plan = collect.decide(r("details", "C", question="А сколько будет стоить?", page_count=30),
                              [COURSE], "C", "30 страниц. А сколько это будет стоить?")
        self.assertEqual((plan.step, plan.question, plan.field), (collect.ANSWER, "А сколько будет стоить?",
                                                                  "originality"))
        self.assertEqual(plan.updates, {"C": {"page_count": 30}})

    def test_everything_known_goes_to_the_price(self):
        order = o("R", "collecting", **FULL)
        plan = collect.decide(r("details", "R"), [order], "R", "нет, сама нашла", {"R": Counter(referral=1)})
        self.assertEqual(plan.step, collect.PRICE)

    def test_technical_topic_is_declined_at_once(self):
        plan = collect.decide(r("details", "E", work_type="курсовая", topic="Разработка базы данных магазина"),
                              [EMPTY], "E", "курсовая, тема разработка базы данных магазина")
        self.assertEqual(plan.step, collect.DECLINE)

    def test_thanks_while_collecting_gets_a_short_reply_and_the_question(self):
        plan = collect.decide(r("other", "R"), [REFERAT], "R", "спасибо!")
        self.assertEqual((plan.step, plan.field), (collect.OTHER, "deadline"))

    def test_required_field_asked_twice_without_answer_goes_to_a_person(self):
        plan = collect.decide(r("other", "R"), [REFERAT], "R", "ну не знаю", {"R": Counter(deadline=2)})
        self.assertEqual(plan.step, collect.ESCALATE)


class WhichOrder(unittest.TestCase):

    def test_focus_takes_an_unmarked_answer(self):
        plan = collect.decide(r("details", None, deadline="2099-12-30"), [COURSE, REFERAT], "R", "к 30 декабря")
        self.assertEqual(plan.order_id, "R")

    def test_unclear_with_two_orders_and_no_collecting_focus_asks(self):
        plan = collect.decide(r("details", None, originality="75%"), [COURSE, REFERAT, DIPLOMA], "D", "75%")
        self.assertEqual((plan.step, plan.choices), (collect.ASK_WHICH, ["C", "R"]))

    def test_named_order_wins_over_the_focus(self):
        plan = collect.decide(r("details", "C", originality="75%"), [COURSE, REFERAT], "R",
                              "по курсовой оригинальность нужна 75%")
        self.assertEqual((plan.order_id, plan.updates), ("C", {"C": {"originality": "75%"}}))


class NotThisStage(unittest.TestCase):

    def test_payment_failed_read_and_quoted_orders_go_to_the_current_loop(self):
        self.assertEqual(collect.decide(r("payment", "S"), [SOCIOLOGY], "S", "оплатила").step, collect.HAND_OVER)
        self.assertEqual(collect.decide(None, [REFERAT], "R", "…").step, collect.HAND_OVER)
        self.assertEqual(collect.decide(r("question", "S", question="а дешевле можно?"), [SOCIOLOGY], "S",
                                        "а дешевле можно?").step, collect.HAND_OVER)

    def test_other_work_instead_of_a_quoted_order_is_asked(self):
        plan = collect.decide(r("replace_work", "S", work_type="курсовая"), [SOCIOLOGY], "S",
                              "а можно вместо эссе лучше курсовую?")
        self.assertEqual((plan.step, plan.order_id), (collect.ASK_REPLACE, "S"))


class Cancel(unittest.TestCase):

    def test_cancel_of_a_quote_is_carried_and_collecting_goes_on(self):
        plan = collect.decide(r("details", "R", cancel=["S"], deadline="2099-12-28"), [SOCIOLOGY, REFERAT], "R",
                              "к 28 декабря. А эссе уже не нужно")
        self.assertEqual((plan.step, plan.cancel_ids, plan.field), (collect.ASK_FIELD, ["S"], "originality"))

    def test_cancel_of_the_order_being_collected_goes_to_a_person(self):
        plan = collect.decide(r("cancel", "C", cancel=["C"]), [SOCIOLOGY, COURSE], "C",
                              "не нужна курсовая, отдельным заказом")
        self.assertEqual(plan.step, collect.ESCALATE)


class Phrases(unittest.TestCase):
    FORBIDDEN = re.compile(r"завож|заведу|завела|открыва|записал|оформля|систем|\bбот|админ", re.IGNORECASE)

    def all_texts(self):
        for name in phrases._ASK:
            for v in range(4):
                for work in ("курсовая", "реферат", "эссе", "презентация", "статья", "что-то своё", None):
                    yield phrases.ask(name, work, v)
        yield phrases.which_order(["курсовая", "реферат"])
        yield phrases.replace_or_separate("эссе", "курсовая")
        yield phrases.confirm_deadline("31 декабря")

    def test_no_internal_steps_and_no_period_at_the_end(self):
        for text in self.all_texts():
            self.assertNotRegex(text, self.FORBIDDEN, text)
            self.assertFalse(text.endswith("."), text)
            self.assertNotIn("{", text, text)

    def test_work_names_agree(self):
        self.assertEqual(phrases.ask("deadline", "курсовая"), "Подскажите, к какому числу нужно сдать курсовую?")
        self.assertEqual(phrases.ask("topic", "Реферат"), "Подскажите, какая тема у реферата?")
        self.assertEqual(phrases.ask("wishes", "эссе", 1), "Подскажите, есть ли пожелания к эссе?")
        self.assertEqual(phrases.ask("topic", "что-то своё"), "Подскажите, какая тема у работы?")

    def test_repeat_uses_another_wording(self):
        self.assertNotEqual(phrases.ask("originality", "курсовая", 0), phrases.ask("originality", "курсовая", 1))

    def test_which_order_and_replace(self):
        self.assertEqual(phrases.which_order(["курсовая", "реферат"]), "Подскажите, это по курсовой или по реферату?")
        self.assertEqual(phrases.replace_or_separate("эссе", "курсовая"),
                         "Подскажите, заменить эссе или оформить курсовую отдельным заказом?")
        self.assertEqual(phrases.same_work_note("курсовая"), "Да, как раз уточняем детали по этой работе")


if __name__ == "__main__":
    unittest.main()
