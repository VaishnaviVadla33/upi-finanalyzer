"""Bills and safe to spend: find payments that repeat, and work out what is safe to spend today."""
import calendar
import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import mean, median

from flask import jsonify, render_template, request, session

from features.entries import payee_key
from features.limits_and_notifications import check_alerts
from shared.server import app, db, load_settings, load_transactions, login_required, user_settings_collection
from shared import ledger


# ═══ Finding bills and the forecast ══════════════════════════════════════════════════════════════════════════════

RECENT = 6             # look at this many latest payments, so an old pattern does not hide a new one
STILL_EXPECTED = 10    # days after the due date that money is still set aside for a bill
PACE_DAYS = 30
MIN_PACE_DAYS = 14     # with less history than this, a forecast would be a guess


# ── Payments that repeat ──────────────────────────────────────────────────────
class Cycle:
    """A gap between payments: a number of days, or calendar months."""

    def __init__(self, label, days=0, months=0, slack=1):
        self.label, self.days, self.months, self.slack = label, days, months, slack
        self.length = days or months * 30.44

    def after(self, day, times=1):
        return add_months(day, self.months * times) if self.months else day + timedelta(days=self.days * times)

    def error(self, days):
        """Return the average number of days payments were away from this cycle, or None if they do not follow it."""
        errors, missing = [], 0
        for earlier, later in zip(days, days[1:]):
            # A bill nobody added leaves a double gap. Allow one, but not for short cycles, where it fits anything
            times = 2 if self.length >= 28 and (later - earlier).days > self.length * 1.5 else 1
            missing += times - 1
            errors.append(abs((later - self.after(earlier, times)).days))
        return None if missing > 1 or max(errors) > self.slack else mean(errors)


# On a tie the first one wins
CYCLES = [
    Cycle("month", months=1, slack=4), Cycle("28 days", days=28, slack=2), Cycle("week", days=7), Cycle("2 weeks", days=14),
    Cycle("56 days", days=56, slack=2), Cycle("84 days", days=84, slack=3), Cycle("2 months", months=2, slack=4),
    Cycle("3 months", months=3, slack=5),
]


def add_months(day, count):
    month = day.month - 1 + count
    year, month = day.year + month // 12, month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def find_bills(transactions, today):
    """Return the payments that repeat, soonest first."""
    by_payee = defaultdict(list)
    for t in ledger.oldest_first(transactions):
        if t["payment_type"] == "debit" and t["date"] and payee_key(t["name"]):
            by_payee[payee_key(t["name"])].append(t)

    bills = []
    for key, payments in by_payee.items():
        # A friend may get the same rent share monthly and other amounts in between, so also try each amount alone
        groups = [(key, payments)]
        if not read_pattern(payments, today):
            by_amount = defaultdict(list)
            for t in payments:
                by_amount[t["amount"]].append(t)
            groups = [(f"{key}:{amount:g}", same) for amount, same in by_amount.items() if len(same) < len(payments)]
        for bill_id, group in groups:
            bill = read_pattern(group, today)
            if bill:
                bills.append(dict(bill, id=bill_id, name=group[-1]["name"], category=group[-1]["payee_type"]))
    return sorted(bills, key=lambda b: b["due"])


def read_pattern(payments, today):
    """Describe how these payments repeat, or return None when they do not."""
    per_day = defaultdict(float)
    for t in payments:
        per_day[date.fromisoformat(t["date"])] += t["amount"]
    days = [day for day in sorted(per_day) if day <= today][-RECENT:]
    amounts = [per_day[day] for day in days]
    if len(days) < 3:
        return None
    steady = max(amounts) <= min(amounts) * 1.1

    best = None
    for cycle in CYCLES:
        error = cycle.error(days)
        if error is None:
            continue
        # Weekly habits and changing amounts need more proof before they are called a bill
        if cycle.length < 28 and not (steady and len(days) >= 4):
            continue
        if not steady and not (len(days) >= 4 and max(amounts) <= min(amounts) * 2.5):
            continue
        if best is None or error < best[0]:
            best = error, cycle
    if not best:
        return None

    cycle = best[1]
    due = cycle.after(days[-1])
    late = (today - due).days
    if late > max(STILL_EXPECTED, cycle.length):
        return None  # it has stopped
    was_fixed = len(set(amounts[:-1])) == 1
    return {
        "amount": round(amounts[-1] if was_fixed else median(amounts[-3:]), 2),
        "fixed": was_fixed,
        "change": round(amounts[-1] - amounts[-2], 2) if was_fixed else 0,
        "every": cycle.label,
        "per_month": round((amounts[-1] if was_fixed else median(amounts[-3:])) * 30.44 / cycle.length, 2),
        "last": days[-1].isoformat(), "due": due.isoformat(), "late": max(late, 0), "times": len(per_day),
        "_cycle": cycle,
    }


def left_this_month(bill, today, month_end):
    """Return how many times this bill is still expected before the month ends."""
    due, count = date.fromisoformat(bill["due"]), 0
    if bill["late"] > STILL_EXPECTED:
        due = bill["_cycle"].after(due)
    while due <= month_end:
        count += 1
        due = bill["_cycle"].after(due)
    return count


# ── Safe to spend ─────────────────────────────────────────────────────────────
def make_plan(transactions, settings, now=None):
    now = now or datetime.now(ledger.IST)
    today = now.date()
    hidden = settings.get("hidden_bills") or []
    hidden_ids = {h["id"] for h in hidden}
    found = find_bills(transactions, today)
    bills = [b for b in found if b["id"] not in hidden_ids]
    # A payment marked "not a bill" counts as everyday spending again
    bill_keys = {b["id"] for b in bills}

    month_start, month_end = today.replace(day=1), today.replace(day=calendar.monthrange(today.year, today.month)[1])
    spent = spent_today = recent = 0
    first_day = None
    for t in transactions:
        if not t["date"] or t["date"] > today.isoformat():
            continue
        day = date.fromisoformat(t["date"])
        first_day = min(first_day or day, day)
        if t["payment_type"] == "credit":
            continue
        key = payee_key(t["name"])
        everyday = key not in bill_keys and f"{key}:{t['amount']:g}" not in bill_keys
        if day >= month_start:
            spent += t["amount"]
        if everyday and day == today:
            spent_today += t["amount"]
        if everyday and timedelta(0) < today - day <= timedelta(days=PACE_DAYS):
            recent += t["amount"]

    upcoming = [(b, left_this_month(b, today, month_end)) for b in bills]
    set_aside = sum(b["amount"] * count for b, count in upcoming)
    goal = settings.get("savings_goal") or {}
    goal = float(goal.get("monthly_target") or 0) if goal.get("enabled") else 0
    available = ledger.month_money(transactions, settings, now)
    money = available["amount"]
    if available["source"] == "usual":
        goal = 0  # a normal month's spending already leaves out whatever they save
    days_left = (month_end - today).days + 1
    # Money moved to savings is part of the goal, so it is set aside once. Money taken out can be spent
    moves = ledger.savings_moves(settings)
    put_away = ledger.moved(moves, today.strftime("%Y-%m")) if available["source"] in ("own", "income") else 0
    reserve, taken = max(goal, put_away), max(0, -put_away)
    in_account = ledger.account(transactions, ledger.real_balance(settings), moves)

    # Today's everyday spending comes out of today's share. Everything else has already left the month's money
    pool = money + taken - reserve - (spent - spent_today) - set_aside
    share = max(0, math.floor(pool / days_left))
    after_today = pool - spent_today
    safe = {
        "ready": money > 0, "source": available["source"], "money": round(money, 2), "goal": reserve, "taken": taken,
        "in_account": in_account["now"] if in_account else None,
        "spent": round(spent - spent_today, 2), "bills": round(set_aside, 2),
        "bill_count": sum(count for _, count in upcoming), "days_left": days_left, "pool": round(pool, 2),
        "share": share, "spent_today": round(spent_today, 2), "left": round(share - spent_today, 2),
        "tomorrow": max(0, math.floor(after_today / (days_left - 1))) if days_left > 1 else None,
        "short": round(max(0, -after_today), 2),
    }

    known_days = min(PACE_DAYS, (today - first_day).days) if first_day else 0
    forecast = None
    if money > 0 and known_days >= MIN_PACE_DAYS:
        pace = recent / known_days
        total = spent + set_aside + pace * (days_left - 1) + max(0, pace - spent_today)
        # What is left over apart from money already in savings
        keep = money - put_away - total
        if in_account and available["source"] != "usual":
            keep = min(keep, in_account["now"] - (total - spent))  # entries can be missing, the account is not
        forecast = {"spend": round(total), "keep": round(keep), "pace": round(pace), "goal": max(0, goal - max(0, put_away))}

    return {
        "today": today.isoformat(), "month_end": month_end.isoformat(),
        "bills": [{key: value for key, value in b.items() if key != "_cycle"} for b in bills],
        "hidden": [h for h in hidden if h["id"] in {b["id"] for b in found}],
        "monthly_total": round(sum(b["per_month"] for b in bills)),
        "safe": safe, "forecast": forecast,
    }


# ═══ Pages and requests ══════════════════════════════════════════════════════════════════════════════════════════


@app.route('/plan')
@login_required
def plan_page():
    return render_template('bills_and_plan.html',
                           user_name=session.get('user_name'),
                           active_page='plan')


@app.route('/api/plan')
@login_required
def get_plan():
    """Payments that repeat, what is safe to spend today and a month-end forecast."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    email = session['user_email']
    try:
        return jsonify({'success': True, 'plan': make_plan(load_transactions(email), load_settings(email))})
    except Exception as e:
        print(f"Plan failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not load your plan. Please try again.'})


@app.route('/api/bills', methods=['PUT'])
@login_required
def hide_bill():
    """Mark a repeating payment as not a bill, or bring it back."""
    data = request.get_json(silent=True) or {}
    bill_id, name = str(data.get('id') or '')[:200], str(data.get('name') or '')[:120]
    if not bill_id or not db:
        return jsonify({'success': False, 'message': 'Could not change that bill.'})
    email = session['user_email']
    try:
        hidden = [h for h in load_settings(email).get('hidden_bills') or [] if h['id'] != bill_id]
        if data.get('hidden'):
            hidden.append({'id': bill_id, 'name': name})
        user_settings_collection.document(email).set({'hidden_bills': hidden[-200:]}, merge=True)
    except Exception as e:
        print(f"Hiding a bill failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not change that. Please try again.'})
    return jsonify({'success': True, 'message': 'Removed from your bills.' if data.get('hidden') else 'Back in your bills.'})


@app.route('/api/user-settings/monthly-money', methods=['PUT'])
@login_required
def set_monthly_money():
    """Set how much money there is for a month. Empty means: use the money that came in."""
    text = str((request.get_json(silent=True) or {}).get('amount') or '').strip()
    try:
        amount = round(float(text), 2) if text else 0
    except ValueError:
        amount = -1
    if not 0 <= amount < 1e9 or (text and not amount):
        return jsonify({'success': False, 'message': 'Enter an amount above zero, or leave it empty.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        user_settings_collection.document(session['user_email']).set({'monthly_money': amount}, merge=True)
    except Exception as e:
        print(f"Saving the monthly amount failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not save that. Please try again.'})
    return jsonify({'success': True, 'message': 'Amount saved.' if amount else 'Amount removed.',
                    'alerts': check_alerts(session['user_email'])})
