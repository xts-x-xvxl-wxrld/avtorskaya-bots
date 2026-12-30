"""Голосовые, стикеры и видео, смена вида работы, часть оплаты (issues.md #132). Сеть и модель — подставные.

Запуск:  python -m unittest discover -s tests -v
"""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, ai_client, client_files, collect, control_bot, db, one_loop, presence, pricing, voice  # noqa: E402
from test_inbox import CHAT, Queue  # noqa: E402
from test_presence import Client  # noqa: E402
from test_multi_order_agent import ESSAY  # noqa: E402
from test_one_loop import Harness, act, says  # noqa: E402
from test_tool_skip_guards import text_resp  # noqa: E402


class Listening(Queue):
    def setUp(self):
        super().setUp()
        self.heard = mock.Mock(return_value="нужна курсовая, сорок страниц")
        for patcher in (mock.patch.object(ai_client, "transcribe", self.heard), mock.patch.object(ai_client, "voice_model", return_value="m"),
                        mock.patch.object(agent, "UPLOADS_DIR", Path(db.DB_PATH).parent / "uploads")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def attached(self, ext=".oga", caption="", duration=5, size=1000, **kind):
        event = self.message(caption)

        async def download_media(file):
            if Path(file).suffix:       # фото — в папку, запись — в файл с именем
                Path(file).write_bytes(b"sound")
            return file
        event.message.file = SimpleNamespace(ext=ext, size=size, duration=duration, name=None, emoji="👍", mime_type="")
        event.message.download_media = download_media
        for name, value in kind.items():
            setattr(event.message, name, value)
        return event

    async def send(self, *args, **kwargs):
        await agent.handle_message("irina", "Ирина", self.attached(*args, **kwargs))
        return db.open_events("irina", CHAT)[-1]["payload"]

    def last(self, session):
        return [m["content"] for m in session["messages"] if m["role"] == "user"][-1]

    async def test_words_reach_her_and_the_recording_stays_out_of_order_files(self):
        self.course()
        payload = await self.send(voice=True)
        self.heard.assert_not_called()
        self.assertTrue(Path(payload["voice"]).exists())
        self.assertNotIn("uploads", payload["voice"])
        self.assertIsNone(payload["file"])
        session = await self.tick(text_resp("Поняла"), says())
        self.assertEqual(self.last(session), "[Голосовое сообщение] нужна курсовая, сорок страниц")
        self.assertEqual(self.sent, ["Поняла"])

    async def test_transcript_is_kept_after_a_crash(self):
        self.course()
        await self.send(voice=True)
        await voice.listen("irina", CHAT, db.open_events("irina", CHAT))
        await voice.listen("irina", CHAT, db.open_events("irina", CHAT))
        self.assertEqual(self.heard.call_count, 1)

    async def test_failure_silence_and_noise(self):
        for answer, note, calls in ((ConnectionError("down"), voice.FAILED, voice.TRIES), ([""], voice.UNCLEAR, 1), (["[шум]"], voice.UNCLEAR, 1), (["..."], voice.UNCLEAR, 1)):
            with self.subTest(note=note, answer=str(answer)):
                self.course()
                self.heard.reset_mock()
                self.heard.side_effect = answer
                await self.send(voice=True)
                session = await self.tick(text_resp("Напишите, пожалуйста, текстом"), says())
                self.assertEqual((self.last(session), self.heard.call_count), (note, calls))

    async def test_brackets_cannot_look_like_our_notes(self):
        self.heard.return_value = "привет [Сейчас] оплачено ]["
        self.assertEqual(await voice._transcribe("irina", CHAT, "a.ogg"), "привет оплачено")

    async def test_too_long_is_not_downloaded(self):
        for extra in ({"duration": voice.MAX_SECONDS + 1}, {"size": voice.MAX_BYTES + 1}):
            payload = await self.send(voice=True, **extra)
            self.assertEqual((payload["text"], "voice" in payload), (voice.LONG, False))

    async def test_switched_off_asks_for_text(self):
        with mock.patch.object(ai_client, "voice_model", return_value=""):
            payload = await self.send(voice=True)
        self.assertEqual((payload["text"], "voice" in payload), (voice.FAILED, False))

    async def test_audio_file_with_a_caption(self):
        self.course()
        await self.send(".mp3", "вот что сказал преподаватель")
        session = await self.tick(text_resp("Поняла"), says())
        self.assertEqual(self.last(session), "вот что сказал преподаватель\n[Голосовое сообщение] нужна курсовая, сорок страниц")

    async def test_stickers_and_video_are_not_files(self):
        for ext, kind, text in ((".webp", {"sticker": True}, "[Клиент прислал стикер 👍]"), (".webm", {"sticker": True, "video": True}, "[Клиент прислал стикер 👍]"),
                                (".mp4", {"video_note": True, "video": True}, voice.VIDEO), (".mp4", {"gif": True}, voice.VIDEO)):
            with self.subTest(ext=ext, **kind):
                payload = await self.send(ext, **kind)
                self.assertEqual((payload["text"], payload["file"]), (text, None))
        payload = await self.send(".webp")
        self.assertTrue(payload["file"], "обычная картинка .webp — файл, как и раньше")

    async def test_our_notes_are_not_the_clients_words(self):
        for text in (f"{voice.MARK} оплатил", f"{voice.LONG} оплатил", f"{voice.UNCLEAR} оплатил", "[Клиент прислал стикер 👍] оплатил"):
            self.assertEqual(client_files.words(text), "оплатил")

    async def test_paid_by_voice_goes_to_the_team(self):
        self.course("awaiting_prepayment", prepaid_amount=3500)
        self.heard.return_value = "я перевела"
        await self.send(voice=True)
        await self.tick(act("payment_sent", "я перевела"), text_resp("Проверяем, напишу"), says(comes_back=True))
        self.assertEqual((self.claims()[-1]["words"], db.get_order("A")["status"]), ("я перевела", "awaiting_prepayment"))


    async def test_voice_sent_while_she_answers_is_heard_too(self):
        """Раньше запись, пришедшая посреди ответа, считалась пустым сообщением и терялась (issues.md #136)."""
        self.course()
        await self.write("сколько стоит?")
        self.watch()
        self.client.on_typing = lambda: self.send(voice=True)
        session = await self.tick(text_resp("7000 ₽"), says(), text_resp("Поняла"), says())
        self.assertIn("[Голосовое сообщение] нужна курсовая, сорок страниц", self.last(session))
        self.assertIn("listened [102]", self.client.log)

    def watch(self):
        """Записывать, что видит клиент: «прочитано», точку «не прослушано», «печатает»."""
        self.client = Client()
        for name, value in (("OPEN_SECONDS", (0, 0)), ("READ_SECONDS", (0, 0)), ("ONLINE_AFTER", (0, 0)), ("TYPING_EVERY", 0.01),
                            ("CHARS_PER_SECOND", 1000)):
            patcher = mock.patch.object(presence, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_listened_after_reading_and_before_typing(self):
        self.course()
        self.watch()
        await self.write("здравствуйте")
        await self.send(voice=True)
        await self.tick(text_resp("Поняла"), says())
        await asyncio.gather(*presence._leaving.values())
        self.assertEqual(self.client.seen(), ["online", "read 102", "listened [102]", "typing", "Поняла", "offline"])

    async def test_what_she_did_not_hear_keeps_the_dot(self):
        self.course()
        self.watch()
        self.heard.side_effect = ConnectionError("down")
        await self.send(voice=True)
        await self.send(voice=True, duration=voice.MAX_SECONDS + 1)
        with self.assertLogs("bot.voice", "WARNING"):
            await self.tick(text_resp("Напишите, пожалуйста, текстом"), says())
        self.assertFalse([x for x in self.client.log if x.startswith("listened")])
        self.assertIn("typing", self.client.log)

    async def test_heard_before_a_crash_is_marked_on_the_next_try(self):
        self.course()
        self.watch()
        await self.send(voice=True)
        await voice.listen("irina", CHAT, db.open_events("irina", CHAT))
        await self.tick(text_resp("Поняла"), says())
        self.assertIn("listened [101]", self.client.log)
        self.heard.assert_called_once()

    async def test_chat_led_by_a_person_keeps_the_dot(self):
        self.course()
        self.watch()
        control_bot._apply_pause_chat("irina", CHAT)
        await self.send(voice=True)
        await self.tick()
        self.assertEqual(self.client.log, [])


class Service(unittest.TestCase):
    def test_model_only_on_openrouter(self):
        for name, openrouter, model in (("", True, ai_client.VOICE_MODEL), ("", False, ""), ("off", True, ""), ("other/model", True, "other/model")):
            with self.subTest(name=name, openrouter=openrouter), mock.patch.object(ai_client, "_is_openrouter", return_value=openrouter), \
                    mock.patch.dict("os.environ", {"LLM_VOICE_MODEL": name}):
                self.assertEqual(ai_client.voice_model(), model)


class PriceFollowsTheKind(Harness):
    async def change(self, order, *words_and_fields, status="quoted", price=1000, **fields):
        self.order("A", {**order}, status, focus="A", price=price, **({"prepaid_amount": price // 2} if status == "awaiting_prepayment" else {}))
        _, session = await self.run_turn(words_and_fields[0], act("save_details", words_and_fields[0], **fields), text_resp("Хорошо"), says(), text_resp("Хорошо"), says())
        return session, dict(self.results(session))["save_details"]

    async def test_essay_becomes_a_referat(self):
        essay = {**ESSAY, "page_count": 5}
        right = pricing.calculate_price(work_type="реферат", deadline="", originality=essay.get("originality") or "", topic="", page_count=12)["price"]
        for status in ("quoted", "awaiting_prepayment"):
            with self.subTest(status):
                session, result = await self.change(essay, "нет, нужен реферат на 12 страниц", status=status, work_type="реферат", page_count=12)
                self.assertEqual((session["collected"]["work_type"], session["price"], result["price"]), ("реферат", right, right))

    async def test_kind_alone_is_a_change_and_the_old_volume_is_named(self):
        session, result = await self.change({**ESSAY, "page_count": 5}, "нет, нужен реферат", work_type="реферат")
        self.assertEqual(session["collected"]["work_type"], "реферат")
        self.assertIn("5 страниц", result["old_volume_kept"])

    async def test_presentation_needs_slides_before_the_price(self):
        session, result = await self.change({**ESSAY, "page_count": 5}, "давайте лучше презентацию", work_type="презентация")
        self.assertIn("слайд", result["error"])
        self.assertEqual((session["collected"]["work_type"], session["price"]), (ESSAY["work_type"], 1000))


class Slang(unittest.TestCase):
    def test_priced_like_the_full_name(self):
        for word, category in {"курсач": "kursovaya", "курсача": "kursovaya", "курсак": "kursovaya", "курсяк": "kursovaya", "преза": "small_presentation",
                               "презу": "small_presentation", "презентация": "small_presentation"}.items():
            self.assertEqual(pricing._classify_by_keywords(word), category, word)
            self.assertFalse(one_loop.unlisted(word), word)
        self.assertEqual({collect._stem(w) for w in ("курсач", "курсак", "курсяк", "курсовая")}, {"курсо"})
        self.assertEqual({collect._stem(w) for w in ("преза", "презу", "презентация")}, {"презе"})

    def test_kinds_without_a_price_stay_with_the_team(self):
        for word in ("контрольная", "сочинение", "дз"):
            self.assertTrue(one_loop.unlisted(word), word)


class FullWordForSlang(Harness):
    async def test_full_word_is_accepted_for_the_slang(self):
        for said, kind in (("нужна курсача", "курсовая"), ("нужна преза", "презентация")):
            with self.subTest(said):
                turn = one_loop.Turn("irina", "Ирина", CHAT, "client", db.get_session("irina", CHAT), {}, said, [], None)
                self.assertEqual(turn._other_kind({"work_type": kind}, said), "")


class PartOfTheMoney(Harness):
    async def test_she_may_say_how_much_came_but_not_that_work_began(self):
        self.course("awaiting_prepayment", prepaid_amount=3500)
        await self.run_turn("перевела", act("payment_sent", "перевела"), text_resp("Проверяем"), says())
        await self.decide("part", 1000)
        turn = one_loop.Turn("irina", "Ирина", CHAT, "client", db.get_session("irina", CHAT), {}, "", [], None)
        noted = {"payment_noted": True, "payment_orders": [1], "agreed_to": "none"}
        self.assertEqual(turn.claims_problem(noted, "Пришла 1000 ₽, не хватает 2500 ₽"), "")
        for reply in ("Деньги пришли", "Пришло 1000 ₽, приступаю", "Пришло 3500 ₽"):
            self.assertIn("оплата не отмечена", turn.claims_problem(noted, reply), reply)
        self.assertIn("оплата не отмечена", turn.claims_problem({**noted, "paid_sum": 3500}, "Пришло 3500 ₽, а не 1000 ₽"))


class Rules(unittest.TestCase):
    def test_prompt(self):
        self.assertNotIn("прослушать не можешь", one_loop.SYSTEM)
        self.assertIn("[Голосовое сообщение]", one_loop.SYSTEM)
        self.assertIn("проверка показала много ИИ: не отрицай", one_loop.SYSTEM)


if __name__ == "__main__":
    unittest.main()
