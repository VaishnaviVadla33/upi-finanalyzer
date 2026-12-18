"""
Money the person says they moved to savings, or took back out.

Moves are kept apart from entries (in "savings_moves" of user_settings), so spending, categories, limits and the money
map never count them. Only the account balance and the savings goal do. Where the money went is not asked.
"""
import math
import secrets
from datetime import datetime

import ledger

MAX_MOVES = 2000  # they share one Firestore document, which has a size limit


def new_move(data, settings, now=None):
    """Check a move from the browser. Raises ValueError with a message that is safe to show."""
    now = now or datetime.now(ledger.IST)
    kind = data.get("kind")
    if kind not in ("in", "out"):
        raise ValueError("Choose to move money to savings or take it out.")
    try:
        amount = round(float(str(data.get("amount") or "").replace(",", "")), 2)
    except ValueError:
        amount = 0
    if not math.isfinite(amount) or not 0 < amount < 1e9:
        raise ValueError("Enter an amount above zero.")
    today = now.strftime("%Y-%m-%d")
    try:
        day = datetime.strptime(str(data.get("date") or today), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("Enter the date you moved the money.")
    if not "2000-01-01" <= day <= today:
        raise ValueError("The date cannot be in the future.")
    moves = ledger.savings_moves(settings)
    if len(moves) >= MAX_MOVES:
        raise ValueError("Your savings list is full.")
    saved = ledger.moved(moves)
    if kind == "out" and amount > saved:
        raise ValueError(f"You have ₹{saved:,.0f} in savings, so you cannot take out more than that.")
    clock = "00:00"  # the time of a past day is not known
    if day == today:
        # A move made now comes after the last real balance, even in the same instant, or it would look already included
        clock, real = now.strftime("%H:%M:%S.%f"), ledger.real_balance(settings)
        if real and real["at"].startswith(today) and clock <= real["at"][11:]:
            clock = real["at"][11:] + "1"
    return {"id": secrets.token_hex(6), "kind": kind, "amount": amount, "date": day, "time": clock}


def without(moves, move_id):
    """Return the moves with one undone, or raise ValueError."""
    left = [move for move in moves if move["id"] != move_id]
    if len(left) == len(moves):
        raise ValueError("That was already undone.")
    if ledger.moved(left) < 0:
        raise ValueError("Some of this money was taken out later. Undo that first.")
    return left


def stored(moves):
    return [{key: move[key] for key in ("id", "kind", "amount", "date", "time")} for move in moves]


def summary(settings, now=None):
    """Return the totals for this month, this year and since the start, with every month that had a move."""
    now = now or datetime.now(ledger.IST)
    moves, months = ledger.savings_moves(settings), {}
    for move in moves:
        month = months.setdefault(move["date"][:7], {"month": move["date"][:7], "in": 0, "out": 0})
        month[move["kind"]] = round(month[move["kind"]] + move["amount"], 2)
    goal = settings.get("savings_goal") or {}
    target = float(goal.get("monthly_target") or 0) if goal.get("enabled") else 0
    return {
        "total": ledger.moved(moves),
        "put": round(sum(m["in"] for m in months.values()), 2),
        "taken": round(sum(m["out"] for m in months.values()), 2),
        "month": ledger.moved(moves, now.strftime("%Y-%m")),
        "year": ledger.moved(moves, now.strftime("%Y-")), "year_target": target * 12,
        "months": [months[key] for key in sorted(months, reverse=True)],
        "moves": [{key: move[key] for key in ("id", "kind", "amount", "date")} for move in reversed(moves)][:50],
    }
