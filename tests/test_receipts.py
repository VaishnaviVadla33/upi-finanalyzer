"""Tests for the neural parser and the double check. They use made-up text and need no model."""
import base64
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import receipt_readers, receipts  # noqa: E402

BOXES = [  # text, left, right, top
    ("Transaction Successful", 0.2, 0.6, 0.10), ("07:37pmon11Aug2024", 0.2, 0.5, 0.14),
    ("Paidto", 0.06, 0.18, 0.26), ("Asha Stores", 0.21, 0.5, 0.35), ("?1,250", 0.8, 0.94, 0.35),
    ("asha@okbank", 0.21, 0.5, 0.40), ("Service fee", 0.06, 0.3, 0.6), ("+3", 0.9, 0.94, 0.6),
    ("UTR:123456789012", 0.21, 0.6, 0.9),
]


def details(**changes):
    return dict({"name": "Asha Stores", "amount": "2596", "payment_type": "debit",
                 "payee_type": "Other", "date": "2024-08-11", "time": "19:37", "utr": "123456789012", "status": ""}, **changes)


class NeuralParserTests(unittest.TestCase):
    def test_reads_every_field(self):
        self.assertEqual(receipt_readers.parse_boxes(BOXES), details(amount="1250"))

    def test_blank_when_nothing_is_found(self):
        self.assertEqual(receipt_readers.parse_boxes([])["amount"], "")

    def test_bill_items_are_not_the_amount(self):
        self.assertIsNone(receipt_readers.parse_right_amount("+349"))
        self.assertEqual(receipt_readers.parse_right_amount("R353"), 353)


class DoubleCheckTests(unittest.TestCase):
    def test_disagreement_leaves_amount_blank(self):
        self.assertEqual(receipts.combine(details(amount="2996"), details())["amount"], "")

    def test_one_method_can_fill_a_gap(self):
        result = receipts.combine(details(amount="", date="", time=""), details())
        self.assertEqual((result["amount"], result["date"], result["time"]), ("2596", "2024-08-11", "19:37"))

    def test_keeps_spaces_from_tesseract(self):
        self.assertEqual(receipts.combine(details(), details(name="AshaStores"))["name"], "Asha Stores")

    def test_different_dates_are_left_blank(self):
        result = receipts.combine(details(), details(date="2024-08-17"))
        self.assertEqual((result["date"], result["time"]), ("", ""))

    def test_different_payment_types_are_left_blank(self):
        self.assertEqual(receipts.combine(details(), details(payment_type="credit"))["payment_type"], "")


GAPS = {"name": "", "amount": "", "payment_type": ""}


def upload(method="auto", allow_cloud=False):
    stream = io.BytesIO()
    Image.new("RGB", (60, 120), "white").save(stream, "PNG")
    stream.seek(0)
    return receipts.extract_transaction_details(SimpleNamespace(stream=stream), method, allow_cloud)


class AutomaticTests(unittest.TestCase):
    """Replace all three readers and check which ones are used."""

    def run_auto(self, layout, neural=None, gemini=None, allow_cloud=False, key="k"):
        with patch.dict("os.environ", {"GEMINI_API_KEY": key}), \
                patch.object(receipts, "neural_available", return_value=True), \
                patch.object(receipts, "read_with_layout", return_value=layout), \
                patch.object(receipts, "read_with_neural", return_value=neural) as self.neural, \
                patch.object(receipts, "read_with_gemini", side_effect=[gemini]) as self.gemini:
            return upload("auto", allow_cloud)

    def test_stops_at_the_fast_method_when_complete(self):
        self.assertEqual(self.run_auto(details(), allow_cloud=True), details())
        self.neural.assert_not_called()
        self.gemini.assert_not_called()

    def test_uses_neural_network_before_cloud(self):
        self.assertEqual(self.run_auto(details(amount=""), details(), allow_cloud=True), details())
        self.gemini.assert_not_called()

    def test_never_uses_cloud_without_permission(self):
        result = self.run_auto(details(**GAPS), details(**GAPS), details(), allow_cloud=False)
        self.gemini.assert_not_called()
        self.assertEqual(result["amount"], "")
        self.assertIn("sent or received", result["note"])

    def test_never_uses_cloud_without_a_key(self):
        self.run_auto(details(**GAPS), details(**GAPS), details(), allow_cloud=True, key="")
        self.gemini.assert_not_called()

    def test_cloud_fills_gaps_when_allowed(self):
        self.assertEqual(self.run_auto(details(**GAPS), details(**GAPS), details(), allow_cloud=True), details())

    def test_cloud_cannot_change_a_different_local_amount(self):
        local = details(name="")
        self.assertEqual(self.run_auto(local, local, details(amount="9999"), allow_cloud=True)["amount"], "")

    def test_keeps_local_results_when_cloud_fails(self):
        local = details(name="")
        result = self.run_auto(local, local, receipt_readers.GeminiError("Limit reached"), allow_cloud=True)
        self.assertEqual((result["amount"], result["note"]), ("2596", "Limit reached"))


@patch.dict("os.environ", {"GEMINI_API_KEY": "secret-key"})
class GeminiTests(unittest.TestCase):
    ANSWER = {"name": "Asha Stores", "amount": "₹2,596", "payment_type": "debit",
              "date": "2024-08-11", "time": "19:37", "utr": "123456789012"}

    def ask(self, answer=None, status=200, body=None, allow_cloud=True):
        response = requests.Response()
        response.status_code = status
        body = body or {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}
        response._content = json.dumps(body).encode()
        with patch.object(receipt_readers.requests, "post", return_value=response) as self.post:
            return upload("gemini", allow_cloud)

    def test_reads_and_checks_the_answer(self):
        self.assertEqual(self.ask(self.ANSWER), details())

    def test_nothing_is_sent_without_permission(self):
        result = self.ask(self.ANSWER, allow_cloud=False)
        self.post.assert_not_called()
        self.assertIn("Tick the box", result["note"])

    def test_impossible_values_are_left_blank(self):
        result = self.ask(dict(self.ANSWER, amount="-5", date="2024-13-45", utr="T123"))
        self.assertEqual((result["amount"], result["date"], result["time"], result["utr"]), ("", "", "", ""))

    def test_null_values_are_left_blank(self):
        result = self.ask(dict.fromkeys(self.ANSWER))
        self.assertEqual((result["name"], result["amount"], result["date"]), ("", "", ""))

    def test_errors_give_a_clear_note(self):
        for status, words in {429: "limit", 404: "model", 403: "key", 500: "error"}.items():
            self.assertIn(words, self.ask(status=status, body={"error": {}})["note"])
        self.assertIn("usable", self.ask(body={"candidates": []})["note"])
        self.assertIn("usable", self.ask(answer=[1])["note"])

    def test_key_is_in_a_header_and_hidden_image_data_is_removed(self):
        self.ask(self.ANSWER)
        self.assertNotIn("secret-key", self.post.call_args.args[0])
        image = Image.new("RGB", (60, 120))
        image.getexif()[270] = "private"
        data = receipt_readers.build_request(image)["contents"][0]["parts"][0]["inlineData"]["data"]
        self.assertFalse(Image.open(io.BytesIO(base64.b64decode(data))).getexif())


if __name__ == "__main__":
    unittest.main()
