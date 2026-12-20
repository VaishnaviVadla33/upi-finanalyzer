"""Turn saved transactions into the numbers the pages show."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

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
        "upi_id": data.get("upi_id") or "",
        "after_balance": data.get("after_balance") or "",
    }


def oldest_first(transactions):
    return sorted(transactions, key=lambda t: (t["date"], t["time"]))


def with_balance(transactions, real=None, moves=()):
    """
    Add the running balance after each entry, oldest first.

    real is the amount the person said was in their account at a moment ({"amount", "at"}). Then balances count on from
    it, and entries up to that moment get None: payments that were never added make any earlier balance a guess.
    moves (from savings_moves) change the balance too, but are not returned as entries.
    """
    balance, result = 0, []
    for transaction in oldest_first([*transactions, *moves]):
        balance += signed(transaction)
        result.append(dict(transaction, balance=round(balance, 2)))
    if real:
        offset = real["amount"] - balance_at(result, real["at"])
        for row in result:
            row["balance"] = round(row["balance"] + offset, 2) if moment(row) > real["at"] else None
    for row in result:
        if row["balance"] is not None and row["balance"] < 0:
            row["balance"] = None  # an account cannot hold less than nothing: money that came in was not added
    return [row for row in result if "kind" not in row]


def savings_moves(settings):
    """Money moved to savings ("in") or taken back ("out"), oldest first, shaped so balances can treat it like entries."""
    moves = [dict(move, payment_type="debit" if move["kind"] == "in" else "credit")
             for move in (settings or {}).get("savings_moves") or []]
    return oldest_first(moves)


def moved(moves, period=""):
    """Moved to savings minus taken out, for dates that start with period, such as "2026-12" or "2026-"."""
    return round(sum(-signed(move) for move in moves if move["date"].startswith(period)), 2)


def moment(transaction):
    """"2026-12-18 14:05", to compare an entry with the time a real balance was given."""
    when = f"{transaction['date']} {transaction['time'] or '00:00'}"
    # Entries have no seconds. A scanned payment remembers the balance it came after, for when both are in one minute
    after = transaction.get("after_balance") or ""
    return after + "1" if after.startswith(when) else when


def balance_at(rows, at):
    """The balance at that moment (rows with a running balance, before any real balance is applied)."""
    return next((row["balance"] for row in reversed(rows) if moment(row) <= at), 0)


def account(transactions, real, moves=()):
    """What is in the account now, from the real balance the person gave and the entries since then."""
    if not real:
        return None
    since = [t for t in transactions if moment(t) > real["at"]]
    added = sum(t["amount"] for t in since if t["payment_type"] == "credit")
    spent = sum(t["amount"] for t in since if t["payment_type"] == "debit")
    saved = moved([move for move in moves if moment(move) > real["at"]])
    before = sum(signed(t) for t in [*transactions, *moves] if moment(t) <= real["at"])
    changes = [*since, *(move for move in moves if moment(move) > real["at"])]
    largest = sorted(changes, key=lambda t: t["amount"], reverse=True)[:6]  # small new payments must not hide a big one
    return {"amount": real["amount"], "at": real["at"], "now": round(real["amount"] + added - spent - saved, 2), "saved": saved,
            "added": round(added, 2), "spent": round(spent, 2),
            # Above zero: money left the account that is not in the entries. Adding an old receipt makes it smaller.
            "missing": round(before - real["amount"], 2),
            # What made the balance change most, newest first, so a surprising total can be checked
            "change_count": len(changes),
            "changes": [{"name": t.get("name") or ("Moved to savings" if t["kind"] == "in" else "Taken out of savings"),
                         "amount": signed(t), "date": t["date"], "time": t["time"]} for t in oldest_first(largest)[::-1]]}


def available(transactions, settings):
    """The most that can be paid or saved now: the real account, or else what the entries add up to. None if neither is known."""
    moves = savings_moves(settings)
    in_account = account(transactions, real_balance(settings), moves)
    if in_account:
        return in_account["now"]
    if any(t["payment_type"] == "credit" for t in transactions):
        return round(sum(signed(t) for t in transactions) - moved(moves), 2)
    return None  # only payments were added, so nothing says how much money there is


def real_balance(settings):
    real = (settings or {}).get("real_balance")
    return real if isinstance(real, dict) and isinstance(real.get("amount"), (int, float)) and real.get("at") else None


def signed(transaction):
    return transaction["amount"] if transaction["payment_type"] == "credit" else -transaction["amount"]


def last_months(now, count):
    """Return month keys such as 2026-12, oldest first."""
    year, month, keys = now.year, now.month, []
    for _ in range(count):
        keys.append(f"{year}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return keys[::-1]


def summarise(transactions, now=None, months=6, recent=8, real=None, moves=()):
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
    entries = with_balance(transactions, real, moves)
    return {
        "balance": round(sum(signed(t) for t in transactions) - moved(moves), 2),
        "account": account(transactions, real, moves),
        "total_income": round(sum(m["in"] for m in totals.values()), 2),
        "total_expenses": round(sum(m["out"] for m in totals.values()), 2),
        "transaction_count": len(transactions),
        "months": [dict(month=key, **totals[key]) for key in keys],
        "month_categories": dict(sorted(categories[keys[-1]].items(), key=lambda item: -item[1])),
        "recent_transactions": entries[-recent:][::-1],
    }


def usual_month(transactions, now):
    """Return what this person spends in a normal month, or None before there is one whole month to learn from."""
    dates = [t["date"] for t in transactions if t["date"]]
    if not dates:
        return None
    first, this_month, spent = min(dates), now.strftime("%Y-%m"), defaultdict(float)
    for t in transactions:
        month = t["date"][:7]
        whole = month > first[:7] or first[8:] <= "05"  # entries that start mid-month would look like a cheap month
        if t["payment_type"] == "debit" and month < this_month and whole:
            spent[month] += t["amount"]
    return round(median(spent[month] for month in sorted(spent)[-3:]), 2) if spent else None


def month_money(transactions, settings, now):
    """
    Work out what this month's spending can be compared with. Many people only add payments they make, so:
      "own"     an amount they typed in
      "income"  money that came in, when it is large enough to be their income and not a friend paying them back
      "usual"   no idea of their money, so compare with what they normally spend
      None      nothing to compare with yet
    """
    start, today = now.strftime("%Y-%m-01"), now.strftime("%Y-%m-%d")
    income = spent = 0
    for t in transactions:
        if start <= t["date"] <= today:
            if t["payment_type"] == "credit":
                income += t["amount"]
            else:
                spent += t["amount"]
    usual, own = usual_month(transactions, now), float(settings.get("monthly_money") or 0)
    if own:
        amount, source = own, "own"
    elif income and income >= max(spent, usual or 0) / 2:
        amount, source = income, "income"
    else:
        amount, source = usual or 0, "usual" if usual else None
    return {"amount": round(amount, 2), "source": source, "spent": round(spent, 2), "usual": usual}


def limits_in_use(transactions, settings, now):
    """Return every limit that is switched on, with how much of it is used."""
    starts = {
        "daily": now, "weekly": now - timedelta(days=now.weekday()),
        "monthly": now.replace(day=1), "yearly": now.replace(month=1, day=1),
    }
    today, limits = now.strftime("%Y-%m-%d"), []
    for alert in settings.get("spending_alerts") or []:
        limit, period = alert.get("limit") or 0, alert.get("type", "monthly")
        category = alert.get("category", "all")
        category = "Utilities" if category == "Bills" else category
        if not alert.get("enabled", True) or limit <= 0 or alert.get("transaction_type", "debit") != "debit":
            continue
        start = starts.get(period, starts["monthly"]).strftime("%Y-%m-%d")
        spent = round(sum(t["amount"] for t in transactions if t["payment_type"] == "debit"
                          and start <= t["date"] <= today and category in ("all", t["payee_type"])), 2)
        limits.append({
            "id": alert.get("id"), "name": alert.get("name", "Limit"), "type": period, "limit": limit, "start": start,
            "current": spent, "category": category, "transaction_type": "debit", "percentage": spent / limit * 100,
        })
    return limits


def check_goals(transactions, settings, now=None):
    """Return (savings progress or None, limits that have been reached, whether this month's money is known)."""
    now = now or datetime.now(IST)
    money, progress = month_money(transactions, settings, now), None
    known = money["source"] in ("own", "income")
    goal = settings.get("savings_goal") or {}
    target = goal.get("monthly_target") or 0
    moves = savings_moves(settings)
    put_away = moved(moves, now.strftime("%Y-%m"))
    if goal.get("enabled") and target > 0:
        # Only money that was moved is saved. What is left of this month's money could still be moved
        can_save, most = None, available(transactions, settings)
        if known:
            can_save = money["amount"] - money["spent"] - put_away
        if most is not None:
            # Payments can be missing from the entries, so never offer more than the account holds
            can_save = most if can_save is None else min(can_save, most)
        progress = {
            "can_save": None if can_save is None else round(max(0, can_save), 2),
            "target": target, "current": put_away, "income": money["amount"], "expenses": money["spent"],
            "percentage": put_away / target * 100, "remaining": round(max(target - put_away, 0), 2),
            "status": "achieved" if put_away >= target else "negative" if put_away < 0 else "in_progress",
        }
    reached = [limit for limit in limits_in_use(transactions, settings, now) if limit["current"] >= limit["limit"]]
    return progress, reached, known
