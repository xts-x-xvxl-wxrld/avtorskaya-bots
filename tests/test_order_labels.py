"""Имя заказа с началом темы не обрывается на предлоге (issues.md #77).

Живая проверка 2026-12-24: «Отменяем расчёт по заказу «эссе: Влияние удалённой работы на»?»."""
import unittest

from bot import agent

LIVE_TOPIC = "Влияние удалённой работы на семью"


def essay(order_id, topic):
    return {"order_id": order_id, "collected": {"work_type": "Эссе", "topic": topic}}


class TopicHead(unittest.TestCase):
    def test_live_topic_is_named_in_full(self):
        labels = agent._order_labels([essay("A", "Роль социальных сетей в жизни студентов"), essay("B", LIVE_TOPIC)])
        self.assertEqual(labels["B"], f"эссе: {LIVE_TOPIC}")

    def test_long_topic_never_ends_on_a_preposition_or_conjunction(self):
        cases = {
            "Роль социальных сетей в жизни студентов": "Роль социальных сетей…",
            "Влияние удалённой работы на семью и детей": "Влияние удалённой работы…",
            "Маркетинг, реклама и продвижение товаров в сети": "Маркетинг, реклама и продвижение…",
            "Экономика — основы и практика в регионе": "Экономика — основы…",
        }
        for topic, expected in cases.items():
            with self.subTest(topic):
                self.assertEqual(agent._topic_head(topic, 4), expected)

    def test_short_topic_is_unchanged(self):
        self.assertEqual(agent._topic_head("Маркетинг в соцсетях", 4), "Маркетинг в соцсетях")
        self.assertEqual(agent._topic_head("", 4), "")

    def test_which_order_question_uses_the_same_cut(self):
        question = agent._which_order_question([
            {"collected": {"work_type": "Эссе", "topic": "Роль социальных сетей в жизни студентов и школьников"}},
            {"collected": {"work_type": "Курсовая", "topic": "Маркетинг"}},
        ])
        self.assertEqual(question, "Подскажите, это по какой работе: эссе «Роль социальных сетей в жизни студентов…» "
                                   "или курсовая «Маркетинг»?")

    def test_label_still_fits_the_leading_label_filter(self):
        label = agent._order_labels([essay("A", "Сравнительный социально-экономический анализ регионального "
                                                "развития территорий"), essay("B", LIVE_TOPIC)])["A"]
        self.assertEqual(agent._strip_order_labels(f"[{label}] Принято"), "Принято")


if __name__ == "__main__":
    unittest.main()
