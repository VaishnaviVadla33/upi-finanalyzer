"""
Shared group expenses: who owes whom. Nothing here reads or saves anything.

Sums are done in paise (whole numbers), so shares always add up to exactly the amount paid.
A repayment is stored like an expense paid by one person for one other person, so the same sums settle it.
"""
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import wraps

from flask import jsonify, request, session
from google.cloud.firestore_v1.base_query import FieldFilter

from features.limits_and_notifications import add_new, deliver_alerts, preferences, rupees_exact
from shared.server import app, current_store, db, groups_collection, is_demo, login_required, problem, run_later, too_many
from shared import ledger


# ═══ Splitting and balances ══════════════════════════════════════════════════════════════════════════════════════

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
    """Divide paise by parts. The few paise left over go one each to the first people. groups.html does the same."""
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


def group_balances(expenses):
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


# ═══ Requests ════════════════════════════════════════════════════════════════════════════════════════════════════


def is_active_member(group, email):
    """People waiting for approval are listed in the group but must not see its data."""
    return any(m.get('email') == email and m.get('status') != 'pending' for m in group.get('members', []))


def is_group_admin(group, email):
    return group.get('admin_email') == email or any(
        m.get('email') == email and m.get('role') == 'admin' and m.get('status') != 'pending'
        for m in group.get('members', [])
    )


def member_list(members):
    """Firestore can only search a plain list of emails, so it is stored next to the members."""
    return {'members': members, 'member_emails': [m.get('email') for m in members]}


class GroupProblem(ValueError):
    """Something the person can fix, with a message for the page."""


def group_action(f):
    """Turn a GroupProblem into its message, and any other error into a plain one."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not db:
            return jsonify({'success': False, 'message': 'Database not available.'})
        try:
            return f(*args, **kwargs)
        except GroupProblem as e:
            return jsonify({'success': False, 'message': str(e)})
        except Exception as e:
            return problem(e)
    return decorated


def checked(function, *args):
    """Run a check from the first part of this file, whose messages are meant for the page."""
    try:
        return function(*args)
    except ValueError as e:
        raise GroupProblem(str(e))


def open_group(group_id, change=False):
    """Return (reference, group) for an approved member. change=True is for adding or changing expenses."""
    reference = groups_collection.document(group_id)
    doc = reference.get()
    data = doc.to_dict() if doc.exists else None
    if not data or not is_active_member(data, session['user_email']):
        raise GroupProblem('This group was not found, or you are not in it.')
    if change and data.get('is_archived'):
        raise GroupProblem('This group is put away. Bring it back first.')
    if change and next(m for m in data['members'] if m.get('email') == session['user_email']).get('role') == 'viewer':
        raise GroupProblem('You can look at this group, but not change it.')
    return reference, data


def is_guest(email):
    return str(email or '').startswith(GUEST)


def active_emails(group):
    return [m.get('email') for m in group.get('members') or [] if m.get('status') != 'pending']


def member_name(group, email):
    people = [*(group.get('members') or []), *(group.get('past_members') or [])]
    return next((m.get('name') for m in people if m.get('email') == email and m.get('name')), None) or str(email).split('@')[0]


def load_expenses(group_ids):
    """Return {group id: expenses}, asking for every group at the same time."""
    if not group_ids:
        return {}
    expenses = current_store().collection('group_expenses')  # the threads below have no session to find it with

    def load(group_id):
        docs = expenses.where(filter=FieldFilter('group_id', '==', group_id)).get()
        return group_id, [dict(doc.to_dict(), id=doc.id) for doc in docs]

    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(pool.map(load, group_ids))


def owed_to(email, group_id):
    """What the group owes this person in paise. Below zero, they owe."""
    return group_balances(load_expenses([group_id])[group_id]).get(email, 0)


def tell_people(emails, key, title, text):
    """Put a group message in people's notifications. It never goes to the person who caused it, or out of the demo."""
    emails = {e for e in emails if e and e != session['user_email'] and not is_guest(e)}
    if emails and not is_demo():
        run_later(deliver_group_message, current_store(), sorted(emails), {'key': key, 'title': title, 'text': text, 'url': '/group'})


def deliver_group_message(store, emails, alert):
    """Runs in the background, where there is no session."""
    for email in emails:
        try:
            settings = store.collection('user_settings').document(email).get()
            if not preferences(settings.to_dict() if settings.exists else {})['groups']:
                continue
            reference = store.collection('notifications').document(email)
            doc = reference.get()
            saved = doc.to_dict() if doc.exists else {}
            new, stored = add_new([alert], saved)
            if new:
                reference.set(stored, merge=True)
                deliver_alerts(store, email, new, saved.get('devices') or [], False)
        except Exception as e:
            print(f"Telling a group member failed: {type(e).__name__}")


def can_change(expense, group, email):
    return email in (expense.get('added_by'), expense.get('paid_by')) or is_group_admin(group, email)


def find_expense(group_id, expense_id):
    reference = current_store().collection('group_expenses').document(expense_id)
    doc = reference.get()
    if not doc.exists or doc.to_dict().get('group_id') != group_id:
        raise GroupProblem('That expense was not found. Someone may have deleted it.')
    return reference, doc.to_dict()


@app.route('/api/group/<group_id>/money', methods=['GET'])
@login_required
@group_action
def group_money(group_id):
    """The group's shared expenses, what each person is owed, and the payments that settle it."""
    _, group = open_group(group_id)
    me, rows = session['user_email'], load_expenses([group_id])[group_id]
    totals = group_balances(rows)
    emails = list(dict.fromkeys([*active_emails(group), *[e for e, amount in totals.items() if amount]]))
    rows.sort(key=lambda r: (r['date'], str(r.get('created_at'))), reverse=True)
    shown = [{**{key: r.get(key) for key in ('id', 'kind', 'name', 'amount', 'category', 'date', 'paid_by', 'split_by', 'split', 'added_by')},
              # Which of their own entries it came from is nobody else's business
              'entry_id': r.get('entry_id') if r.get('added_by') == me else None, 'can_change': can_change(r, group, me)} for r in rows]
    people = {e for r in rows for e in [r['paid_by'], r.get('added_by'), *[s['email'] for s in r.get('split') or []]]} | set(emails)
    return jsonify({'success': True, 'expenses': shown, 'names': {e: member_name(group, e) for e in people if e},
                    'balances': [{'email': e, 'amount': totals.get(e, 0) / 100} for e in emails],
                    'repayments': repayments(totals)})


@app.route('/api/group/<group_id>/expenses', methods=['POST'])
@login_required
@group_action
def add_expense(group_id):
    _, group = open_group(group_id, change=True)
    data, me = request.get_json(silent=True) or {}, session['user_email']
    expense = checked(clean_expense, data, active_emails(group))
    if data.get('entry_id'):
        expense['entry_id'] = str(data['entry_id'])[:60]
    added = current_store().collection('group_expenses').add(
        dict(expense, group_id=group_id, added_by=me, created_at=datetime.now(ledger.IST)))[1]
    name, payer, exact = member_name(group, me), member_name(group, expense['paid_by']), rupees_exact
    for share in expense['split']:
        tell_people([share['email']], f'group:{added.id}', f"{group.get('name')}: {expense['name']}",
                    f"{name} added {exact(expense['amount'])}, paid by {payer}. Your share is {exact(share['amount'])}.")
    return jsonify({'success': True, 'id': added.id, 'message': 'Expense added.'})


@app.route('/api/group/<group_id>/expenses/<expense_id>', methods=['PUT', 'DELETE'])
@login_required
@group_action
def change_expense(group_id, expense_id):
    _, group = open_group(group_id, change=True)
    reference, old = find_expense(group_id, expense_id)
    if not can_change(old, group, session['user_email']):
        raise GroupProblem('Only the person who added it, the person who paid, or a group admin can change this.')
    if request.method == 'DELETE':
        reference.delete()
        return jsonify({'success': True, 'message': 'Deleted. The balances are updated.'})
    if old.get('kind') != 'expense':
        raise GroupProblem('Delete this record and add it again.')
    # Someone who has left can stay in an expense they were already part of
    allowed = {*active_emails(group), old['paid_by'], *[s['email'] for s in old.get('split') or []]}
    new = checked(clean_expense, request.get_json(silent=True) or {}, allowed)
    reference.update(dict(new, updated_at=datetime.now(ledger.IST)))
    return jsonify({'success': True, 'message': 'Expense updated.'})


@app.route('/api/group/<group_id>/repaid', methods=['POST'])
@login_required
@group_action
def add_repayment(group_id):
    """Record that one person paid another back. No money moves here."""
    _, group = open_group(group_id, change=True)
    data, me = request.get_json(silent=True) or {}, session['user_email']
    allowed = {*active_emails(group), *[m.get('email') for m in group.get('past_members') or []]}
    record = checked(clean_repayment, data, allowed)
    giver, receiver = record['paid_by'], record['split'][0]['email']
    if me not in (giver, receiver) and not is_group_admin(group, me):
        raise GroupProblem('Only the two people, or a group admin, can record this.')
    added = current_store().collection('group_expenses').add(
        dict(record, group_id=group_id, added_by=me, created_at=datetime.now(ledger.IST)))[1]
    tell_people([giver, receiver], f'group:{added.id}', f"{group.get('name')}: paid back",
                f"{member_name(group, me)} noted that {member_name(group, giver)} paid {member_name(group, receiver)} "
                f"{rupees_exact(record['amount'])}.")
    return jsonify({'success': True, 'id': added.id, 'message': 'Noted. The balances are updated.'})


@app.route('/api/group/<group_id>/remind', methods=['POST'])
@login_required
@group_action
def remind_member(group_id):
    """Remind someone who owes you. The amount is worked out here, never taken from the page."""
    _, group = open_group(group_id)
    to, me = (request.get_json(silent=True) or {}).get('email'), session['user_email']
    payments = repayments(group_balances(load_expenses([group_id])[group_id]))
    owed = next((r['amount'] for r in payments if r['from'] == to and r['to'] == me), 0)
    if not owed or to not in active_emails(group):
        raise GroupProblem('This person does not owe you anything now.')
    if is_guest(to):
        raise GroupProblem('They are not using the app. Send them a message instead.')
    if is_demo():
        raise GroupProblem('The demo does not send reminders to anyone.')
    if too_many('remind', f'{group_id}:{me}:{to}', 1, 60 * 24):
        raise GroupProblem('You already reminded them today.')
    tell_people([to], f'remind:{group_id}:{me}:{time.time():.0f}', f"{group.get('name')}: a small reminder",
                f"You owe {member_name(group, me)} {rupees_exact(owed)}. After you pay, mark it as paid in the group.")
    return jsonify({'success': True, 'message': f'{member_name(group, to)} will see a reminder in the app.'})


@app.route('/api/group/<group_id>/guests', methods=['POST'])
@login_required
@group_action
def add_guest(group_id):
    """Add someone by name only, so a bill can be split with a person who does not use the app."""
    reference, group = open_group(group_id, change=True)
    name = ' '.join(str((request.get_json(silent=True) or {}).get('name') or '').split())[:80]
    if not name:
        raise GroupProblem('Type a name.')
    if len(group['members']) >= MAX_PEOPLE:
        raise GroupProblem(f'A group can have up to {MAX_PEOPLE} people.')
    if any((m.get('name') or '').lower() == name.lower() for m in group['members']):
        raise GroupProblem(f'{name} is already in this group. Add a last name or a letter.')
    guest = {'email': GUEST + secrets.token_hex(6), 'name': name, 'role': 'guest', 'status': 'active', 'joined_at': datetime.now()}
    reference.update({**member_list([*group['members'], guest]), 'updated_at': datetime.now()})
    return jsonify({'success': True, 'email': guest['email'], 'message': f'{name} is added. You can split with them now.'})


@app.route('/api/group/<group_id>/guests/<guest>/link', methods=['POST'])
@login_required
@group_action
def link_guest(group_id, guest):
    """Give a guest's expenses to their new account, so nobody is in the group twice."""
    reference, group = open_group(group_id, change=True)
    to = (request.get_json(silent=True) or {}).get('email')
    if not is_group_admin(group, session['user_email']):
        raise GroupProblem('Only admins can do this.')
    if not is_guest(guest) or guest not in active_emails(group) or is_guest(to) or to not in active_emails(group):
        raise GroupProblem('Choose someone who has joined with their own account.')
    expenses = current_store().collection('group_expenses')
    for expense in load_expenses([group_id])[group_id]:
        if guest in (expense['paid_by'], *[s['email'] for s in expense.get('split') or []]):
            changed = replace_person(expense, guest, to)
            expenses.document(expense['id']).update({key: changed[key] for key in ('paid_by', 'split', 'split_by')})
    # Last, so a failure above leaves the guest there to try again
    reference.update({**member_list([m for m in group['members'] if m.get('email') != guest]), 'updated_at': datetime.now()})
    return jsonify({'success': True, 'message': f'Their expenses now belong to {member_name(group, to)}.'})


@app.route('/api/group/<group_id>/share-entries', methods=['PUT'])
@login_required
@group_action
def share_entries(group_id):
    """Each person decides for themselves if the group may see all their own entries. It starts switched off."""
    reference, group = open_group(group_id)
    share = (request.get_json(silent=True) or {}).get('on') is True
    for member in group['members']:
        if member.get('email') == session['user_email']:
            member['shares_entries'] = share
    reference.update({'members': group['members'], 'updated_at': datetime.now()})
    return jsonify({'success': True, 'message': 'This group can now see all your entries.' if share else 'Your own entries are private again.'})
