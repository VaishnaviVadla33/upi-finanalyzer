"""Choose how a receipt is read: layout rules, a neural network, cloud AI, or a mix of them."""
import re

from PIL import Image

import gemini_ocr
import neural_ocr
import receipt_ocr

NEEDED = ("name", "amount", "payment_type", "date", "time")


def read_with_both(image):
    return combine(receipt_ocr.read_receipt(image), neural_ocr.read_receipt(image))


def read_automatically(image, allow_cloud=False):
    """Start with the fastest method and move to a stronger one only when something is missing."""
    details = receipt_ocr.read_receipt(image)
    if is_complete(details):
        return details
    if neural_ocr.available():
        details = combine(details, neural_ocr.read_receipt(image))
        if is_complete(details):
            return details
    if allow_cloud and gemini_ocr.available():
        try:
            details = fill_gaps(details, gemini_ocr.read_receipt(image))
        except gemini_ocr.GeminiError as error:
            details["note"] = str(error)  # keep what the local methods found
    return details


def is_complete(details):
    return all(details[field] for field in NEEDED)


def combine(layout, neural):
    """Keep what both methods agree on, and leave a field blank when they disagree."""
    result = {field: neural[field] or layout[field] for field in neural}
    for field in ("amount", "payment_type", "utr"):
        if layout[field] and neural[field] and layout[field] != neural[field]:
            result[field] = ""
    if layout["date"] and neural["date"] and (layout["date"], layout["time"]) != (neural["date"], neural["time"]):
        result["date"] = result["time"] = ""
    # The neural reader is better at letters, Tesseract at spaces between words
    if letters(layout["name"]) == letters(neural["name"]):
        result["name"] = layout["name"]
    result["payee_type"] = receipt_ocr.categorise(result["name"])
    if result["payee_type"] == "Other":
        result["payee_type"] = layout["payee_type"]
    return result


def fill_gaps(local, cloud):
    """Fill missing fields from the cloud answer. A different amount means neither can be trusted."""
    result = {field: local[field] or cloud[field] for field in cloud}
    if local["amount"] and cloud["amount"] and local["amount"] != cloud["amount"]:
        result["amount"] = ""
    if local["payee_type"] == "Other":
        result["payee_type"] = cloud["payee_type"]
    return result


def letters(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


METHODS = {
    "auto": "Automatic (recommended)",
    "layout": "Fast: layout rules + Tesseract",
    "neural": "Neural network: RapidOCR",
    "both": "Double check: compares both",
    "gemini": "Cloud AI: Google Gemini",
}


def available_methods():
    """Return {key: label} for the methods that can run with this setup."""
    missing = set()
    if not neural_ocr.available():
        missing |= {"neural", "both"}
    if not gemini_ocr.available():
        missing.add("gemini")
    return {key: label for key, label in METHODS.items() if key not in missing}


def read_image(image, method, allow_cloud):
    if method == "gemini":
        if not allow_cloud:
            raise gemini_ocr.GeminiError("Tick the box to allow sending this screenshot to Google.")
        return gemini_ocr.read_receipt(image)
    if method == "auto":
        return read_automatically(image, allow_cloud)
    return {"layout": receipt_ocr.read_receipt, "neural": neural_ocr.read_receipt, "both": read_with_both}[method](image)


def extract_transaction_details(file, method="auto", allow_cloud=False):
    """
    Return the details found in an uploaded image. Unreadable fields stay blank.

    An optional "note" explains anything the person should know or check.
    """
    if method not in available_methods():
        method = "auto"
    try:
        details = read_image(Image.open(file.stream), method, allow_cloud)
    except gemini_ocr.GeminiError as error:
        details = dict(receipt_ocr.empty_transaction(), note=str(error))
    except Exception as error:
        # Receipt contents are private, so log only the type of failure
        print(f"Receipt could not be read: {type(error).__name__}")
        details = receipt_ocr.empty_transaction()
    if details["status"]:
        details["note"] = (f"This payment {'failed' if details['status'] == 'failed' else 'is still pending'}. "
                           "Add it only if the money left your account and has not come back.")
    if not details["payment_type"]:
        details["payment_type"] = "debit"  # the form needs a value, so ask the person to check it
        if "note" not in details:
            details["note"] = "Check whether this money was sent or received."
    return details
