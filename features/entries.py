"""Entries: save, edit and delete payments, remember categories, and spot a payment that was already added."""
import re
import unicodedata
from collections import Counter
from datetime import datetime, timedelta

from flask import jsonify, render_template, request, session

from features.limits_and_notifications import check_alerts
from shared.server import (
    app, credit_collection, db, debit_collection, load_settings, load_transactions, login_required, user_settings_collection,
)
from shared import ledger


# ═══ Names, categories and duplicates ════════════════════════════════════════════════════════════════════════════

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


def clean_upi_id(value):
    """Return a UPI ID such as shop@bank in small letters, "" when empty, or raise ValueError."""
    upi_id = str(value or "").strip().lower()
    if upi_id and not re.fullmatch(r"[a-z0-9._-]{1,100}@[a-z0-9.-]{2,64}", upi_id):
        raise ValueError("That QR does not have a valid UPI ID.")
    return upi_id

# Payments someone was warned about on Scan and pay and then left with "Not now".
#
# Only what stayed unspent counts. Paying the same person within a day takes that much off again, which is worked out from
# the entries each time, so editing or deleting an entry stays right. It is never money in savings and never changes a balance.
CLOCK = "%Y-%m-%d %H:%M:%S"
CHANGED_MIND = timedelta(hours=24)
NO_NAME = timedelta(hours=3)  # checked by amount only: any payment of that category soon after is taken as the same one


def paid_after(item, transactions):
    """What was paid to the same person in the day after this check."""
    nameless = not item["upi_id"] and not item["name"]
    until = (datetime.strptime(item["at"], CLOCK) + (NO_NAME if nameless else CHANGED_MIND)).strftime(CLOCK)[:16]
    name = payee_key(item["name"])
    return sum(t["amount"] for t in transactions if t["payment_type"] == "debit"
               and item["at"][:16] <= f"{t['date']} {t['time'] or '00:00'}" <= until
               and (t["payee_type"] == item.get("category") if nameless else t["upi_id"] == item["upi_id"] if t["upi_id"] and item["upi_id"] else name and payee_key(t["name"]) == name))


# ═══ Pages and requests ══════════════════════════════════════════════════════════════════════════════════════════


@app.route('/history')
@login_required
def history():
    return render_template('entries.html',
                           user_name=session.get('user_name'),
                           active_page='history')


def parse_entry(data):
    """Check an entry from the browser. Raises ValueError with a message that is safe to show."""
    try:
        amount = round(float(data.get('amount')), 2)
    except (TypeError, ValueError):
        amount = 0
    if not 0 < amount < 1e9:  # also rejects "nan" and "inf"
        raise ValueError('Enter an amount above zero.')
    try:
        when = datetime.strptime(f"{data.get('date')} {data.get('time')}", '%Y-%m-%d %H:%M')
    except ValueError:
        raise ValueError('Enter the date and time of the payment.')
    kind, category = data.get('payment_type'), data.get('payee_type')
    if kind not in ('credit', 'debit'):
        raise ValueError('Choose money in or money out.')
    entry = {
        'name'        : str(data.get('name') or '').strip()[:120] or 'Unknown',
        'amount'      : amount,
        'payment_type': kind,
        'payee_type'  : category if category in ledger.CATEGORIES else 'Other',
        'date'        : when.replace(tzinfo=ledger.IST),
        'time'        : when.strftime('%H:%M'),
    }
    if 'utr' in data:  # an edit that does not mention it must not erase it
        entry['utr'] = clean_utr(data['utr'])
    if data.get('upi_id'):
        entry['upi_id'] = clean_upi_id(data['upi_id'])
    return entry


def collection_for(payment_type):
    return credit_collection if payment_type == 'credit' else debit_collection


@app.route('/api/save-transactions-bulk', methods=['POST'])
@login_required
def save_transactions_bulk():
    return save_entries((request.get_json(silent=True) or {}).get('transactions') or [])


@app.route('/api/save-transaction', methods=['POST'])
@login_required
def save_transaction():
    return save_entries([request.get_json(silent=True) or {}])


def save_entries(rows):
    """
    Save one or more entries. Nothing is saved if any of them has a problem.

    An entry that looks already added is refused unless it has "allow_duplicate".
    "remember" keeps its category for later payments to the same name.
    """
    if not 0 < len(rows) <= 50:
        return jsonify({'success': False, 'message': 'Add between 1 and 50 entries at a time.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    entries = []
    for number, row in enumerate(rows, 1):
        try:
            entries.append(parse_entry(row))
        except ValueError as e:
            return jsonify({'success': False, 'message': f'Entry {number}: {e}' if len(rows) > 1 else str(e)})

    email, saved = session['user_email'], 0
    try:
        real = ledger.real_balance(load_settings(email)) if any(row.get('after_balance') for row in rows) else None
        for row, entry in zip(rows, entries):
            if real and row.get('after_balance') == real['at']:
                entry['after_balance'] = real['at']
        before, adding = load_transactions(email), [as_shown(entry) for entry in entries]
        found = find_duplicates(adding, before)
        duplicates = [dict(match, index=i) for i, match in enumerate(found) if match and not rows[i].get('allow_duplicate')]
        if duplicates:
            message = ('This payment looks' if len(duplicates) == 1 else f'{len(duplicates)} payments look') + ' already added. Nothing is saved yet.'
            return jsonify({'success': False, 'message': message, 'duplicates': duplicates})

        for entry in entries:
            collection_for(entry['payment_type']).add(
                dict(entry, submitted_by=email, created_at=datetime.now(ledger.IST)))
            saved += 1
    except Exception as e:
        print(f"Saving entries failed: {type(e).__name__}")
        message = f'Only {saved} of {len(entries)} were saved. Please try the rest again.' if saved else 'Could not save. Please try again.'
        return jsonify({'success': False, 'saved_count': saved, 'message': message})

    message = f"{saved} {'entry' if saved == 1 else 'entries'} saved."
    pay_cache.pop(session.get('demo_id') or email, None)
    remembered = {entry['name']: entry['payee_type'] for row, entry in zip(rows, entries) if row.get('remember')}
    if remembered and not remember_categories(email, remembered):
        message += ' The category could not be remembered.'
    message += already_counted(email, adding)
    return jsonify({'success': True, 'saved_count': saved, 'message': message, 'account': account_after(email, before + adding),
                    'alerts': check_alerts(email, before + adding)})


def account_after(email, entries):
    """The real balance once these are saved, to show next to them. None if it was never set."""
    try:
        settings = load_settings(email)
        return ledger.account(entries, ledger.real_balance(settings), ledger.savings_moves(settings))
    except Exception:
        return None  # the entries are saved; only this extra line is missing


def already_counted(email, entries):
    """Entries from before the real balance was set do not change it, which looks like a bug unless it is said."""
    try:
        real = ledger.real_balance(load_settings(email))
    except Exception:
        return ''
    older = [entry for entry in entries if real and ledger.moment(entry) <= real['at']]
    if not older:
        return ''
    when = datetime.strptime(real['at'][:16], '%Y-%m-%d %H:%M')
    when = f"{when.day} {when:%b}, {when.hour % 12 or 12}:{when:%M} {'am' if when.hour < 12 else 'pm'}"
    one = len(older) == 1
    which = ('It is' if len(entries) == 1 else 'One of them is') if one else f'{len(older)} of them are'
    return (f" {which} from before you set your balance ({when}), so the balance already includes {'it' if one else 'them'}."
            f" If the money moved after you checked, press Update balance on Home.")


def as_shown(entry):
    return ledger.clean_transaction(None, entry, entry['payment_type'])


def find_duplicates(entries, saved):
    """For each entry (None when incomplete) return the payment it repeats, saved earlier or higher in this list."""
    result = []
    for i, entry in enumerate(entries):
        match = entry and find_duplicate(entry, saved + [e for e in entries[:i] if e])
        if match:
            certainty, other = match
            result.append({'certainty': certainty, 'in_list': other['id'] is None,
                           **{key: other[key] for key in ('name', 'amount', 'date', 'time')}})
        else:
            result.append(None)
    return result


pay_cache = {}


@app.route('/api/check-entries', methods=['POST'])
@login_required
def check_entries():
    """Before saving, suggest categories and point out payments that look already added."""
    rows = (request.get_json(silent=True) or {}).get('transactions') or []
    if not db or not 0 < len(rows) <= 50:
        return jsonify({'success': False, 'message': 'Nothing to check.'})
    entries = []
    for row in rows:
        try:
            entries.append(as_shown(parse_entry(row)))
        except ValueError:
            entries.append(None)  # still being filled in
    try:
        saved, rules = load_transactions(session['user_email']), category_rules(session['user_email'])
    except Exception as e:
        print(f"Checking entries failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not check these entries.'})
    results = []
    for row, duplicate in zip(rows, find_duplicates(entries, saved)):
        category, reason = suggest_category(str(row.get('name') or ''), rules, saved)
        results.append({'category': category, 'reason': reason, 'duplicate': duplicate})
    return jsonify({'success': True, 'results': results})


def category_rules(email):
    return load_settings(email).get('category_rules') or []


def remember_categories(email, choices):
    """choices: {name: category}, or None as the category to forget it. Returns whether it worked."""
    try:
        rules = category_rules(email)
        for name, category in choices.items():
            rules = set_rule(rules, name, category)
        user_settings_collection.document(email).set({'category_rules': rules}, merge=True)
        return True
    except Exception as e:
        print(f"Remembering a category failed: {type(e).__name__}")
        return False


@app.route('/api/category-rules', methods=['PUT'])
@login_required
def change_category_rule():
    """Set the category remembered for a name, or forget it when no category is given."""
    data = request.get_json(silent=True) or {}
    name, category = str(data.get('name') or '').strip()[:120], data.get('category')
    if not payee_key(name) or category not in (None, *ledger.CATEGORIES):
        return jsonify({'success': False, 'message': 'Choose a name and a category.'})
    if not db or not remember_categories(session['user_email'], {name: category}):
        return jsonify({'success': False, 'message': 'Could not change that. Please try again.'})
    return jsonify({'success': True, 'message': 'Category remembered.' if category else 'Forgotten. Saved entries stay as they are.'})


@app.route('/api/transactions')
@login_required
def get_all_transactions():
    """Return every entry with its running balance, newest first."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        email = session['user_email']
        settings = load_settings(email)
        entries = ledger.with_balance(load_transactions(email), ledger.real_balance(settings), ledger.savings_moves(settings))
        return jsonify({'success': True, 'transactions': entries[::-1]})
    except Exception as e:
        print(f"Loading entries failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not load your entries. Please try again.'})


@app.route('/api/transaction/<transaction_id>', methods=['DELETE', 'PUT'])
@login_required
def manage_transaction(transaction_id):
    """Change or delete one of this person's own entries."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        for kind in ('credit', 'debit'):
            reference = collection_for(kind).document(transaction_id)
            doc = reference.get()
            if doc.exists and doc.to_dict().get('submitted_by') == session['user_email']:
                break
        else:
            return jsonify({'success': False, 'message': 'That entry was not found.'})

        if request.method == 'DELETE':
            reference.delete()
            return jsonify({'success': True, 'message': 'Entry deleted.'})

        data = request.get_json(silent=True) or {}
        entry = parse_entry(data)
        if entry['payment_type'] == kind:
            reference.update(entry)
        else:
            # Money in and money out are separate collections, so the entry has to move
            collection_for(entry['payment_type']).add({**doc.to_dict(), **entry})
            reference.delete()
        message = 'Entry updated.'
        if data.get('update_older'):
            changed = update_older_categories(session['user_email'], entry['name'], entry['payee_type'])
            message = f"Entry updated, and {changed} other{'' if changed == 1 else 's'} with the same name."
        if data.get('remember') and not remember_categories(session['user_email'], {entry['name']: entry['payee_type']}):
            message += ' The category could not be remembered.'
        return jsonify({'success': True, 'message': message, 'alerts': check_alerts(session['user_email'])})
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)})
    except Exception as e:
        print(f"Changing an entry failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not change that entry. Please try again.'})


def update_older_categories(email, name, category):
    """Give every saved payment with this name the same category. Returns how many changed."""
    key, changed = payee_key(name), 0
    if not key:
        return 0
    for t in load_transactions(email):
        if payee_key(t['name']) == key and t['payee_type'] != category:
            collection_for(t['payment_type']).document(t['id']).update({'payee_type': category})
            changed += 1
    return changed
