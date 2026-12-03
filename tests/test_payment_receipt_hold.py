"""issues.md #30: если автопроверка скриншота оплаты говорит, что это не перевод
(looks_valid=false, суммы нет или она другая), заказ один раз не продвигается —
клиента просят прислать нормальный чек. На повторное заявление об оплате заказ
продвигается, но карточка админа помечена ⚠️. Нет скриншота или vision упал —
работаем как раньше."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import agent, ai_client  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_submit_button import SubmitButtonBase  # noqa: E402

QR = {"amount_seen": None, "recipient_seen": "个体户张三", "looks_valid": False,
      "note": "Это не скриншот банковского перевода, а изображение QR-кода"}
GOOD = {"amount_seen": 15500, "recipient_seen": "И.", "looks_valid": True, "note": ""}


def _session(status="awaiting_prepayment", **extra):
    s = {"status": status, "price": 31000, "prepaid_amount": 15500,
         "payment_proof_paths": ["/proofs/1.jpg"], "payment_receipt_rerequested": False}
    s.update(extra)
    return s


class ReceiptHold(unittest.TestCase):
    def setUp(self):
        for target, name, kw in (
            (agent, "sync_order_to_sheet", {}),
            (agent, "_payment_requisites", {"return_value": {"phone": "+7", "recipient": "И.", "bank": "Б"}}),
        ):
            patcher = mock.patch.object(target, name, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)

    def confirm(self, session, vision):
        with mock.patch.object(ai_client, "analyze_payment_screenshot", return_value=vision) as m:
            result = agent._tool_confirm_payment_sent("Ирина", "irina", 1, None, session)
        return result, m

    def test_reason(self):
        r = agent._suspicious_receipt_reason
        self.assertIsNotNone(r(QR, 15500))
        self.assertIsNotNone(r({"amount_seen": None, "looks_valid": True}, 15500))
        self.assertIsNotNone(r({"amount_seen": 1550, "looks_valid": True}, 15500))
        self.assertIsNone(r(GOOD, 15500))
        self.assertIsNone(r({"amount_seen": "15 500,00 ₽", "looks_valid": True}, 15500))
        self.assertIsNone(r({"error": "vision failed"}, 15500))
        self.assertIsNone(r(None, 15500))

    def test_bad_prepayment_screenshot_holds_once(self):
        s = _session()
        result, _ = self.confirm(s, QR)
        self.assertIn("error", result)
        self.assertIn("15500", result["error"])
        self.assertEqual(s["status"], "awaiting_prepayment")
        self.assertTrue(s["payment_receipt_rerequested"])
        self.assertNotIn("payment_claim_at", s)

        result, _ = self.confirm(s, QR)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(s["status"], "in_progress")
        self.assertTrue(s["payment_claim_note"].startswith(agent.SUSPICIOUS_RECEIPT_MARK))
        self.assertFalse(s["payment_receipt_rerequested"])

    def test_good_receipt_after_hold_has_no_warning(self):
        s = _session()
        self.confirm(s, QR)
        result, _ = self.confirm(s, GOOD)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(s["status"], "in_progress")
        self.assertNotIn("⚠️", s["payment_claim_note"])

    def test_good_receipt_advances(self):
        s = _session()
        result, _ = self.confirm(s, GOOD)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(s["status"], "in_progress")
        self.assertNotIn("⚠️", s["payment_claim_note"])

    def test_vision_failure_advances(self):
        s = _session()
        result, _ = self.confirm(s, {"error": "автопроверка скриншота не удалась"})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(s["status"], "in_progress")

    def test_no_screenshot_advances_without_vision(self):
        s = _session(payment_proof_paths=[])
        result, m = self.confirm(s, QR)
        self.assertEqual(result, {"ok": True})
        m.assert_not_called()

    def test_final_payment_holds_and_checks_remaining_amount(self):
        s = _session(status="awaiting_final_payment")
        result, m = self.confirm(s, {"amount_seen": 15500, "looks_valid": True})
        self.assertEqual(result, {"ok": True}, "остаток 31000 - 15500 = 15500")
        self.assertEqual(m.call_args.args[1], 15500)

        s = _session(status="awaiting_final_payment")
        result, _ = self.confirm(s, QR)
        self.assertIn("error", result)
        self.assertEqual(s["status"], "awaiting_final_payment")
        result, _ = self.confirm(s, QR)
        self.assertEqual(s["status"], "awaiting_final_release")
        self.assertTrue(s["payment_claim_note"].startswith(agent.SUSPICIOUS_RECEIPT_MARK))

    def test_new_order_resets_flag(self):
        s = _session(payment_receipt_rerequested=True, collected={"work_type": "Курсовая"},
                     order_id=None, messages=[])
        s["status"] = "completed"
        with mock.patch.object(agent.db, "archive_order"):
            agent._tool_start_new_order("irina", 1, s)
        self.assertFalse(s["payment_receipt_rerequested"])


class ReceiptFlagDb(SubmitButtonBase):
    def test_round_trips(self):
        self.seed(status="awaiting_prepayment")
        self.assertFalse(self.order()["payment_receipt_rerequested"])
        self.seed(status="awaiting_prepayment", payment_receipt_rerequested=True)
        self.assertTrue(self.order()["payment_receipt_rerequested"])


if __name__ == "__main__":
    unittest.main()
