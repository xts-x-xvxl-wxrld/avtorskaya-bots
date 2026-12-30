"""Нажать каждую кнопку бота команды (issues.md #135).

База, в которой есть заказы на всех стадиях, оплаты, вопросы, эскалации и отказы. Бот рассылает уведомления, а тест обходит
всё, что он показал: нажимает каждую кнопку, на просьбу «напишите следующим сообщением» отвечает, нажимает кнопки ответа и так
далее. Каждое нажатие идёт через настоящий обработчик из run_control_bot() и начинается с той базы, при которой кнопку показали.

Новая кнопка попадает сюда сама. Если до неё отсюда не дойти, test_no_button_is_left_out назовёт строку: допишите заказ в world().

Запуск:  python -m unittest discover -s tests -v
"""
import ast
import asyncio
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from collections import deque
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from telethon import Button as RealButton  # noqa: E402
from telethon import events  # noqa: E402
from telethon.errors import MessageNotModifiedError  # noqa: E402

from bot import agent, briefs, control_bot, db, scheduler  # noqa: E402
from bot.tg_limits import CAPTION_LIMIT, MESSAGE_LIMIT, tg_len  # noqa: E402
from test_submit_button import FakeMessage, _StopLoop  # noqa: E402

BOSS, BOSS2, WRITER, WRITER2, GONE, STRANGER, NEWBIE = 1, 2, 10, 11, 12, 99, 20
NAMES = {BOSS: "boss", BOSS2: "boss2", WRITER: "writer", WRITER2: "writer2", GONE: "gone", STRANGER: "stranger", NEWBIE: "newbie"}
SECRET_NAME, SECRET_USER = "Секретова", "secret_client"
PRICE, PREPAID = 77770, 33330           # таких чисел больше нигде нет: увидел исполнитель — утечка
RECEIPT = "receipt_secret.png"
HELPERS = {"_inline", "_more_button", "_cancel_row"}
SOURCE = Path(control_bot.__file__)


def ago(hours: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - hours * 3600))


def day(n: int) -> str:
    return (date.today() + timedelta(days=n)).isoformat()


class Card:
    """Сообщение бота с кнопками в чате одного человека."""
    def __init__(self, person, text, buttons):
        self.person, self.text = person, text
        self.buttons = [row if isinstance(row, list) else [row] for row in buttons] if isinstance(buttons, list) else [[buttons]] if buttons else []

    def data(self):
        return [(b.text, control_bot._callback_data(b).decode()) for row in self.buttons for b in row]


class TeamTelegram:
    """Вместо TelegramClient: помнит обработчики и всё, что бот показал, и проверяет то, на чём споткнулся бы настоящий Telegram."""
    last = None

    def __init__(self, *_args, **_kwargs):
        self.handlers, self.cards, self.files, self.texts, self.problems = [], [], [], [], []
        TeamTelegram.last = self

    def on(self, builder):
        def register(fn):
            self.handlers.append((builder, fn))
            return fn
        return register

    def start(self, bot_token=None):
        raise _StopLoop()

    def show(self, person, text, buttons=None, limit=MESSAGE_LIMIT):
        if not (text or "").strip():
            self.problems.append("пустое сообщение")
        if tg_len(text or "") > limit:
            self.problems.append(f"сообщение длиннее {limit}")
        if re.search(r"\bNone\b", text or ""):
            self.problems.append(f"None в тексте: {text[:200]}")
        card = Card(person, text or "", buttons)
        for label, data in card.data():
            if not label.strip() or len(data.encode()) > 64:
                self.problems.append(f"плохая кнопка {label!r} {data!r}")
        self.texts.append((person, text or "", [label for label, _ in card.data()]))
        self.cards.append(card)
        return SimpleNamespace(id=len(self.texts))

    async def send_message(self, to, text, buttons=None, **_):
        return self.show(to, text, buttons)

    async def edit_message(self, to, _message_id, text, buttons=None):
        return self.show(to, text, buttons)

    async def send_file(self, to, paths, caption=None, buttons=None, **_):
        paths = paths if isinstance(paths, list) else [paths]
        for path in paths:
            if not Path(path).is_file():
                raise FileNotFoundError(path)
            self.files.append((to, Path(path).name))
        if caption or buttons:
            self.show(to, caption, buttons, CAPTION_LIMIT)
        return SimpleNamespace(id=1)

    async def get_entity(self, who):
        people = {**NAMES, **{name: number for number, name in NAMES.items()}}
        if who not in people:
            raise ValueError("нет такого")
        number = who if isinstance(who, int) else people[who]
        return SimpleNamespace(id=number, username=NAMES[number], first_name=NAMES[number], last_name=None)


class Event:
    """Нажатие на кнопку карточки или сообщение боту."""
    def __init__(self, client, person, match=None, card=None, text="", message=None):
        self.client, self.sender_id, self.pattern_match, self.card, self.raw_text = client, person, match, card, text
        self.message = message or SimpleNamespace(file=None, grouped_id=None)
        self.answers, self.shown = [], 0

    async def answer(self, message=None, alert=False):
        self.answers.append(message)
        if message and len(message) > 200:
            self.client.problems.append(f"ответ на нажатие длиннее 200: {message[:80]}")

    async def respond(self, text, buttons=None):
        self.shown += 1
        return self.client.show(self.sender_id, text, buttons)

    async def edit(self, text, buttons=None):
        new = Card(self.sender_id, text, buttons)
        if (new.text, new.data()) == (self.card.text, self.card.data()):
            self.shown += 1                      # человек и так видит то, что просил
            raise MessageNotModifiedError(None)
        self.shown += 1
        self.card.text, self.card.buttons = new.text, new.buttons
        return self.client.show(self.sender_id, text, buttons)

    async def get_message(self):
        return SimpleNamespace(text=self.card.text, buttons=self.card.buttons)

    async def get_sender(self):
        return await self.client.get_entity(self.sender_id)


class Errors(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.found = []

    def emit(self, record):
        if "username=nobody" not in record.getMessage():        # опечатка в @username — так и задумано
            self.found.append(record.getMessage() + (f": {record.exc_info[1]!r}" if record.exc_info else ""))


class ButtonSpy:
    """Button, который помнит, какая строка control_bot.py сделала кнопку."""
    lines: set[int] = set()

    @staticmethod
    def inline(text, data=None):
        frame = sys._getframe(1)
        while frame.f_code.co_name in HELPERS:
            frame = frame.f_back
        ButtonSpy.lines.add(frame.f_lineno)
        return RealButton.inline(text, data)


class Walk(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {"CONTROL_BOT_TOKEN": "t", "API_ID": "1", "API_HASH": "h", "ADMIN_TELEGRAM_IDS": "", "WORKER_TELEGRAM_IDS": ""}
        for patcher in (mock.patch.object(db, "DB_PATH", self.tmp / "bot.db"), mock.patch.dict(os.environ, env),
                        mock.patch.object(control_bot, "_admin_ids", return_value={BOSS, BOSS2}),
                        mock.patch.object(control_bot, "TelegramClient", TeamTelegram),
                        mock.patch.object(control_bot, "Button", ButtonSpy),
                        mock.patch.object(control_bot, "DELIVERABLES_DIR", self.tmp / "deliverables"),
                        mock.patch.object(agent, "UPLOADS_DIR", self.tmp / "uploads"),
                        mock.patch.object(control_bot, "sheets"), mock.patch.object(control_bot.health, "beat"),
                        mock.patch.object(agent, "sync_order_to_sheet", create=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        control_bot._unreachable.clear()
        control_bot._submit_locks.clear()
        self.errors = Errors()
        log = logging.getLogger("bot")
        log.addHandler(self.errors)
        self.addCleanup(log.removeHandler, self.errors)
        self.addCleanup(setattr, log, "propagate", log.propagate)
        log.propagate = False           # ожидаемые ошибки (файла нет) не засоряют вывод, неожиданные покажет сам тест
        with self.assertRaises(_StopLoop):
            control_bot.run_control_bot()
        self.client = TeamTelegram.last
        self.findings: dict[str, str] = {}
        self.pressed: dict[tuple, str] = {}
        self.used: set[str] = set()

    # ── База ────────────────────────────────────────────────────────────────────

    def file(self, *parts) -> str:
        path = self.tmp.joinpath(*map(str, parts))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return str(path)

    def order(self, name, status, *, chat=None, collected=None, **extra) -> str:
        self.chats = getattr(self, "chats", 1000) + 1
        chat = chat or self.chats
        order_id = db.create_order("irina", chat)
        about_chat = {k: extra.pop(k) for k in list(extra) if k in db._CHAT_COLUMNS}
        db.save_order_state(order_id, **{"status": status, "price": PRICE, "saved": True, "collected": {
            "work_type": "курсовая", "topic": f"Тема {name}", "deadline": day(20), "page_count": "30", "originality": "70%",
            "wishes": "Шрифт 14", "full_name": SECRET_NAME, **(collected or {})}, **extra})
        session = db.get_order(order_id)
        control_bot._save(session | {"messages": [{"role": "user", "content": "здравствуйте"}], "client_username": SECRET_USER, **about_chat})
        self.ids[name] = order_id
        return order_id

    def ask(self, name, kind, **extra) -> int:
        order = db.get_order(self.ids[name])
        return db.add_question("irina", order["chat_id"], order["order_id"], kind, extra.pop("text", "Что ответить?"), "а можно?", **extra)

    def world(self):
        self.ids = {}
        paid = {"prepaid_amount": PREPAID, "broadcast_sent": True}
        mine = {**paid, "claimed_by": WRITER, "claimed_at": ago(50)}
        two = lambda name: [self.file("deliverables", name, "1.docx"), self.file("deliverables", name, "2.docx")]  # noqa: E731
        for person, name in ((WRITER, "writer"), (WRITER2, "writer2")):
            db.add_staff(person, name, "worker", BOSS)
        for person in (BOSS, BOSS2, WRITER, WRITER2):
            db.set_subscribed(person, True)

        self.order("свободный", "in_progress", prepaid_amount=PREPAID)
        self.order("свободный 2", "in_progress", **paid)
        work = self.order("в работе", "in_progress", **mine)
        chat = db.get_order(work)["chat_id"]
        guide = self.file("uploads", "irina", chat, "методичка.docx")
        db.tag_uploaded_file(guide, work, "irina", chat)
        db.queue_files_for_writer([guide])
        self.order("у админа", "in_progress", **{**mine, "claimed_by": BOSS})
        self.order("просрочен", "in_progress", collected={"deadline": day(-2)}, **mine)
        self.order("завтра", "in_progress", collected={"deadline": day(1)}, **mine)
        self.order("сдан", "in_progress", delivered_at=ago(2), deliverable_paths=two("a"), deliverable_note="готово",
                   client_delivery_text="Посмотрите приложение", **mine)
        self.order("сдан 1", "in_progress", delivered_at=ago(2), deliverable_paths=two("b")[:1], **mine)
        self.order("одобрен", "in_progress", delivered_at=ago(2), deliverable_paths=two("c"), deliverable_approved=True,
                   deliverable_review_notified=True, **mine)
        wrong = {"correction_text": "Поправьте введение", "correction_requested_at": ago(1)}
        self.order("правки", "revision_requested", delivered_at=ago(30), **wrong, **mine)
        self.order("правки давно", "revision_in_progress", delivered_at=ago(200), correction_text="Список литературы",
                   correction_requested_at=ago(80), correction_notified=True, **mine)
        answered = {"worker_replied_at": ago(1), "correction_notified": True, **wrong}
        self.order("ответ", "revision_in_progress", worker_reply_text="Исправлено", worker_reply_paths=two("d"), **answered, **mine)
        self.order("ответ 1", "revision_in_progress", worker_reply_paths=two("e")[:1], **answered, **mine)
        self.order("ответ текстом", "revision_in_progress", worker_reply_text="Так и должно быть", **answered, **mine)
        self.order("отказ", "in_progress", release_requested_at=ago(1), release_reason="Не успеваю", **mine)
        self.order("ушёл", "in_progress", **{**mine, "claimed_by": GONE})
        self.order("ушёл, правки", "revision_requested", **wrong, **{**mine, "claimed_by": GONE})
        self.order("не уходит", "in_progress", client_send_failures=5, client_send_failure_info="работа: ошибка", **mine)
        self.order("цена", "quoted", last_activity_at=ago(80), nudged_at=ago(50))
        self.order("цена, пауза", "quoted", last_activity_at=ago(2), paused=True, escalated_at=ago(1), escalation_notified=True,
                   escalation_reason="Спор")
        self.order("счёт", "awaiting_prepayment", last_activity_at=ago(2))
        self.order("собираем", "collecting")
        self.order("техника", "declined", decline_reason="чертежи", declined_at=ago(1))
        self.order("готов", "completed", delivered_at=ago(30), deliverable_approved=True, **mine)
        self.order("остаток", "awaiting_final_payment", delivered_at=ago(5), deliverable_approved=True, owes_balance=True, **mine)
        receipt = self.file("proofs", RECEIPT)
        self.order("старая оплата", "in_progress", payment_claim_note="клиент перевёл", payment_claim_at=ago(1),
                   payment_proof_paths=[receipt], **mine)
        self.order("эскалация", "in_progress", paused=True, escalated_at=ago(1), escalation_reason="Клиент ругается", **mine)
        self.order("сам написал", "quoted", paused=True, escalated_at=ago(1), escalation_source="manual")
        db.save_session("irina", 5000, [{"role": "user", "content": "алло"}], {}, True, False, paused=True, escalated_at=ago(1),
                        escalation_reason="Ничего не понятно", client_username=SECRET_USER)

        for name, final, receipts in (("счёт", False, [receipt]), ("остаток", True, [])):
            order = db.get_order(self.ids[name])
            db.add_payment("irina", order["chat_id"], [{"order_id": order["order_id"], "due": PREPAID, "final": final}], "перевела", receipts,
                           "на чеке другая сумма" if receipts else "")
        self.ask("собираем", "price", payload={"suggest": 5000, "why": "30 страниц"})
        self.ask("цена", "price")
        for kind in ("money_back", "complaint", "guarantee", "preview", "promise", "other", "fact", "failed"):
            self.ask("в работе", kind)
        self.ask("остаток", "payment", payload={"files": [receipt]})
        self.ask("в работе", "deadline", audience="writer", text="Нужно на два дня раньше")
        self.ask("в работе", "change", audience="writer", text="Страниц: было 30, стало 25")
        db.add_rule("Работаем без выходных", BOSS)

    # ── Нажатия ─────────────────────────────────────────────────────────────────

    def quick_db(self):
        """Дальше та же база живёт в памяти, на одном соединении: её надо вернуть назад тысячи раз."""
        with closing(sqlite3.connect(db.DB_PATH)) as disk:
            disk.execute("PRAGMA journal_mode=DELETE")
        memory = self.memory = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(memory.close)
        memory.deserialize(db.DB_PATH.read_bytes())

        class Connection:
            def __getattr__(self, name):
                return getattr(memory, name)

            def close(self):
                memory.rollback()
        patcher = mock.patch.object(db, "_connect", lambda: db._Nested(db._shared.conn) if getattr(db._shared, "conn", None) else Connection())
        patcher.start()
        self.addCleanup(patcher.stop)

    def save(self):
        return self.memory.serialize(), frozenset(str(p) for d in ("deliverables", "uploads", "proofs") for p in (self.tmp / d).rglob("*") if p.is_file())

    def load(self, saved):
        base, files = saved
        self.memory.deserialize(base)
        for path in files:
            if not os.path.exists(path):
                self.file(Path(path).relative_to(self.tmp))

    def sql(self, query):
        self.memory.execute(query)
        self.memory.commit()

    def bad(self, what, where):
        self.findings.setdefault(what, where)

    async def run_handlers(self, event, kind, probe, where, errors_expected=False):
        """Обработчики, которым Telethon отдал бы это событие."""
        client = self.client
        client.cards, client.files, client.texts, client.problems, self.errors.found = [], [], [], [], []
        ran = 0
        for builder, fn in client.handlers:
            if not isinstance(builder, kind):
                continue
            match = builder.match(probe) if getattr(builder, "match", None) else True
            if builder.__class__ is events.NewMessage and builder.pattern is None:
                match = True
            elif builder.__class__ is events.NewMessage:
                match = builder.pattern(probe)
            if not match:
                continue
            ran += 1
            self.used.add(fn.__name__)
            event.pattern_match = match
            try:
                await fn(event)
            except Exception as exc:
                self.bad(f"{fn.__name__}: {type(exc).__name__} {exc}", where)
        for problem in client.problems + ([] if errors_expected else self.errors.found):
            self.bad(problem, where)
        for person, text, labels in client.texts:
            if person not in (BOSS, BOSS2) and (leak := [s for s in (SECRET_NAME, SECRET_USER, str(PRICE), str(PREPAID)) if s in text + " ".join(labels)]):
                self.bad(f"не админ видит {leak}", f"{where}: {text[:150]}")
        for person, name in client.files:
            if person not in (BOSS, BOSS2) and name == RECEIPT:
                self.bad("не админ получил чек клиента", where)
        return ran

    async def press(self, person, card, label, data, note="", errors_expected=False):
        """Нажать; вернуть событие. Карточку меняем копией — исходная остаётся как была."""
        where = f"{NAMES[person]} «{label}» {data}{note}"
        event = Event(self.client, person, card=Card(person, card.text, card.buttons))
        ran = await self.run_handlers(event, events.CallbackQuery, data.encode(), where, errors_expected)
        if ran != 1:
            self.bad(f"обработчиков у кнопки «{label}»: {ran}", where)
        elif not event.answers:
            self.bad(f"кнопка «{label}» крутится: нет answer()", where)
        elif not (event.shown or self.client.texts or self.client.files or any(event.answers) or data == "m:noop"):
            self.bad(f"кнопка «{label}» молчит", where)
        return event

    async def write(self, person, text="", files=(), note=""):
        where = f"{NAMES[person]} пишет {text!r} {list(files)}{note}"
        event = Event(self.client, person, text=text, message=FakeMessage(files[0]) if files else None)
        await self.run_handlers(event, events.NewMessage, text, where)
        return event

    TYPED = {"add_writer": ("@newbie", "@nobody", "@writer", ""), "money_sum": ("100", "много", ""), "ask_price": ("6000", "дорого", ""), "ask_text": ("Скажите, что можно", "")}
    PAGER = ("◀️", "▶️")
    FILES = {"submit_work", "submit_reply", "send_preview", "replace_delivery", "replace_reply"}

    def key(self, card, label, data):
        """Одну и ту же кнопку из разных списков нажимаем один раз: номер в списке и раздел не важны. Листаем до конца."""
        if label in self.PAGER:
            return card.person, data
        if give := re.match(r"o:(y?to):[^:]*:(.+):(\d+)$", data):      # передать: каждый заказ и каждый человек, но не все пары
            action, order_id, who = give.groups()
            return card.person, action, who if (card.person, action, who) not in self.pressed else order_id
        return card.person, re.sub(r"\d", "", label), re.sub(r"^(o:\w+):[^:]*:", r"\1:", re.sub(r"^(m:(?:cat|full):\w+):\d+", r"\1", data))

    async def explore(self, people, cards, each):
        """Обойти всё, до чего можно дойти с этих карточек. each(card, label, data, saved, event) — дополнительные проверки."""
        saved = self.save()
        queue = deque((card, saved) for card in cards)
        while queue:
            card, saved = queue.popleft()
            if card.person not in people:
                continue
            for label, data in card.data():
                key = self.key(card, label, data)
                if key in self.pressed:
                    continue
                self.pressed[key] = data
                self.load(saved)
                event = await self.press(card.person, card, label, data)
                new, after = list(self.client.cards), self.save()
                queue.extend((c, after) for c in new)
                pending = db.get_pending_admin_input(card.person)
                if pending and data.split(":")[0] != "m":
                    kind = pending["kind"]
                    replies = [("", ("Работа.docx",)), ("комментарий", ())] if kind in self.FILES else [(t, ()) for t in self.TYPED.get(kind, ("Понятно", ""))]
                    for text, files in replies:
                        self.load(after)
                        if not (await self.write(card.person, text, files)).shown:
                            self.bad(f"ответ на «{label}» остался без ответа", f"{data} {text!r}")
                        wrote = self.save()
                        queue.extend((c, wrote) for c in self.client.cards)
                        self.load(after)
                        self.sql("DELETE FROM active_orders")
                        if not (await self.write(card.person, text, files, " — а заказа уже нет")).shown:
                            self.bad(f"ответ на «{label}» остался без ответа: заказа уже нет", f"{data} {text!r}")
                if label not in self.PAGER:
                    await each(card, label, data, saved, after, event)

    async def start(self):
        """База, уведомления одного круга бота команды и /start у каждого."""
        self.world()
        self.quick_db()
        self.base = self.save()
        self.client.cards = []
        with mock.patch.object(control_bot.asyncio, "sleep", side_effect=_StopLoop), self.assertRaises(_StopLoop):
            await control_bot.run_control_loop(self.client)
        for problem in self.client.problems + self.errors.found:
            self.bad(problem, "уведомления")
        cards = list(self.client.cards)
        for person in (BOSS, WRITER, WRITER2):
            for command in ("/start", "/menu", "/help"):
                await self.write(person, command)
                cards += self.client.cards
        return cards


class EveryButton(Walk):
    ABOUT_ORDER = re.compile(r"(o|sub|rl|cdt|rpl|claim|unclaim|(approve|reject|replace)_(delivery|reply)|(pause|resume)_payment):")
    FILE_BUTTON = re.compile(r"(files|m:proof|m:file|money:file|ask:show)\b")

    def others(self, person):
        return [t for t in self.client.texts if t[0] != person]

    async def each(self, card, label, data, saved, after, event):
        """Что ещё бывает с этой кнопкой в жизни. Прокрутка меню никого не касается — её нажимаем второй раз, и только."""
        me = card.person
        self.load(saved)
        pressed = await self.press(me, card, label, data)            # карточка теперь такая, какой её оставило первое нажатие
        first = self.others(me)
        await self.press(me, pressed.card, label, data, " второй раз")
        if first and {t[0] for t in first} == {t[0] for t in self.others(me)}:
            self.bad(f"второе нажатие «{label}» снова пишет другим", f"{data}: {self.others(me)[0][1][:120]}")

        if me == BOSS:
            for other in (WRITER, WRITER2, STRANGER):
                self.load(saved)
                before = self.memory.serialize()
                event = await self.press(other, Card(other, "Карточка", []), label, data, " — кнопка админа")
                if other == STRANGER and event.answers != ["Нет доступа."]:
                    self.bad(f"чужой нажал «{label}» и не получил отказ", data)
                if other != WRITER and not data.startswith(("claim:", "m:sub")) and (self.memory.serialize() != before or self.client.files or self.others(other)):
                    self.bad(f"кнопка админа «{label}» сработала у другого", f"{NAMES[other]} {data}")

        if self.FILE_BUTTON.match(data):
            self.load(saved)
            for path in saved[1]:
                os.unlink(path)
            event = await self.press(me, card, label, data, " файлов нет на диске", errors_expected=True)
            if not event.shown and not any(event.answers):
                self.bad(f"«{label}»: файлы пропали, а человеку ничего не сказано", data)

        if data.startswith("m:") and not self.FILE_BUTTON.match(data):
            return
        self.load(saved)
        self.sql("UPDATE active_orders SET status='cancelled'")
        await self.late(card, label, data, " после отмены заказа")
        self.sql("DELETE FROM active_orders")
        await self.late(card, label, data, " заказа нет")

    async def late(self, card, label, data, when):
        db.clear_pending_admin_input(card.person)
        await self.press(card.person, card, label, data, when)
        if not self.ABOUT_ORDER.match(data):
            return
        if self.others(card.person):
            self.bad(f"старая кнопка «{label}» пишет другим{when}", f"{data}: {self.others(card.person)[0][1][:120]}")
        if db.get_pending_admin_input(card.person):
            self.bad(f"старая кнопка «{label}» просит ответ, который уже не нужен{when}", data)

    async def old_and_broken(self):
        """Кнопки из старых сообщений, испорченные данные и набранные вручную команды."""
        saved = self.save()
        work, chat = self.ids["в работе"], db.get_order(self.ids["в работе"])["chat_id"]
        for data in ("m:proof", "m:file", "m:file:d", "m:cat", "m:cat:zzz:0", "m:full:orders:x", "m:it:my:0:0", "m:it:my:0", "m:staff:x", "m:sub", "m:zzz",
                     "m:cancel", "t:zzz", "t:rm:0:x", "t:rm", "o:zzz:-:" + work, "o:cd", "o:to:-:" + work, "o:to:-:" + work + ":x", "rl:keep:nope", "rl:undo:nope",
                     "files:nope", "claim:nope", "unclaim:nope", "unclaim:" + work, "sub:w:nope", "sub:ok:" + work, "sub:no:" + work, "rpl:7:d:" + self.ids["сдан"],
                     "money:yes:999", "money:zzz:1", "ask:yes:999", "ask:zzz:1", "ask:take1:1", "rule:del:999", "resume_esc:irina:999", "mute_me_esc:irina:999",
                     "keep_off_esc:irina:999"):
            for person in (BOSS, WRITER, STRANGER):
                self.load(saved)
                await self.press(person, Card(person, "Старая карточка", []), "старая кнопка", data)
                self.load(saved)
        for command in ("/deliver", "/reply", "/pause_payment", "/resume_payment", "/pause irina", "/resume irina"):
            for target in (work, self.ids["правки"], self.ids["старая оплата"], "nope", str(chat), "999"):
                for person in (BOSS, WRITER, STRANGER):
                    self.load(saved)
                    before = self.memory.serialize()
                    event = await self.write(person, f"{command} {target}")
                    if person == BOSS and not event.shown:
                        self.bad(f"команда {command} молчит", target)
                    if person == STRANGER and (self.memory.serialize() != before or self.client.texts):
                        self.bad(f"команда {command} сработала у чужого", target)
        db.set_pending_admin_input(BOSS, "remove_writer", "")       # вопрос команды, которой больше нет
        await self.write(BOSS, "@writer")
        for command in ("/start", "/menu", "/help", "/orders", "/claim 1"):
            self.load(saved)
            await self.write(STRANGER, command)
            await self.write(BOSS, command)
            if not self.client.texts:
                self.bad(f"команда {command} молчит", "")
        self.load(saved)

    def left_out(self) -> list[str]:
        """Обработчики, которые не сработали, и строки, где кнопка делается, но сюда не попала."""
        missed = [fn.__name__ for builder, fn in self.client.handlers if isinstance(builder, events.CallbackQuery) and fn.__name__ not in self.used]
        source = SOURCE.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef) and node.name in HELPERS:
                helper = range(node.lineno, node.end_lineno + 1)
                ButtonSpy.lines.update(helper)
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) and getattr(node.func.value, "id", "") == "Button" else getattr(node.func, "id", "")
            if name in HELPERS | {"inline"} and not ButtonSpy.lines & set(range(node.lineno, node.end_lineno + 1)):
                missed.append(f"control_bot.py:{node.lineno}: {source.splitlines()[node.lineno - 1].strip()[:110]}")
        return missed

    async def test_every_button_works(self):
        asyncio.get_running_loop().set_debug(False)     # IsolatedAsyncioTestCase включает отладку, с ней обход заметно дольше
        cards = await self.start()
        await self.explore({BOSS, WRITER, WRITER2}, cards, self.each)
        self.load(self.base)
        await self.old_and_broken()
        self.assertFalse(self.findings, "\n" + "\n".join(f"• {what}\n    {where}" for what, where in self.findings.items()))
        self.assertFalse(left := self.left_out(), "до этих кнопок тест не дошёл — допишите заказ или вопрос в world():\n" + "\n".join(left))


if __name__ == "__main__":
    unittest.main()
