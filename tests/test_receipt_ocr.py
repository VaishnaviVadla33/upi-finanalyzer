"""Receipt parsing tests. All names and numbers are made up."""
import sys
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import receipt_ocr as ocr  # noqa: E402


class AmountTests(unittest.TestCase):
    def test_parses_valid_amounts(self):
        for text, value in {"1": 1, "281": 281, "1,500": 1500, "1,00,000": 100000, "99.50": 99.5}.items():
            self.assertEqual(ocr.parse_amount(text), value)

    def test_rejects_text_that_is_not_an_amount(self):
        for text in ["", "0", "1,5", "12,34", ",500", "1.2.3"]:
            self.assertIsNone(ocr.parse_amount(text))

    def test_both_rows_must_agree(self):
        payee, account = ocr.Amount(2596.0, 0), ocr.Amount(2996.0, 0)
        self.assertEqual(ocr.choose_amount(payee, payee, ""), "2596")
        self.assertEqual(ocr.choose_amount(payee, account, ""), "")
        self.assertEqual(ocr.choose_amount(None, account, ""), "")

    def test_never_guesses_from_ids_or_phone_numbers(self):
        text = "Transaction ID\nT2412345678901234567890\nUTR: 238141504200\n+919999999999"
        self.assertEqual(ocr.choose_amount(None, None, text), "")

    def test_uses_amount_with_a_currency_sign(self):
        self.assertEqual(ocr.choose_amount(None, None, "Total Rs. 1,250"), "1250")

    def test_keeps_every_rupee_and_paisa(self):
        self.assertEqual(ocr.format_amount(12345.67), "12345.67")
        self.assertEqual(ocr.format_amount(1234567.0), "1234567")


class DateTests(unittest.TestCase):
    def test_reads_date_and_time(self):
        self.assertEqual(ocr.parse_datetime("06:34 pm on 06 Dec 2024"), datetime(2024, 12, 6, 18, 34))

    def test_reads_date_without_spaces(self):
        self.assertEqual(ocr.parse_datetime("06:34pmon06Dec2024"), datetime(2024, 12, 6, 18, 34))

    def test_reads_date_before_time(self):
        for text in ("14 Mar 2025, 6:42 pm", "14 March 2025 at 06:42 PM"):
            self.assertEqual(ocr.parse_datetime(text), datetime(2025, 3, 14, 18, 42))

    def test_repairs_misread_zeros(self):
        self.assertEqual(ocr.parse_datetime("67:40 PM on 06 Aug 2624"), datetime(2024, 8, 6, 19, 40))

    def test_unreadable_date_is_not_replaced_with_today(self):
        self.assertIsNone(ocr.parse_datetime("no date here"))
        self.assertEqual(ocr.empty_transaction()["date"], "")


class PaymentTypeTests(unittest.TestCase):
    def test_unknown_type_is_not_guessed(self):
        self.assertEqual(ocr.payment_type_from_text("Amount credited"), "credit")
        self.assertEqual(ocr.payment_type_from_text("You paid Asha"), "debit")
        self.assertEqual(ocr.payment_type_from_text("Payment complete"), "")


class NameTests(unittest.TestCase):
    def test_stops_at_contact_details(self):
        for contact in (["+919999999999"], ["+91 ..... .0120"], ["asha@okbank"], ["ashakumar123", "-3@okbank"],
                        ["XXXXXX1234"], ["CUSTOMER -", "112233445"]):
            self.assertEqual(ocr.name_from_lines(["Asha Kumar", "(Office)"] + contact), "Asha Kumar (Office)")


class LabelAndCategoryTests(unittest.TestCase):
    def label(self, text):
        return ocr.find_label([ocr.Line(text, 0, 10)], ocr.PAYEE_LABELS)[1]

    def test_labels_allow_for_ocr_mistakes(self):
        self.assertEqual(self.label("Patd to"), "debit")
        self.assertEqual(self.label("Received fram"), "credit")
        self.assertIsNone(self.label("Transfer Details"))

    def test_categories_match_whole_words_only(self):
        self.assertEqual(ocr.categorise("SWIGGY"), "Food")
        self.assertEqual(ocr.categorise("Nicola Busari"), "Other")  # contains "ola" and "bus"


class BackgroundTests(unittest.TestCase):
    def test_light_and_dark_mode_both_become_dark_on_white(self):
        for background, ink in [(255, 0), (20, 240), (100, 255)]:
            pixels = np.full((20, 100), background, dtype="uint8")
            pixels[5:15, 10:20] = ink
            flat = np.asarray(ocr.flatten_background(Image.fromarray(pixels)))
            self.assertEqual(flat[0, 0], 255)
            self.assertLess(flat[10, 15], 30)


if __name__ == "__main__":
    unittest.main()
