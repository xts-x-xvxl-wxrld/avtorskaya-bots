"""Офлайн-тесты шага 3 редизайна бота команды (bot/control_bot.py, issues.md #40):
«🗂 Заказы» с фильтрами и кнопки действий админа на карточке заказа.

- фильтры «⚠️ Проблемные» (срок прошёл, исполнитель снят, клиенту не уходит) и
  «💸 Выплаты исполнителям» (работа одобрена, выплата не отмечена);
- на карточке только кнопки, которые сейчас имеют смысл; у исполнителя их нет;
- «👉 Передать» — выбор человека → подтверждение → передача; «↩️ В свободные» и
  «💸 Исполнителю оплачено» — через подтверждение; «⏸ Пауза бота» / «▶️ Включить бота» — сразу;
- после действия — штамп «что · кто, когда» и путь назад к списку;
- уведомления «заказ надо передать» несут кнопку вместо «/reassign …».

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import control_bot, db  # noqa: E402
from tests.test_home_queue import Base, _data  # noqa: E402
from tests.test_menu_cards import ADMIN, WRITER, _texts  # noqa: E402
from tests.test_client_facing_text import RecordingClient  # noqa: E402
from tests.test_submit_button import FakeTelegramClient  # noqa: E402

ORDER = "irina-1-a"
OTHER_ADMIN = 303


def _ago(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


class OrdersBase(Base):
    async def tap_order(self, data: str, sender_id: int = ADMIN):
        return await self.tap(data, sender_id=sender_id, handler="_cb_order")

    def card_data(self, key: str, index: int = 0) -> list[str]:
        _, rows = control_bot._card_view(key, index, "admin", ADMIN)
        return _data(rows)


class ProblemAndPayoutLists(OrdersBase):
    def test_problem_list_collects_overdue_orphaned_and_unreachable(self):
        self.seed(order_id="irina-1-a", chat_id=1, claimed_by=WRITER, saved=True, price=5000,
                  collected={"deadline": _ago(2)})                                      # срок прошёл
        self.seed(order_id="irina-2-a", chat_id=2, claimed_by=12345, saved=True, price=5000)  # снят
        self.seed(order_id="irina-3-a", chat_id=3, status="awaiting_final_payment", claimed_by=WRITER,
                  saved=True, price=5000, client_send_failures=control_bot.CLIENT_SEND_ALERT_AFTER)
        self.seed(order_id="irina-4-a", chat_id=4, claimed_by=WRITER, saved=True, price=5000)  # всё хорошо
        self.seed(order_id="irina-5-a", chat_id=5, claimed_by=WRITER, saved=True, price=5000,
                  collected={"deadline": _ago(2)}, delivered_at="2026-12-14 10:00:00")  # сдано — не проблема
        ids = [s["order_id"] for s in control_bot._cat_problem_fetch(ADMIN)]
        self.assertEqual(sorted(ids), ["irina-1-a", "irina-2-a", "irina-3-a"])

        texts = {}
        for i in range(3):
            text, _ = control_bot._card_view("problem", i, "admin", ADMIN)
            texts[control_bot._cat_problem_fetch(ADMIN)[i]["order_id"]] = text
        self.assertIn("Срок сдачи прошёл", texts["irina-1-a"])
        self.assertIn("больше не в команде", texts["irina-2-a"])
        self.assertIn("Не удаётся отправить клиенту", texts["irina-3-a"])

    def test_payout_list_and_button_only_after_approval(self):
        self.seed(claimed_by=WRITER, saved=True, price=10000, delivered_at="2026-12-14 10:00:00")
        self.assertEqual(control_bot._cat_payout_fetch(ADMIN), [], "не одобрено — ещё могут вернуть")
        self.assertNotIn(f"o:pw:a0:{ORDER}", self.card_data("active"))
        self.seed(claimed_by=WRITER, saved=True, price=10000, status="awaiting_final_payment",
                  delivered_at="2026-12-14 10:00:00", deliverable_approved=True)
        self.assertEqual([s["order_id"] for s in control_bot._cat_payout_fetch(ADMIN)], [ORDER])
        text, _ = control_bot._card_view("payout", 0, "admin", ADMIN)
        self.assertIn(f"💸 Исполнителю к выплате: {control_bot.writer_payout(10000)} ₽", text)
        self.assertIn(f"o:pw:w0:{ORDER}", self.card_data("payout"))


class ActionButtons(OrdersBase):
    def test_buttons_follow_the_order_state(self):
        self.seed(claimed_by=WRITER)
        self.assertEqual(_texts(control_bot._card_view("active", 0, "admin", ADMIN)[1])[:5],
                         ["📖 Подробнее", "👉 Передать", "↩️ В свободные", "👀 Показать часть", "⏸ Пауза бота"])

        self.seed(claimed_by=WRITER, status="revision_in_progress")
        data = self.card_data("active")
        self.assertIn(f"o:pk:a0:{ORDER}", data)
        self.assertNotIn(f"o:fr:a0:{ORDER}", data, "правки в свободные не вернуть")

        self.seed(claimed_by=WRITER, status="in_progress", delivered_at="2026-12-14 10:00:00")
        self.assertNotIn(f"o:fr:a0:{ORDER}", self.card_data("active"), "сданное ждёт проверки")

        self.seed(claimed_by=WRITER, status="in_progress", delivered_at=None, paused=True)
        data = self.card_data("active")
        self.assertIn(f"o:rs:a0:{ORDER}", data)
        self.assertNotIn(f"o:pz:a0:{ORDER}", data)

    def test_waiting_for_client_card_has_cancel_and_pause(self):
        self.seed(status="quoted", price=5000)
        data = [d for d in self.card_data("stalled") if d.startswith("o:")]
        self.assertEqual(data, [f"o:cx:s0:{ORDER}", f"o:pz:s0:{ORDER}"])

    def test_free_order_admin_gets_actions_writer_does_not(self):
        self.seed()
        _, rows = control_bot._card_view("orders", 0, "admin", ADMIN)
        self.assertIn(f"o:pk:f0:{ORDER}", _data(rows))
        self.assertNotIn(f"o:fr:f0:{ORDER}", _data(rows), "и так свободен")
        _, rows = control_bot._card_view("orders", 0, "worker", WRITER)
        self.assertFalse([d for d in _data(rows) if d.startswith("o:")], "у исполнителя кнопок админа нет")

    async def test_writer_cannot_use_order_actions(self):
        self.seed(claimed_by=WRITER)
        event = await self.tap_order(f"o:fr:-:{ORDER}", sender_id=WRITER)
        self.assertEqual(event.answers, [("Нет доступа.", True)])
        event = await self.tap_order(f"o:yfr:-:{ORDER}", sender_id=WRITER)
        self.assertEqual(event.edits, [])
        self.assertEqual(db.get_order(ORDER)["claimed_by"], WRITER)

    def test_callback_data_fits_with_real_long_ids(self):
        long_order = f"albert-{10 ** 12}-{1765800000000000000}"
        db.save_session("albert", 10 ** 12, messages=[], collected={"work_type": "курсовая"}, greeted=True,
                        done=False, order_id=long_order, status="in_progress", claimed_by=WRITER,
                        saved=True, price=5000, deliverable_approved=True)
        session = db.get_order(long_order)
        for ctx in ("a123", "w999", None):
            for row in control_bot._order_actions(session, ctx):
                for data in _data([row]):
                    self.assertLessEqual(len(data.encode()), control_bot.CALLBACK_DATA_LIMIT, data)
        data = control_bot._odata("yto", "a123", long_order, str(9_999_999_999))
        self.assertIsNotNone(data)
        self.assertLessEqual(len(data.encode()), control_bot.CALLBACK_DATA_LIMIT)


class HandOver(OrdersBase):
    def setUp(self):
        super().setUp()
        db.add_staff(OTHER_ADMIN, "second_admin", "admin", ADMIN)

    async def test_picker_confirm_and_hand_over(self):
        self.seed(claimed_by=WRITER)
        event = await self.tap_order(f"o:pk:a0:{ORDER}")
        text, rows = event.edits[0]
        self.assertIn("Кому передать заказ", text)
        self.assertEqual(_texts(rows), ["🙋 Себе (0)", "@boss (0)", "✖ Отмена"],
                         "себе первым, нынешнего исполнителя в списке нет")
        self.assertEqual(_data(rows), [f"o:to:a0:{ORDER}:{ADMIN}", f"o:to:a0:{ORDER}:{OTHER_ADMIN}",
                                       f"m:cat:active:0:{ORDER}"], "«Отмена» — назад на ту же карточку")

        event = await self.tap_order(f"o:to:a0:{ORDER}:{OTHER_ADMIN}")
        text, rows = event.edits[0]
        self.assertIn("Передать заказ @boss?", text)
        self.assertEqual(_data(rows), [f"o:yto:a0:{ORDER}:{OTHER_ADMIN}", f"m:cat:active:0:{ORDER}"])
        self.assertEqual(db.get_order(ORDER)["claimed_by"], WRITER, "до «Да» ничего не меняется")

        event = await self.tap_order(f"o:yto:a0:{ORDER}:{OTHER_ADMIN}")
        self.assertEqual(db.get_order(ORDER)["claimed_by"], OTHER_ADMIN)
        text, rows = event.edits[0]
        self.assertIn("👉 Передан: @boss · @boss", text)
        self.assertIn("m:home", _data(rows))
        sent_to = [to for to, _, _ in FakeTelegramClient.last.sent]
        self.assertIn(WRITER, sent_to, "прежнему исполнителю — что заказ снят")

    async def test_removed_person_cannot_be_picked_from_an_old_button(self):
        self.seed(claimed_by=WRITER)
        db.remove_staff(OTHER_ADMIN)
        event = await self.tap_order(f"o:yto:a0:{ORDER}:{OTHER_ADMIN}")
        self.assertEqual(event.answers, [("Этого человека уже нет в команде.", True)])
        self.assertEqual(db.get_order(ORDER)["claimed_by"], WRITER)

    async def test_back_to_free_needs_confirmation(self):
        self.seed(claimed_by=WRITER, broadcast_sent=True)
        event = await self.tap_order(f"o:fr:a0:{ORDER}")
        self.assertIn("Вернуть заказ в свободные?", event.edits[0][0])
        self.assertEqual(db.get_order(ORDER)["claimed_by"], WRITER)

        event = await self.tap_order(f"o:yfr:a0:{ORDER}")
        order = db.get_order(ORDER)
        self.assertIsNone(order["claimed_by"])
        self.assertFalse(order["broadcast_sent"], "команде снова придёт оповещение")
        text, rows = event.edits[0]
        self.assertIn("↩️ Возвращён в свободные", text)
        self.assertEqual(_data(rows), ["m:cat:active:0", "m:home"], "заказ ушёл из списка — назад к списку")

    async def test_revision_cannot_go_back_to_free(self):
        self.seed(claimed_by=WRITER, status="revision_in_progress")
        event = await self.tap_order(f"o:yfr:-:{ORDER}")
        self.assertTrue(event.answers[0][1])
        self.assertNotIn("/reassign", event.answers[0][0])
        self.assertEqual(db.get_order(ORDER)["claimed_by"], WRITER)

    async def test_standalone_card_from_an_alert(self):
        self.seed(claimed_by=12345)  # исполнитель снят
        event = await self.tap_order(f"o:cd:-:{ORDER}")
        text, rows = event.edits[0]
        self.assertIn("больше не в команде", text)
        self.assertIn(f"o:pk:-:{ORDER}", _data(rows))
        self.assertEqual(_data(rows)[-1], "m:home")
        event = await self.tap_order(f"o:pk:-:{ORDER}")
        self.assertEqual(_data(event.edits[0][1])[-1], f"o:cd:-:{ORDER}", "«Отмена» — к той же карточке")


class PauseAndPayout(OrdersBase):
    async def test_pause_and_resume_act_at_once_and_flip_the_button(self):
        self.seed(claimed_by=WRITER)
        event = await self.tap_order(f"o:pz:a0:{ORDER}")
        self.assertTrue(db.get_session("irina", 1)["paused"])
        self.assertTrue(db.get_session("irina", 1)["escalation_notified"], "админ сам поставил — не будим")
        text, rows = event.edits[0]
        self.assertIn("⏸ Бот на паузе в чате с клиентом", text)
        self.assertIn(f"o:rs:a0:{ORDER}", _data(rows), "та же карточка, кнопка сменилась")

        event = await self.tap_order(f"o:pz:a0:{ORDER}")
        self.assertEqual(event.answers, [("Бот в этом чате уже на паузе.", True)])

        event = await self.tap_order(f"o:rs:a0:{ORDER}")
        self.assertFalse(db.get_session("irina", 1)["paused"])
        self.assertIn(f"o:pz:a0:{ORDER}", _data(event.edits[0][1]))

    async def test_writer_paid_needs_confirmation(self):
        self.seed(claimed_by=WRITER, saved=True, price=10000, status="awaiting_final_payment",
                  delivered_at="2026-12-14 10:00:00", deliverable_approved=True)
        event = await self.tap_order(f"o:pw:w0:{ORDER}")
        self.assertIn(f"перевели {control_bot.writer_payout(10000)} ₽", event.edits[0][0])
        self.assertFalse(db.get_order(ORDER)["writer_paid"])

        event = await self.tap_order(f"o:ypw:w0:{ORDER}")
        self.assertTrue(db.get_order(ORDER)["writer_paid"])
        self.assertIn("💸 Выплата исполнителю отмечена", event.edits[0][0])
        self.assertEqual(control_bot._cat_payout_fetch(ADMIN), [])

        event = await self.tap_order(f"o:ypw:w0:{ORDER}")
        self.assertTrue(event.answers[0][1], "второй раз — только сообщение, что уже отмечено")

    async def test_stale_and_missing(self):
        event = await self.tap_order("o:zz:-:nope")
        self.assertEqual(event.answers, [("Заказ закрыт или в архиве.", True)])
        self.seed()
        event = await self.tap_order(f"o:zz:-:{ORDER}")
        self.assertEqual(event.answers, [(control_bot.STALE_CARD_TEXT, True)])


class AlertsCarryHandOverButton(OrdersBase):
    async def test_overdue_deadline_alert_to_admins_has_button_writer_copy_does_not(self):
        self.seed(claimed_by=WRITER, collected={"deadline": _ago(1)})
        client = RecordingClient()
        with mock.patch.object(control_bot, "_display_name", mock.AsyncMock(return_value="@w")):
            await control_bot._notify_deadline_reminders(client)
        by_to = dict(client.buttons)
        self.assertIsNone(by_to[WRITER])
        self.assertIn(f"o:pk:-:{ORDER}", _data(by_to[ADMIN]))
        self.assertFalse([t for _, t in client.messages if "/reassign" in t])


if __name__ == "__main__":
    unittest.main()
