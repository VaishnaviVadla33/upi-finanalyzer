"""
Admin: the one person who runs FinAnalyzer sees who uses it, and can add, edit, pause and remove accounts.

There is one admin sign-in, kept in .env and not in the database. It is separate from every normal account.
The page shows a total balance and nothing else about money. Never send entries, names of payees or settings from here.
"""
import hashlib
import hmac
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import wraps

from firebase_admin import auth
from flask import jsonify, redirect, render_template, request, session, url_for

from features.account import delete_entries, new_user, send_reset_link, set_password, verify_password
from features.groups import remove_from_groups
from shared import ledger
from shared.server import (
    app, db, end_sessions, forget_attempts, is_demo, load_entries, load_settings, notifications_collection, problem, too_many,
    users_collection, valid_email,
)

IDLE = 30 * 60          # seconds without a click before the admin must sign in again
BALANCE_AGE = 10 * 60   # working out a balance reads every entry, so keep it this long
LOG_LENGTH = 100
LETTERS = 'abcdefghjkmnpqrstuvwxyz23456789'  # no 0, o, 1, l or i, which look alike
_balances = {}          # email: (when, balance)


# ═══ Signing in ══════════════════════════════════════════════════════════════════════════════════════════════════


def admin_account():
    return os.getenv('ADMIN_EMAIL', '').strip().lower(), os.getenv('ADMIN_PASSWORD_HASH', '').strip()


def admin_key():
    """Kept in the session, so a new admin password signs out everyone who used the old one."""
    return hashlib.sha256('|'.join(admin_account()).encode()).hexdigest()


def is_admin():
    saved = session.get('admin') or {}
    return (all(admin_account()) and hmac.compare_digest(str(saved.get('key')), admin_key())
            and time.time() - saved.get('seen', 0) < IDLE)


def admin_only(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not is_admin():
            session.pop('admin', None)
            return jsonify({'success': False, 'signed_out': True, 'message': 'Please sign in again.'}), 401
        if is_demo():  # otherwise every collection below would be the made-up one
            for key in ('demo_id', 'user_email', 'user_name'):
                session.pop(key, None)
        session['admin'] = {**session['admin'], 'seen': time.time()}
        if not db:
            return jsonify({'success': False, 'message': 'Database not available.'})
        try:
            return f(*args, **kwargs)
        except Exception as e:
            return problem(e)
    return decorated


@app.route('/admin')
def admin():
    signed_in = is_admin()
    if signed_in:
        session['admin'] = {**session['admin'], 'seen': time.time()}
    page = app.make_response(render_template('admin.html', signed_in=signed_in, ready=all(admin_account())))
    page.headers['X-Robots-Tag'] = 'noindex'
    return page


@app.route('/admin/sign-in', methods=['POST'])
def admin_sign_in():
    body = request.get_json(silent=True) or {}
    email, stored = admin_account()
    if not email or not stored:
        return jsonify({'success': False, 'message': 'The admin sign-in is not set up yet.'})
    # Counted for everyone together: an address can be faked, and only one person needs this page
    if too_many('admin', 'sign-in', 10, 15):
        return jsonify({'success': False, 'message': 'Too many attempts. Please wait 15 minutes.'})
    right_password = verify_password(str(body.get('password') or ''), stored)
    right_email = hmac.compare_digest(str(body.get('email') or '').strip().lower().encode(), email.encode())
    if not (right_email and right_password):
        return jsonify({'success': False, 'message': 'Wrong email or password.'})
    forget_attempts('admin', 'sign-in')
    session['admin'] = {'key': admin_key(), 'seen': time.time()}
    return jsonify({'success': True})


@app.route('/admin/sign-out', methods=['POST'])
def admin_sign_out():
    session.pop('admin', None)
    return redirect(url_for('admin'))


# ═══ Reading ═════════════════════════════════════════════════════════════════════════════════════════════════════


def day(value):
    when = ledger.to_ist(value)
    return when.strftime('%Y-%m-%d') if when else ''


def user_for_page(doc):
    """Only these fields may leave the server. The record also holds the password code."""
    data = doc.to_dict()
    return {'email': doc.id, 'name': data.get('name') or doc.id.split('@')[0], 'joined': day(data.get('created_at')),
            'last_seen': day(data.get('last_login')), 'paused': data.get('paused') is True,
            'temporary': data.get('temporary_password') is True}


def find_user(body):
    """Return (email, record) for the user named in a request, or (email, None)."""
    email = str(body.get('email') or '').strip().lower()
    doc = users_collection.document(email).get() if valid_email(email) and '/' not in email else None
    return email, doc.to_dict() if doc and doc.exists else None


NOT_FOUND = {'success': False, 'message': 'This user was not found. Refresh the page.'}


@app.route('/api/admin/users', methods=['GET'])
@admin_only
def list_users():
    users = [user_for_page(doc) for doc in users_collection.stream()]
    users.sort(key=lambda u: u['name'].lower())
    users.sort(key=lambda u: u['joined'], reverse=True)
    return jsonify({'success': True, 'users': users, 'today': datetime.now(ledger.IST).strftime('%Y-%m-%d'), 'log': read_log()})


@app.route('/api/admin/balances', methods=['POST'])
@admin_only
def user_balances():
    """The balance each person sees on Home. The entries are added up here and never sent."""
    body = request.get_json(silent=True) or {}
    emails = [e for e in dict.fromkeys(body.get('emails') or []) if isinstance(e, str) and valid_email(e) and '/' not in e][:25]
    now = time.time()
    missing = [e for e in emails if body.get('fresh') is True or now - _balances.get(e, (0, 0))[0] > BALANCE_AGE]
    if missing:
        entries = load_entries(missing)
        with ThreadPoolExecutor(max_workers=8) as pool:
            settings = dict(zip(missing, pool.map(load_settings, missing)))
        if len(_balances) > 5000:
            _balances.clear()
        for email in missing:
            _balances[email] = (now, ledger.available(entries[email], settings[email]))
    return jsonify({'success': True, 'balances': {e: _balances[e][1] for e in emails if e in _balances}})


# ═══ What the admin did ══════════════════════════════════════════════════════════════════════════════════════════


def hidden_email(email):
    """ra***@gmail.com: enough to recognise, but removing a user does not leave their address behind."""
    name, _, place = email.partition('@')
    return f'{name[:2]}***@{place}'


def read_log():
    doc = db.collection('admin').document('log').get()
    return (doc.to_dict() or {}).get('items', []) if doc.exists else []


def write_log(action, email):
    """A failure here must not hide that the change itself worked."""
    try:
        item = {'at': datetime.now(ledger.IST).strftime('%Y-%m-%d %H:%M'), 'action': action, 'who': hidden_email(email)}
        db.collection('admin').document('log').set({'items': [item, *read_log()][:LOG_LENGTH]})
    except Exception as e:
        print(f"Writing the admin log failed: {type(e).__name__}")


# ═══ Changing ════════════════════════════════════════════════════════════════════════════════════════════════════


def clean_name(value):
    return ' '.join(str(value or '').split())[:80]


def temporary_password():
    """About 59 bits of chance, in groups of four so it is easy to read out."""
    return '-'.join(''.join(secrets.choice(LETTERS) for _ in range(4)) for _ in range(3))


@app.route('/api/admin/users', methods=['POST'])
@admin_only
def add_user():
    body = request.get_json(silent=True) or {}
    name, email = clean_name(body.get('name')), str(body.get('email') or '').strip().lower()
    if len(name) < 2:
        return jsonify({'success': False, 'message': 'Type their name.'})
    if not valid_email(email) or '/' in email:
        return jsonify({'success': False, 'message': 'Type a valid email address.'})
    if users_collection.document(email).get().exists:
        return jsonify({'success': False, 'message': 'This email already has an account.'})
    password = temporary_password()
    new_user(name, email, password, last_login=None, temporary_password=True)
    write_log('Added', email)
    return jsonify({'success': True, 'password': password, 'message': f'{name} is added.'})


@app.route('/api/admin/users', methods=['PUT'])
@admin_only
def edit_user():
    """Change the name, or pause and resume. The email cannot change: every entry and group is filed under it."""
    body = request.get_json(silent=True) or {}
    email, user = find_user(body)
    if user is None:
        return jsonify(NOT_FOUND)
    if 'paused' in body:
        paused = body['paused'] is True
        users_collection.document(email).update({'paused': paused})
        if paused:
            end_sessions(email)
        write_log('Paused' if paused else 'Resumed', email)
        return jsonify({'success': True, 'message': 'Paused. They are signed out and cannot sign in.' if paused else 'They can sign in again.'})
    name = clean_name(body.get('name'))
    if len(name) < 2:
        return jsonify({'success': False, 'message': 'Type their name.'})
    users_collection.document(email).update({'name': name})
    write_log('Changed the name of', email)
    return jsonify({'success': True, 'message': 'Name saved.'})


@app.route('/api/admin/users/password', methods=['POST'])
@admin_only
def help_with_password():
    body = request.get_json(silent=True) or {}
    email, user = find_user(body)
    if user is None:
        return jsonify(NOT_FOUND)
    if body.get('way') == 'link':
        if too_many('reset', email, 4, 60):
            return jsonify({'success': False, 'message': 'Several reset emails were already sent. Try again in an hour.'})
        try:
            send_reset_link(email, user.get('name'))
        except Exception as e:
            return problem(e, 'Could not send the email. Make a temporary password instead.')
        write_log('Sent a reset link to', email)
        return jsonify({'success': True, 'message': 'Reset link sent. Ask them to look in Spam too.'})
    password = temporary_password()
    set_password(email, password, temporary=True)
    end_sessions(email)  # whoever used the old password is out
    forget_attempts('login', email)
    write_log('Made a temporary password for', email)
    return jsonify({'success': True, 'password': password, 'message': 'Temporary password made.'})


@app.route('/api/admin/users', methods=['DELETE'])
@admin_only
def remove_user():
    body = request.get_json(silent=True) or {}
    email, user = find_user(body)
    if user is None:
        return jsonify(NOT_FOUND)
    if str(body.get('confirm') or '').strip().lower() != email:
        return jsonify({'success': False, 'message': 'Type their email exactly to confirm.'})
    try:
        # Paused first, so nothing new is saved meanwhile. The account itself goes last: if a step fails, it is still listed to try again
        users_collection.document(email).update({'paused': True})
        end_sessions(email)
        remove_from_groups(email)
        delete_entries(email)
        notifications_collection.document(email).delete()
        try:
            auth.delete_user(auth.get_user_by_email(email).uid)
        except auth.UserNotFoundError:
            pass
        users_collection.document(email).delete()
    except Exception as e:
        return problem(e, 'Stopped before everything was removed. The account is paused. Please try again.')
    _balances.pop(email, None)
    write_log('Removed', email)
    return jsonify({'success': True, 'message': 'The account and all its entries are removed.'})
