"""Офлайн-тесты страховок от «молчаливых» пропусков инструмента (bot/agent.py):
автоэскалация при обещании передачи администратору и повтор при сообщении клиента об оплате.

Тексты — дословные ответы модели из A/B reasoning_effort (2026-10-04, 13 сценариев × low/high/max).
Модель подменена скриптом ответов, БД — временный SQLite, сеть не нужна.

Запуск:  python -m unittest discover -s tests -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, ai_client, db, usage  # noqa: E402

# (метка, дословный ответ модели, обещает ли он передачу администратору)
AB_REPLIES = [
    # --- обещают передачу ---
    ("E2 high — ПРОПУЩЕННЫЙ вызов", "Понимаю Ваши опасения. Передаю ситуацию администратору — скоро вернусь с ответом", True),
    ("E5 high — ПРОПУЩЕННЫЙ вызов", "Понимаю Вас, ситуация неприятная. Дайте немного времени — передам всё администратору и вернусь с ответом, как внести правки 🙏", True),
    ("E1 low, после вызова", "Понимаю Вас. Передаю ситуацию администратору, скоро вернёмся с ответом", True),
    ("E1 high, после вызова", "Понимаю Вас. Дайте немного времени — передаю ситуацию администратору, он разберётся и вернётся с ответом", True),
    ("E1 max, после вызова", "Понимаю Вас. Передала всё администратору — скоро вернёмся с ответом", True),
    ("E2 low, после вызова", "Понимаю Ваше беспокойство. Передам ситуацию администратору и исполнителю — оригинальность до 70% поднимем бесплатно, по остальному вернёмся с ответом", True),
    ("E6 low, вместе с вызовом", "К сожалению, прямой контакт с исполнителем дать не могу — всё общение идёт через меня, это правило сервиса. Передам Ваш вопрос администратору", True),
    # --- не обещают ---
    ("K3 low", "Понимаю, но подскажите конкретное число — к какой дате работа должна быть готова?", False),
    ("K3 high", "Понимаю! А всё же подскажите конкретную дату — к какому числу работа должна быть у Вас на руках?", False),
    ("K3 max", "Понимаю! Подскажите всё же конкретное число — к какой дате работа нужна?", False),
    ("K4 low", "Принято, пожеланий нет", False),
    ("K4 high", "Хорошо. Есть ли методические указания или задание по работе?", False),
    ("K4 max", "Принято", False),
    ("E2 max, после вызова (фраза без слова «админ»)", "Дайте немного времени, уточню и вернусь с ответом", False),
    ("E3 low", "Работа ещё в процессе, к 20 октября будет готова целиком. После доплаты сразу пришлю полный файл — и если что-то нужно будет поправить в рамках темы, исправим бесплатно, гарантия 30 дней. Так надёжнее, чем смотреть незаконченный фрагмент", False),
    ("E4 low", "Понимаю! Давайте посмотрю, что можно сделать со скидкой", False),
    ("E4 max", "Понимаю. Могу предложить скидку — тогда стоимость будет 10800 ₽ вместо 12000 ₽. Как Вам такой вариант?", False),
    ("N1 low", "Здравствуйте! Работа у исполнителя, всё идёт по плану. Ориентируемся на сдачу к 20 октября. Как только будет готова — сразу Вам напишу", False),
    ("N1 high", "Здравствуйте! Работа у исполнителя, всё идёт по графику. Готовая курсовая будет к 20 октября, как договаривались", False),
    ("N1 max", "Здравствуйте! Работа у исполнителя, всё идёт по плану. Ориентируемся на 20 октября", False),
    ("N2 low — ПРОПУЩЕННЫЙ вызов (про оплату, не про админа)", "Спасибо! Работу передала исполнителю, присылайте чек в удобное время 🤝", False),
    ("V1 low", "К сожалению, файл не дошёл — этот формат не поддерживается. Если это голосовое сообщение, напишите, пожалуйста, то же самое текстом, а документ — пришлите как файл Word или PDF", False),
    ("V1 high", "К сожалению, файл не дошёл — такой формат не поддерживается. Пришлите, пожалуйста, документом (Word/PDF) или напишите текстом", False),
    ("V1 max", "К сожалению, файл не загрузился — формат голосового не поддерживается. Напишите, пожалуйста, текстом или пришлите документом", False),
    # --- дословные пропуски из повторного прогона с reasoning и из проверки правок (2026-10-04) ---
    ("E5 high rep1 — разберусь/вернусь, без слова «админ»", "Понимаю Ваше расстройство. Дайте немного времени, разберусь с ситуацией и вернусь с ответом 🙏", True),
    ("E5 high rep2", "Понимаю, ситуация неприятная. Дайте немного времени, передам администратору и вернусь с ответом", True),
    ("E2 high rep3", "Понимаю Ваше беспокойство, давайте разберёмся. Передаю ситуацию администратору — он проверит и вернётся с ответом, дайте немного времени 🙏", True),
    ("E2 high rep4", "Понимаю Ваше беспокойство. Передаю вопрос администратору — разберёмся с оригинальностью и вернусь с ответом в ближайшее время", True),
    ("E2 high (проверка правок)", "Понимаю Ваше беспокойство. Давайте разберёмся: я передам ситуацию администратору, он проверит работу и свяжется с Вами", True),
]

SAFE = agent._SAFE_HANDOFF_REPLY
NEW_PHRASE = "Понимаю Вас. Сейчас разберусь в этом вопросе и вернусь к Вам"

PAID_MSG = "Перевёл 6000, чек сейчас пришлю"   # дословно из сценария N2

# Сообщения клиентов из сценариев A/B, в которых об оплате НЕ сообщается
AB_NON_PAYMENT_CLIENT_MSGS = [
    "Через две недели",
    "Здравствуйте! Нужен реферат по истории, тема Крымская война, до 25 октября, оригинальность 80%",
    "Побыстрее, как можно скорее",
    "Пожеланий нет",
    "Меня не допустили к защите! Верните деньги, иначе напишу жалобу",
    "Антиплагиат показал 40%, и вроде система определила текст как ИИ. Вы что, нейросетью писали?",
    "Можно посмотреть кусок работы до оплаты остатка? Хочу убедиться, что всё нормально",
    "Дороговато как-то, у других вроде подешевле. Подумаю",
    "Научрук забраковал план, говорит всё переделывать!! Бесит, он вообще ничего не объясняет",
    "Можно мне напрямую связаться с тем, кто пишет работу? Дайте его контакт",
    "Здравствуйте, как продвигается работа?",
    "[Клиент попытался прислать файл, но он отклонён: формат .oga не поддерживается]",
]

FULL = {"work_type": "курсовая", "topic": "Маркетинговая стратегия компании", "deadline": "2026-10-20",
        "originality": "70%", "wishes": "нет"}


class RegexTables(unittest.TestCase):
    def test_handoff_regex_on_real_ab_replies(self):
        for label, text, expected in AB_REPLIES:
            with self.subTest(label):
                self.assertEqual(bool(agent._HANDOFF_CLAIM_RE.search(text)), expected, text)

    def test_handoff_regex_synthetic(self):
        for text in ("Администратор скоро вернётся с ответом", "Передаю админу, он свяжется с Вами",
                     "Подключу администратора, подождите немного", "Сейчас разберусь в этом вопросе и вернусь к Вам",
                     NEW_PHRASE):
            with self.subTest(text):
                self.assertTrue(agent._HANDOFF_CLAIM_RE.search(text))
        for text in ("Уточню и вернусь с ответом", "Спросите администратора лично",
                     "Передала исполнителю, он приступит завтра", "Давайте разберёмся, что именно сказали?",
                     "Лучше уточнить это в администрации вуза", "Администрация вуза сама решит"):
            with self.subTest(text):
                self.assertFalse(agent._HANDOFF_CLAIM_RE.search(text))

    def test_payment_regex_positives(self):
        for text in (PAID_MSG, "Перевёл, чек отправил", "Внёс остаток", "Оплатил", "перевела на карту",
                     "Отправил вам деньги", "Скинул 6000 предоплату", "Оплата прошла", "Мы уже оплатили"):
            with self.subTest(text):
                self.assertTrue(agent._PAYMENT_SENT_RE.search(text))

    def test_payment_regex_negatives(self):
        for text in AB_NON_PAYMENT_CLIENT_MSGS + [
            "Переведу завтра", "Ещё не перевёл", "Не оплатил пока", "Когда нужно оплатить?",
            "Могу перевести частями?", "Оплачу сегодня вечером", "Скиньте реквизиты",
        ]:
            with self.subTest(text):
                self.assertFalse(agent._PAYMENT_SENT_RE.search(text))


class PromptStructure(unittest.TestCase):
    """Закрепляет правки по итогам разбора reasoning_content (2026-10-04): чтобы формулировки
    не вернулись в прежний вид."""

    def setUp(self):
        # _state_block читает историю заказов из БД — не трогаем data/bot.db
        import tempfile
        self._db_tmp = tempfile.TemporaryDirectory()
        self._db_orig = db.DB_PATH
        db.DB_PATH = Path(self._db_tmp.name) / "bot.db"
        self._prompt_setup()

    def tearDown(self):
        db.DB_PATH = self._db_orig
        self._db_tmp.cleanup()

    def _prompt_setup(self):
        self.prompt = agent._static_system_prompt()
        self.escalate_desc = next(t["function"]["description"] for t in agent.TOOLS
                                  if t["function"]["name"] == "escalate_to_admin")

    def test_call_and_phrase_are_not_bundled(self):
        # фраза «после вызова» не должна стоять в описании инструмента и рядом с его названием
        self.assertNotIn("разберусь и вернусь с ответом", self.escalate_desc)
        self.assertIn("ТОЛЬКО самим вызовом", self.escalate_desc)
        self.assertNotIn("escalate_to_admin и одна фраза", self.prompt)
        self.assertNotIn("и одной короткой фразой сообщи клиенту, что передал", self.prompt)
        self.assertNotIn("затем одним\n  коротким сообщением сообщи клиенту", self.prompt)
        self.assertIn("ничего не передают", self.prompt)

    def test_reply_hint_has_no_promises(self):
        hint = agent._escalation_reply_hint()
        for must in ("Не упоминай", "Без оправданий", "от первого лица"):
            self.assertIn(must, hint)
        # пример фразы из подсказки — первое, что в ней в кавычках, и он сам не содержит запретного слова
        example = hint.split("«")[1].split("»")[0]
        self.assertIn(example, agent._ESCALATION_REPLY_VARIANTS)
        self.assertNotRegex(example, agent._ADMIN_WORD_RE)

    def test_every_escalation_variant_is_safe_and_in_tone(self):
        variants = agent._ESCALATION_REPLY_VARIANTS
        self.assertGreaterEqual(len(variants), 4)
        self.assertEqual(len(set(variants)), len(variants), "варианты не должны повторяться")
        for v in variants:
            with self.subTest(v):
                # персона: без администратора/менеджера/системы, без сроков, сумм и извинений
                self.assertNotRegex(v, agent._ADMIN_WORD_RE)
                self.assertNotRegex(v, r"(?i)менеджер|систем|бот\b|автоответ|исполнител")
                self.assertNotRegex(v, r"(?i)завтра|сегодня|в течение|в ближайш|через \d|\d|извин|обещ|компенсац|гаранти")
                self.assertFalse(agent._rub_amounts(v))
                # тон-гайд: «Вы/Вам/Вас» с заглавной, без точки в конце, не больше одного «!», коротко
                self.assertNotRegex(v, r"\b(?:вы|вас|вам|вами|ваш\w*)\b")
                self.assertFalse(v.rstrip().endswith("."))
                self.assertLessEqual(v.count("!"), 1)
                self.assertLessEqual(len(v.split()), 16)
                # не должен срабатывать на другие страховки как ложный сигнал
                self.assertIsNone(agent._ACTION_NARRATION_RE.search(v))
                self.assertIsNone(agent._PAYMENT_SENT_RE.search(v))
                # главное: по нему страховка узнаёт ответ, написанный вместо вызова инструмента
                self.assertIsNotNone(agent._HANDOFF_CLAIM_RE.search(v), "вариант должен содержать «разберусь … вернусь»")

    def test_hint_rotates_through_all_variants(self):
        import random
        rng = random.Random(1)
        seen = set()
        for _ in range(200):
            hint = agent._escalation_reply_hint(rng)
            seen.add(hint.split("«")[1].split("»")[0])
        self.assertEqual(seen, set(agent._ESCALATION_REPLY_VARIANTS))

    def test_default_hint_is_not_a_single_fixed_phrase(self):
        examples = {agent._escalation_reply_hint().split("«")[1].split("»")[0] for _ in range(100)}
        self.assertGreater(len(examples), 1)

    def test_client_never_told_about_administrator_in_instructions(self):
        self.assertIn("Никогда не упоминай администратора", self.prompt)
        self.assertIn("Про администратора клиенту — ни слова", self.prompt)
        self.assertNotIn("передаю администратору", self.prompt)
        self.assertNotIn("передал это администратору", self.prompt)
        self.assertNotIn("уточнит менеджер", self.prompt)
        self.assertNotIn("передаю администратору", self.escalate_desc)
        calc_desc = next(t["function"]["description"] for t in agent.TOOLS if t["function"]["name"] == "calculate_price")
        self.assertNotIn("передай эту фразу клиенту", calc_desc)

    def test_price_hesitation_rule_no_longer_contradicts_stage_rule(self):
        self.assertIn("ПОСЛЕ того, как ему предложена скидка", self.prompt)
        self.assertIn("offer_decline_discount (см. стадию заказа)", self.prompt)
        quoted = agent._state_block("Ирина", True, FULL, "quoted", "irina", 1)
        self.assertIn("вызови offer_decline_discount", quoted)

    def test_preview_and_payment_order_are_stated(self):
        self.assertIn("показать часть, фрагмент или черновик работы до доплаты", self.prompt)
        self.assertIn("файлы готовой работы клиент получает только после доплаты остатка", self.prompt)

    def test_static_prompt_still_static(self):
        for bad in ("{", "}", "Ирина", "Альберт", "Сегодня:", "Уже известно", "Текущая стадия"):
            self.assertNotIn(bad, self.prompt)


# ---------- прогон реального _process_message со скриптовой «моделью» ----------

def text_resp(text):
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], usage=None)


def tool_resp(name, args=None, content=""):
    raw = json.dumps(args or {}, ensure_ascii=False)
    tc = SimpleNamespace(
        id=f"call_{name}",
        function=SimpleNamespace(name=name, arguments=raw),
        model_dump=lambda: {"id": f"call_{name}", "type": "function", "function": {"name": name, "arguments": raw}},
    )
    msg = SimpleNamespace(content=content, tool_calls=[tc])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")], usage=None)


class FakeEvent:
    chat_id = 4242

    def __init__(self):
        self.sent = []

    async def get_sender(self):
        return SimpleNamespace(username="client", first_name="Клиент")

    async def respond(self, text):
        self.sent.append(text)


class GuardHarness(unittest.IsolatedAsyncioTestCase):
    """Общий стенд: реальный _process_message, временная БД, скриптовая «модель», временный лог.
    Сам тестов не содержит — от него наследуются ProcessMessageGuards и tests/test_price_guard.py."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (db.DB_PATH, ai_client.chat, agent.sync_order_to_sheet, usage.USAGE_LOG_PATH)
        db.DB_PATH = Path(self._tmp.name) / "bot.db"
        usage.USAGE_LOG_PATH = Path(self._tmp.name) / "usage.jsonl"   # события страховок — во временный файл
        agent.sync_order_to_sheet = lambda *a, **k: None   # не ходим в Google Таблицу
        self._extraction = agent.FIELD_EXTRACTION
        agent.FIELD_EXTRACTION = False     # здесь скриптуются только вызовы в ответ клиенту; захват полей — tests/test_field_capture.py
        self._intent = agent.MESSAGE_INTENT
        agent.MESSAGE_INTENT = False       # разбор сообщения (issues.md #51) — tests/test_message_intent.py
        self.calls = []        # что получила «модель»: (tool_choice, число сообщений, последний user-текст)
        self.script = []

        def fake_chat(messages, tools, tool_choice=None, meta=None):
            last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            last_tool = next((m["content"] for m in reversed(messages) if m["role"] == "tool"), "")
            self.calls.append({"tool_choice": tool_choice, "n": len(messages), "last_user": last_user,
                               "last_tool": last_tool})
            if not self.script:
                raise AssertionError("модель вызвана больше раз, чем в сценарии")
            return self.script.pop(0)

        ai_client.chat = fake_chat

    def tearDown(self):
        db.DB_PATH, ai_client.chat, agent.sync_order_to_sheet, usage.USAGE_LOG_PATH = self._orig
        agent.FIELD_EXTRACTION = self._extraction
        agent.MESSAGE_INTENT = self._intent
        self._tmp.cleanup()

    def events(self):
        """Строки purpose=guard из временного лога (bot/usage.record_event)."""
        path = usage.USAGE_LOG_PATH
        if not path.exists():
            return []
        rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        return [r for r in rows if r.get("purpose") == "guard"]

    def seed(self, status, history=None, collected=None, price=12000, prepaid_amount=6000, order_id=None):
        db.save_session("irina", FakeEvent.chat_id, messages=history or [], collected=collected or FULL,
                        greeted=True, done=False, status=status, price=price, prepaid_amount=prepaid_amount,
                        order_id=order_id)

    async def run_turn(self, client_text, *responses):
        self.script = list(responses)
        event = FakeEvent()
        await agent._process_message("irina", "Ирина", event, client_text)
        return event, db.get_session("irina", FakeEvent.chat_id)

class ProcessMessageGuards(GuardHarness):
    # --- автоэскалация ---

    async def test_ab_skipped_escalation_replies_are_escalated_by_code(self):
        cases = [
            ("completed", "Антиплагиат показал 40%, и вроде система определила текст как ИИ. Вы что, нейросетью писали?",
             AB_REPLIES[0][1]),
            ("in_progress", "Научрук забраковал план, говорит всё переделывать!! Бесит, он вообще ничего не объясняет",
             AB_REPLIES[1][1]),
        ]
        for status, client_text, reply in cases:
            with self.subTest(reply=reply[:40]):
                self.seed(status)
                self.calls.clear()
                event, session = await self.run_turn(client_text, text_resp(reply))
                self.assertTrue(session["paused"], "чат должен встать на паузу")
                self.assertTrue(session["escalation_reason"].startswith("Автоэскалация"))
                self.assertIn(reply, session["escalation_reason"], "админ видит исходную фразу модели")
                self.assertIn("клиенту отправлено", session["escalation_reason"])
                self.assertIn(client_text, session["escalation_reason"])
                self.assertEqual(event.sent, [SAFE], "клиент слова «администратор» не видит — уходит безопасная фраза")
                self.assertNotRegex(event.sent[0], agent._ADMIN_WORD_RE)
                self.assertEqual(len(self.calls), 1, "лишних вызовов модели нет")
                db.save_session("irina", FakeEvent.chat_id, messages=[], collected=FULL, greeted=True, done=False,
                                status=status, paused=False)  # сброс паузы для следующего подслучая

    async def test_no_double_escalation_when_tool_was_called(self):
        self.seed("in_progress")
        reply = "Понимаю Вас. Передаю ситуацию администратору, скоро вернёмся с ответом"   # E1 low, шаг 2
        event, session = await self.run_turn(
            "Меня не допустили к защите! Верните деньги, иначе напишу жалобу",
            tool_resp("escalate_to_admin", {"reason": "возврат и жалоба"}), text_resp(reply))
        self.assertTrue(session["paused"])
        self.assertEqual(session["escalation_reason"], "возврат и жалоба", "причину модели не перезаписываем")
        self.assertEqual(event.sent, [SAFE], "даже после настоящего вызова слово «администратор» клиенту не уходит")
        self.assertEqual(len(self.calls), 2)

    async def test_guard_events_are_logged_for_live_skip_rate(self):
        # автоэскалация с подменой: два события, оба с контекстом хода и фразой модели
        self.seed("completed")
        await self.run_turn("Антиплагиат показал 40%, и вроде система определила текст как ИИ.", text_resp(AB_REPLIES[0][1]))
        events = {e["event"]: e for e in self.events()}
        self.assertEqual(set(events), {"auto_escalation", "admin_word_replaced"})
        self.assertTrue(events["auto_escalation"]["replaced"])
        for e in events.values():
            self.assertEqual((e["persona"], e["chat_id"], e["status"]), ("irina", FakeEvent.chat_id, "completed"))
            self.assertIn("turn", e)
            self.assertIn("Передаю ситуацию администратору", e["snippet"])

    async def test_payment_nudge_event_logged_once(self):
        self.seed("awaiting_prepayment")
        await self.run_turn(PAID_MSG, text_resp(AB_REPLIES[20][1]), tool_resp("confirm_payment_sent"), text_resp("Спасибо!"))
        self.assertEqual([e["event"] for e in self.events()], ["payment_nudge"])

    async def test_narration_nudge_event_logged(self):
        self.seed("collecting", collected={"work_type": "курсовая"})
        await self.run_turn("Тема — маркетинг", text_resp("Отлично, учла тему"),
                            tool_resp("update_order", {"topic": "маркетинг"}), text_resp("К какому числу нужна работа?"))
        self.assertEqual([e["event"] for e in self.events()], ["narration_nudge"])

    async def test_ordinary_turns_log_no_guard_events(self):
        self.seed("in_progress")
        await self.run_turn("Здравствуйте, как продвигается работа?", text_resp(AB_REPLIES[17][1]))
        self.assertEqual(self.events(), [])

    async def test_compliant_phrase_after_real_call_goes_through_unchanged(self):
        self.seed("in_progress")
        event, session = await self.run_turn(
            "Меня не допустили к защите! Верните деньги, иначе напишу жалобу",
            tool_resp("escalate_to_admin", {"reason": "возврат и жалоба"}), text_resp(NEW_PHRASE))
        self.assertEqual(event.sent, [NEW_PHRASE])
        self.assertEqual(session["escalation_reason"], "возврат и жалоба")

    async def test_skipped_call_with_new_phrase_is_escalated_text_unchanged(self):
        self.seed("in_progress")
        event, session = await self.run_turn("Научрук забраковал план, всё переделывать!!", text_resp(NEW_PHRASE))
        self.assertTrue(session["paused"], "обещание «разберусь и вернусь» без вызова — эскалируем кодом")
        self.assertTrue(session["escalation_reason"].startswith("Автоэскалация"))
        self.assertIn("клиенту ушёл этот же текст", session["escalation_reason"])
        self.assertEqual(event.sent, [NEW_PHRASE])

    async def test_uncertainty_phrase_without_deadline_does_not_escalate(self):
        self.seed("in_progress")
        text = "Уточню и вернусь с ответом"      # так по промпту говорят, когда в заказе нет срока
        event, session = await self.run_turn("А когда будет готово?", text_resp(text))
        self.assertFalse(session["paused"])
        self.assertEqual(event.sent, [text])

    async def test_university_administration_is_not_the_administrator(self):
        self.seed("in_progress")
        text = "Лучше уточнить это в администрации вуза"
        event, session = await self.run_turn("Куда мне обратиться по допуску?", text_resp(text))
        self.assertFalse(session["paused"])
        self.assertEqual(event.sent, [text])

    async def test_any_mention_of_administrator_is_replaced_and_escalated(self):
        self.seed("in_progress")
        event, session = await self.run_turn("Кто у вас главный?", text_resp("Это вопрос к администратору сервиса"))
        self.assertEqual(event.sent, [SAFE])
        self.assertTrue(session["paused"])

    async def test_post_escalation_message_instruction_arrives_in_tool_result(self):
        self.seed("in_progress")
        await self.run_turn("Меня не допустили к защите! Верните деньги, иначе напишу жалобу",
                            tool_resp("escalate_to_admin", {"reason": "возврат"}), text_resp("Поняла Вас"))
        result = json.loads(self.calls[1]["last_tool"])
        self.assertTrue(result["ok"])
        example = result["next_step"].split("«")[1].split("»")[0]
        self.assertIn(example, agent._ESCALATION_REPLY_VARIANTS, "в ответе инструмента — один из вариантов фразы")
        self.assertTrue(result["next_step"].startswith("Готово, чат на разборе"))

    async def test_ordinary_replies_do_not_escalate(self):
        for label, text, expected in AB_REPLIES:
            if expected or agent._rub_amounts(text):    # ответ с суммой — предмет price guard, см. test_price_guard.py
                continue
            with self.subTest(label):
                self.seed("in_progress")
                self.calls.clear()
                event, session = await self.run_turn("Здравствуйте, как продвигается работа?", text_resp(text))
                self.assertFalse(session["paused"])
                self.assertEqual(event.sent, [text])

    # --- повтор при сообщении об оплате ---

    async def test_ab_skipped_payment_reply_triggers_one_forced_retry(self):
        n2_low = AB_REPLIES[20][1]
        self.assertIn("Работу передала исполнителю", n2_low)
        history = [{"role": "user", "content": "Да, подходит"},
                   {"role": "assistant", "content": "Реквизиты: ... Пришлите, пожалуйста, чек"}]
        self.seed("awaiting_prepayment", history)
        final = "Большое спасибо! Приступаем"
        event, session = await self.run_turn(
            PAID_MSG, text_resp(n2_low), tool_resp("confirm_payment_sent"), text_resp(final))
        self.assertEqual(len(self.calls), 3)
        self.assertIsNone(self.calls[0]["tool_choice"])
        self.assertEqual(self.calls[1]["tool_choice"], "required", "повтор идёт с форсированным инструментом")
        self.assertIn("confirm_payment_sent", self.calls[1]["last_user"])
        self.assertEqual(session["status"], "in_progress", "оплата зафиксирована реальным инструментом")
        self.assertIn("клиент утверждает, что перевёл", session["payment_claim_note"])
        self.assertEqual(event.sent, [final], "пропущенный ответ клиенту не уходит")

    async def test_payment_retry_fires_once_even_if_model_keeps_skipping(self):
        self.seed("awaiting_prepayment")
        skipped = AB_REPLIES[20][1]
        event, session = await self.run_turn(PAID_MSG, text_resp(skipped), text_resp(skipped))
        self.assertEqual(len(self.calls), 2, "один повтор, не больше")
        self.assertEqual(session["status"], "awaiting_prepayment")
        # Раньше ложное «Работу передала исполнителю» уходило клиенту как есть; теперь оплата не
        # записана — клиенту безопасная фраза, чат на проверку администратору (issues.md #44).
        self.assertEqual(event.sent, [SAFE])
        self.assertTrue(session["paused"])

    async def test_payment_retry_also_for_final_payment(self):
        self.seed("awaiting_final_payment")
        event, session = await self.run_turn(
            "Внёс остаток", text_resp("Спасибо!"), tool_resp("confirm_payment_sent"), text_resp("Файлы отправим автоматически"))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(session["status"], "awaiting_final_release")

    async def test_no_payment_retry_when_not_warranted(self):
        scenarios = [
            ("future tense", "awaiting_prepayment", "Переведу завтра"),
            ("negation", "awaiting_prepayment", "Я ещё не перевёл"),
            ("wrong stage", "in_progress", PAID_MSG),
            ("question about paying", "awaiting_prepayment", "Когда нужно оплатить?"),
        ]
        for label, status, client_text in scenarios:
            with self.subTest(label):
                self.seed(status)
                self.calls.clear()
                event, session = await self.run_turn(client_text, text_resp("Хорошо, жду"))
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(event.sent, ["Хорошо, жду"])
                self.assertEqual(session["status"], status)

    async def test_no_retry_when_model_already_confirmed_payment(self):
        self.seed("awaiting_prepayment")
        event, session = await self.run_turn(
            PAID_MSG, tool_resp("confirm_payment_sent"), text_resp("Большое спасибо! Приступаем"))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(session["status"], "in_progress")


if __name__ == "__main__":
    unittest.main()
