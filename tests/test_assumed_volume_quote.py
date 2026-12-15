"""Офлайн-тесты issues.md #33: цена, посчитанная по подставленному стандартному объёму, звучит
вместе с этим объёмом (bot/agent.py: _assumed_pages, _tool_calculate_price, цикл _process_message).

Исходный провал: calculate_price вернул assumed «объём не указан — принят стандартный объём
Диплом/ВКР (65 стр.)», а Ирина назвала 31000 ₽, не спросив объём и не сказав, что цена для 65 страниц.

Запуск:  python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import agent  # noqa: E402
from bot.pricing import calculate_price  # noqa: E402
from test_tool_skip_guards import FULL, GuardHarness, text_resp, tool_resp  # noqa: E402

DIPLOMA = {**FULL, "work_type": "диплом"}


def price_of(collected):
    return calculate_price(discount_type="none", **agent._price_kwargs(collected))


class AssumedPagesHelpers(unittest.TestCase):
    def test_reads_the_standard_volume_from_the_real_pricing_result(self):
        # связка с текстом из bot/pricing.py: если формулировка там поменяется, этот тест упадёт
        self.assertEqual(agent._assumed_pages(price_of(DIPLOMA)), 65)
        pages = agent._assumed_pages(price_of(FULL))
        self.assertIsInstance(pages, int)
        self.assertGreater(pages, 0)

    def test_no_assumption_when_the_client_named_the_volume(self):
        self.assertIsNone(agent._assumed_pages(price_of({**DIPLOMA, "page_count": 80})))
        self.assertIsNone(agent._assumed_pages({"assumed": ["срок сдачи не указан — надбавка за срочность не рассчитана"]}))
        self.assertIsNone(agent._assumed_pages({}))

    def test_mentions_pages(self):
        for text in ("Стоимость 31000 ₽ из расчёта 65 страниц", "31000 ₽ (65 стр.)", "на 65 листов — 31000 ₽"):
            with self.subTest(text):
                self.assertTrue(agent._mentions_pages(text, 65))
        for text in ("Стоимость 31000 ₽", "Стоимость 31000 ₽, 165 страниц", "оригинальность 65%"):
            with self.subTest(text):
                self.assertFalse(agent._mentions_pages(text, 65))

    def test_tool_result_carries_a_volume_note_only_when_volume_was_assumed(self):
        with_note = agent._tool_calculate_price(DIPLOMA, {})
        self.assertIn("из расчёта 65 страниц", with_note["volume_note"])
        self.assertNotIn("volume_note", agent._tool_calculate_price({**DIPLOMA, "page_count": 80}, {}))


class VolumeQuoteFlow(GuardHarness):
    async def quote_turn(self, *replies, collected=DIPLOMA):
        self.seed("collecting", collected=collected, price=None, prepaid_amount=None)
        return await self.run_turn("Пожеланий нет", tool_resp("calculate_price"), tool_resp("save_order"),
                                   *[text_resp(r) for r in replies])

    async def test_quote_without_the_volume_is_retried_once(self):
        price = price_of(DIPLOMA)["price"]
        bare = f"Стоимость — {price} ₽, предоплата 50%. Подходит?"
        fixed = f"Стоимость — {price} ₽ из расчёта 65 страниц. По методичке объём такой же?"
        event, session = await self.quote_turn(bare, fixed)
        self.assertEqual(len(self.calls), 4)
        self.assertIn("65 страниц", self.calls[3]["last_user"])
        self.assertEqual(event.sent, [fixed])
        self.assertEqual([e["event"] for e in self.events()], ["volume_nudge"])
        self.assertEqual(session["price"], price)

    async def test_volume_sentence_is_appended_if_the_retry_still_omits_it(self):
        price = price_of(DIPLOMA)["price"]
        bare = f"Стоимость — {price} ₽, предоплата 50%. Подходит?"
        event, _ = await self.quote_turn(bare, bare)
        self.assertEqual(len(self.calls), 4, "один повтор, не больше")
        self.assertEqual(event.sent, [f"{bare}\n\n{agent._volume_note_reply(65)}"])
        self.assertEqual([e["event"] for e in self.events()], ["volume_nudge", "volume_note_appended"])

    async def test_quote_that_names_the_volume_goes_through_unchanged(self):
        price = price_of(DIPLOMA)["price"]
        text = f"Стоимость — {price} ₽ из расчёта 65 страниц. Объём по методичке такой же?"
        event, _ = await self.quote_turn(text)
        self.assertEqual(event.sent, [text])
        self.assertEqual(self.events(), [])

    async def test_no_check_when_the_client_named_the_volume(self):
        collected = {**DIPLOMA, "page_count": 80}
        price = price_of(collected)["price"]
        text = f"Стоимость — {price} ₽. Подходит?"
        event, _ = await self.quote_turn(text, collected=collected)
        self.assertEqual(event.sent, [text])
        self.assertEqual(self.events(), [])

    async def test_asking_the_volume_instead_of_quoting_is_fine(self):
        text = "Подскажите, сколько страниц требует методичка?"
        event, _ = await self.quote_turn(text)
        self.assertEqual(event.sent, [text])
        self.assertEqual(self.events(), [])


if __name__ == "__main__":
    unittest.main()
