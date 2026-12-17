"""Turn saved transactions into the numbers shown in the passbook."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
CATEGORIES = ["Food", "Transport", "Shopping", "Entertainment", "Utilities", "Other"]


def to_ist(value):
    """Firestore returns UTC times, so convert before taking a day or month."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)


def clean_transaction(doc_id, data, payment_type):
    """Return one transaction in the shape the pages use."""
    when = to_ist(data.get("date")) or to_ist(data.get("created_at"))
    category = data.get("payee_type") or "Other"
    return {
        "id": doc_id,
        "name": data.get("name") or "Unknown",
        "amount": float(data.get("amount") or 0),
        "payment_type": payment_type,
        "payee_type": "Utilities" if category == "Bills" else category,  # the old bulk page used "Bills"
        "date": when.strftime("%Y-%m-%d") if when else "",
        "time": data.get("time") or (when.strftime("%H:%M") if when else ""),
        "utr": data.get("utr") or "",
    }


def oldest_first(transactions):
    return sorted(transactions, key=lambda t: (t["date"], t["time"]))


def with_balance(transactions):
    """Add the running balance after each entry, oldest first."""
    balance, result = 0, []
    for transaction in oldest_first(transactions):
        balance += signed(transaction)
        result.append(dict(transaction, balance=round(balance, 2)))
    return result


def signed(transaction):
    return transaction["amount"] if transaction["payment_type"] == "credit" else -transaction["amount"]


def last_months(now, count):
    """Return month keys such as 2026-12, oldest first."""
    year, month, keys = now.year, now.month, []
    for _ in range(count):
        keys.append(f"{year}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return keys[::-1]


def summarise(transactions, now=None, months=6, recent=8):
    now = now or datetime.now(IST)
    totals = defaultdict(lambda: {"in": 0.0, "out": 0.0})
    categories = defaultdict(lambda: defaultdict(float))
    for t in transactions:
        month = t["date"][:7]
        if t["payment_type"] == "credit":
            totals[month]["in"] += t["amount"]
        else:
            totals[month]["out"] += t["amount"]
            categories[month][t["payee_type"]] += t["amount"]

    keys = last_months(now, months)
    entries = with_balance(transactions)
    return {
        "balance": entries[-1]["balance"] if entries else 0,
        "total_income": round(sum(m["in"] for m in totals.values()), 2),
        "total_expenses": round(sum(m["out"] for m in totals.values()), 2),
        "transaction_count": len(transactions),
        "months": [dict(month=key, **totals[key]) for key in keys],
        "month_categories": dict(sorted(categories[keys[-1]].items(), key=lambda item: -item[1])),
        "recent_transactions": entries[-recent:][::-1],
    }


def check_goals(transactions, settings, now=None):
    """Return (savings progress or None, limits that have been reached, whether money came in this month)."""
    now = now or datetime.now(IST)
    starts = {
        "daily": now, "weekly": now - timedelta(days=now.weekday()),
        "monthly": now.replace(day=1), "yearly": now.replace(month=1, day=1),
    }
    today = now.strftime("%Y-%m-%d")

    def total(kind, period, category="all"):
        start = starts.get(period, starts["monthly"]).strftime("%Y-%m-%d")
        return round(sum(
            t["amount"] for t in transactions
            if t["payment_type"] == kind and start <= t["date"] <= today and category in ("all", t["payee_type"])
        ), 2)

    income, expenses = total("credit", "monthly"), total("debit", "monthly")
    goal, progress = settings.get("savings_goal") or {}, None
    target = goal.get("monthly_target") or 0
    if goal.get("enabled") and target > 0 and income > 0:
        kept = round(income - expenses, 2)
        progress = {
            "target": target, "current": kept, "income": income, "expenses": expenses,
            "percentage": kept / target * 100, "remaining": max(target - kept, 0),
            "status": "achieved" if kept >= target else "negative" if kept < 0 else "in_progress",
        }

    reached = []
    for alert in settings.get("spending_alerts") or []:
        limit, period = alert.get("limit") or 0, alert.get("type", "monthly")
        category = alert.get("category", "all")
        category = "Utilities" if category == "Bills" else category
        spent = total("debit", period, category)
        if alert.get("enabled", True) and limit > 0 and spent >= limit and alert.get("transaction_type", "debit") == "debit":
            reached.append({
                "id": alert.get("id"), "name": alert.get("name", "Limit"), "type": period, "limit": limit,
                "current": spent, "category": category, "transaction_type": "debit", "percentage": spent / limit * 100,
            })
    return progress, reached, income > 0
