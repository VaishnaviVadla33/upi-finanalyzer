"""
Shared by every feature: the Flask app, the database, sign-in checks, limits, email and error pages.

A feature file imports what it needs from here. Nothing here may import a feature.
"""
import hashlib
import json
import os
import re
import secrets
import smtplib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.mime.text import MIMEText
from functools import wraps
from pathlib import Path

import certifi
import firebase_admin
from dotenv import load_dotenv
from firebase_admin import credentials, firestore
from flask import Flask, has_request_context, jsonify, redirect, render_template, request, session, url_for
from google.cloud.firestore_v1.base_query import FieldFilter
from werkzeug.local import LocalProxy

os.environ['REQUESTS_CA_BUNDLE'] = certifi.where()
os.environ['SSL_CERT_FILE'] = certifi.where()
os.environ['GRPC_DEFAULT_SSL_ROOTS_FILE_PATH'] = certifi.where()
os.environ['GRPC_VERBOSITY'] = 'ERROR'
os.environ['GRPC_TRACE'] = ''

from shared import demo_store, ledger  # noqa: E402

load_dotenv()  # before anything below reads a setting

ROOT = Path(__file__).resolve().parent.parent  # the project folder, which holds templates/ and static/
app = Flask(__name__, root_path=str(ROOT), template_folder='templates', static_folder='static')

# Anyone who knows this key can sign in as anyone. Without one, use a random key: people sign in again after a restart
app.secret_key = os.getenv('SECRET_KEY') or secrets.token_hex(32)
app.config['SESSION_COOKIE_SECURE'] = bool(os.getenv('RENDER'))  # the live site is HTTPS only
app.config['MAX_CONTENT_LENGTH'] = 12 * 1024 * 1024  # one screenshot per request
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)  # counted from the last visit

# ── Firebase ──────────────────────────────────────────────────────────────────
try:
    # Method 1: Try Render Secret File first (production)
    secret_file_path = "/etc/secrets/FIREBASE_CREDENTIALS.json"
    if os.path.exists(secret_file_path):
        print(f"✅ Found Firebase credentials at: {secret_file_path}")
        cred = credentials.Certificate(secret_file_path)
        firebase_admin.initialize_app(cred)
        db = firestore.client()
        print("✅ Firebase initialized from Secret File")
    
    # Method 2: Try environment variable (backup)
    elif os.getenv('FIREBASE_CREDENTIALS_JSON'):
        print("🔄 Trying Firebase credentials from environment variable")
        firebase_creds_json = os.getenv('FIREBASE_CREDENTIALS_JSON')
        cred_dict = json.loads(firebase_creds_json)
        # Fix newline escaping in private key
        if 'private_key' in cred_dict:
            cred_dict['private_key'] = cred_dict['private_key'].replace('\\n', '\n')
        cred = credentials.Certificate(cred_dict)
        firebase_admin.initialize_app(cred)
        db = firestore.client()
        print("✅ Firebase initialized from environment variable")
    
    # Method 3: Try local file (development)
    else:
        firebase_key_path = os.getenv('FIREBASE_KEY_PATH', 'FIREBASE_CREDENTIALS.json')
        if os.path.exists(firebase_key_path):
            print(f"✅ Found local Firebase credentials at: {firebase_key_path}")
            cred = credentials.Certificate(firebase_key_path)
            firebase_admin.initialize_app(cred)
            db = firestore.client()
            print("✅ Firebase initialized from local file")
        else:
            print("❌ No Firebase credentials found")
            db = None
            
except Exception as e:
    print(f"❌ Firebase initialization failed: {str(e)}")
    db = None

real_db = db


def current_store():
    """Demo visitors get their own in-memory data. Everyone else gets Firestore."""
    if has_request_context() and session.get('demo_id'):
        return demo_store.store_for(session['demo_id'])
    return real_db


def is_demo():
    return bool(session.get('demo_id'))


# These look up the right store on every use, so no route can mix the two up
db = LocalProxy(current_store)
credit_collection = LocalProxy(lambda: current_store().collection('credit_transactions'))
debit_collection  = LocalProxy(lambda: current_store().collection('debit_transactions'))
groups_collection = LocalProxy(lambda: current_store().collection('groups'))
users_collection  = LocalProxy(lambda: current_store().collection('users'))
user_settings_collection = LocalProxy(lambda: current_store().collection('user_settings'))
notifications_collection = LocalProxy(lambda: current_store().collection('notifications'))


# ═══ Reading what is saved ═══════════════════════════════════════════════════════════════════════════════════════


def load_settings(email):
    doc = user_settings_collection.document(email).get()
    return doc.to_dict() if doc.exists else {}


def load_entries(emails):
    """Return {email: entries}, asking the database for everyone at the same time."""
    store = current_store()  # the threads below have no session to find it with

    def load(job):
        email, kind = job
        docs = store.collection(f'{kind}_transactions').where(filter=FieldFilter('submitted_by', '==', email)).get()
        return email, [ledger.clean_transaction(doc.id, doc.to_dict(), kind) for doc in docs]

    entries = {email: [] for email in emails}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for email, found in pool.map(load, [(email, kind) for email in entries for kind in ('credit', 'debit')]):
            entries[email] += found
    return entries


def load_transactions(email):
    """Return everything this person has saved, in the shape the pages use."""
    return load_entries([email])[email]


# ═══ Email ═══════════════════════════════════════════════════════════════════════════════════════════════════════

EMAIL_RE = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')


def valid_email(e: str) -> bool:
    return bool(e and EMAIL_RE.match(e))


def send_email_notification(to_email, subject, body):
    if is_demo():
        return False  # anyone can open the demo, so it must never send email
    return deliver_email(to_email, subject, body)


def email_ready():
    return bool(os.getenv('SENDER_EMAIL', '').strip() and os.getenv('SENDER_APP_PASSWORD', '').strip())


def deliver_email(to_email, subject, body):
    """Send one email with Gmail. Runs outside a request too, so the caller must rule out demo visitors."""
    try:
        if not email_ready():
            return False
        SENDER_EMAIL = os.environ['SENDER_EMAIL'].strip()
        SENDER_PASSWORD = os.environ['SENDER_APP_PASSWORD'].strip()
        
        msg = MIMEText(body)
        msg['Subject'] = subject
        msg['From'] = SENDER_EMAIL
        msg['To'] = to_email
        
        with smtplib.SMTP('smtp.gmail.com', 587, timeout=10) as server:
            server.starttls()
            server.login(SENDER_EMAIL, SENDER_PASSWORD)
            server.send_message(msg)
        
        return True
    except Exception as e:
        print(f"Email failed: {type(e).__name__}")
        return False


# ═══ Errors, limits and sign-in checks ═══════════════════════════════════════════════════════════════════════════


def run_later(function, *args):
    threading.Thread(target=function, args=args, daemon=True).start()


def problem(error, message='Something went wrong. Please try again.'):
    """Log only the type of error: its text can hold private details, so it must not reach the page either."""
    print(f"{request.method} {request.url_rule} failed: {type(error).__name__}")
    return jsonify({'success': False, 'message': message})

_attempts, _attempts_lock = {}, threading.Lock()


def too_many(action, who, limit, minutes):
    """Count one attempt, and return True when there were too many. Kept in memory, so a restart clears it."""
    now, key = time.time(), (action, who)
    with _attempts_lock:
        if len(_attempts) > 5000:
            for old in [k for k, times in _attempts.items() if now - times[-1] > 3600]:
                del _attempts[old]
        recent = [at for at in _attempts.get(key, []) if now - at < minutes * 60]
        _attempts[key] = recent + [now]
        return len(recent) >= limit


def forget_attempts(action, who):
    with _attempts_lock:
        _attempts.pop((action, who), None)


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_email' not in session:
            return redirect(url_for('auth_page'))
        return f(*args, **kwargs)
    return decorated


@app.before_request
def leave_demo_for_real_account():
    """Signing in or up must use the real database, never the demo one."""
    if is_demo() and request.path in ('/auth', '/login', '/register', '/api/forgot-password', '/reset-password'):
        session.clear()


_ended, SESSION_CHECK = {}, 60  # seconds between looking in the database for each person


def ended_sessions(email):
    """The database record that ends someone's sign-ins. It is named by a code, so no email stays after an account is removed."""
    return real_db.collection('ended_sessions').document(hashlib.sha256(email.encode()).hexdigest())


def end_sessions(email):
    """Sign this person out everywhere. Sign-ins after this moment work as usual."""
    now = time.time()
    ended_sessions(email).set({'at': now})
    _ended[email] = (now, now)


@app.before_request
def stop_ended_sessions():
    """A sign-in lasts 30 days in the browser, so removing or pausing an account must end it here."""
    email = session.get('user_email')
    if not email or is_demo() or real_db is None or request.endpoint == 'static':
        return
    checked_at, ended_at = _ended.get(email, (0, 0))
    if time.time() - checked_at > SESSION_CHECK:
        try:
            ended_at = (ended_sessions(email).get().to_dict() or {}).get('at')
        except Exception as e:
            print(f"Checking a sign-in failed: {type(e).__name__}")  # a short database problem must not sign everyone out
        if len(_ended) > 5000:
            _ended.clear()
        _ended[email] = (time.time(), ended_at if isinstance(ended_at, (int, float)) else 0)
        ended_at = _ended[email][1]
    if ended_at and ended_at >= session.get('since', 0):  # equal counts too: clocks move in small steps
        for key in ('user_email', 'user_name', 'since', 'temporary_password'):
            session.pop(key, None)


@app.context_processor
def page_defaults():
    return {'demo': is_demo(), 'categories': ledger.CATEGORIES, 'user_email': session.get('user_email', '')}


@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(500)
def show_error(error):
    message = 'Something went wrong. Please try again.' if error.code == 500 else 'That page was not found.'
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'message': message}), error.code
    return render_template('error.html', message=message), error.code


@app.after_request
def add_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'  # reset links carry a code in their address
    if request.path.startswith(('/api/', '/admin')):
        response.headers['Cache-Control'] = 'no-store'
    elif request.endpoint == 'static' and 'v' in request.args:
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return response


@app.url_defaults
def version_static_files(endpoint, values):
    """Put each file's change time in its address, so browsers can keep it until it really changes."""
    if endpoint == 'static' and 'filename' in values:
        try:
            values['v'] = int(os.path.getmtime(os.path.join(app.static_folder, values['filename'])))
        except OSError:
            pass


# ═══ Files the browser asks for ══════════════════════════════════════════════════════════════════════════════════


@app.route('/favicon.ico')
def favicon():
    return app.send_static_file('favicon.ico')


@app.route('/sw.js')
def service_worker():
    # Served from the top folder, because a service worker only covers pages below its own address
    response = app.send_static_file('js/sw.js')
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/health')
def health_check():
    """Tells the hosting service that the app is up, without describing the server to strangers."""
    return jsonify({'status': 'healthy' if real_db else 'no database'}), 200 if real_db else 503


@app.route('/.well-known/appspecific/com.chrome.devtools.json')
def chrome_devtools():
    return '', 204
