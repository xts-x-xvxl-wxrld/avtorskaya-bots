"""Сбор данных в общем цикле (issues.md #96): что решает код, что бы ни вернула модель. «Модель» — скрипт ответов.

Запуск:  python -m unittest tests.test_loop_collect -v
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db, phrases, reader, turn_loop  # noqa: E402
from test_multi_order_agent import CHAT, COURSE  # noqa: E402
from test_tool_skip_guards import text_resp, tool_resp  # noqa: E402
from test_turn_loop import LoopHarness, claims, person  # noqa: E402

FULL = {**COURSE, "methodics": "нет", "wishes": "нет"}


def soon(days: int = 30) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() + days * 86400))


def save(words, also="", more=False, technical=False, **fields):
    return tool_resp(turn_loop.SAVE_DETAILS, {"client_words": words, "also_asked": also, "one_more_work": more,
                                              "technical": technical, **fields})


def old_read(kind=reader.OTHER, **kw):
    return tool_resp(reader.TOOL_NAME, {"kind": kind, "order_id": "", "fields": {}, "question": "", **kw})


class Harness(LoopHarness):
    def collecting(self, asked="", **collected):
        history = [{"role": "assistant", "content": phrases.ask(asked, collected.get("work_type")), "asked": asked, "order": "A"}] if asked else []
        self.order("A", collected, "collecting", focus="A", history=history)

    def almost(self, asked="referral", **extra):
        self.collecting(asked, **{**FULL, "deadline": soon(), **extra})


class FirstContact(Harness):
    async def test_hello(self):
        event, session = await self.run_turn("Здравствуйте", text_resp("—"))
        self.assertEqual(event.sent, ["Добрый день, меня зовут Ирина. " + phrases.ask("work_type", None)])
        self.assertEqual(session["messages"][-1]["asked"], "work_type")
        self.assertEqual(len(db.list_chat_orders("irina", CHAT)), 1)

    async def test_everything_at_once_gets_the_price_in_one_call(self):
        text = f"Курсовая, тема Маркетинг в соцсетях, к {agent._human_date(soon())}, 70%, методички и пожеланий нет, нашла сама"
        event, session = await self.run_turn(text, save("Курсовая", **{**FULL, "deadline": soon(), "referral": "нет"}))
        self.assertEqual(len(self.seen_messages), 1)
        self.assertEqual((session["status"], bool(session["saved"])), ("quoted", True))
        self.assertIn(f"Добрый день, меня зовут Ирина. Стоимость курсовой — {session['price']} ₽", event.sent[0])
        self.assertNotIn("referral", session["collected"])

    async def test_switched_off_goes_the_old_way(self):
        agent.AGENT_LOOP = "off"
        await self.run_turn("Здравствуйте", old_read())
        self.assertEqual(self.kinds(), ["read"])


class Saving(Harness):
    async def test_detail_is_saved_and_next_question_asked_by_code(self):
        self.collecting("topic", work_type="Курсовая")
        event, session = await self.run_turn("Маркетинг в соцсетях", save("Маркетинг в соцсетях", topic="Маркетинг в соцсетях"))
        self.assertEqual(session["collected"]["topic"], "Маркетинг в соцсетях")
        self.assertIn(phrases.ask("deadline", "Курсовая"), event.sent[0])

    async def test_words_the_client_never_said_save_nothing(self):
        self.collecting("originality", work_type="Курсовая", topic="Маркетинг", deadline=soon())
        _, session = await self.run_turn("не знаю", save("семьдесят процентов", originality="70%"), text_resp("—"))
        self.assertNotIn("originality", session["collected"])

    async def test_originality_without_a_number_is_not_saved(self):
        for value in ("стандартная", "не нужна"):
            with self.subTest(value):
                self.collecting("originality", work_type="Курсовая", topic="Маркетинг", deadline=soon())
                _, session = await self.run_turn(value, save(value, originality=value), text_resp("—"))
                self.assertNotIn("originality", session["collected"])
                self.assertEqual(session["status"], "collecting")
                self.assertIsNone(session["price"])

    async def test_past_date_is_not_saved(self):
        self.collecting("deadline", work_type="Курсовая", topic="Маркетинг")
        _, session = await self.run_turn("к 1 января 2020", save("1 января 2020", deadline="2020-01-01"),
                                         text_resp("Эта дата уже прошла, к какому числу нужна работа?"), claims())
        self.assertNotIn("deadline", session["collected"])

    async def test_deadline_in_words_is_said_back(self):
        self.collecting("deadline", work_type="Курсовая", topic="Маркетинг")
        event, _ = await self.run_turn("через две недели", save("через две недели", deadline=soon(14)))
        self.assertIn(phrases.confirm_deadline(agent._human_date(soon(14))), event.sent[0])

    async def test_one_more_wish_does_not_erase_the_first(self):
        self.collecting("referral", work_type="Курсовая", wishes="больше примеров")
        _, session = await self.run_turn("и источники новые", save("источники новые", wishes="источники новые"))
        self.assertEqual(session["collected"]["wishes"], "больше примеров; источники новые")

    async def test_another_work_never_silently_replaces_the_first(self):
        self.collecting("deadline", work_type="Курсовая", topic="Маркетинг")
        await self.run_turn("а ещё реферат", save("ещё реферат", work_type="Реферат"), tool_resp(turn_loop.OTHER_MATTER),
                            old_read(reader.NEW_WORK, fields={"work_type": "Реферат"}))
        works = sorted(o["collected"]["work_type"] for o in db.list_chat_orders("irina", CHAT))
        self.assertEqual(works, ["Курсовая", "Реферат"])

    async def test_replacing_the_work_when_the_client_wants_it(self):
        self.collecting("deadline", work_type="Курсовая", topic="Маркетинг")
        _, session = await self.run_turn("не курсовая, а диплом", save("а диплом", work_type="диплом", instead=True))
        self.assertEqual((session["order_id"], session["collected"]["work_type"]), ("A", "диплом"))

    async def test_two_works_in_one_message(self):
        await self.run_turn("нужна курсовая и ещё реферат", save("нужна курсовая", work_type="курсовая", more=True),
                            old_read(reader.NEW_WORK, fields={"work_type": "реферат"}))
        works = sorted(o["collected"]["work_type"] for o in db.list_chat_orders("irina", CHAT))
        self.assertEqual(works, ["курсовая", "реферат"])


    async def test_model_is_told_what_was_just_asked(self):
        """«Нет» про методичку записывалось как «нет пожеланий»: модели показывали следующий вопрос."""
        self.collecting("methodics", **{**COURSE, "deadline": soon()})
        event, session = await self.run_turn("нет", save("нет", methodics="нет"))
        facts = next(m["content"] for m in self.seen_messages[0] if str(m["content"]).startswith("[Факты]"))
        self.assertIn("только что спросили: методические указания", facts)
        self.assertNotIn("пожелания", facts)
        self.assertIn(phrases.ask("wishes", "Курсовая"), event.sent[0])


class Answers(Harness):
    async def test_answer_and_the_next_question(self):
        self.collecting("deadline", work_type="Курсовая", topic="Маркетинг")
        event, session = await self.run_turn(f"к {agent._human_date(soon())}, а гарантия есть?",
                                             save("гарантия есть", also="гарантия", deadline=soon()),
                                             text_resp("Гарантия — 30 дней"), claims())
        self.assertEqual(session["collected"]["deadline"], soon())
        self.assertEqual(event.sent, ["Гарантия — 30 дней\n\n" + phrases.ask("originality", "Курсовая")])

    async def test_own_question_is_not_doubled(self):
        self.collecting("methodics", **{**COURSE, "deadline": soon()})
        event, session = await self.run_turn("да", text_resp("Пришлёте файл или опишете словами?"), claims())
        self.assertEqual(event.sent, ["Пришлёте файл или опишете словами?"])
        self.assertNotIn("asked", session["messages"][-1])

    async def test_invented_price_never_reaches_the_client(self):
        for text in ("Примерно 5000 ₽", "Обычно 200 ₽ за страницу"):
            with self.subTest(text):
                self.collecting("topic", work_type="Курсовая")
                event, _ = await self.run_turn("сколько стоит?", text_resp(text), text_resp("Назову, когда узнаем детали"), claims())
                self.assertIn("Назову, когда узнаем детали", event.sent[0])
                self.assertNotIn(text, event.sent[0])

    async def test_client_never_hears_about_the_system(self):
        self.assertTrue(turn_loop.facts_problem("Расскажите, что нужно, система уточнит детали", set(), lambda t: False))
        self.assertFalse(turn_loop.facts_problem("Это процент текста, который система проверки считает своим", set(), lambda t: False))

    async def test_unapproved_discount_never_reaches_the_client(self):
        self.collecting("topic", work_type="Курсовая")
        event, _ = await self.run_turn("скидки есть?", text_resp("Дадим скидку 10%"), claims(discount="offered"),
                                       text_resp("Есть скидка 1000 ₽ за приведённого друга"), claims())
        self.assertNotIn("10%", event.sent[0])


class Finish(Harness):
    async def test_price_is_counted_saved_and_written_by_code(self):
        self.almost()
        event, session = await self.run_turn("никто", save("никто", referral="нет"))
        price = agent.calculate_price(**agent._price_kwargs(session["collected"]))["price"]
        self.assertEqual((session["status"], session["price"]), ("quoted", price))
        self.assertIn(f"{price} ₽, из расчёта 40 страниц. Предоплата 50% — {round(price / 2)} ₽", event.sent[0])
        self.assertIn("другой объём", event.sent[0])

    async def test_named_volume_is_not_questioned(self):
        self.almost(page_count=30)
        event, _ = await self.run_turn("никто", save("никто", referral="нет"))
        self.assertNotIn("из расчёта", event.sent[0])
        self.assertNotIn("объём", event.sent[0])

    async def test_technical_topic_is_declined_by_code(self):
        self.collecting("topic", work_type="Курсовая")
        event, session = await self.run_turn("веб-приложение на Django", save("Django", topic="веб-приложение на Django"))
        self.assertEqual((session["status"], bool(session["paused"])), ("declined", False))
        self.assertEqual(event.sent[0] in agent._DECLINE_REPLY_VARIANTS, True)

    async def test_technical_work_missing_from_the_list_goes_to_a_person(self):
        self.collecting("topic", work_type="Курсовая")
        event, session = await self.run_turn("расчёт балки", save("расчёт балки", topic="расчёт балки", technical=True))
        self.assertPerson(event, session)

    async def test_refund_goes_to_a_person_even_with_a_technical_word(self):
        self.collecting("topic", work_type="Курсовая")
        event, session = await self.run_turn("верните деньги за программу на Python", person("возврат"))
        self.assertPerson(event, session)

    async def test_required_detail_unanswered_twice_goes_to_a_person(self):
        ask = {"role": "assistant", "content": "Оригинальность?", "asked": "originality", "order": "A"}
        self.order("A", {k: COURSE[k] for k in ("work_type", "topic")} | {"deadline": soon()}, "collecting", focus="A",
                   history=[ask, {"role": "user", "content": "хм", "order": "A"}, ask])
        event, session = await self.run_turn("хм", text_resp("—"))
        self.assertPerson(event, session)

    async def test_model_failure_after_saving_still_asks_the_next_question(self):
        self.collecting("topic", work_type="Курсовая")
        event, session = await self.run_turn("Маркетинг. а план?", save("Маркетинг", also="план", topic="Маркетинг"))
        self.assertEqual(session["collected"]["topic"], "Маркетинг")
        self.assertEqual(len(event.sent), 1)


class NotOurs(Harness):
    async def test_files_and_two_orders_in_collection_go_the_old_way(self):
        session = {"messages": [{"role": "user", "content": "x"}], "status": "collecting", "order_id": "A"}
        one = [{"status": "collecting"}]
        self.assertTrue(agent._collect_loop_takes(session, "x", None, one))
        self.assertFalse(agent._collect_loop_takes(session, "x", ["f.docx"], one))
        self.assertFalse(agent._collect_loop_takes(session, "x", None, one * 2))
        for mark in ("cancel_confirm", "change_request", "quote_asked", "file_offer", "file_mismatch"):
            asked = session | {"messages": [{"role": "assistant", "content": "?", mark: ["A"]}, {"role": "user", "content": "x"}]}
            self.assertFalse(agent._collect_loop_takes(asked, "x", None, one), mark)


if __name__ == "__main__":
    unittest.main()
