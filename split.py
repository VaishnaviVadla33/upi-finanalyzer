"""
Shared group expenses: who owes whom. Nothing here reads or saves anything.

Sums are done in paise (whole numbers), so shares always add up to exactly the amount paid.
A repayment is stored like an expense paid by one person for one other person, so the same sums settle it.
"""
from datetime import datetime, timedelta

import ledger

WAYS = ("equal", "amounts", "parts")
MOST = 10_000_000  # rupees in one expense
MAX_PEOPLE = 50
GUEST = "guest:"   # someone added by name only, without an account


def paise(value):
    """Turn rupees into paise. Raises ValueError for text, negative numbers and NaN."""
    try:
        amount = round(float(value) * 100)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Enter a valid amount.")
    if not 0 <= amount <= MOST * 100:
        raise ValueError("Enter a valid amount.")
    return amount


def divide(total, parts):
    """Divide paise by parts. The few paise left over go one each to the first people. group.html does the same."""
    whole = sum(parts)
    shares = [total * part // whole for part in parts]
    left = total - sum(shares)
    for i, part in enumerate(parts):
        if left and part:
            shares[i] += 1
            left -= 1
    return shares


def make_split(amount, way, people, allowed):
    """Return [{email, amount, part}] for an expense. people is [{email, value}] as typed on the page."""
    if way not in WAYS:
        raise ValueError("Choose how to split it.")
    if not isinstance(people, list) or not 0 < len(people) <= MAX_PEOPLE or not all(isinstance(p, dict) for p in people):
        raise ValueError("Choose at least one person.")
    emails = [p.get("email") for p in people]
    if not all(isinstance(e, str) for e in emails) or len(set(emails)) != len(emails) or any(e not in allowed for e in emails):
        raise ValueError("Someone in this split is not in the group.")
    total = paise(amount)
    if way == "amounts":
        shares = [paise(p.get("value") or 0) for p in people]
        if sum(shares) != total:
            raise ValueError("The shares must add up to the full amount.")
        parts = [None] * len(people)
    else:
        try:
            parts = [1 if way == "equal" else int(p.get("value") or 0) for p in people]
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Parts must be whole numbers.")
        if any(not 0 <= part <= 100 for part in parts) or not sum(parts):
            raise ValueError("Parts must be whole numbers up to 100.")
        shares = divide(total, parts)
    return [{"email": email, "amount": share / 100, "part": part} for email, share, part in zip(emails, shares, parts) if share or part]


def clean_day(value):
    """Return the date as text. Tomorrow is allowed, because phones can be in another time zone."""
    try:
        day = datetime.strptime(str(value), "%Y-%m-%d")
    except ValueError:
        raise ValueError("Choose a valid date.")
    if day.year < 2000 or day.date() > (datetime.now(ledger.IST) + timedelta(days=1)).date():
        raise ValueError("The date cannot be in the future.")
    return day.strftime("%Y-%m-%d")


def clean_expense(data, allowed):
    """Check an expense typed by a member. Raises ValueError with a message for the page."""
    name = " ".join(str(data.get("name") or "").split())[:120]
    if not name:
        raise ValueError("Type what it was for.")
    if paise(data.get("amount")) < 1:
        raise ValueError("Enter the amount.")
    if data.get("paid_by") not in allowed:
        raise ValueError("Choose who paid.")
    category = data.get("category")
    return {
        "kind": "expense", "name": name, "amount": paise(data["amount"]) / 100, "paid_by": data["paid_by"],
        "category": category if category in ledger.CATEGORIES else "Other", "date": clean_day(data.get("date")),
        "split_by": data.get("split_by"), "split": make_split(data["amount"], data.get("split_by"), data.get("people"), allowed),
    }


def clean_repayment(data, allowed):
    """Check a "paid back" record."""
    giver, receiver = data.get("from"), data.get("to")
    if giver not in allowed or receiver not in allowed or giver == receiver:
        raise ValueError("Choose who paid whom.")
    if paise(data.get("amount")) < 1:
        raise ValueError("Enter the amount.")
    amount = paise(data["amount"]) / 100
    return {"kind": "repaid", "name": "Paid back", "amount": amount, "paid_by": giver, "category": "Other",
            "date": clean_day(data.get("date")), "split_by": "amounts", "split": [{"email": receiver, "amount": amount, "part": None}]}


def balances(expenses):
    """Return {email: paise}. Above zero: the group owes them. Below zero: they owe. All of them add up to zero."""
    totals = {}
    for expense in expenses:
        # Use the shares for both sides, so one damaged record can never make money appear
        for share in expense.get("split") or []:
            amount = paise(share["amount"])
            totals[expense["paid_by"]] = totals.get(expense["paid_by"], 0) + amount
            totals[share["email"]] = totals.get(share["email"], 0) - amount
    return totals


def repayments(totals):
    """The payments that settle everything, largest first: at most one less than the number of people."""
    owing = sorted([[-amount, email] for email, amount in totals.items() if amount < 0], key=lambda p: (-p[0], p[1]))
    owed = sorted([[amount, email] for email, amount in totals.items() if amount > 0], key=lambda p: (-p[0], p[1]))
    # People whose amounts match exactly can settle with one payment
    result = []
    for debt in owing:
        match = next((credit for credit in owed if credit[0] == debt[0]), None)
        if match and debt[0]:
            result.append({"from": debt[1], "to": match[1], "amount": debt[0] / 100})
            debt[0] = match[0] = 0
    owing, owed = [d for d in owing if d[0]], [c for c in owed if c[0]]
    while owing and owed:
        amount = min(owing[0][0], owed[0][0])
        result.append({"from": owing[0][1], "to": owed[0][1], "amount": amount / 100})
        owing[0][0] -= amount
        owed[0][0] -= amount
        owing = sorted([d for d in owing if d[0]], key=lambda p: (-p[0], p[1]))
        owed = sorted([c for c in owed if c[0]], key=lambda p: (-p[0], p[1]))
    return sorted(result, key=lambda r: -r["amount"])


def replace_person(expense, old, new):
    """Move one person's part of an expense to someone else. Used when a guest gets an account."""
    changed = dict(expense, paid_by=new if expense["paid_by"] == old else expense["paid_by"])
    shares = {}
    for share in expense.get("split") or []:
        email = new if share["email"] == old else share["email"]
        if email in shares:
            before = shares[email]
            part = before["part"] + share["part"] if before.get("part") and share.get("part") else None
            shares[email] = {"email": email, "amount": (paise(before["amount"]) + paise(share["amount"])) / 100, "part": part}
        else:
            shares[email] = dict(share, email=email)
    if len(shares) < len(expense.get("split") or []):
        changed["split_by"] = "amounts"  # one person now has two shares, so it is no longer equal
    return dict(changed, split=list(shares.values()))
