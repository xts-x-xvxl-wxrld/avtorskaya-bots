"""Учёт рекомендаций (issues.md #63): кто кого привёл, без участия админа.

Рекомендатель определяется только точно: по нику в Telegram (ровно один наш клиент с таким ником)
или по пересланному контакту человека, который уже писал нам. Имя без ника записывается без
рекомендателя — кредита нет, но в журнале видно. Номер телефона из контакта не хранится.

Запуск:  python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent, db  # noqa: E402
from test_tool_skip_guards import FakeEvent, GuardHarness, text_resp  # noqa: E402

CHAT = FakeEvent.chat_id          # новый клиент, которого привели
MASHA = 700                        # тот, кто порекомендовал
PHONE = "+79990001122"


def known_client(chat_id: int, tg_username: str | None = None, persona: str = "irina") -> None:
    db.save_session(persona, chat_id, messages=[], collected={}, greeted=True, done=False,
                    tg_username=tg_username)


class ContactEvent(FakeEvent):
    def __init__(self, user_id: int, first_name: str = "Маша"):
        super().__init__()
        self.raw_text = ""
        self.message = SimpleNamespace(
            file=None, contact=SimpleNamespace(user_id=user_id, first_name=first_name, last_name="",
                                               phone_number=PHONE))


class Recording(GuardHarness):
    async def turn_with_referral(self, text):
        db.save_session("irina", CHAT, messages=[], collected={"work_type": "Курсовая", "referral": text},
                        greeted=True, done=False, status="collecting", order_id="new")
        return await self.run_turn("ок", text_resp("Хорошо"))

    async def test_nick_of_a_known_client_names_the_referrer(self):
        known_client(MASHA, "masha_k")
        await self.turn_with_referral("подруга @Masha_K")
        row = db.get_referral(CHAT)
        self.assertEqual((row["referrer_chat_id"], row["matched_by"], row["state"]), (MASHA, "username", "pending"))
        self.assertEqual(row["amount"], 1000)
        self.assertEqual(row["referred_order_id"], "new")

    async def test_name_without_a_nick_is_recorded_without_a_referrer(self):
        known_client(MASHA, "masha_k")
        await self.turn_with_referral("подруга маша")
        row = db.get_referral(CHAT)
        self.assertIsNone(row["referrer_chat_id"])
        self.assertEqual((row["state"], row["referral_text"]), ("unmatched", "подруга маша"))

    async def test_nick_shared_by_two_clients_matches_nobody(self):
        known_client(MASHA, "masha_k")
        known_client(701, "masha_k")
        await self.turn_with_referral("@masha_k")
        self.assertEqual(db.get_referral(CHAT)["state"], "unmatched")

    async def test_first_name_stored_as_client_username_is_never_matched(self):
        # client_username хранит имя, когда ника нет; совпадать может только настоящий ник
        db.save_session("irina", MASHA, messages=[], collected={}, greeted=True, done=False,
                        client_username="Masha")
        await self.turn_with_referral("Masha")
        self.assertEqual(db.get_referral(CHAT)["state"], "unmatched")

    async def test_client_naming_themselves_gets_no_credit(self):
        known_client(CHAT, "client")
        await self.turn_with_referral("@client")
        row = db.get_referral(CHAT)
        self.assertEqual((row["referrer_chat_id"], row["state"]), (CHAT, "ineligible"))

    async def test_client_who_ordered_before_is_not_new(self):
        known_client(MASHA, "masha_k")
        db.save_session("albert", CHAT, messages=[], collected={"work_type": "Эссе"}, greeted=True, done=False,
                        status="completed", order_id="old")
        await self.turn_with_referral("@masha_k")
        row = db.get_referral(CHAT)
        self.assertEqual(row["state"], "ineligible")
        self.assertIn("не новый", row["note"])

    async def test_real_username_is_saved_from_every_message(self):
        await self.run_turn("Здравствуйте", text_resp("Добрый день!"))
        self.assertEqual(db.get_session("irina", CHAT)["tg_username"], "client")
        self.assertEqual(db.find_client_by_username("@Client"), CHAT)

    async def test_forwarded_contact_names_the_referrer_and_keeps_no_phone(self):
        known_client(MASHA)   # ника нет — контакт всё равно находит
        db.save_session("irina", CHAT, messages=[], collected={"work_type": "Курсовая"}, greeted=True,
                        done=False, status="collecting", order_id="new")
        event = ContactEvent(MASHA)
        text, _ = await agent._extract_text_and_file("irina", CHAT, event)
        self.assertEqual(text, "[Клиент переслал контакт: Маша]")
        self.script = [text_resp("Спасибо!")]
        await agent._process_message("irina", "Ирина", event, text)
        row = db.get_referral(CHAT)
        self.assertEqual((row["referrer_chat_id"], row["matched_by"], row["state"]), (MASHA, "contact", "pending"))
        session = db.get_session("irina", CHAT)
        self.assertEqual(session["collected"]["referral"], "контакт: Маша", "вопрос о рекомендации больше не нужен")
        conn = sqlite3.connect(db.DB_PATH)
        dump = "\n".join(str(line) for line in conn.iterdump())
        conn.close()
        self.assertNotIn(PHONE.lstrip("+"), dump, "номер телефона из контакта нигде не хранится")
        self.assertNotIn(PHONE.lstrip("+"), str(self.calls), "и в модель не уходит")

    async def test_contact_of_a_stranger_gives_no_credit(self):
        db.save_session("irina", CHAT, messages=[], collected={"work_type": "Курсовая"}, greeted=True,
                        done=False, status="collecting", order_id="new")
        event = ContactEvent(999)
        text, _ = await agent._extract_text_and_file("irina", CHAT, event)
        self.script = [text_resp("Спасибо!")]
        await agent._process_message("irina", "Ирина", event, text)
        self.assertEqual(db.get_referral(CHAT)["state"], "unmatched")

    async def test_one_referrer_per_client_and_a_name_can_be_upgraded_later(self):
        known_client(MASHA, "masha_k")
        known_client(701, "dima_p")
        await self.turn_with_referral("маша")
        self.assertEqual(db.get_referral(CHAT)["state"], "unmatched")
        await self.turn_with_referral("@masha_k")
        self.assertEqual(db.get_referral(CHAT)["referrer_chat_id"], MASHA, "ник дополняет запись с одним именем")
        await self.turn_with_referral("@dima_p")
        self.assertEqual(db.get_referral(CHAT)["referrer_chat_id"], MASHA, "второго рекомендателя не бывает")


class Journal(unittest.TestCase):
    def setUp(self):
        self._orig = db.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        db.DB_PATH = Path(self._tmp.name) / "bot.db"

    def tearDown(self):
        db.DB_PATH = self._orig
        self._tmp.cleanup()

    def test_list_shows_credit_state_for_accounting(self):
        known_client(MASHA, "masha_k")
        db.save_session("irina", 500, messages=[], collected={}, greeted=True, done=False, status="awaiting_prepayment",
                        order_id="r500", tg_username="vika")
        db.record_referral(500, "r500", "@masha_k", MASHA, "username", 1000)
        db.record_referral(501, None, "маша", None, None, 1000)
        rows = {r["referred_chat_id"]: r for r in db.list_referrals()}
        self.assertEqual(rows[500]["credit"], "ждёт оплаты")
        self.assertEqual((rows[500]["referrer_name"], rows[500]["referred_name"]), ("masha_k", "vika"))
        self.assertEqual(rows[501]["credit"], "нет")
        db.save_session("irina", 500, messages=[], collected={}, greeted=True, done=False, status="in_progress",
                        order_id="r500")
        self.assertEqual({r["referred_chat_id"]: r for r in db.list_referrals()}[500]["credit"], "заработан")
        self.assertEqual(db.reserve_referral_credit(MASHA, "m1"), 1000)
        self.assertEqual({r["referred_chat_id"]: r for r in db.list_referrals()}[500]["credit"], "использован")

    def test_existing_database_gets_the_new_column_and_table_on_startup(self):
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute("CREATE TABLE sessions (persona TEXT NOT NULL, chat_id INTEGER NOT NULL, "
                     "messages TEXT NOT NULL DEFAULT '[]', collected TEXT NOT NULL DEFAULT '{}', "
                     "greeted INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0, client_username TEXT, "
                     "PRIMARY KEY (persona, chat_id))")
        conn.execute("INSERT INTO sessions (persona, chat_id, client_username) VALUES ('irina', 5, 'Маша')")
        conn.commit()
        conn.close()
        session = db.get_session("irina", 5)
        self.assertIsNone(session["tg_username"], "старые клиенты без ника, пока не напишут снова")
        self.assertEqual(session["client_username"], "Маша")
        conn = sqlite3.connect(db.DB_PATH)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertIn("tg_username", cols)
        self.assertIn("referrals", tables)


if __name__ == "__main__":
    unittest.main()
