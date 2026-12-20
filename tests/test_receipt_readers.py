"""Receipt parsing tests. All names and numbers are made up."""
import shutil
import sys
import unittest
from datetime import datetime
from io import BytesIO
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import receipt_readers, receipts  # noqa: E402


class AmountTests(unittest.TestCase):
    def test_parses_valid_amounts(self):
        for text, value in {"1": 1, "281": 281, "1,500": 1500, "1,00,000": 100000, "99.50": 99.5}.items():
            self.assertEqual(receipt_readers.parse_amount(text), value)

    def test_rejects_text_that_is_not_an_amount(self):
        for text in ["", "0", "1,5", "12,34", ",500", "1.2.3"]:
            self.assertIsNone(receipt_readers.parse_amount(text))

    def test_both_rows_must_agree(self):
        payee, account = receipt_readers.Amount(2596.0, 0), receipt_readers.Amount(2996.0, 0)
        self.assertEqual(receipt_readers.choose_amount(payee, payee, ""), "2596")
        self.assertEqual(receipt_readers.choose_amount(payee, account, ""), "")
        self.assertEqual(receipt_readers.choose_amount(None, account, ""), "")

    def test_never_guesses_from_ids_or_phone_numbers(self):
        text = "Transaction ID\nT2412345678901234567890\nUTR: 238141504200\n+919999999999"
        self.assertEqual(receipt_readers.choose_amount(None, None, text), "")

    def test_uses_amount_with_a_currency_sign(self):
        self.assertEqual(receipt_readers.choose_amount(None, None, "Total Rs. 1,250"), "1250")

    def test_keeps_every_rupee_and_paisa(self):
        self.assertEqual(receipt_readers.format_amount(12345.67), "12345.67")
        self.assertEqual(receipt_readers.format_amount(1234567.0), "1234567")


class DateTests(unittest.TestCase):
    def test_reads_date_and_time(self):
        self.assertEqual(receipt_readers.parse_datetime("06:34 pm on 06 Dec 2024"), datetime(2024, 12, 6, 18, 34))

    def test_reads_date_without_spaces(self):
        self.assertEqual(receipt_readers.parse_datetime("06:34pmon06Dec2024"), datetime(2024, 12, 6, 18, 34))

    def test_reads_date_before_time(self):
        for text in ("14 Mar 2025, 6:42 pm", "14 March 2025 at 06:42 PM"):
            self.assertEqual(receipt_readers.parse_datetime(text), datetime(2025, 3, 14, 18, 42))

    def test_repairs_misread_zeros(self):
        self.assertEqual(receipt_readers.parse_datetime("67:40 PM on 06 Aug 2624"), datetime(2024, 8, 6, 19, 40))

    def test_unreadable_date_is_not_replaced_with_today(self):
        self.assertIsNone(receipt_readers.parse_datetime("no date here"))
        self.assertEqual(receipt_readers.empty_transaction()["date"], "")


class PaymentTypeTests(unittest.TestCase):
    def test_unknown_type_is_not_guessed(self):
        self.assertEqual(receipt_readers.payment_type_from_text("Amount credited"), "credit")
        self.assertEqual(receipt_readers.payment_type_from_text("You paid Asha"), "debit")
        self.assertEqual(receipt_readers.payment_type_from_text("Payment complete"), "")


class NameTests(unittest.TestCase):
    def test_stops_at_contact_details(self):
        for contact in (["+919999999999"], ["+91 ..... .0120"], ["asha@okbank"], ["ashakumar123", "-3@okbank"],
                        ["XXXXXX1234"], ["CUSTOMER -", "112233445"]):
            self.assertEqual(receipt_readers.name_from_lines(["Asha Kumar", "(Office)"] + contact), "Asha Kumar (Office)")


class LabelAndCategoryTests(unittest.TestCase):
    def label(self, text):
        return receipt_readers.find_label([receipt_readers.Line(text, 0, 10)], receipt_readers.PAYEE_LABELS)[1]

    def test_labels_allow_for_ocr_mistakes(self):
        self.assertEqual(self.label("Patd to"), "debit")
        self.assertEqual(self.label("Received fram"), "credit")
        self.assertIsNone(self.label("Transfer Details"))

    def test_categories_match_whole_words_only(self):
        self.assertEqual(receipt_readers.categorise("SWIGGY"), "Food")
        self.assertEqual(receipt_readers.categorise("Nicola Busari"), "Other")  # contains "ola" and "bus"


class BackgroundTests(unittest.TestCase):
    def test_light_and_dark_mode_both_become_dark_on_white(self):
        for background, ink in [(255, 0), (20, 240), (100, 255)]:
            pixels = np.full((20, 100), background, dtype="uint8")
            pixels[5:15, 10:20] = ink
            flat = np.asarray(receipt_readers.flatten_background(Image.fromarray(pixels)))
            self.assertEqual(flat[0, 0], 255)
            self.assertLess(flat[10, 15], 30)


class StatusTests(unittest.TestCase):
    def test_words(self):
        for text, expected in [("Transaction Successful\nPaid to", ""), ("Transaction Failed", "failed"), ("Payment is pending", "pending"),
                               ("PaymentFailed", "failed"), ("Transaction Processing", "pending"), ("Paid to Pending Traders", "")]:
            self.assertEqual(receipt_readers.find_status(text), expected, text)

    @mock.patch.object(receipt_readers.pytesseract.pytesseract, "tesseract_cmd", shutil.which("tesseract") or "C:/Program Files/Tesseract-OCR/tesseract.exe")
    @unittest.skipUnless(shutil.which("tesseract") or Path("C:/Program Files/Tesseract-OCR/tesseract.exe").exists(), "needs Tesseract")
    def test_failed_receipt_is_pointed_out(self):
        image = Image.open(Path(__file__).resolve().parent.parent / "static/img/sample-receipt.png").convert("RGB")
        font = next((f for f in ("C:/Windows/Fonts/Nirmala.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf") if Path(f).exists()), None)
        if not font:
            self.skipTest("no font")
        for word, colour in (("Failed", (190, 40, 40)), ("Pending", (200, 130, 20))):
            canvas = ImageDraw.Draw(image)
            canvas.rectangle((0, 0, 1080, 140), fill=colour)
            canvas.text((60, 60), f"Transaction {word}", font=ImageFont.truetype(font, 48), fill="white")
            file = BytesIO()
            image.save(file, "PNG")
            details = receipts.extract_transaction_details(mock.Mock(stream=BytesIO(file.getvalue())))
            self.assertEqual((details["status"], details["amount"]), (word.lower(), "1275"))
            self.assertIn("Add it only if", details["note"])


if __name__ == "__main__":
    unittest.main()
