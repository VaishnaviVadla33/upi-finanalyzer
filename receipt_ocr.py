"""Read transaction details from UPI receipt screenshots.

Tesseract's English model has no rupee sign, so it reads "₹281" as "2281",
"%281" and so on. Text alone cannot tell those apart from real digits. This
module uses the receipt's layout instead: it finds the amount at the right of
the payee row, removes the first symbol (the rupee sign), and reads only digits.
Receipts repeat the amount beside the bank account, which is used as a check.
"""
import re
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher

import numpy as np
import pytesseract
from PIL import Image, ImageFilter, ImageOps

WORK_WIDTH = 1080  # every screenshot is resized to this width, so distances below are comparable

PAYEE_LABELS = {
    "paid to": "debit",
    "sent to": "debit",
    "mobile recharged": "debit",
    "fastag recharge for": "debit",
    "received from": "credit",
}
ACCOUNT_LABELS = {"debited from": "debit", "credited to": "credit"}

CATEGORIES = {
    "Food": ["restaurant", "food", "foods", "zomato", "swiggy", "cafe", "hotel", "dining"],
    "Transport": ["uber", "ola", "metro", "bus", "taxi", "petrol", "fuel", "rapido", "fastag"],
    "Entertainment": ["movie", "cinema", "netflix", "spotify", "bookmyshow"],
    "Utilities": ["electricity", "water", "gas", "internet", "mobile", "recharge", "bill",
                  "prepaid", "postpaid", "tax", "passport", "government"],
    "Shopping": ["amazon", "flipkart", "mall", "store", "shop", "myntra"],
}


@dataclass
class Line:
    text: str
    top: int
    bottom: int


def empty_transaction():
    return {
        "name": "", "amount": "", "payment_type": "", "payee_type": "Other",
        "date": "", "time": "", "utr": "",
        "status": "",  # "failed" or "pending"; blank when it went through or could not be told
    }


def read_receipt(image):
    colour = prepare(image)
    image = colour.convert("L")
    lines = read_lines(image)
    text = "\n".join(line.text for line in lines)
    details = empty_transaction()

    payee_line, payee_type = find_label(lines, PAYEE_LABELS)
    account_line, account_type = find_label(lines, ACCOUNT_LABELS)
    details["payment_type"] = payee_type or account_type or payment_type_from_text(text)

    payee_amount = read_row_amount(image, payee_line)
    account_amount = read_row_amount(image, account_line)
    details["amount"] = choose_amount(payee_amount, account_amount, text)

    if payee_line:
        left_edge = payee_amount.left if payee_amount else int(WORK_WIDTH * 0.8)
        details["name"] = read_name(colour, payee_line, left_edge)

    when = parse_datetime(text) or read_header_datetime(image, payee_line)
    if when:
        details["date"], details["time"] = when.strftime("%Y-%m-%d"), when.strftime("%H:%M")

    details["payee_type"] = categorise(f"{details['name']} {payee_line.text if payee_line else ''}")
    details["utr"] = find_utr(text)
    details["status"] = find_status(text)
    return details


# ── Image and text ────────────────────────────────────────────────────────────

def prepare(image):
    """Return an upright RGB image at a standard width."""
    image = ImageOps.exif_transpose(image).convert("RGB")
    height = round(image.height * WORK_WIDTH / image.width)
    return image.resize((WORK_WIDTH, height), Image.LANCZOS)


def dark_on_light(image):
    """Invert light text on a dark or coloured background: Tesseract prefers dark on white."""
    pixels = np.asarray(image).astype(int)
    background = np.median(pixels)
    if pixels.max() - background > background - pixels.min():
        image = ImageOps.invert(image)
    return ImageOps.autocontrast(image)


def flatten_background(image):
    """
    Turn any receipt into dark text on white.

    Each row's background is its median brightness, so coloured headers, dark
    mode and light mode all work in a single pass.
    """
    pixels = np.asarray(image).astype(int)
    contrast = np.abs(pixels - np.median(pixels, axis=1, keepdims=True))
    return Image.fromarray((255 - np.clip(contrast * 1.6, 0, 255)).astype("uint8"))


def read_lines(image, min_confidence=0):
    """Return the lines of text, skipping words Tesseract is less sure about than min_confidence (0-100)."""
    data = pytesseract.image_to_data(
        flatten_background(image), config="--oem 3 --psm 6", output_type=pytesseract.Output.DICT
    )
    groups = {}
    for i, word in enumerate(data["text"]):
        if word.strip() and float(data["conf"][i]) >= min_confidence:
            groups.setdefault((data["block_num"][i], data["par_num"][i], data["line_num"][i]), []).append(i)
    return [
        Line(
            " ".join(data["text"][i] for i in words),
            min(data["top"][i] for i in words),
            max(data["top"][i] + data["height"][i] for i in words),
        )
        for words in groups.values()
    ]


def find_label(lines, labels):
    """Find the line closest to one of the labels, allowing for OCR mistakes."""
    best_score, best = 0.75, (None, None)
    for line in lines:
        text = re.sub(r"[^a-z ]", "", line.text.lower()).strip()
        for label, payment_type in labels.items():
            score = SequenceMatcher(None, text, label).ratio()
            if score > best_score:
                best_score, best = score, (line, payment_type)
    return best


# ── Amount ────────────────────────────────────────────────────────────────────

@dataclass
class Amount:
    value: float
    left: int


def runs(mask, max_gap=0):
    """Return [start, end) ranges where mask is true, joining gaps up to max_gap."""
    result = []
    for i in np.flatnonzero(mask):
        if result and i - result[-1][1] <= max_gap:
            result[-1][1] = int(i) + 1
        else:
            result.append([int(i), int(i) + 1])
    return result


def ink(image):
    """Return a mask of text pixels: those far from the background brightness."""
    pixels = np.asarray(image).astype(int)
    distance = np.abs(pixels - np.median(pixels))
    return distance > max(60, distance.max() * 0.45)


def read_row_amount(image, label):
    """Read the amount at the right end of the first row below a label."""
    if label is None:
        return None
    x0, x1 = int(WORK_WIDTH * 0.62), int(WORK_WIDTH * 0.965)
    y0 = label.bottom + 4
    area = image.crop((x0, y0, x1, min(y0 + int(WORK_WIDTH * 0.2), image.height)))
    mask = ink(area)

    # The amount is the right-most group of symbols in the first row with text at the far right
    far_right = mask[:, int(mask.shape[1] * 0.8):].any(axis=1)
    rows = [r for r in runs(far_right, max_gap=4) if r[1] - r[0] >= 16]
    if not rows:
        return None
    top, bottom = rows[0]
    row = mask[top:bottom]
    groups = runs(row.any(axis=0), max_gap=22)
    if not groups:
        return None
    left, right = groups[-1]

    symbols = runs(row[:, left:right].any(axis=0))
    if len(symbols) < 2:
        return None
    digits_left = left + (symbols[0][1] + symbols[1][0]) // 2  # cut just after the rupee sign

    digits = area.crop((digits_left, max(0, top - 6), min(right + 6, area.width), bottom + 8))
    value = read_digits(digits)
    return None if value is None else Amount(value, x0 + left)


def read_digits(image):
    image = dark_on_light(image)
    image = ImageOps.expand(image, border=30, fill=255)
    text = pytesseract.image_to_string(
        image, config="--oem 3 --psm 7 -c tessedit_char_whitelist=0123456789,."
    ).strip()
    return parse_amount(text)


def parse_amount(text):
    """Parse Indian or western formatted amounts: 1,500  1,00,000  99.50"""
    if not re.fullmatch(r"(\d+|\d{1,3}(,\d{2,3})*,\d{3})(\.\d{1,2})?", text):
        return None
    value = float(text.replace(",", ""))
    return value if value > 0 else None


def format_amount(value):
    return str(int(value)) if value.is_integer() else f"{value:.2f}"


def choose_amount(payee, account, text):
    """
    Accept an amount only when the payee row and the account row agree.

    Tesseract can misread a digit (2,596 as 2,996), and a wrong amount is worse
    than a blank one. If neither row was found, look for "Rs" or "INR" instead.
    """
    if payee or account:
        agree = payee and account and payee.value == account.value
        return format_amount(payee.value) if agree else ""
    match = re.search(r"(?:₹|\bRs\.?|\bINR)\s*([\d,]+(?:\.\d{1,2})?)", text, re.I)
    value = parse_amount(match.group(1)) if match else None
    return format_amount(value) if value else ""  # blank is safer than a guess


# ── Name, date and category ───────────────────────────────────────────────────

# UPI ID, phone number, masked account, or a code such as a vehicle number
_CONTACT_LINE = re.compile(r"[\w.\-]{3,}@[a-z]{2,}|\+?\d{8,}|[X*]{4,}|^(?=(?:\D*\d){4})[A-Z0-9]{8,12}$")


def without_emoji(image):
    """Return a greyscale image with coloured areas blanked. Text is grey, emoji are not."""
    pixels = np.asarray(image).astype(int)
    coloured = (pixels.max(axis=2) - pixels.min(axis=2)) > 70
    mask = Image.fromarray((coloured * 255).astype("uint8"))
    # Fill holes inside emoji, then grow slightly to cover their soft edges
    mask = mask.filter(ImageFilter.MaxFilter(45)).filter(ImageFilter.MinFilter(45)).filter(ImageFilter.MaxFilter(5))
    grey = np.asarray(image.convert("L")).copy()
    grey[np.asarray(mask) > 0] = np.median(grey)
    return Image.fromarray(grey)


def read_name(image, label, right_edge):
    """Read the text between the profile picture and the amount, above the phone number or UPI ID."""
    y0 = label.bottom + 4
    area = image.crop((
        int(WORK_WIDTH * 0.19), y0, right_edge - 8, min(y0 + int(WORK_WIDTH * 0.32), image.height)
    ))
    return name_from_lines([line.text for line in read_lines(without_emoji(area), min_confidence=40)])


def name_from_lines(lines):
    """Join the lines of a name, stopping at the phone number, UPI ID or customer number below it."""
    name = []
    for i, line in enumerate(lines):
        line = line.replace(" ", "")
        following = lines[i + 1].replace(" ", "") if i + 1 < len(lines) else ""
        wrapped_upi_id = "@" in following and not _CONTACT_LINE.search(following)
        if _CONTACT_LINE.search(line) or line.startswith("+") or line.endswith("-") or wrapped_upi_id:
            break
        name.append(lines[i])
    return clean_name(" ".join(name))


def clean_name(text):
    text = re.sub(r"[^A-Za-z0-9\s&.'()\-]", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -.'&")


def payment_type_from_text(text):
    if re.search(r"\b(credited|received)\b", text, re.I):
        return "credit"
    return "debit" if re.search(r"\b(debited|paid|sent)\b", text, re.I) else ""


def read_header_datetime(image, label):
    """Take a second, enlarged look at the header for small or blurry screenshots."""
    if label is None or label.top < 60:
        return None
    header = image.crop((0, 0, WORK_WIDTH, label.top))
    for scale in (2, 1.5):
        enlarged = header.resize((int(header.width * scale), int(header.height * scale)), Image.LANCZOS)
        when = parse_datetime("\n".join(line.text for line in read_lines(enlarged)))
        if when:
            return when
    return None


_CLOCK = r"(?P<hour>\d{1,2})[:.](?P<minute>\d{2})\s*(?P<half>[ap])\.?m\b\.?"
_DAY = r"(?P<day>\d{1,2})\s*(?P<month>[a-z]{3})[a-z]*\.?,?\s*(?P<year>\d{4})"
_DATE_FORMATS = [
    re.compile(_CLOCK.replace(r"\b", "") + r"\s*on\s*" + _DAY, re.I),  # 07:40 PM on 06 Aug 2024
    re.compile(_DAY + r"\s*(?:,|at|\||-)?\s*" + _CLOCK, re.I),  # 14 Mar 2025, 6:42 pm
]


def parse_datetime(text):
    match = next((found for found in (pattern.search(text) for pattern in _DATE_FORMATS) if found), None)
    if not match:
        return None
    hour, minute, half, day, month, year = match.group("hour", "minute", "half", "day", "month", "year")
    # Round digits get confused in some fonts: "07:40 ... 2024" can be read as "67:40 ... 2624"
    if len(hour) == 2 and hour[0] in "689":
        hour = "0" + hour[1]
    if year[0] == "2" and year[1] in "689":
        year = "20" + year[2:]
    try:
        return datetime.strptime(f"{day} {month} {year} {hour}:{minute} {half}m", "%d %b %Y %I:%M %p")
    except ValueError:
        return None


# The 12-digit bank reference: "UTR: 1234..." in PhonePe, "UPI transaction ID" in Google Pay, "UPI Ref No" in Paytm
_UTR = re.compile(r"(?:\bUTR|\bUPI\s*(?:transaction|txn|ref(?:erence)?))[^\d\n]{0,12}\n?[^\d\n]{0,5}((?:\d ?){11}\d)(?!\d)", re.I)


_NOT_PAID = re.compile(r"(?:transaction|payment)\s*(?:is\s*|has\s*)?(?:(failed|declined|unsuccessful)|(pending|processing|in\s*progress))"
                       r"|(failed|declined)\s*(?:transaction|payment)", re.I)


def find_status(text):
    """Say when the receipt itself shows the payment did not go through."""
    match = _NOT_PAID.search(text)
    if not match:
        return ""
    return "pending" if match.group(2) else "failed"


def find_utr(text):
    match = _UTR.search(text)
    return match.group(1).replace(" ", "") if match else ""


def categorise(text):
    words = set(re.findall(r"[a-z]+", text.lower()))
    for category, keywords in CATEGORIES.items():
        if words.intersection(keywords):
            return category
    return "Other"
