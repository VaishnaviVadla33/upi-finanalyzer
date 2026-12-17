"""Read UPI receipts with RapidOCR: small neural networks that find and read text.

Optional. Install with: pip install -r requirements-ml.txt
It runs on this computer, so screenshots are not sent anywhere.
"""
import importlib.util
import re
from functools import lru_cache

import numpy as np
from PIL import ImageOps

import receipt_ocr as common


def available():
    return importlib.util.find_spec("rapidocr_onnxruntime") is not None


@lru_cache(maxsize=1)
def load_model():
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR()


def read_receipt(image):
    return parse_boxes(detect_text(image))


def detect_text(image):
    """Return (text, left, right, top) for each piece of text, as fractions of the image width."""
    image = ImageOps.exif_transpose(image).convert("RGB")
    width = image.width
    image = image.crop((0, 0, width, min(image.height, int(width * 1.6))))  # details are near the top
    found, _ = load_model()(np.asarray(image)[:, :, ::-1])
    return [
        (text, box[0][0] / width, box[2][0] / width, box[0][1] / width)
        for box, text, _ in (found or [])
    ]


def parse_boxes(boxes):
    details = common.empty_transaction()
    boxes = sorted(boxes, key=lambda box: box[3])
    text = "\n".join(box[0] for box in boxes)
    squashed = re.sub(r"[^a-z]", "", text.lower())  # the model often drops spaces

    if "receivedfrom" in squashed or "creditedto" in squashed:
        details["payment_type"] = "credit"
    elif any(label in squashed for label in ("paidto", "debitedfrom", "sentto")):
        details["payment_type"] = "debit"

    details["utr"] = common.find_utr(text)
    details["status"] = common.find_status(text)
    when = common.parse_datetime(text)
    if when:
        details["date"], details["time"] = when.strftime("%Y-%m-%d"), when.strftime("%H:%M")

    # Payee and account rows carry the same amount at the right edge
    amounts = [(parse_right_amount(t), top) for t, left, right, top in boxes
               if top > 0.25 and left > 0.6 and right > 0.9]
    amounts = [(value, top) for value, top in amounts if value]
    if amounts:
        value, payee_top = amounts[0]
        details["amount"] = common.format_amount(value)
        details["name"] = common.name_from_lines(
            [t for t, left, right, top in boxes if 0.18 < left < 0.3 and payee_top - 0.06 < top < payee_top + 0.4]
        )
    details["payee_type"] = common.categorise(details["name"])
    return details


def parse_right_amount(text):
    """The rupee sign comes back as '?', 'R' or nothing. A plus sign marks a bill item, not the total."""
    match = re.fullmatch(r"[^\d+]{0,2}([\d,]+(?:\.\d{1,2})?)", text.strip())
    return common.parse_amount(match.group(1)) if match else None
