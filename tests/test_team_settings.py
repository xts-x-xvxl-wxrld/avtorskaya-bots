"""Офлайн-тесты шага 4 редизайна бота команды (bot/control_bot.py, issues.md #40):
«👥 Команда», «⚙️ Настройки», убранные набираемые команды, /help и список команд.

- «👥 Команда»: один человек на экран, без telegram_id; «📂 Заказы» открывает его заказы;
  «➖ Убрать» только у добавленных через бота, не у себя и не у людей из .env, через
  подтверждение; «➕ Добавить исполнителя» — @username следующим сообщением с «✖ Отмена»;
- «⚙️ Настройки»: оповещения о новых заказах вкл/выкл; повторный /start их не включает;
- набранные старые команды получают ответ «теперь в меню», запасные (/deliver, /pause …) — нет.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
from tests.test_home_queue import Base, _data  # noqa: E402
from tests.test_menu_cards import ADMIN, WRITER, _texts  # noqa: E402
from tests.test_submit_button import FakeEvent, FakeMessage, FakeNewMessageEvent, FakeTelegramClient  # noqa: E402

ORDER = "irina-1-a"
ADDED = 5550001        # исполнитель, добавленный через бота
ADDED_ADMIN = 5550002  # админ, добавленный через бота
NEWCOMER = 7770001


class TeamBase(Base):
    def setUp(self):
        super().setUp()
        db.add_staff(ADDED, "new_writer", "worker", ADMIN)
        self.client = FakeTelegramClient.last

    async def tap_team(self, data: str, sender_id: int = ADMIN):
        return await self.tap(data, sender_id=sender_id, handler="_cb_team")

    async def type_text(self, text: str, sender_id: int = ADMIN):
        event = FakeNewMessageEvent(FakeMessage(None), raw_text=text, sender_id=sender_id)
        await self.client.handler("_catch_pending_admin_input")[1](event)
        return event

    async def view(self, index: int, member_id=None, sender_id: int = ADMIN):
        return await control_bot._team_view(self.client, index, sender_id, member_id)


class TeamScreen(TeamBase):
    async def test_one_member_per_card_admins_first_no_ids(self):
        self.assertEqual([m["telegram_id"] for m in control_bot._team_members()], [ADMIN, WRITER, ADDED])
        text, rows = await self.view(0)
        self.assertIn("(это вы)", text)
        self.assertIn("🛡 Админ", text)
        self.assertNotIn("t:rm:", " ".join(_data(rows)), "себя не убрать")
        self.assertIn("1 / 3", _texts(rows))
        self.assertEqual(_data(rows)[-2:], ["t:add", "m:home"])

        text, rows = await self.view(2)
        self.assertIn("@new_writer", text)
        self.assertIn("✍️ Исполнитель", text)
        self.assertIn(f"t:rm:2:{ADDED}", _data(rows))
        for i in range(3):
            text, _ = await self.view(i)
            for telegram_id in (ADMIN, WRITER, ADDED):
                self.assertNotIn(str(telegram_id), text, "никаких telegram_id на экране")

    async def test_env_member_cannot_be_removed_here(self):
        text, rows = await self.view(1)
        self.assertIn("настройках сервера", text)
        self.assertFalse([d for d in _data(rows) if d.startswith("t:rm:")])
        event = await self.tap_team(f"t:yrm:1:{WRITER}")
        self.assertTrue(event.answers[0][1])
        self.assertEqual(control_bot._role_for(WRITER), "worker")

    async def test_member_id_keeps_the_same_person_when_the_list_shifts(self):
        db.add_staff(ADDED_ADMIN, "second_admin", "admin", ADMIN)  # встал перед исполнителями
        text, _ = await self.view(2, member_id=ADDED)
        self.assertIn("@new_writer", text)

    async def test_member_orders_button_opens_order_cards(self):
        self.seed(claimed_by=ADDED)
        text, rows = await self.view(2)
        self.assertIn("📋 Заказов в работе: 1", text)
        self.assertIn(f"t:ord:2:{ADDED}", _data(rows))
        event = await self.tap_team(f"t:ord:2:{ADDED}")
        _, rows = event.edits[0]
        self.assertIn(f"o:cd:-:{ORDER}", _data(rows))
        self.assertEqual(_data(rows)[-2:], [f"m:staff:2:{ADDED}", "m:home"])

    async def test_menu_opens_team_and_pager(self):
        event = await self.tap("m:staff")
        text, rows = event.edits[0]
        self.assertTrue(text.startswith("👥 Команда"))
        self.assertIn("m:staff:1", _data(rows))
        event = await self.tap(f"m:staff:0:{ADDED}")
        self.assertIn("@new_writer", event.edits[0][0])
        event = await self.tap("m:staff:x")
        self.assertEqual(event.answers, [(control_bot.STALE_CARD_TEXT, True)])

    async def test_writer_has_no_team_access(self):
        for data in ("m:staff", "m:staff:0"):
            event = await self.tap(data, sender_id=WRITER)
            self.assertEqual(event.answers, [("Нет доступа.", True)], data)
        for data in ("t:add", f"t:rm:2:{ADDED}", f"t:yrm:2:{ADDED}", f"t:ord:2:{ADDED}"):
            event = await self.tap_team(data, sender_id=WRITER)
            self.assertEqual(event.answers, [("Нет доступа.", True)], data)
            self.assertEqual(event.edits, [], data)
        self.assertIsNone(db.get_pending_admin_input(WRITER))
        self.assertEqual(control_bot._role_for(ADDED), "worker")

    def test_callback_data_fits_with_long_ids(self):
        big = 9_999_999_999_999
        for data in (f"t:yrm:999:{big}", f"t:ord:999:{big}", f"m:staff:999:{big}"):
            self.assertLessEqual(len(data.encode()), control_bot.CALLBACK_DATA_LIMIT)


class RemoveMember(TeamBase):
    async def test_remove_asks_first_then_removes_and_lists_orders(self):
        self.seed(claimed_by=ADDED)
        event = await self.tap_team(f"t:rm:2:{ADDED}")
        text, rows = event.edits[0]
        self.assertIn("Убрать @new_writer из команды?", text)
        self.assertIn("заказов в работе: 1", text)
        self.assertEqual(_data(rows), [f"t:yrm:2:{ADDED}", f"m:staff:2:{ADDED}"])
        self.assertEqual(control_bot._role_for(ADDED), "worker", "до подтверждения ничего не меняется")

        event = await self.tap_team(f"t:yrm:2:{ADDED}")
        self.assertIsNone(control_bot._role_for(ADDED))
        text, rows = event.edits[0]
        self.assertIn("@new_writer убран(а) из команды", text)
        self.assertIn(f"o:cd:-:{ORDER}", _data(rows), "оставшиеся заказы — кнопками")
        self.assertEqual(_data(rows)[-2:], ["m:staff", "m:home"])

        event = await self.tap_team(f"t:yrm:2:{ADDED}")
        self.assertEqual(event.answers, [("Этого человека уже нет в команде.", True)])

    async def test_admin_cannot_remove_self(self):
        db.add_staff(ADDED_ADMIN, "second_admin", "admin", ADMIN)
        event = await self.tap_team(f"t:yrm:1:{ADDED_ADMIN}", sender_id=ADDED_ADMIN)
        self.assertEqual(event.answers, [("Себя убрать нельзя.", True)])
        self.assertEqual(control_bot._role_for(ADDED_ADMIN), "admin")

    async def test_stale_typed_remove_question_points_to_the_button(self):
        db.set_pending_admin_input(ADMIN, "remove_writer")
        event = await self.type_text("@new_writer")
        self.assertIn("➖ Убрать", event.replies[0][0])
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        self.assertEqual(control_bot._role_for(ADDED), "worker", "текстом больше не убираем")


class AddMember(TeamBase):
    async def test_add_writer_by_username(self):
        event = await self.tap_team("t:add")
        text, rows = event.edits[0]
        self.assertIn("@username", text)
        self.assertEqual(_data(rows), ["m:cancel:add_writer"])
        self.assertEqual(db.get_pending_admin_input(ADMIN)["kind"], "add_writer")

        self.client.get_entity = mock.AsyncMock(return_value=mock.Mock(id=NEWCOMER, username="new_guy"))
        event = await self.type_text("@new_guy")
        self.assertEqual(control_bot._role_for(NEWCOMER), "worker")
        self.assertIn(NEWCOMER, db.list_subscribers())
        self.assertIsNone(db.get_pending_admin_input(ADMIN))
        text, buttons = event.replies[0]
        self.assertIn("@new_guy добавлен(а)", text)
        self.assertNotIn(str(NEWCOMER), text)
        self.assertEqual(_data(buttons), [f"m:staff:0:{NEWCOMER}", "m:home"])

    async def test_unknown_username_keeps_the_question_open(self):
        await self.tap_team("t:add")
        self.client.get_entity = mock.AsyncMock(side_effect=ValueError("no such user"))
        event = await self.type_text("@ghost")
        text, buttons = event.replies[0]
        self.assertIn("Не нашёл @ghost", text)
        self.assertEqual(_data(buttons), ["m:cancel:add_writer"])
        self.assertEqual(db.get_pending_admin_input(ADMIN)["kind"], "add_writer")

    async def test_existing_member_is_not_re_added_or_demoted(self):
        db.add_staff(ADDED_ADMIN, "second_admin", "admin", ADMIN)
        await self.tap_team("t:add")
        self.client.get_entity = mock.AsyncMock(return_value=mock.Mock(id=ADDED_ADMIN, username="second_admin"))
        event = await self.type_text("@second_admin")
        self.assertIn("уже в команде", event.replies[0][0])
        self.assertEqual(control_bot._role_for(ADDED_ADMIN), "admin", "админа не понизили до исполнителя")

    async def test_cancel_clears_the_question(self):
        await self.tap_team("t:add")
        await self.tap("m:cancel:add_writer")
        self.assertIsNone(db.get_pending_admin_input(ADMIN))


class Settings(TeamBase):
    async def test_toggle_new_order_alerts(self):
        db.set_subscribed(WRITER, True)
        event = await self.tap("m:set", sender_id=WRITER)
        text, rows = event.edits[0]
        self.assertIn("Оповещения о новых заказах: включены", text)
        self.assertNotIn("приходят всегда", text, "это только для админа")
        self.assertEqual(_data(rows), ["m:sub:0", "m:home"])

        event = await self.tap("m:sub:0", sender_id=WRITER)
        self.assertNotIn(WRITER, db.list_subscribers())
        text, rows = event.edits[0]
        self.assertIn("выключены", text)
        self.assertEqual(_data(rows), ["m:sub:1", "m:home"])

        await self.tap("m:sub:1", sender_id=WRITER)
        self.assertIn(WRITER, db.list_subscribers())

    async def test_admin_settings_explain_admin_alerts(self):
        event = await self.tap("m:set")
        self.assertIn("приходят всегда", event.edits[0][0])

    async def test_bad_toggle_data_is_stale(self):
        event = await self.tap("m:sub:2", sender_id=WRITER)
        self.assertEqual(event.answers, [(control_bot.STALE_CARD_TEXT, True)])
        self.assertIsNone(db.get_subscribed(WRITER))

    async def test_start_subscribes_only_the_first_time(self):
        start = self.client.handler("_start")[1]

        async def run(sender_id):
            event = FakeEvent(sender_id)
            event.get_sender = mock.AsyncMock(return_value=mock.Mock(first_name="Мария"))
            await start(event)
            return event

        await run(WRITER)
        self.assertTrue(db.get_subscribed(WRITER))
        db.set_subscribed(WRITER, False)
        await run(WRITER)
        self.assertFalse(db.get_subscribed(WRITER), "выключил в настройках — /start не включает обратно")

    async def test_team_card_shows_muted_member(self):
        db.set_subscribed(ADDED, False)
        text, _ = await self.view(2)
        self.assertIn("🔕 Оповещения о новых заказах выключены", text)


class Commands(TeamBase):
    def test_retired_commands_answer_with_the_menu(self):
        builder, _ = self.client.handler("_retired_command")
        for text in ("/orders", "/myorders", "/claim irina-1-a", "/reassign irina-1-a @x", "/unclaim x",
                     "/paid_writer x", "/add_writer", "/remove_writer", "/list_staff", "/subscribe",
                     "/unsubscribe", "/active", "/escalations", "/payments", "/reviews"):
            self.assertTrue(builder.pattern(text), text)
        for text in ("/start", "/menu", "/help", "/deliver irina-1-a готово", "/reply irina-1-a",
                     "/pause irina 1", "/resume irina 1", "/pause_payment x", "/resume_payment x", "/ordersx"):
            self.assertFalse(builder.pattern(text), text)

    async def test_retired_command_reply(self):
        _, fn = self.client.handler("_retired_command")
        event = FakeEvent(WRITER)
        await fn(event)
        text, buttons = event.replies[0]
        self.assertEqual(text, control_bot.RETIRED_COMMAND_TEXT)
        self.assertEqual(_data(buttons), ["m:home"])
        event = FakeEvent(12345)  # не из команды — молчим
        await fn(event)
        self.assertEqual(event.replies, [])

    def test_old_command_handlers_are_gone(self):
        names = {fn.__name__ for _, fn in self.client.handlers}
        for name in ("_orders", "_myorders", "_claim", "_reassign", "_unclaim", "_paid_writer", "_subscribe",
                     "_unsubscribe", "_add_writer", "_remove_writer", "_list_staff", "_active"):
            self.assertNotIn(name, names)
        for name in ("_deliver", "_reply", "_pause", "_resume", "_pause_payment", "_resume_payment"):
            self.assertIn(name, names, "запасные пути остаются")

    def test_help_text_per_role(self):
        worker, admin = control_bot._help_text("worker"), control_bot._help_text("admin")
        self.assertIn("🆕 Свободные заказы", worker)
        self.assertNotIn("👥 Команда", worker)
        self.assertIn("👥 Команда", admin)
        for text in (worker, admin):
            for command in control_bot.RETIRED_COMMANDS:
                self.assertNotIn(f"/{command}", text)

    async def test_register_bot_commands(self):
        calls = []

        async def fake_call(request):
            calls.append(request)

        await control_bot._register_bot_commands(fake_call)
        self.assertEqual([c.command for c in calls[0].commands], ["start", "menu", "help"])

        async def broken(request):
            raise RuntimeError("network")

        await control_bot._register_bot_commands(broken)  # ошибка не роняет бота


if __name__ == "__main__":
    unittest.main()
