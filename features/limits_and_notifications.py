"""
Spending limits and notifications: decide when spending deserves one, then show it in the app and send it to phones and email.

Phone and computer notifications use the Web Push standard. Messages are encrypted for one browser and signed with
VAPID_PRIVATE_KEY, so the push service knows they are ours. Make a key with "python tools/make_notification_key.py".
"""
import base64
import json
import os
import re
import secrets
import time
from datetime import datetime
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import jsonify, request, session
from pywebpush import webpush, WebPushException

from shared.server import (
    app, current_store, db, deliver_email, email_ready, is_demo, load_settings, load_transactions, login_required,
    notifications_collection, problem, run_later, user_settings_collection,
)
from shared import ledger


# ═══ When to notify ══════════════════════════════════════════════════════════════════════════════════════════════

DEFAULT_CHOICES = {"limits": True, "savings": True, "unusual": True, "groups": True, "email": False}
NEAR = 80            # percent of a limit
UNUSUAL_MONTH = 1.25       # times a usual month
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
    return {key: bool(saved.get(key, default)) for key, default in DEFAULT_CHOICES.items()}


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
    if wanted["unusual"] and not over and money["usual"] and spent >= money["usual"] * UNUSUAL_MONTH:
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


# ═══ Sending to phones and computers ═════════════════════════════════════════════════════════════════════════════

# The address comes from the browser, so only ever send to real push services
SERVICES = re.compile(r"(fcm\.googleapis\.com|[a-z0-9.-]+\.(push\.services\.mozilla\.com|notify\.windows\.com|push\.apple\.com))")
CONTACT = "https://finanalyzer-app.onrender.com"  # only a plain address works, no path after it


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def private_key():
    return os.getenv("VAPID_PRIVATE_KEY", "").strip()


def public_key():
    """Return the key browsers need, or None when notifications are not set up."""
    try:
        raw = base64.urlsafe_b64decode(private_key() + "=" * (-len(private_key()) % 4))
        key = ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1()).public_key()
    except ValueError:
        return None
    return encode(key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def clean_device(data):
    """Check what a browser sent. Returns None when it is not a real push address."""
    if not isinstance(data, dict) or not isinstance(data.get("keys"), dict):
        return None
    endpoint, keys = data.get("endpoint"), {name: data["keys"].get(name) for name in ("p256dh", "auth")}
    if not isinstance(endpoint, str) or len(endpoint) > 1000:
        return None
    if not all(isinstance(value, str) and re.fullmatch(r"[\w-]{16,120}=*", value) for value in keys.values()):
        return None
    try:
        address = urlsplit(endpoint)
        ok = address.scheme == "https" and not address.username and address.port in (None, 443) and SERVICES.fullmatch(address.hostname or "")
    except ValueError:
        return None
    return {"endpoint": endpoint, "keys": keys} if ok else None


def send_push(device, alert):
    """Returns "sent", "gone" (this browser no longer wants them) or "failed"."""
    try:
        webpush(device, json.dumps({key: alert[key] for key in ("key", "title", "text", "url")}),
                vapid_private_key=private_key(), vapid_claims={"sub": CONTACT}, ttl=24 * 3600, timeout=10)
        return "sent"
    except WebPushException as e:
        status = getattr(e.response, "status_code", None)
        print(f"Push failed: {status}")
        return "gone" if status in (404, 410) else "failed"
    except Exception as e:
        print(f"Push failed: {type(e).__name__}")
        return "failed"


# ═══ Limits, the bell and settings ═══════════════════════════════════════════════════════════════════════════════


@app.route('/api/user-settings/spending-alerts', methods=['POST'])
@login_required
def add_spending_alert():
    """Add a new spending alert"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        limit = float(data.get('limit') or 0)
        if not 0 < limit < 1e9:
            return jsonify({'success': False, 'message': 'Enter a limit above zero.'})
        if data.get('type', 'monthly') not in PERIODS or data.get('category', 'all') not in ('all', *ledger.CATEGORIES):
            return jsonify({'success': False, 'message': 'Choose a period and a category.'})

        alert = {
            'id': secrets.token_hex(8),
            'name': str(data.get('name') or 'Limit').strip()[:60],
            'type': data.get('type', 'monthly'),  # daily, weekly, monthly
            'limit': limit,
            'category': data.get('category', 'all'),  # all or specific category
            'enabled': True,
            'created_at': datetime.now()
        }
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        settings_ref = user_settings_collection.document(user_email)
        settings_doc = settings_ref.get()
        
        if settings_doc.exists:
            settings = settings_doc.to_dict()
            alerts = settings.get('spending_alerts', [])
        else:
            alerts = []
        
        alerts.append(alert)
        
        settings_ref.set({
            'spending_alerts': alerts,
            'updated_at': datetime.now()
        }, merge=True)
        
        return jsonify({'success': True, 'message': 'Limit added.', 'alerts': check_alerts(user_email)})
    except Exception as e:
        return problem(e)


@app.route('/api/user-settings/spending-alerts/<alert_id>', methods=['DELETE'])
@login_required
def delete_spending_alert(alert_id):
    """Delete a spending alert"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        settings_ref = user_settings_collection.document(user_email)
        settings_doc = settings_ref.get()
        
        if not settings_doc.exists:
            return jsonify({'success': False, 'message': 'Settings not found'})
        
        settings = settings_doc.to_dict()
        alerts = settings.get('spending_alerts', [])
        
        # Remove alert with matching ID
        alerts = [a for a in alerts if a.get('id') != alert_id]
        
        settings_ref.update({
            'spending_alerts': alerts,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Limit removed.'})
    except Exception as e:
        return problem(e)


@app.route('/api/user-settings/spending-alerts/<alert_id>/toggle', methods=['PUT'])
@login_required
def toggle_spending_alert(alert_id):
    """Enable/disable a spending alert"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        settings_ref = user_settings_collection.document(user_email)
        settings_doc = settings_ref.get()
        
        if not settings_doc.exists:
            return jsonify({'success': False, 'message': 'Settings not found'})
        
        settings = settings_doc.to_dict()
        alerts = settings.get('spending_alerts', [])
        
        # Toggle alert
        for alert in alerts:
            if alert.get('id') == alert_id:
                alert['enabled'] = not alert.get('enabled', True)
                break
        
        settings_ref.update({
            'spending_alerts': alerts,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Limit updated.', 'alerts': check_alerts(user_email)})
    except Exception as e:
        return problem(e)


MAX_DEVICES = 8


def check_alerts(email, transactions=None, settings=None, send=True):
    """
    Work out which alerts are new, store them and send them. Returns the new ones for the page to show.
    A problem here must never make saving an entry look failed, so it only returns an empty list.
    """
    try:
        settings = load_settings(email) if settings is None else settings
        alerts = find_alerts(load_transactions(email) if transactions is None else transactions, settings)
        if not alerts:
            return []
        reference = notifications_collection.document(email)
        doc = reference.get()
        saved = doc.to_dict() if doc.exists else {}
        new, stored = add_new(alerts, saved)
        if not new:
            return []
        reference.set(stored, merge=True)
        if send and not is_demo():
            # Sending can take seconds, so the page does not wait for it
            use_email = preferences(settings)['email'] and email_ready()
            run_later(deliver_alerts, current_store(), email, new, saved.get('devices') or [], use_email)
        return new
    except Exception as e:
        print(f"Checking alerts failed: {type(e).__name__}")
        return []


def deliver_alerts(store, email, alerts, devices, use_email):
    """Runs in the background, where there is no session. Returns how many devices and emails worked."""
    reached, gone = 0, []
    for device in devices:
        results = [send_push(device, alert) for alert in alerts]
        reached += 'sent' in results
        if 'gone' in results:
            gone.append(device['endpoint'])
    if gone:
        try:
            reference = store.collection('notifications').document(email)
            kept = [d for d in (reference.get().to_dict() or {}).get('devices') or [] if d['endpoint'] not in gone]
            reference.set({'devices': kept}, merge=True)
        except Exception as e:
            print(f"Removing an old device failed: {type(e).__name__}")
    mailed = False
    if use_email:
        subject = alerts[0]['title'] if len(alerts) == 1 else f'{len(alerts)} alerts about your spending'
        body = '\n\n'.join(f"{alert['title']}\n{alert['text']}" for alert in alerts)
        mailed = deliver_email(email, f'FinAnalyzer: {subject}',
                               f'{body}\n\nThis is based on the entries you added. You can turn these emails off in Settings.')
    return reached, mailed


@app.route('/api/notifications', methods=['GET'])
@login_required
def list_notifications():
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        doc = notifications_collection.document(session['user_email']).get()
        saved = doc.to_dict() if doc.exists else {}
        return jsonify({
            'success': True, 'items': saved.get('items') or [], 'unread': sum(not i['read'] for i in saved.get('items') or []),
            'devices': len(saved.get('devices') or []), 'push_key': None if is_demo() else public_key(),
            'email_ready': email_ready() and not is_demo(),
        })
    except Exception as e:
        print(f"Loading notifications failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not load your notifications.'})


@app.route('/api/notifications/read', methods=['POST'])
@login_required
def mark_notifications_read():
    try:
        reference = notifications_collection.document(session['user_email'])
        doc = reference.get()
        items = (doc.to_dict() if doc.exists else {}).get('items') or []
        if any(not item['read'] for item in items):
            reference.set({'items': [dict(item, read=True) for item in items]}, merge=True)
        return jsonify({'success': True})
    except Exception as e:
        print(f"Marking notifications failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not update your notifications.'})


@app.route('/api/user-settings/notify', methods=['PUT'])
@login_required
def set_notification_choices():
    data = request.get_json(silent=True) or {}
    chosen = {key: bool(data[key]) for key in DEFAULT_CHOICES if key in data}
    if chosen.get('email') and (is_demo() or not email_ready()):
        return jsonify({'success': False, 'message': 'The demo cannot send email.' if is_demo() else 'Email is not set up on this server yet.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        user_settings_collection.document(session['user_email']).set({'notify': chosen}, merge=True)
    except Exception as e:
        print(f"Saving notification choices failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not save that. Please try again.'})
    return jsonify({'success': True, 'message': 'Saved.', 'alerts': check_alerts(session['user_email'])})


@app.route('/api/notifications/devices', methods=['POST', 'DELETE'])
@login_required
def change_device():
    """Start or stop sending notifications to one browser."""
    if is_demo():
        return jsonify({'success': False, 'message': 'Create an account to get notifications on your device.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    data = request.get_json(silent=True) or {}
    device = clean_device(data)
    if request.method == 'POST' and not device:
        return jsonify({'success': False, 'message': 'This browser cannot receive notifications.'})
    try:
        reference = notifications_collection.document(session['user_email'])
        doc = reference.get()
        devices = [d for d in (doc.to_dict() if doc.exists else {}).get('devices') or [] if d['endpoint'] != data.get('endpoint')]
        if request.method == 'POST':
            devices.append(device)
        reference.set({'devices': devices[-MAX_DEVICES:]}, merge=True)
    except Exception as e:
        print(f"Saving a device failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not save this device. Please try again.'})
    return jsonify({'success': True, 'message': 'Notifications are on for this device.' if request.method == 'POST' else 'Notifications are off for this device.'})


@app.route('/api/notifications/test', methods=['POST'])
@login_required
def send_test_notification():
    if is_demo():
        return jsonify({'success': False, 'message': 'The demo cannot send notifications outside the app.'})
    if time.time() - session.get('tested_at', 0) < 20:
        return jsonify({'success': False, 'message': 'Please wait a few seconds before the next test.'})
    email = session['user_email']
    try:
        doc = notifications_collection.document(email).get()
        devices = (doc.to_dict() if doc.exists else {}).get('devices') or []
        use_email = preferences(load_settings(email))['email'] and email_ready()
    except Exception as e:
        print(f"Test notification failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not send a test. Please try again.'})
    if not devices and not use_email:
        return jsonify({'success': False, 'message': 'Turn on this device or email first.'})
    session['tested_at'] = time.time()
    alert = {'key': 'test', 'title': 'Notifications are working', 'text': 'You will hear from FinAnalyzer when you spend too much.', 'url': '/settings#notifications'}
    reached, mailed = deliver_alerts(current_store(), email, [alert], devices, use_email)
    parts = [f"{reached} device{'' if reached == 1 else 's'}"] * bool(reached) + ['your email'] * mailed
    if not parts:
        return jsonify({'success': False, 'message': 'The test could not be delivered. Turn the device off and on, then try again.'})
    return jsonify({'success': True, 'message': f"Test sent to {' and '.join(parts)}."})
