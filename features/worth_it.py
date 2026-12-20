"""
"Worth it?": ask about past payments, learn which ones this person regrets, and say so before they pay again.

Answers and the warning test live in user_settings. Everything else is worked out from them and the entries each time, so
deleting an entry also takes its answer out of the numbers.
"""
import math
import random
import secrets
from datetime import datetime, timedelta
from statistics import median

import numpy as np
from flask import jsonify, render_template, request, session

from features.bills_and_plan import make_plan
from features.entries import CHANGED_MIND, CLOCK, NO_NAME, paid_after, pay_cache, payee_key
from features.limits_and_notifications import rupees
from shared.server import app, db, load_settings, load_transactions, login_required, problem, user_settings_collection
from shared import ledger


# ═══ Questions, learning and warnings ════════════════════════════════════════════════════════════════════════════

ANSWERS = ("yes", "no", "skip")
MAX_ANSWERS, MAX_TRIALS = 1500, 500  # they share one Firestore document, which has a size limit
MAX_LEARN = 400  # the latest answers are learned from
ASK_A_DAY, ASK_DAYS, ASK_FROM = 3, 30, 10  # questions a day, how far back, and the smallest amount in rupees
ASK_LATER = 1               # questions a day once there are KNOWN answers
SURE, ODD_AMOUNT = 0.8, 2   # answers that must agree to be sure about a shop, unless it costs this many times the usual
ASK_AGAIN = timedelta(days=30)  # habits change, so something sure is checked again after this long
ENOUGH, KNOWN = 10, 20      # answers before the first warning, and before it stops saying "still learning"
GROUP, RECENT = 4, 10       # answers needed about one kind of payment, and how many of the latest count
SHARE = 0.6                 # how many of them must be regretted before it counts as a pattern
PER_SIDE = 10               # test payments needed with and without a warning before comparing
KINDS = {"Food": "food", "Transport": "travel", "Shopping": "shopping", "Entertainment": "entertainment", "Utilities": "bill"}


# ── Asking ────────────────────────────────────────────────────────────────────
def saved_answers(settings):
    return list((settings or {}).get("worth") or [])


def save_answer(settings, entry_id, value, now=None):
    """Return the answers with this one added, changed, or taken out when value is None."""
    kept = [a for a in saved_answers(settings) if a["id"] != entry_id]
    if value:
        kept.append({"id": entry_id, "answer": value, "at": (now or datetime.now(ledger.IST)).strftime(CLOCK)})
    return kept[-MAX_ANSWERS:]


def worth_questions(transactions, settings, bills=(), now=None, more=False):
    """
    Payments to ask about. Never today's: regret needs a night's sleep. Nothing about shops it is already sure of.

    At first the newest, from different shops. After KNOWN answers fewer, starting with the one it finds hardest to guess.
    """
    now = now or datetime.now(ledger.IST)
    given, today = {a["id"]: a for a in saved_answers(settings)}, now.strftime("%Y-%m-%d")
    rows = rated(transactions, settings)
    learned = len(rows) >= KNOWN
    room = ASK_A_DAY if more else (ASK_LATER if learned else ASK_A_DAY) - sum(a["at"].startswith(today) for a in given.values())
    first = (now - timedelta(days=ASK_DAYS)).strftime("%Y-%m-%d")
    paid = [t for t in ledger.oldest_first(transactions)[::-1] if t["payment_type"] == "debit"]
    skipped = [payee_key(t["name"]) for t in paid if given.get(t["id"], {}).get("answer") == "skip"]
    fixed = {payee_key(name) for name in bills}  # nobody needs to be asked if the rent was worth it
    new, repeats, seen = [], [], set()
    for t in paid:
        key = payee_key(t["name"])
        if (t["id"] in given or not first <= t["date"] < today or t["amount"] < ASK_FROM or t["payee_type"] == "Utilities"
                or key and (key in fixed or skipped.count(key) >= 2) or is_sure(t, rows, now)):
            continue
        (repeats if key in seen else new).append(t)
        seen.add(key)
    if room <= 0:
        return []
    if learned:
        model = RegretModel(rows)
        new.sort(key=lambda t: abs(model.chance(t) - 0.5))
    return [{k: t[k] for k in ("id", "name", "amount", "date", "time", "payee_type")} for t in (new + repeats)[:room]]


def is_sure(payment, rows, now):
    """Whether the answers about this shop (at this time of day, if there are enough) already agree."""
    key = payee_key(payment["name"])
    shop = [r for r in rows if key and payee_key(r["name"]) == key]
    group = [r for r in shop if part_of_day(r["time"]) == part_of_day(payment["time"])]
    group = (group if len(group) >= GROUP else shop)[-RECENT:]
    if len(group) < GROUP:
        return False
    share = sum(r["regret"] for r in group) / len(group)
    return (max(share, 1 - share) >= SURE and payment["amount"] <= ODD_AMOUNT * median(r["amount"] for r in group)
            and group[-1]["answered"] >= (now - ASK_AGAIN).strftime(CLOCK))


def rated(transactions, settings):
    """Payments answered yes or no, in the order they were answered."""
    entries = {t["id"]: t for t in transactions if t["payment_type"] == "debit"}
    return [dict(entries[a["id"]], regret=a["answer"] == "no", answered=a["at"]) for a in sorted(saved_answers(settings), key=lambda a: a["at"])
            if a["answer"] != "skip" and entries.get(a["id"], {}).get("date")][-MAX_LEARN:]


# ── Learning ──────────────────────────────────────────────────────────────────
def part_of_day(time):
    hour = int((time or "12:00")[:2])
    return "late-night" if hour >= 22 or hour < 5 else "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"


def is_weekend(date):
    return datetime.strptime(date, "%Y-%m-%d").weekday() >= 5


class RegretModel:
    """Logistic regression with an L2 penalty, which keeps guesses near the person's average until there is evidence."""

    def __init__(self, rows, penalty=2.0):
        amounts = {}
        for row in rows:
            amounts.setdefault(row["payee_type"], []).append(row["amount"])
        self.usual = {category: median(values) for category, values in amounts.items()}
        self.columns = {name: i for i, name in enumerate(sorted({name for row in rows for name in self.describe(row)}))}
        x, y = np.array([self.numbers(row) for row in rows]), np.array([float(row["regret"]) for row in rows])
        weights, shrink = np.zeros(x.shape[1]), np.full(x.shape[1], penalty)
        shrink[self.columns["always"]] = 0.1
        for _ in range(25):  # Newton's method
            guess = self.squash(x @ weights)
            step = np.linalg.solve((x.T * (guess * (1 - guess))) @ x + np.diag(shrink), x.T @ (y - guess) - shrink * weights)
            weights += step
            if np.abs(step).max() < 1e-6:
                break
        self.weights = weights

    @staticmethod
    def squash(value):
        return 1 / (1 + np.exp(-np.clip(value, -30, 30)))

    def describe(self, row):
        category, part = row["payee_type"], part_of_day(row["time"])
        found = {"always": 1.0, f"category:{category}": 1.0, f"part:{part}": 1.0, f"both:{category}:{part}": 1.0,
                 "weekend": float(is_weekend(row["date"])),
                 "size": max(-2.0, min(2.0, math.log(max(row["amount"], 1) / max(self.usual.get(category, row["amount"]), 1))))}
        if payee_key(row["name"]):
            found[f"payee:{payee_key(row['name'])}"] = found[f"payee:{payee_key(row['name'])}:{part}"] = 1.0
        return found

    def numbers(self, row):
        line = [0.0] * len(self.columns)
        for name, value in self.describe(row).items():
            if name in self.columns:
                line[self.columns[name]] = value
        return line

    def chance(self, row):
        """How likely this person is to regret the payment, from 0 to 1."""
        return float(self.squash(np.dot(self.numbers(row), self.weights)))


def how_well(rows):
    """Guess each answer using only the ones before it, next to always giving the person's usual answer."""
    right = simple = 0
    tested = range(max(ENOUGH, len(rows) - 60), len(rows))
    for i in tested:
        before, truth = rows[:i], rows[i]["regret"]
        right += (RegretModel(before).chance(rows[i]) >= 0.5) == truth
        simple += (sum(r["regret"] for r in before) * 2 > i) == truth
    return {"tested": len(tested), "right": right, "simple": simple}


def kinds_of(row, rows):
    """The groups a payment belongs to, as (words, test)."""
    key, category, kind = payee_key(row["name"]), row["payee_type"], KINDS.get(row["payee_type"])
    part, weekend = part_of_day(row["time"]), is_weekend(row["date"])
    if key:
        yield f"{part} payments to {row['name']}", lambda r: payee_key(r["name"]) == key and part_of_day(r["time"]) == part
        yield f"payments to {row['name']}", lambda r: payee_key(r["name"]) == key
    if not kind:
        return  # "Other" is a mix of everything, so it teaches nothing
    same = [r["amount"] for r in rows if r["payee_type"] == category]
    yield f"{part} {kind} payments", lambda r: r["payee_type"] == category and part_of_day(r["time"]) == part
    if weekend:
        yield f"weekend {kind} payments", lambda r: r["payee_type"] == category and is_weekend(r["date"])
    if same and row["amount"] > median(same):
        usual = median(same)
        yield f"{kind} payments over {rupees(usual)}", lambda r: r["payee_type"] == category and r["amount"] > usual
    yield f"{kind} payments", lambda r: r["payee_type"] == category


def evidence(row, rows):
    """The kind of payment this is that they regret most, counted, or None."""
    best = None
    newest = ledger.oldest_first(rows)[::-1]
    for words, belongs in kinds_of(row, rows):
        group = [r for r in newest if belongs(r)][:RECENT]
        regretted = [r for r in group if r["regret"]]
        if len(group) < GROUP or len(regretted) < SHARE * len(group):
            continue
        strength = (len(regretted) + 1) / (len(group) + 3)  # 4 of 4 says less than 9 of 10
        if not best or strength > best["strength"]:
            best = {"words": words, "regretted": len(regretted), "of": len(group), "strength": strength,
                    "cost": round(sum(r["amount"] for r in regretted), 2), "ids": {r["id"] for r in regretted}}
    return best


def regret_warning(payment, transactions, settings, now=None):
    """What to say before this payment, or None. Both the model and plain counts must agree."""
    now, rows = now or datetime.now(ledger.IST), rated(transactions, settings)
    if len(rows) < ENOUGH:
        return None
    row = dict(payment, date=now.strftime("%Y-%m-%d"), time=now.strftime("%H:%M"))
    found = evidence(row, rows)
    if not found or RegretModel(rows).chance(row) < 0.5:
        return None
    return f"You regretted {found['regretted']} of your last {found['of']} {found['words']}. Those {found['regretted']} cost {rupees(found['cost'])}."


# ── Do warnings help? ─────────────────────────────────────────────────────────
def assign_to_test(settings, payment, now=None, coin=None):
    """
    Decide by chance whether a warning is shown, and note it. Returns (trials, shown).

    Checking the same payment again within a day keeps the first decision, or people could check until it changes.
    """
    now = now or datetime.now(ledger.IST)
    named = payment["upi_id"] or payment["name"]
    target = {"upi_id": payment["upi_id"], "name": payment["name"], "category": "" if named else payment["payee_type"]}
    since = (now - (CHANGED_MIND if named else NO_NAME)).strftime(CLOCK)
    trials = list(settings.get("worth_trials") or [])
    for i, old in enumerate(trials):
        if old["at"] >= since and all(old[key] == value for key, value in target.items()):
            trials[i] = dict(old, amount=payment["amount"])
            return trials, old["shown"]
    shown = random.random() < 0.5 if coin is None else coin
    trials.append({"id": secrets.token_hex(6), **target, "amount": payment["amount"], "at": now.strftime(CLOCK), "shown": shown})
    return trials[-MAX_TRIALS:], shown


def chance_lower(paid_a, not_a, paid_b, not_b):
    """The chance that side A really goes ahead less often than side B, starting from no opinion (two Beta distributions)."""
    log_beta = lambda a, b: math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
    a, b, c, d = paid_a + 1, not_a + 1, paid_b + 1, not_b + 1
    return sum(math.exp(log_beta(a + i, b + d) - math.log(d + i) - log_beta(1 + i, d) - log_beta(a, b)) for i in range(c))


def results(transactions, settings, now=None):
    now = now or datetime.now(ledger.IST)
    until = (now - CHANGED_MIND).strftime(CLOCK)  # before that they may still pay
    sides = {True: [], False: []}
    for trial in settings.get("worth_trials") or []:
        if trial["at"] <= until:
            sides[trial["shown"]].append(paid_after(trial, transactions))
    count = lambda side: {"checked": len(side), "paid": sum(p > 0 for p in side), "average": round(sum(side) / len(side), 2) if side else 0}
    shown, hidden = count(sides[True]), count(sides[False])
    ready = min(shown["checked"], hidden["checked"]) >= PER_SIDE
    return {"on": bool(settings.get("worth_test")), "shown": shown, "hidden": hidden, "needed": PER_SIDE, "ready": ready,
            "chance": round(chance_lower(shown["paid"], shown["checked"] - shown["paid"], hidden["paid"], hidden["checked"] - hidden["paid"]), 3) if ready else None}


# ── The page ──────────────────────────────────────────────────────────────────
def worth_summary(transactions, settings, now=None):
    now = now or datetime.now(ledger.IST)
    rows, month = rated(transactions, settings), now.strftime("%Y-%m")
    regretted = [r for r in rows if r["regret"]]
    patterns = []
    found = sorted(filter(None, (evidence(r, rows) for r in regretted)), key=lambda f: (-f["strength"], -f["cost"])) if len(rows) >= ENOUGH else []
    for item in found:
        if not any(item["ids"] <= other["ids"] for other in patterns):
            patterns.append(item)
    return {"count": len(rows), "enough": ENOUGH, "known": KNOWN, "regretted": len(regretted),
            "spent": round(sum(r["amount"] for r in rows), 2), "cost": round(sum(r["amount"] for r in regretted), 2),
            "cost_month": round(sum(r["amount"] for r in regretted if r["date"].startswith(month)), 2),
            "patterns": [{key: p[key] for key in ("words", "regretted", "of", "cost")} for p in patterns[:3]],
            "how_well": how_well(rows) if len(rows) >= KNOWN else None, "test": results(transactions, settings, now),
            "latest": [{key: r[key] for key in ("id", "name", "amount", "date", "time", "regret")} for r in rows[::-1][:30]]}


# ═══ Pages and requests ══════════════════════════════════════════════════════════════════════════════════════════


@app.route('/worth')
@login_required
def worth_page():
    return render_template('worth_it.html',
                           user_name=session.get('user_name'),
                           active_page='worth')


@app.route('/api/worth', methods=['GET', 'POST'])
@login_required
def worth_data():
    """GET: questions and what was learned. POST: one answer ("yes", "no", "skip", or null to forget it)."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    email = session['user_email']
    try:
        entries, settings = load_transactions(email), load_settings(email)
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            entry_id, value = data.get('id'), data.get('answer')
            mine = any(t['id'] == entry_id and t['payment_type'] == 'debit' for t in entries)
            if not mine or value not in (None, *ANSWERS):
                return jsonify({'success': False, 'message': 'That payment is not in your entries any more.'})
            user_settings_collection.document(email).set({'worth': save_answer(settings, entry_id, value)}, merge=True)
            pay_cache.pop(session.get('demo_id') or email, None)
            return jsonify({'success': True, 'message': 'Saved.' if value else 'Answer removed.'})
        bills = [bill['name'] for bill in make_plan(entries, settings)['bills']]
        return jsonify({'success': True, 'data': dict(worth_summary(entries, settings),
                        questions=worth_questions(entries, settings, bills, more=request.args.get('more') == '1'))})
    except Exception as e:
        return problem(e, 'Could not do that right now. Please try again.')


@app.route('/api/worth/test', methods=['PUT'])
@login_required
def change_worth_test():
    """Turn the warning test on or off. Off means every warning is shown."""
    on = (request.get_json(silent=True) or {}).get('on')
    if not db or not isinstance(on, bool):
        return jsonify({'success': False, 'message': 'Could not change that.'})
    try:
        user_settings_collection.document(session['user_email']).set({'worth_test': on}, merge=True)
        pay_cache.pop(session.get('demo_id') or session['user_email'], None)
        return jsonify({'success': True, 'message': 'The test is on.' if on else 'The test is off. Every warning is shown.'})
    except Exception as e:
        return problem(e, 'Could not change that. Please try again.')
