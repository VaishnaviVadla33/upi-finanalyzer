"""Measure receipt extraction accuracy on labelled screenshots.

Usage: python tools/evaluate_receipts.py [--method auto|layout|neural|both] [--batch new] [--split dev|test] [--scale 0.75] [--quality 40] [--verbose]

Reads samples/expected.json and the images beside it. They are real payments,
so the samples folder is never committed.
"""
import argparse
import contextlib
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
sys.path.insert(0, str(ROOT))
with contextlib.redirect_stdout(io.StringIO()):
    import app  # noqa: E402, F401  (loads every feature)
    from features.receipts import METHODS, extract_transaction_details

# The samples are private, so they are never sent to the cloud method
LOCAL_METHODS = [method for method in METHODS if method != "gemini"]

FIELDS = ["amount", "name", "payment_type", "date", "time"]


def simplify(field, value):
    if field == "amount":
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if field == "name":  # ignore case, spacing, punctuation and emoji
        return re.sub(r"[^a-z0-9]", "", str(value).lower())
    return value


def load(path, scale, quality):
    image = Image.open(path).convert("RGB")
    if scale != 1:
        image = image.resize((int(image.width * scale), int(image.height * scale)), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality) if quality else image.save(buffer, "PNG")
    buffer.seek(0)
    return SimpleNamespace(stream=buffer)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["dev", "test"], help="dev: used for tuning, test: held out")
    parser.add_argument("--method", choices=LOCAL_METHODS, default="auto")
    parser.add_argument("--batch", help="only images with this batch name in expected.json")
    parser.add_argument("--scale", type=float, default=1)
    parser.add_argument("--quality", type=int)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    expected = json.loads((ROOT / "samples/expected.json").read_text(encoding="utf8"))
    items = sorted(expected.items())
    if args.batch:
        items = [item for item in items if item[1].get("batch") == args.batch]
    if args.split:
        items = items[0 if args.split == "dev" else 1::2]

    correct, all_correct, blank, spaced, started = dict.fromkeys(FIELDS, 0), 0, 0, 0, time.time()
    for filename, truth in items:
        with contextlib.redirect_stdout(io.StringIO()):
            found = extract_transaction_details(load(ROOT / "samples" / filename, args.scale, args.quality), args.method)
        wrong = [f for f in FIELDS if simplify(f, found.get(f)) != simplify(f, truth[f])]
        for field in FIELDS:
            correct[field] += field not in wrong
        all_correct += not wrong
        spaced += str(found.get("name")).lower().split() == truth["name"].lower().split()
        blank += found.get("amount") in ("", None)
        if args.verbose and wrong:
            print(filename, {f: (found.get(f), truth[f]) for f in wrong})

    total = len(items)
    for field in FIELDS:
        print(f"{field:13} {correct[field]:2}/{total}  {correct[field] / total:.0%}")
    print(f"{'all fields':13} {all_correct:2}/{total}  {all_correct / total:.0%}")
    print(f"{'name + spaces':13} {spaced:2}/{total}  {spaced / total:.0%}")
    print(f"amount left blank: {blank}   {(time.time() - started) / total:.2f}s per image")


if __name__ == "__main__":
    main()
