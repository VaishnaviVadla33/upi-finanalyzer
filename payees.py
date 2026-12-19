"""Remember categories for each payee, and spot a payment that was already added."""
import re
import unicodedata
from collections import Counter
from datetime import datetime

import ledger

MAX_RULES = 300  # they share one Firestore document, which has a size limit
UTR_LENGTH = 12


# ── Categories that learn ─────────────────────────────────────────────────────

def payee_key(name):
    """Compare names without spaces, punctuation or capitals: "Meena  Tiffin" equals "MeenaTiffin"."""
    key = "".join(c for c in (name or "").casefold() if unicodedata.category(c)[0] not in "ZPSC")
    return "" if key == "unknown" else key


def set_rule(rules, name, category):
    """Return the rules with this payee's category set, or forgotten when category is None."""
    key = payee_key(name)
    rules = [rule for rule in rules or [] if rule.get("key") != key]
    if key and category:
        rules.append({"key": key, "name": name.strip(), "category": category})
    return rules[-MAX_RULES:]


def suggest_category(name, rules, history):
    """Return (category, reason). The person's own rule wins, then what they usually chose before."""
    key = payee_key(name)
    if not key:
        return None, None
    for rule in rules or []:
        if rule.get("key") == key and rule.get("category") in ledger.CATEGORIES:
            return rule["category"], "rule"
    # "Other" is what an entry gets when nobody chose, so it teaches nothing
    used = Counter(t["payee_type"] for t in history
                   if payee_key(t["name"]) == key and t["payee_type"] in ledger.CATEGORIES and t["payee_type"] != "Other")
    return (used.most_common(1)[0][0], "history") if used else (None, None)


# ── Duplicate payments ────────────────────────────────────────────────────────

def clean_utr(value):
    """Return the 12-digit UPI reference, "" when empty, or raise ValueError."""
    digits = re.sub(r"\s", "", str(value or ""))
    if digits and not re.fullmatch(rf"[0-9]{{{UTR_LENGTH}}}", digits):
        raise ValueError(f"The UTR number has {UTR_LENGTH} digits. Leave it empty if you are not sure.")
    return digits


def compare(new, old):
    """Return "same" when the UTR matches, "maybe" when the details do, or None."""
    # Moving money between your own accounts gives one UTR to both the money out and the money in
    if new["payment_type"] != old["payment_type"]:
        return None
    new_utr, old_utr = new.get("utr"), old.get("utr")
    if new_utr and new_utr == old_utr:
        return "same"
    if abs(new["amount"] - old["amount"]) >= 0.005 or new["date"] != old["date"]:
        return None
    if new_utr and old_utr:
        # Different numbers mean different payments, unless one or two digits were misread
        misread = sum(a != b for a, b in zip(new_utr, old_utr)) <= 2
        return "maybe" if misread and minutes_apart(new, old) <= 1 else None
    # A scanned payment is saved with the time PhonePe was opened, and the name in the QR can differ from the receipt
    # A quick check is saved at the same moment, often without a name
    scanned = bool(new.get("upi_id")) != bool(old.get("upi_id")) or not payee_key(new["name"]) or not payee_key(old["name"])
    if payee_key(new["name"]) == payee_key(old["name"]) or minutes_apart(new, old) <= (5 if scanned else 1):
        return "maybe"
    return None


def minutes_apart(a, b):
    try:
        gap = datetime.strptime(a["time"], "%H:%M") - datetime.strptime(b["time"], "%H:%M")
    except (TypeError, ValueError):
        return 24 * 60
    return abs(gap.total_seconds()) / 60


def find_duplicate(entry, others):
    """Return (certainty, matching entry), preferring a UTR match, or None."""
    maybe = None
    for other in others:
        certainty = compare(entry, other)
        if certainty == "same":
            return certainty, other
        if certainty and not maybe:
            maybe = certainty, other
    return maybe
