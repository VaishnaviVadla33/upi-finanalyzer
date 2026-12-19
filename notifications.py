"""Decide when spending deserves a notification. Nothing here sends anything."""
from datetime import datetime

import ledger

DEFAULTS = {"limits": True, "savings": True, "unusual": True, "groups": True, "email": False}
NEAR = 80            # percent of a limit
UNUSUAL = 1.25       # times a usual month
KEEP_ITEMS, KEEP_KEYS = 50, 400
PERIODS = {"daily": "today", "weekly": "this week", "monthly": "this month", "yearly": "this year"}


def rupees(value):
    """Write an amount the Indian way: 123456 becomes ₹1,23,456."""
    digits = f"{abs(value):.0f}"
    head, tail = digits[:-3], digits[-3:]
    while head:
        head, tail = head[:-2], f"{head[-2:]},{tail}"
    return f"₹{tail}"


def rupees_exact(value):
    """Like rupees, but with paise when there are any: a person's share must not be rounded."""
    paise = round(abs(value) * 100)
    return rupees(paise // 100) + (f".{paise % 100:02d}" if paise % 100 else "")


def preferences(settings):
    saved = settings.get("notify") or {}
    return {key: bool(saved.get(key, default)) for key, default in DEFAULTS.items()}


def find_alerts(transactions, settings, now=None):
    """
    Return everything worth telling this person right now.

    Each alert has a key naming the limit and the period, so the same one is sent once a day, week, month or year.
    """
    now = now or datetime.now(ledger.IST)
    wanted, alerts = preferences(settings), []
    month, month_name = now.strftime("%Y-%m"), now.strftime("%B")

    def add(key, title, text, url):
        alerts.append({"key": key, "title": " ".join(title.split()), "text": text, "url": url})

    if wanted["limits"]:
        for limit in ledger.limits_in_use(transactions, settings, now):
            if limit["percentage"] < NEAR:
                continue
            full = limit["percentage"] >= 100
            add(f"limit:{limit['id']}:{limit['start']}:{'full' if full else 'near'}",
                f"{limit['name']}: {'limit reached' if full else 'close to the limit'}",
                f"{rupees(limit['current'])} spent {PERIODS.get(limit['type'], 'this month')}. "
                f"The limit is {rupees(limit['limit'])}.", "/settings#alerts")

    money = ledger.month_money(transactions, settings, now)
    spent, amount = money["spent"], money["amount"]
    over = False
    if wanted["savings"] and money["source"] in ("own", "income"):
        goal = settings.get("savings_goal") or {}
        target = float(goal.get("monthly_target") or 0) if goal.get("enabled") else 0
        amount += max(0, -ledger.moved(ledger.savings_moves(settings), month))  # taken out of savings to spend
        over = spent > amount
        if over:
            add(f"over:{month}", "You have spent more than this month's money",
                f"{rupees(spent)} spent in {month_name}, out of {rupees(amount)}. Nothing is left to save.", "/plan")
        elif target and spent > amount - target:
            add(f"goal:{month}", "You are spending your savings",
                f"{rupees(spent)} spent in {month_name}. {rupees(amount - spent)} is left, and your goal was to keep {rupees(target)}.", "/plan")
    if wanted["unusual"] and not over and money["usual"] and spent >= money["usual"] * UNUSUAL:
        add(f"unusual:{month}", "You are spending more than usual",
            f"{rupees(spent)} spent in {month_name} so far. A usual month is about {rupees(money['usual'])}.", "/analytics")
    return alerts


def add_new(alerts, saved, now=None):
    """Return (alerts not sent before, what to store). saved is the stored document, or {}."""
    now = now or datetime.now(ledger.IST)
    sent = saved.get("sent") or []
    new = [dict(alert, at=now.isoformat(timespec="minutes"), read=False) for alert in alerts if alert["key"] not in sent]
    return new, {
        "items": (new + (saved.get("items") or []))[:KEEP_ITEMS],
        "sent": (sent + [alert["key"] for alert in new])[-KEEP_KEYS:],
    }
