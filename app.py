from flask import Flask, request, jsonify, render_template, session, redirect, url_for, has_request_context
from werkzeug.local import LocalProxy
from PIL import Image
import pytesseract
import re
import hmac
import hashlib
import secrets
from datetime import datetime, timedelta
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import json                          # ← REQUIRED for load_firebase_config()
import firebase_admin
from firebase_admin import credentials, firestore, auth
from google.cloud.firestore_v1.base_query import FieldFilter
from dotenv import load_dotenv
from functools import wraps
import smtplib
from email.mime.text import MIMEText
import certifi
import requests

os.environ['REQUESTS_CA_BUNDLE']               = certifi.where()
os.environ['SSL_CERT_FILE']                    = certifi.where()
os.environ['GRPC_DEFAULT_SSL_ROOTS_FILE_PATH'] = certifi.where()
os.environ['GRPC_VERBOSITY'] = 'ERROR'
os.environ['GRPC_TRACE']     = ''


import demo_store
import gemini_ocr
import ledger
import notifications
import payees
import planner
import prepay
import push
import savings
import split
import unspent
import worth
from receipt_methods import available_methods, extract_transaction_details

load_dotenv()  # before anything below reads a setting

app = Flask(__name__, template_folder='templates', static_folder='static')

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

def load_firebase_config():
    """
    Load Firebase CLIENT config from environment variables.
    ALWAYS returns a dict (never None) so the API endpoint never errors.
    """
    try:
        config = {
            "apiKey": os.getenv('FIREBASE_API_KEY'),
            "authDomain": os.getenv('FIREBASE_AUTH_DOMAIN'),
            "databaseURL": os.getenv('FIREBASE_DATABASE_URL'),
            "projectId": os.getenv('FIREBASE_PROJECT_ID'),
            "storageBucket": os.getenv('FIREBASE_STORAGE_BUCKET'),
            "messagingSenderId": os.getenv('FIREBASE_MESSAGING_SENDER_ID'),
            "appId": os.getenv('FIREBASE_APP_ID'),
            "measurementId": os.getenv('FIREBASE_MEASUREMENT_ID')
        }
        
        # Check if all required fields are present
        required_fields = ['apiKey', 'authDomain', 'projectId', 'storageBucket', 'messagingSenderId', 'appId']
        missing_fields = [field for field in required_fields if not config.get(field)]
        
        if missing_fields:
            # Return empty config to prevent errors
            return {}
            
        return config
    except Exception as e:
        return {}

# Load once at startup so we can see any errors in the console immediately
FIREBASE_CLIENT_CONFIG = load_firebase_config()

# ── Tesseract ─────────────────────────────────────────────────────────────────
def configure_tesseract():
    """Configure Tesseract OCR path for different environments"""
    # Set environment variable for tessdata
    possible_tessdata_paths = [
        '/usr/share/tesseract-ocr/4.00/tessdata/',
        '/usr/share/tesseract-ocr/5/tessdata/',
        '/usr/share/tessdata/',
        '/usr/local/share/tessdata/',
    ]
    
    for tessdata_path in possible_tessdata_paths:
        if os.path.exists(tessdata_path):
            os.environ['TESSDATA_PREFIX'] = tessdata_path
            print(f"✅ Set TESSDATA_PREFIX to: {tessdata_path}")
            break
    else:
        print("❌ No tessdata directory found")
    
    paths = [
        '/usr/bin/tesseract',  # Docker/Linux (production)
        'tesseract',  # System PATH
        r'C:\Program Files\Tesseract-OCR\tesseract.exe',  # Windows
        r'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',  # Windows x86
        r'C:\Users\{}\AppData\Local\Tesseract-OCR\tesseract.exe'.format(os.getenv('USERNAME', '')),  # Windows local
    ]
    
    for p in paths:
        if os.path.exists(p) or p == 'tesseract':
            pytesseract.pytesseract.tesseract_cmd = p
            print(f"✅ Tesseract configured at: {p}")
            
            # Test Tesseract configuration
            try:
                version = pytesseract.get_tesseract_version()
                print(f"✅ Tesseract version: {version}")
                
                # Test language availability
                langs = pytesseract.get_languages()
                print(f"✅ Available languages: {langs}")
                
                if 'eng' in langs:
                    print("✅ English language data available")
                else:
                    print("❌ English language data NOT available")
                    
            except Exception as e:
                print(f"❌ Tesseract test failed: {e}")
            
            return
    
    print("❌ Tesseract not found in any expected location")
    # Try to find tesseract in PATH
    import shutil
    tesseract_path = shutil.which('tesseract')
    if tesseract_path:
        pytesseract.pytesseract.tesseract_cmd = tesseract_path
        print(f"✅ Tesseract found in PATH: {tesseract_path}")
    else:
        print("❌ Tesseract not found in PATH either")

configure_tesseract()

# ── Password helpers ──────────────────────────────────────────────────────────
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h    = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100_000)
    return salt + h.hex()

def verify_password(password: str, stored: str) -> bool:
    try:
        if not stored or len(stored) < 32:
            return False
        salt = stored[:32]
        h    = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100_000)
        return hmac.compare_digest(h.hex(), stored[32:])
    except Exception:
        return False

# ── Validation ────────────────────────────────────────────────────────────────
EMAIL_RE = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')

def valid_email(e: str) -> bool:
    return bool(e and EMAIL_RE.match(e))

# ── Email Notification Helpers ────────────────────────────────────────────────
def send_email_notification(to_email, subject, body):
    if is_demo():
        return False  # anyone can open the demo, so it must never send email
    return deliver_email(to_email, subject, body)


def email_ready():
    return bool(os.getenv('SENDER_APP_PASSWORD', '').strip())


def deliver_email(to_email, subject, body):
    """Send one email with Gmail. Runs outside a request too, so the caller must rule out demo visitors."""
    try:
        SENDER_EMAIL = os.getenv('SENDER_EMAIL', 'baluvadla444@gmail.com')
        SENDER_PASSWORD = os.getenv('SENDER_APP_PASSWORD', '').strip()
        
        if not SENDER_PASSWORD:
            return False
        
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

def send_savings_report_email(user_email, savings_data):
    """Send monthly savings report email"""
    subject = f"💰 Your Monthly Savings Report - {datetime.now().strftime('%B %Y')}"
    
    status_emoji = "🎉" if savings_data['status'] == 'achieved' else ("⚠️" if savings_data['status'] == 'negative' else "📊")
    
    body = f"""Hi there!

Here's your monthly savings report:

{status_emoji} Savings Status: {savings_data['status'].replace('_', ' ').title()}

📊 Summary:
• Income: ₹{savings_data['income']:,.0f}
• Expenses: ₹{savings_data['expenses']:,.0f}
• Savings: ₹{savings_data['current']:,.0f}
• Target: ₹{savings_data['target']:,.0f}
• Progress: {savings_data['percentage']:.1f}%

"""
    
    if savings_data['status'] == 'achieved':
        body += f"🎉 Congratulations! You've achieved your savings goal!\n"
    elif savings_data['status'] == 'negative':
        body += f"⚠️ Your expenses exceeded your income this month. Consider reviewing your spending.\n"
    else:
        body += f"💪 Keep going! You need ₹{savings_data['remaining']:,.0f} more to reach your goal.\n"
    
    body += f"""
Keep tracking your finances with FinAnalyzer!

- FinAnalyzer Team"""
    
    return send_email_notification(user_email, subject, body)

# ── Errors and limits ─────────────────────────────────────────────────────────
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
    if request.path.startswith('/api/'):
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


# ── Auth decorator ────────────────────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_email' not in session:
            return redirect(url_for('auth_page'))
        return f(*args, **kwargs)
    return decorated


def is_active_member(group, email):
    """People waiting for approval are listed in the group but must not see its data."""
    return any(m.get('email') == email and m.get('status') != 'pending' for m in group.get('members', []))


def is_group_admin(group, email):
    return group.get('admin_email') == email or any(
        m.get('email') == email and m.get('role') == 'admin' and m.get('status') != 'pending'
        for m in group.get('members', [])
    )


@app.before_request
def leave_demo_for_real_account():
    """Signing in or up must use the real database, never the demo one."""
    if is_demo() and request.path in ('/auth', '/login', '/register', '/api/forgot-password', '/reset-password'):
        session.clear()


@app.context_processor
def page_defaults():
    return {'demo': is_demo(), 'categories': ledger.CATEGORIES, 'user_email': session.get('user_email', '')}


# ═════════════════════════════ PAGE ROUTES ════════════════════════════════════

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

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/auth')
def auth_page():
    if 'user_email' in session:
        return redirect(url_for('dashboard'))
    # Pass firebase_config so {{ firebase_config | tojson }} works in auth.html
    return render_template('auth.html', firebase_config=FIREBASE_CLIENT_CONFIG)

@app.route('/demo')
def start_demo():
    if 'user_email' not in session:
        session['demo_id']    = secrets.token_hex(16)
        session['user_email'] = demo_store.DEMO_EMAIL
        session['user_name']  = demo_store.DEMO_NAME
    target = request.args.get('to', '')
    # Only our own pages, so this link cannot send people to another site
    return redirect(target if target in ('/pay', '/upload', '/analytics', '/plan', '/map', '/history', '/group', '/settings', '/worth') else '/dashboard')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))

@app.route('/dashboard')
@login_required
def dashboard():
    code = request.cookies.get('join')
    if code and not is_demo():  # they came from an invite link and had to sign in first
        response = redirect(url_for('group', join=code))
        response.delete_cookie('join')
        return response
    return render_template('dashboard.html',
                           user_name=session.get('user_name'),
                           active_page='dashboard')

@app.route('/group-dashboard')
def group_dashboard():
    return redirect(url_for('group'))

@app.route('/pay')
@login_required
def pay_page():
    return render_template('pay.html', user_name=session.get('user_name'), active_page='pay')

@app.route('/upload')
@login_required
def upload_page():
    return render_template('upload.html',
                           ocr_methods=available_methods(),
                           cloud_available=gemini_ocr.available() and not is_demo(),
                           user_name=session.get('user_name'),
                           active_page='upload')

@app.route('/upload/shared', methods=['POST'])
def shared_receipts():
    """Receipts shared from PhonePe are taken by sw.js before they get here, so this is only reached when it is not running."""
    return redirect(url_for('upload_page') + '#share-failed', 303)

@app.route('/upload-bulk')
def upload_bulk_page():
    return redirect(url_for('upload_page'))

@app.route('/analytics')
@login_required
def analytics():
    return render_template('analytics.html',
                           user_name=session.get('user_name'),
                           active_page='analytics')

@app.route('/history')
@login_required
def history():
    return render_template('history.html',
                           user_name=session.get('user_name'),
                           active_page='history')

@app.route('/map')
@login_required
def map_page():
    return render_template('map.html',
                           user_name=session.get('user_name'),
                           active_page='map')

@app.route('/worth')
@login_required
def worth_page():
    return render_template('worth.html',
                           user_name=session.get('user_name'),
                           active_page='worth')

@app.route('/plan')
@login_required
def plan_page():
    return render_template('plan.html',
                           user_name=session.get('user_name'),
                           active_page='plan')

@app.route('/group')
@login_required
def group():
    return render_template('group.html',
                           user_name=session.get('user_name'),
                           active_page='group')

@app.route('/settings')
@login_required
def settings():
    return render_template('settings.html',
                           user_name=session.get('user_name'),
                           active_page='settings')

# ═════════════════════════════ AUTH API ═══════════════════════════════════════

@app.route('/api/firebase-config')
def firebase_config_route():
    """
    Serves Firebase client config as JSON.
    Used by auth.html and reset_password.html via fetch() instead of Jinja templating.
    This avoids all Jinja-in-script-tag issues.
    """
    return jsonify(FIREBASE_CLIENT_CONFIG)


class FirebaseAuthError(Exception):
    """Firebase Auth rejected a request. str(error) is Firebase's error code."""


def call_firebase_auth(action, payload):
    """Call the Firebase Auth REST API and return its JSON reply."""
    response = requests.post(
        f'https://identitytoolkit.googleapis.com/v1/accounts:{action}',
        params={'key': os.getenv('FIREBASE_API_KEY')},
        json=payload,
        timeout=10,
    )
    body = response.json()
    if response.status_code != 200:
        # Messages look like "WEAK_PASSWORD : Password should be ..."
        message = body.get('error', {}).get('message', 'UNKNOWN')
        raise FirebaseAuthError(message.split(' ')[0])
    return body


def check_login_password(email, password, user_data):
    """
    Return True if the password is right for this account.

    Password resets happen in Firebase, so once someone has completed a reset
    (which verifies their email) Firebase holds the current password. Unverified
    Firebase users are ignored: anyone can create one for an email they don't own.
    """
    stored_hash = user_data.get('password', '')
    try:
        firebase_user = auth.get_user_by_email(email)
    except auth.UserNotFoundError:
        return verify_password(password, stored_hash)

    has_password = any(p.provider_id == 'password' for p in firebase_user.provider_data)
    if not (firebase_user.email_verified and has_password):
        return verify_password(password, stored_hash)

    try:
        call_firebase_auth('signInWithPassword', {'email': email, 'password': password})
    except FirebaseAuthError as e:
        if str(e) in ('INVALID_LOGIN_CREDENTIALS', 'INVALID_PASSWORD', 'EMAIL_NOT_FOUND'):
            return False
        raise

    if not verify_password(password, stored_hash):
        users_collection.document(email).update({'password': hash_password(password)})
    return True


@app.route('/login', methods=['POST'])
def login():
    try:
        body     = request.get_json(silent=True) or {}
        email    = body.get('email', '').strip().lower()
        password = body.get('password', '')

        if not email:
            return jsonify({'success': False, 'message': 'Please enter your email address.', 'field': 'email'})
        if not valid_email(email):
            return jsonify({'success': False, 'message': 'Please enter a valid email address.', 'field': 'email'})
        if not password:
            return jsonify({'success': False, 'message': 'Please enter your password.', 'field': 'password'})
        if not db or users_collection is None:
            return jsonify({'success': False, 'message': 'Service temporarily unavailable. Please try again.'})

        if too_many('login', email, 10, 15):
            return jsonify({'success': False, 'message': 'Too many attempts. Please wait 15 minutes, or reset your password.'})

        try:
            doc = users_collection.document(email).get()
        except Exception as e:
            return jsonify({'success': False, 'message': 'Login failed. Please try again.'})

        if not doc.exists:
            return jsonify({
                'success': False,
                'message': 'This email is not registered. Please create an account first.',
                'field'  : 'email'
            })

        user_data = doc.to_dict()

        try:
            password_ok = check_login_password(email, password, user_data)
        except Exception as e:
            print(f"Login check failed: {type(e).__name__} {e if isinstance(e, FirebaseAuthError) else ''}")
            if str(e) == 'TOO_MANY_ATTEMPTS_TRY_LATER':
                return jsonify({'success': False, 'message': 'Too many attempts. Please wait a few minutes and try again.'})
            return jsonify({'success': False, 'message': 'Login failed. Please try again.'})

        if not password_ok:
            return jsonify({
                'success': False,
                'message': 'Wrong password. Please try again.',
                'field'  : 'password'
            })

        forget_attempts('login', email)
        display_name          = user_data.get('name') or email.split('@')[0].title()
        session.permanent     = True  # an installed app closes often, and a session that ends with it asks for the password each time
        session['user_email'] = email
        session['user_name']  = display_name

        try:
            users_collection.document(email).update({'last_login': datetime.now()})
        except Exception:
            pass

        return jsonify({
            'success': True,
            'message': f'Welcome back, {display_name}!',
            'user'   : {'email': email, 'name': display_name}
        })

    except Exception as e:
        return jsonify({'success': False, 'message': 'An unexpected error occurred. Please try again.'})


@app.route('/register', methods=['POST'])
def register():
    try:
        body     = request.get_json(silent=True) or {}
        email    = body.get('email', '').strip().lower()
        password = body.get('password', '')
        name     = body.get('name', '').strip()

        if not email:
            return jsonify({'success': False, 'message': 'Please enter your email address.', 'field': 'email'})
        if not valid_email(email):
            return jsonify({'success': False, 'message': 'Please enter a valid email address.', 'field': 'email'})
        if not name or len(name) < 2:
            return jsonify({'success': False, 'message': 'Please enter your full name.', 'field': 'name'})
        if not password:
            return jsonify({'success': False, 'message': 'Please enter a password.', 'field': 'password'})
        if len(password) < 8:
            return jsonify({'success': False, 'message': 'Password must be at least 8 characters.', 'field': 'password'})
        if not db or users_collection is None:
            return jsonify({'success': False, 'message': 'Service temporarily unavailable. Please try again.'})

        try:
            existing = users_collection.document(email).get()
        except Exception as e:
            return jsonify({'success': False, 'message': 'Registration failed. Please try again.'})

        if existing.exists:
            return jsonify({
                'success': False,
                'message': 'An account with this email already exists. Please sign in instead.',
                'field'  : 'email'
            })

        try:
            users_collection.document(email).set({
                'name'              : name,
                'email'             : email,
                'password'          : hash_password(password),
                'created_at'        : datetime.now(),
                'last_login'        : datetime.now(),
                'group_id'          : None,
                'total_transactions': 0,
                'total_spending'    : 0.0,
            })
        except Exception as e:
            return jsonify({'success': False, 'message': 'Registration failed. Please try again.'})

        session.permanent     = True
        session['user_email'] = email
        session['user_name']  = name

        return jsonify({
            'success': True,
            'message': f'Welcome to FinAnalyzer, {name}! Account created.',
            'user'   : {'email': email, 'name': name}
        })

    except Exception as e:
        return jsonify({'success': False, 'message': 'An unexpected error occurred. Please try again.'})


# ── Forgot password ───────────────────────────────────────────────────────────
@app.route('/api/forgot-password', methods=['POST'])
def forgot_password():
    """Send a Firebase password reset email if the account exists."""
    try:
        body  = request.get_json(silent=True) or {}
        email = body.get('email', '').strip().lower()

        if not valid_email(email):
            return jsonify({'success': False, 'message': 'Please enter a valid email address.'})
        if not db or users_collection is None:
            return jsonify({'success': False, 'message': 'Service temporarily unavailable.'})
        if too_many('reset', email, 4, 60):
            return jsonify({'success': False, 'message': 'Several reset emails were already sent. Please try again in an hour.'})

        doc = users_collection.document(email).get()
        if doc.exists:
            # Accounts live in Firestore, so the Firebase Auth user may not exist yet
            try:
                auth.get_user_by_email(email)
            except auth.UserNotFoundError:
                auth.create_user(email=email, display_name=doc.to_dict().get('name') or None)
            call_firebase_auth('sendOobCode', {'requestType': 'PASSWORD_RESET', 'email': email})

        # Same reply either way, so this cannot be used to find registered emails
        return jsonify({
            'success': True,
            'message': 'If this email has an account, a reset link is on its way. Check your spam folder too.'
        })

    except Exception as e:
        print(f"Password reset email failed: {type(e).__name__} {e if isinstance(e, FirebaseAuthError) else ''}")
        return jsonify({'success': False, 'message': 'Could not send the reset email. Please try again later.'})


# ── Reset password page ───────────────────────────────────────────────────────
@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password_page():
    if request.method == 'GET':
        # Firebase reset emails contain: ?mode=resetPassword&oobCode=XXX&apiKey=YYY
        oob_code = request.args.get('oobCode', '')
        # Pass firebase_config so {{ firebase_config | tojson }} works in reset_password.html
        return render_template(
            'reset_password.html',
            oob_code=oob_code
        )

    # POST: Firebase checks the emailed code and tells us which account it belongs to.
    # Never trust an email address sent by the browser here.
    try:
        body         = request.get_json(silent=True) or {}
        oob_code     = body.get('oobCode', '')
        new_password = body.get('password', '')

        if not oob_code or not new_password:
            return jsonify({'success': False, 'message': 'Missing required fields.'})
        if len(new_password) < 8:
            return jsonify({'success': False, 'message': 'Password must be at least 8 characters.'})
        if not db or users_collection is None:
            return jsonify({'success': False, 'message': 'Service unavailable.'})

        try:
            account = call_firebase_auth('resetPassword', {'oobCode': oob_code, 'newPassword': new_password})
        except FirebaseAuthError as e:
            messages = {
                'EXPIRED_OOB_CODE': 'This link has expired. Please request a new one.',
                'INVALID_OOB_CODE': 'This link is invalid or has already been used.',
                'WEAK_PASSWORD'   : 'Password is too weak. Please choose a stronger one.',
            }
            return jsonify({'success': False, 'message': messages.get(str(e), 'Failed to update password. Please try again.')})

        users_collection.document(account['email'].lower()).update({
            'password': hash_password(new_password),
        })
        return jsonify({'success': True, 'message': 'Password updated. You can now sign in.'})

    except Exception as e:
        return jsonify({'success': False, 'message': 'Something went wrong. Please try again.'})

# ═════════════════════════════ TRANSACTION API ════════════════════════════════

@app.route('/api/upload', methods=['POST'])
@login_required
def upload_transaction():
    try:
        file = request.files.get('file') or request.files.get('image')
        if not file or file.filename == '':
            return jsonify({'success': False, 'message': 'No file uploaded.'})
        extracted = extract_transaction_details(
            file,
            method=request.form.get('method', 'auto'),
            # The demo is open to anyone, so it must not spend the owner's Gemini quota
            allow_cloud=request.form.get('allow_cloud') == 'true' and not is_demo(),
        )
        return jsonify({'success': True, 'message': 'File processed.', 'data': extracted})
    except Exception as e:
        return problem(e)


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
        entry['utr'] = payees.clean_utr(data['utr'])
    if data.get('upi_id'):
        entry['upi_id'] = prepay.clean_upi_id(data['upi_id'])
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
    _pay_cache.pop(session.get('demo_id') or email, None)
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
        match = entry and payees.find_duplicate(entry, saved + [e for e in entries[:i] if e])
        if match:
            certainty, other = match
            result.append({'certainty': certainty, 'in_list': other['id'] is None,
                           **{key: other[key] for key in ('name', 'amount', 'date', 'time')}})
        else:
            result.append(None)
    return result


_pay_cache = {}


def scanned_payment():
    """Return the (payee, amount) the pay page sent, or raise ValueError. A quick check has no UPI ID."""
    data = request.get_json(silent=True) or {}
    try:
        payee = {'upi_id': prepay.clean_upi_id(data.get('upi_id')), 'name': str(data.get('name') or '').strip()[:120],
                 'mc': str(data.get('mc') or '')[:4], 'category': data.get('category') if data.get('category') in ledger.CATEGORIES else None}
        amount = round(float(data.get('amount') or 0), 2)
        if not (payee['upi_id'] or data.get('quick') is True) or not 0 <= amount < 1e9:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError('Scan the QR again, or check the amount.')
    return payee, amount


def check_before_paying(payee, amount, entries, settings):
    """The budget check, plus what they regretted before. In the test, some of those warnings are held back by chance."""
    def regret(name, category):
        payment = {'upi_id': payee['upi_id'], 'name': name, 'payee_type': category, 'amount': amount}
        try:
            found = worth.warning(payment, entries, settings)
            if not found or not settings.get('worth_test'):
                return found
            trials, shown = worth.assign(settings, payment)
            if trials != settings.get('worth_trials'):
                user_settings_collection.document(session['user_email']).set({'worth_trials': trials}, merge=True)
                settings['worth_trials'] = trials
            return found if shown else None
        except Exception as e:
            print(f"Checking regrets failed: {type(e).__name__}")
            return None  # the budget check still works
    return prepay.check(payee, amount, entries, settings, regret=regret)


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
            if not mine or value not in (None, *worth.ANSWERS):
                return jsonify({'success': False, 'message': 'That payment is not in your entries any more.'})
            user_settings_collection.document(email).set({'worth': worth.answer(settings, entry_id, value)}, merge=True)
            _pay_cache.pop(session.get('demo_id') or email, None)
            return jsonify({'success': True, 'message': 'Saved.' if value else 'Answer removed.'})
        bills = [bill['name'] for bill in planner.make_plan(entries, settings)['bills']]
        return jsonify({'success': True, 'data': dict(worth.summary(entries, settings),
                        questions=worth.questions(entries, settings, bills, more=request.args.get('more') == '1'))})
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
        _pay_cache.pop(session.get('demo_id') or session['user_email'], None)
        return jsonify({'success': True, 'message': 'The test is on.' if on else 'The test is off. Every warning is shown.'})
    except Exception as e:
        return problem(e, 'Could not change that. Please try again.')


@app.route('/api/pay/check', methods=['POST'])
@login_required
def check_payment():
    """Before someone pays: budget, limits, bills, and whether they have paid this UPI ID before."""
    try:
        payee, amount = scanned_payment()
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        # Asked again each time the amount changes, so keep the entries for a minute instead of reading them every time
        who, now = session.get('demo_id') or session['user_email'], time.time()
        for old in [key for key, (at, _) in list(_pay_cache.items()) if now - at > 60]:
            _pay_cache.pop(old, None)
        if who not in _pay_cache or not amount:
            _pay_cache[who] = now, (load_transactions(session['user_email']), load_settings(session['user_email']))
        return jsonify({'success': True, **check_before_paying(payee, amount, *_pay_cache[who][1])})
    except Exception as e:
        return problem(e, 'The budget check is not working right now. You can still pay.')


@app.route('/api/pay/not-now', methods=['POST'])
@app.route('/api/pay/not-now/<item_id>', methods=['DELETE'])
@login_required
def leave_payment(item_id=None):
    """They were warned and did not pay, so count it as not spent. DELETE takes one off the list."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    email = session['user_email']
    try:
        if item_id:
            items = [item for item in unspent.stored(load_settings(email)) if item['id'] != item_id]
            user_settings_collection.document(email).set({'unspent': items}, merge=True)
            return jsonify({'success': True, 'message': 'Taken off the list.'})
        payee, amount = scanned_payment()
        entries, settings = load_transactions(email), load_settings(email)
        # Checked again here, so the page cannot decide what counts
        result = check_before_paying(payee, amount, entries, settings)
        if not amount or not result['warned']:
            return jsonify({'success': True, 'counted': False})
        settings['unspent'] = unspent.add(settings, dict(payee, name=result['name'], category=result['category']), amount)
        user_settings_collection.document(email).set({'unspent': settings['unspent']}, merge=True)
        return jsonify({'success': True, 'counted': True, 'month': unspent.summary(entries, settings)['month']})
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)})
    except Exception as e:
        return problem(e, 'Could not save that. Please try again.')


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
        category, reason = payees.suggest_category(str(row.get('name') or ''), rules, saved)
        results.append({'category': category, 'reason': reason, 'duplicate': duplicate})
    return jsonify({'success': True, 'results': results})


def load_settings(email):
    doc = user_settings_collection.document(email).get()
    return doc.to_dict() if doc.exists else {}


def category_rules(email):
    return load_settings(email).get('category_rules') or []


def remember_categories(email, choices):
    """choices: {name: category}, or None as the category to forget it. Returns whether it worked."""
    try:
        rules = category_rules(email)
        for name, category in choices.items():
            rules = payees.set_rule(rules, name, category)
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
    if not payees.payee_key(name) or category not in (None, *ledger.CATEGORIES):
        return jsonify({'success': False, 'message': 'Choose a name and a category.'})
    if not db or not remember_categories(session['user_email'], {name: category}):
        return jsonify({'success': False, 'message': 'Could not change that. Please try again.'})
    return jsonify({'success': True, 'message': 'Category remembered.' if category else 'Forgotten. Saved entries stay as they are.'})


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


@app.route('/api/dashboard-data')
@login_required
def dashboard_data():
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        transactions = load_transactions(session['user_email'])
        settings = load_settings(session['user_email'])
        data = ledger.summarise(transactions, real=ledger.real_balance(settings), moves=ledger.savings_moves(settings))
        data['savings'] = savings.summary(settings)
        data['unspent'] = unspent.summary(transactions, settings)
        data['plan'] = planner.make_plan(transactions, settings)
        data['worth'] = worth.questions(transactions, settings, [bill['name'] for bill in data['plan']['bills']])
        data['savings_progress'], data['triggered_alerts'], _ = ledger.check_goals(transactions, settings)
        data['goal_on'] = bool((settings.get('savings_goal') or {}).get('enabled'))
        limits = ledger.limits_in_use(transactions, settings, datetime.now(ledger.IST))
        data['closest_limit'] = max(limits, key=lambda limit: limit['percentage'], default=None)
        data['limit_count'] = len([a for a in settings.get('spending_alerts') or [] if a.get('enabled', True)])
        # They are looking at the app already, so a new alert only goes in the list
        check_alerts(session['user_email'], transactions, settings, send=False)
        return jsonify({'success': True, 'data': data})
    except Exception as e:
        print(f"Dashboard failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not load your entries. Please try again.'})


@app.route('/api/plan')
@login_required
def get_plan():
    """Payments that repeat, what is safe to spend today and a month-end forecast."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    email = session['user_email']
    try:
        return jsonify({'success': True, 'plan': planner.make_plan(load_transactions(email), load_settings(email))})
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


@app.route('/api/user-settings/real-balance', methods=['PUT'])
@login_required
def set_real_balance():
    """Remember what is really in the account now. Entries after this moment count on from it. Empty forgets it."""
    text = str((request.get_json(silent=True) or {}).get('amount') or '').strip().replace(',', '')
    try:
        amount = round(float(text), 2) if text else None
    except ValueError:
        amount = -1.0
    if amount is not None and not 0 <= amount < 1e9:
        return jsonify({'success': False, 'message': 'Enter the amount in your account, 0 or more.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    real = {'amount': amount, 'at': datetime.now(ledger.IST).strftime('%Y-%m-%d %H:%M:%S.%f')} if amount is not None else None
    try:
        user_settings_collection.document(session['user_email']).set({'real_balance': real}, merge=True)
    except Exception as e:
        return problem(e, 'Could not save that. Please try again.')
    _pay_cache.pop(session.get('demo_id') or session['user_email'], None)
    return jsonify({'success': True, 'message': 'Balance saved.' if real else 'Balance removed. Totals come from your entries again.'})


@app.route('/api/savings', methods=['POST'])
@app.route('/api/savings/<move_id>', methods=['DELETE'])
@login_required
def change_savings(move_id=None):
    """Move money to savings, take it out, or undo one of those. It is never counted as spending."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        email = session['user_email']
        settings = load_settings(email)
        moves = ledger.savings_moves(settings)
        if move_id:
            moves, message = savings.without(moves, move_id), 'Undone.'
        else:
            move = savings.new_move(request.get_json(silent=True) or {}, settings)
            moves.append(move)
            message = f"₹{move['amount']:,.10g} {'moved to' if move['kind'] == 'in' else 'taken out of'} savings."
        user_settings_collection.document(email).set({'savings_moves': savings.stored(moves)}, merge=True)
        _pay_cache.pop(session.get('demo_id') or email, None)
        return jsonify({'success': True, 'message': message})
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)})
    except Exception as e:
        return problem(e, 'Could not save that. Please try again.')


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


# ═════════════════════════════ ACCOUNT API ════════════════════════════════════

@app.route('/api/account', methods=['PUT'])
@login_required
def update_account():
    name = ((request.get_json(silent=True) or {}).get('name') or '').strip()[:80]
    if len(name) < 2:
        return jsonify({'success': False, 'message': 'Please enter your name.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        users_collection.document(session['user_email']).set({'name': name}, merge=True)
    except Exception as e:
        print(f"Saving profile failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not save your name. Please try again.'})
    session['user_name'] = name
    return jsonify({'success': True, 'message': 'Name saved.'})


@app.route('/api/account/password', methods=['PUT'])
@login_required
def change_password():
    if is_demo():
        return jsonify({'success': False, 'message': 'The demo account has no password.'})
    body = request.get_json(silent=True) or {}
    current, new = body.get('current') or '', body.get('new') or ''
    if len(new) < 8:
        return jsonify({'success': False, 'message': 'The new password needs at least 8 characters.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    email = session['user_email']
    try:
        user = users_collection.document(email).get()
        if not user.exists or not check_login_password(email, current, user.to_dict()):
            return jsonify({'success': False, 'message': 'Your current password is not right.'})
        # Login checks Firebase first for some accounts, so both places must change
        try:
            auth.update_user(auth.get_user_by_email(email).uid, password=new)
        except auth.UserNotFoundError:
            pass
        users_collection.document(email).update({'password': hash_password(new)})
        return jsonify({'success': True, 'message': 'Password changed.'})
    except Exception as e:
        print(f"Changing password failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not change your password. Please try again.'})


@app.route('/api/account/entries', methods=['DELETE'])
@login_required
def delete_all_entries():
    """Delete this person's entries, goal and alerts. The account and groups stay."""
    if (request.get_json(silent=True) or {}).get('confirm') != 'DELETE':
        return jsonify({'success': False, 'message': 'Type DELETE to confirm.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    email, deleted = session['user_email'], 0
    try:
        for collection in (credit_collection, debit_collection):
            for doc in collection.where(filter=FieldFilter('submitted_by', '==', email)).get():
                doc.reference.delete()
                deleted += 1
        user_settings_collection.document(email).delete()
        notifications_collection.document(email).set({'items': [], 'sent': []}, merge=True)
        return jsonify({'success': True, 'message': f'{deleted} entries deleted.'})
    except Exception as e:
        print(f"Deleting entries failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': f'Stopped after deleting {deleted} entries. Please try again.'})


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
    key, changed = payees.payee_key(name), 0
    if not key:
        return 0
    for t in load_transactions(email):
        if payees.payee_key(t['name']) == key and t['payee_type'] != category:
            collection_for(t['payment_type']).document(t['id']).update({'payee_type': category})
            changed += 1
    return changed


# ═════════════════════════════ GROUP API ══════════════════════════════════════

def member_list(members):
    """Firestore can only search a plain list of emails, so it is stored next to the members."""
    return {'members': members, 'member_emails': [m.get('email') for m in members]}


def find_groups(email):
    """Return this person's groups without reading everyone else's."""
    settings = load_settings(email)
    if settings.get('groups_indexed'):
        return list(groups_collection.where(filter=FieldFilter('member_emails', 'array_contains', email)).get())
    # Groups made before the list of emails existed: look through all of them once per person, and add it
    mine = []
    for doc in groups_collection.stream():
        members = doc.to_dict().get('members') or []
        if any(m.get('email') == email for m in members):
            mine.append(doc)
            if 'member_emails' not in doc.to_dict():
                doc.reference.update({'member_emails': member_list(members)['member_emails']})
    user_settings_collection.document(email).set({'groups_indexed': True}, merge=True)
    return mine


def new_invite_code():
    return ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(8))  # no 0/O or 1/I


def group_for_page(doc):
    """Return a group with dates as text, so it can be sent to the browser."""
    data = {key: value.isoformat() if isinstance(value, datetime) else value for key, value in doc.to_dict().items()}
    data.pop('member_emails', None)
    data['members'] = [{key: value.isoformat() if isinstance(value, datetime) else value for key, value in m.items()}
                       for m in data.get('members') or []]
    return dict(data, id=doc.id)


@app.route('/api/groups', methods=['GET'])
@login_required
def get_all_groups():
    """Groups this person is in, has put away, or has asked to join."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available'})
    email, groups = session['user_email'], []
    try:
        found = find_groups(email)
        mine_in = [doc.id for doc in found if not doc.to_dict().get('is_archived') and is_active_member(doc.to_dict(), email)]
        owed = {group_id: split.balances(rows).get(email, 0) / 100 for group_id, rows in load_expenses(mine_in).items()}
        for doc in found:
            group = group_for_page(doc)
            short = {key: group.get(key) for key in ('id', 'name', 'type', 'color')} | {'members': []}
            mine = next((m for m in group['members'] if m.get('email') == email), {})
            if group.get('is_archived'):
                if group.get('admin_email') == email:
                    groups.append(dict(short, archived=True))
            elif mine.get('status') == 'pending':
                # Waiting for approval: show that the request exists, but nothing about the group's people
                groups.append(dict(short, waiting=True))
            elif mine:
                groups.append(dict(group, owed=owed.get(group['id'], 0)))
        return jsonify({'success': True, 'groups': groups})
    except Exception as e:
        return problem(e, 'Could not load your groups.')


@app.route('/api/group/<group_id>', methods=['GET'])
@login_required
def get_group_detail(group_id):
    """Get single group details"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        if not is_active_member(group.to_dict(), user_email):
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        return jsonify({'success': True, 'data': group_for_page(group)})
    except Exception as e:
        return problem(e)


@app.route('/api/create-group', methods=['POST'])
@login_required
def create_group():
    """Create a new group with enhanced features"""
    try:
        data = request.get_json(silent=True) or {}
        user_email = session.get('user_email')
        user_name = session.get('user_name', user_email.split('@')[0])
        
        # Generate unique invite code
        invite_code = new_invite_code()
        
        group = {
            # Basic info
            'name': str(data.get('name') or '').strip()[:80] or 'Untitled group',
            'description': data.get('description', ''),
            'type': data.get('type', 'Other'),  # Family, Friends, Roommates, Trip, Project, Other
            
            # Visual customization
            'avatar': data.get('avatar', ''),  # URL or base64
            'color': data.get('color', '#1b2a6b'),  # Hex color
            
            # Settings
            'currency': data.get('currency', 'INR'),
            'privacy': data.get('privacy', 'private'),  # public/private
            'auto_approve': data.get('auto_approve', False),
            
            # Access control
            'invite_code': invite_code,
            'admin_email': user_email,
            
            # Members
            'members': [{
                'email': user_email,
                'name': user_name,
                'role': 'admin',  # admin, member, viewer
                'status': 'active',
                'joined_at': datetime.now(),
                'total_spending': 0,
                'transaction_count': 0
            }],
            
            # Stats
            'created_at': datetime.now(),
            'updated_at': datetime.now(),
            'total_transactions': 0,
            'total_spending': 0,
            'is_archived': False,
            
            # Notifications
            'notification_settings': {
                'new_expense': True,
                'payment_received': True,
                'member_joined': True,
                'budget_alert': True
            }
        }
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        group['member_emails'] = [user_email]
        group['id'] = groups_collection.add(group)[1].id
            
        return jsonify({'success': True, 'group': group, 'message': 'Group created.'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/settings', methods=['PUT'])
@login_required
def update_group_settings(group_id):
    """Update group settings (3.1-3.8)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        # Get group
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is admin
        is_admin = is_group_admin(group_data, user_email)
        
        if not is_admin:
            return jsonify({'success': False, 'message': 'Only admins can update group settings'})
        
        # Update fields
        updates = {'updated_at': datetime.now()}
        
        if 'name' in data:
            updates['name'] = str(data['name'] or '').strip()[:80] or 'Untitled group'
        if 'description' in data:
            updates['description'] = data['description']
        if 'avatar' in data:
            updates['avatar'] = data['avatar']
        if 'color' in data:
            updates['color'] = data['color']
        if 'type' in data:
            updates['type'] = data['type']
        if 'currency' in data:
            updates['currency'] = data['currency']
        if 'privacy' in data:
            updates['privacy'] = data['privacy']
        if 'auto_approve' in data:
            updates['auto_approve'] = data['auto_approve']
        if 'notification_settings' in data:
            updates['notification_settings'] = data['notification_settings']
        
        # Regenerate invite code if requested
        if data.get('regenerate_invite_code'):
            updates['invite_code'] = new_invite_code()
        
        group_ref.update(updates)
        
        return jsonify({'success': True, 'message': 'Group settings updated', 'updates': updates})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/archive', methods=['POST'])
@login_required
def archive_group(group_id):
    """Archive/unarchive group (3.6)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check admin
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only admin can archive group'})
        
        is_archived = data.get('archive', True)
        group_ref.update({
            'is_archived': is_archived,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Group put away.' if is_archived else 'Group is back.'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/delete', methods=['DELETE'])
@login_required
def delete_group(group_id):
    """Delete group permanently (3.5)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Only admin can delete
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only admin can delete group'})
        
        for expense in load_expenses([group_id])[group_id]:
            current_store().collection('group_expenses').document(expense['id']).delete()
        group_ref.delete()
        
        return jsonify({'success': True, 'message': 'Group deleted successfully'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/members', methods=['GET'])
@login_required
def get_group_members(group_id):
    """Get all group members with details (2.4, 2.9, 2.10)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        is_member = is_active_member(group_data, user_email)
        if not is_member:
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        
        members = group_data.get('members', [])
        
        # Format member data
        formatted_members = []
        for member in members:
            formatted_members.append({
                'email': member.get('email'),
                'name': member.get('name'),
                'role': member.get('role', 'member'),
                'status': member.get('status', 'active'),
                'joined_at': member.get('joined_at').isoformat() if isinstance(member.get('joined_at'), datetime) else member.get('joined_at'),
                'total_spending': member.get('total_spending', 0),
                'transaction_count': member.get('transaction_count', 0)
            })
        
        return jsonify({'success': True, 'members': formatted_members})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/member/<member_email>', methods=['DELETE'])
@login_required
def remove_member(group_id, member_email):
    """Remove member from group (2.6)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is admin
        is_admin = is_group_admin(group_data, user_email)
        
        if not is_admin:
            return jsonify({'success': False, 'message': 'Only admins can remove members'})
        
        # Cannot remove admin
        if member_email == group_data.get('admin_email'):
            return jsonify({'success': False, 'message': 'Cannot remove group owner'})
        
        if not any(m.get('email') == member_email for m in group_data.get('members', [])):
            return jsonify({'success': False, 'message': 'Member not found'})
        if not is_active_member(group_data, member_email):
            waiting = [m for m in group_data['members'] if m.get('email') != member_email]
            group_ref.update({**member_list(waiting), 'updated_at': datetime.now()})
            return jsonify({'success': True, 'message': 'Request declined.'})
        if owed_to(member_email, group_id):
            return jsonify({'success': False, 'message': 'They still owe money or are owed some. Settle it under Balances first.'})
        group_ref.update(without_member(group_data, member_email))
        return jsonify({'success': True, 'message': 'Removed from the group.'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/member/<member_email>/approve', methods=['POST'])
@login_required
def approve_member(group_id, member_email):
    if not db:
        return jsonify({'success': False, 'message': 'Database not available'})
    group_ref = groups_collection.document(group_id)
    group = group_ref.get()
    if not group.exists:
        return jsonify({'success': False, 'message': 'Group not found'})
    group_data = group.to_dict()
    if not is_group_admin(group_data, session['user_email']):
        return jsonify({'success': False, 'message': 'Only admins can approve people'})
    member = next((m for m in group_data.get('members', []) if m.get('email') == member_email), None)
    if not member:
        return jsonify({'success': False, 'message': 'Member not found'})
    member['status'] = 'active'
    group_ref.update({'members': group_data['members'], 'updated_at': datetime.now()})
    tell_people([member_email], f'joined:{group_id}', f"You are in {group_data.get('name')}", 'You can now add and split expenses.')
    return jsonify({'success': True, 'message': f"{member.get('name') or member_email} can now see the group."})


@app.route('/api/group/<group_id>/member/role', methods=['PUT'])
@login_required
def update_member_role(group_id):
    """Assign member roles (2.5)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        member_email = data.get('member_email')
        new_role = data.get('role')  # admin, member, viewer
        
        if not member_email or not new_role:
            return jsonify({'success': False, 'message': 'Member email and role required'})
        
        if new_role not in ['admin', 'member', 'viewer'] or is_guest(member_email):
            return jsonify({'success': False, 'message': 'Invalid role'})
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is admin
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only group owner can change roles'})
        
        # Update member role
        members = group_data.get('members', [])
        updated = False
        for member in members:
            if member.get('email') == member_email:
                member['role'] = new_role
                updated = True
                break
        
        if not updated:
            return jsonify({'success': False, 'message': 'Member not found'})
        
        group_ref.update({
            'members': members,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': f"Member role updated to {new_role}"})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/transfer-ownership', methods=['POST'])
@login_required
def transfer_ownership(group_id):
    """Transfer group ownership (2.8)"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        new_admin_email = data.get('new_admin_email')
        
        if not new_admin_email:
            return jsonify({'success': False, 'message': 'New admin email required'})
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Only current admin can transfer
        if group_data.get('admin_email') != user_email:
            return jsonify({'success': False, 'message': 'Only current admin can transfer ownership'})
        
        # Check if new admin is a member
        members = group_data.get('members', [])
        new_admin_exists = False
        for member in members:
            if member.get('email') == new_admin_email and member.get('status') != 'pending' and not is_guest(new_admin_email):
                new_admin_exists = True
                member['role'] = 'admin'
            elif member.get('email') == user_email:
                member['role'] = 'member'
        
        if not new_admin_exists:
            return jsonify({'success': False, 'message': 'Choose someone who has already joined'})
        
        group_ref.update({
            'admin_email': new_admin_email,
            'members': members,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Ownership transferred successfully'})
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/invite-link', methods=['GET'])
@login_required
def get_invite_link(group_id):
    """Generate shareable invite link (2.3)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        is_member = is_active_member(group_data, user_email)
        if not is_member:
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        
        invite_code = group_data.get('invite_code')
        
        return jsonify({
            'success': True,
            'invite_code': invite_code,
            'group_name': group_data.get('name')
        })
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/invite-email', methods=['POST'])
@login_required
def invite_by_email(group_id):
    """Invite member via email"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        invite_email = str(data.get('email') or '').strip().lower()
        
        if not valid_email(invite_email):
            return jsonify({'success': False, 'message': 'Enter a valid email address.'})
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        is_member = is_active_member(group_data, user_email)
        if not is_member:
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        
        # Check if email already a member
        if any(m.get('email') == invite_email for m in group_data.get('members', [])):
            return jsonify({'success': False, 'message': 'User is already a member'})
        
        invite_code = group_data.get('invite_code')
        group_name = group_data.get('name')
        inviter_name = session.get('user_name', user_email)
        
        if is_demo():
            return jsonify({'success': False, 'message': f'The demo does not send email. The code to share is {invite_code}.'})

        if not email_ready():
            return jsonify({'success': False, 'message': f'Email is not set up here yet. Share this code instead: {invite_code}'})
        if too_many('invite', user_email, 20, 60 * 24):
            return jsonify({'success': False, 'message': f'You have sent many invites today. Share this code instead: {invite_code}'})
        # Names are typed by people, so keep them on one line: a subject cannot hold a line break
        subject = ' '.join(f'Join "{group_name}" on FinAnalyzer'.split())
        sent = deliver_email(invite_email, subject, f"""Hi!

{inviter_name} invited you to join "{group_name}" on FinAnalyzer.

Your invite code: {invite_code}

On the Groups page, choose "Join with a code" and enter it.""")
        if not sent:
            return jsonify({'success': False, 'message': f'The email could not be sent. Share this code instead: {invite_code}'})
        return jsonify({'success': True, 'message': f'Invite sent to {invite_email}'})
    except Exception as e:
        return problem(e)


@app.route('/api/join-group', methods=['POST'])
@login_required
def join_group():
    """Join group via invite code with auto-approve support"""
    try:
        data = request.get_json(silent=True) or {}
        invite_code = str(data.get('invite_code') or '').strip().upper()
        user_email = session.get('user_email')
        user_name = session.get('user_name', user_email.split('@')[0])
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available.'})
        
        if too_many('join', user_email, 10, 15):
            return jsonify({'success': False, 'message': 'Too many attempts. Please wait a few minutes.'})
        groups = groups_collection.where(filter=FieldFilter('invite_code', '==', invite_code)).get()
        if not groups:
            return jsonify({'success': False, 'message': 'No group has that code. Check it and try again.'})
        
        group_doc = groups[0]
        group_data = group_doc.to_dict()
        
        # Check if already a member
        if any(m['email'] == user_email for m in group_data.get('members', [])):
            return jsonify({'success': False, 'message': 'You are already a member of this group.'})
        
        # Check auto-approve setting
        auto_approve = group_data.get('auto_approve', False)
        
        new_member = {
            'email': user_email,
            'name': user_name,
            'role': 'member',
            'status': 'active' if auto_approve else 'pending',
            'joined_at': datetime.now(),
            'total_spending': 0,
            'transaction_count': 0
        }
        
        group_data['members'].append(new_member)
        group_doc.reference.update({
            **member_list(group_data['members']),
            'updated_at': datetime.now()
        })
        
        admins = [m.get('email') for m in group_data['members'] if is_group_admin(group_data, m.get('email'))]
        tell_people(admins, f'join:{group_doc.id}:{user_email}:{time.time():.0f}',
                    f"{group_data.get('name')}: {user_name} {'joined' if auto_approve else 'wants to join'}",
                    'Open the group to see everyone.' if auto_approve else 'Open the group and approve them under People.')
        message = 'You joined the group.' if auto_approve else 'Request sent. A group admin has to approve it.'
        
        return jsonify({
            'success': True,
            'message': message,
            'status': 'active' if auto_approve else 'pending'
        })
    except Exception as e:
        return problem(e)


@app.route('/api/group/<group_id>/leave', methods=['POST'])
@login_required
def leave_group(group_id):
    """Leave group (2.7)"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available.'})
        
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Admin cannot leave - must transfer ownership first
        if group_data.get('admin_email') == user_email:
            return jsonify({'success': False, 'message': 'Make someone else the owner first, or delete the group.'})
        
        # Someone still waiting for approval has no expenses, so they can always go
        if owed_to(user_email, group_id):
            return jsonify({'success': False, 'message': 'You still owe money or are owed some. Settle it under Balances first.'})
        group_ref.update(without_member(group_data, user_email))

        return jsonify({'success': True, 'message': 'Left group successfully.'})
    except Exception as e:
        return problem(e)


# ── Shared expenses ───────────────────────────────────────────────────────────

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
    """Run a check from split.py, whose messages are meant for the page."""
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
    return str(email or '').startswith(split.GUEST)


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
    return split.balances(load_expenses([group_id])[group_id]).get(email, 0)


def without_member(group, email):
    """What to save when someone leaves. Their name is kept, so older expenses still make sense."""
    gone = [m for m in group.get('past_members') or [] if m.get('email') != email]
    return {**member_list([m for m in group.get('members') or [] if m.get('email') != email]),
            'past_members': [*gone, {'email': email, 'name': member_name(group, email)}], 'updated_at': datetime.now()}


def tell_people(emails, key, title, text):
    """Put a group message in people's notifications. It never goes to the person who caused it, or out of the demo."""
    emails = {e for e in emails if e and e != session['user_email'] and not is_guest(e)}
    if emails and not is_demo():
        run_later(deliver_group_message, real_db, sorted(emails), {'key': key, 'title': title, 'text': text, 'url': '/group'})


def deliver_group_message(store, emails, alert):
    """Runs in the background, where there is no session."""
    for email in emails:
        try:
            settings = store.collection('user_settings').document(email).get()
            if not notifications.preferences(settings.to_dict() if settings.exists else {})['groups']:
                continue
            reference = store.collection('notifications').document(email)
            doc = reference.get()
            saved = doc.to_dict() if doc.exists else {}
            new, stored = notifications.add_new([alert], saved)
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
    totals = split.balances(rows)
    emails = list(dict.fromkeys([*active_emails(group), *[e for e, amount in totals.items() if amount]]))
    rows.sort(key=lambda r: (r['date'], str(r.get('created_at'))), reverse=True)
    shown = [{**{key: r.get(key) for key in ('id', 'kind', 'name', 'amount', 'category', 'date', 'paid_by', 'split_by', 'split', 'added_by')},
              # Which of their own entries it came from is nobody else's business
              'entry_id': r.get('entry_id') if r.get('added_by') == me else None, 'can_change': can_change(r, group, me)} for r in rows]
    people = {e for r in rows for e in [r['paid_by'], r.get('added_by'), *[s['email'] for s in r.get('split') or []]]} | set(emails)
    return jsonify({'success': True, 'expenses': shown, 'names': {e: member_name(group, e) for e in people if e},
                    'balances': [{'email': e, 'amount': totals.get(e, 0) / 100} for e in emails],
                    'repayments': split.repayments(totals)})


@app.route('/api/group/<group_id>/expenses', methods=['POST'])
@login_required
@group_action
def add_expense(group_id):
    _, group = open_group(group_id, change=True)
    data, me = request.get_json(silent=True) or {}, session['user_email']
    expense = checked(split.clean_expense, data, active_emails(group))
    if data.get('entry_id'):
        expense['entry_id'] = str(data['entry_id'])[:60]
    added = current_store().collection('group_expenses').add(
        dict(expense, group_id=group_id, added_by=me, created_at=datetime.now(ledger.IST)))[1]
    name, payer, exact = member_name(group, me), member_name(group, expense['paid_by']), notifications.rupees_exact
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
    new = checked(split.clean_expense, request.get_json(silent=True) or {}, allowed)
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
    record = checked(split.clean_repayment, data, allowed)
    giver, receiver = record['paid_by'], record['split'][0]['email']
    if me not in (giver, receiver) and not is_group_admin(group, me):
        raise GroupProblem('Only the two people, or a group admin, can record this.')
    added = current_store().collection('group_expenses').add(
        dict(record, group_id=group_id, added_by=me, created_at=datetime.now(ledger.IST)))[1]
    tell_people([giver, receiver], f'group:{added.id}', f"{group.get('name')}: paid back",
                f"{member_name(group, me)} noted that {member_name(group, giver)} paid {member_name(group, receiver)} "
                f"{notifications.rupees_exact(record['amount'])}.")
    return jsonify({'success': True, 'id': added.id, 'message': 'Noted. The balances are updated.'})


@app.route('/api/group/<group_id>/remind', methods=['POST'])
@login_required
@group_action
def remind_member(group_id):
    """Remind someone who owes you. The amount is worked out here, never taken from the page."""
    _, group = open_group(group_id)
    to, me = (request.get_json(silent=True) or {}).get('email'), session['user_email']
    payments = split.repayments(split.balances(load_expenses([group_id])[group_id]))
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
                f"You owe {member_name(group, me)} {notifications.rupees_exact(owed)}. After you pay, mark it as paid in the group.")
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
    if len(group['members']) >= split.MAX_PEOPLE:
        raise GroupProblem(f'A group can have up to {split.MAX_PEOPLE} people.')
    if any((m.get('name') or '').lower() == name.lower() for m in group['members']):
        raise GroupProblem(f'{name} is already in this group. Add a last name or a letter.')
    guest = {'email': split.GUEST + secrets.token_hex(6), 'name': name, 'role': 'guest', 'status': 'active', 'joined_at': datetime.now()}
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
            changed = split.replace_person(expense, guest, to)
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


@app.route('/join/<code>')
def join_link(code):
    """An invite link. It only fills in the code: the person still presses Join."""
    code = ''.join(c for c in code.upper() if c.isascii() and c.isalnum())[:8]
    if 'user_email' in session and not is_demo():
        return redirect(url_for('group', join=code))
    response = redirect(url_for('auth_page'))
    response.set_cookie('join', code, max_age=24 * 3600, httponly=True, samesite='Lax', secure=bool(os.getenv('RENDER')))
    return response


# ═══════════════════════════════════════════════════════════════════════════
# SAVINGS GOALS & ALERTS APIs
# ═══════════════════════════════════════════════════════════════════════════

@app.route('/api/user-settings', methods=['GET'])
@login_required
def get_user_settings():
    """Savings goal, limits, remembered categories and notification choices."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        return jsonify({'success': True, 'settings': {'savings_goal': {}, 'spending_alerts': [], **load_settings(session['user_email'])}})
    except Exception as e:
        return problem(e, 'Could not load your settings.')


@app.route('/api/user-settings/savings-goal', methods=['PUT'])
@login_required
def update_savings_goal():
    """Update user's monthly savings goal"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        monthly_target = float(data.get('monthly_target') or 0)
        if not 0 < monthly_target < 1e9:
            return jsonify({'success': False, 'message': 'Enter an amount above zero.'})
        enabled = data.get('enabled', True)
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        settings_ref = user_settings_collection.document(user_email)
        settings_ref.set({
            'savings_goal': {
                'monthly_target': monthly_target,
                'enabled': enabled,
                'updated_at': datetime.now()
            },
            'updated_at': datetime.now()
        }, merge=True)
        
        return jsonify({'success': True, 'message': 'Savings goal saved.', 'alerts': check_alerts(user_email)})
    except Exception as e:
        return problem(e)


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
        if data.get('type', 'monthly') not in notifications.PERIODS or data.get('category', 'all') not in ('all', *ledger.CATEGORIES):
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


# ═════════════════════════════ NOTIFICATIONS ══════════════════════════════════

MAX_DEVICES = 8


def run_later(function, *args):
    threading.Thread(target=function, args=args, daemon=True).start()


def check_alerts(email, transactions=None, settings=None, send=True):
    """
    Work out which alerts are new, store them and send them. Returns the new ones for the page to show.
    A problem here must never make saving an entry look failed, so it only returns an empty list.
    """
    try:
        settings = load_settings(email) if settings is None else settings
        alerts = notifications.find_alerts(load_transactions(email) if transactions is None else transactions, settings)
        if not alerts:
            return []
        reference = notifications_collection.document(email)
        doc = reference.get()
        saved = doc.to_dict() if doc.exists else {}
        new, stored = notifications.add_new(alerts, saved)
        if not new:
            return []
        reference.set(stored, merge=True)
        if send and not is_demo():
            # Sending can take seconds, so the page does not wait for it
            use_email = notifications.preferences(settings)['email'] and email_ready()
            run_later(deliver_alerts, real_db, email, new, saved.get('devices') or [], use_email)
        return new
    except Exception as e:
        print(f"Checking alerts failed: {type(e).__name__}")
        return []


def deliver_alerts(store, email, alerts, devices, use_email):
    """Runs in the background, where there is no session. Returns how many devices and emails worked."""
    reached, gone = 0, []
    for device in devices:
        results = [push.send(device, alert) for alert in alerts]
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
            'devices': len(saved.get('devices') or []), 'push_key': None if is_demo() else push.public_key(),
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
    chosen = {key: bool(data[key]) for key in notifications.DEFAULTS if key in data}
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
    device = push.clean_device(data)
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
        use_email = notifications.preferences(load_settings(email))['email'] and email_ready()
    except Exception as e:
        print(f"Test notification failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not send a test. Please try again.'})
    if not devices and not use_email:
        return jsonify({'success': False, 'message': 'Turn on this device or email first.'})
    session['tested_at'] = time.time()
    alert = {'key': 'test', 'title': 'Notifications are working', 'text': 'You will hear from FinAnalyzer when you spend too much.', 'url': '/settings#notifications'}
    reached, mailed = deliver_alerts(real_db, email, [alert], devices, use_email)
    parts = [f"{reached} device{'' if reached == 1 else 's'}"] * bool(reached) + ['your email'] * mailed
    if not parts:
        return jsonify({'success': False, 'message': 'The test could not be delivered. Turn the device off and on, then try again.'})
    return jsonify({'success': True, 'message': f"Test sent to {' and '.join(parts)}."})


@app.route('/api/dashboard-alerts', methods=['GET'])
@login_required
def get_dashboard_alerts():
    """Savings progress this month, and the spending limits that have been reached."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available'})
    try:
        doc = user_settings_collection.document(session['user_email']).get()
        settings = doc.to_dict() if doc.exists else {}
        progress, reached, has_income = ledger.check_goals(load_transactions(session['user_email']), settings)
        return jsonify({'success': True, 'savings_progress': progress, 'triggered_alerts': reached, 'has_income': has_income})
    except Exception as e:
        print(f"Checking limits failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not check your limits.'})


@app.route('/api/send-savings-email', methods=['POST'])
@login_required
def send_savings_email():
    """Manually send savings report email"""
    try:
        user_email = session.get('user_email')
        
        # Get current savings data
        response = get_dashboard_alerts()
        data = response.get_json()
        
        if not data.get('success') or not data.get('savings_progress'):
            return jsonify({'success': False, 'message': 'No savings data available'})
        
        savings_data = data['savings_progress']
        
        # Send email
        if send_savings_report_email(user_email, savings_data):
            return jsonify({'success': True, 'message': 'Savings report sent to your email'})
        else:
            return jsonify({'success': False, 'message': 'Failed to send email'})
    except Exception as e:
        return problem(e)


# ═══════════════════════════════════════════════════════════════════════════
# GROUP ANALYTICS & REPORTS APIs
# ═══════════════════════════════════════════════════════════════════════════

GROUP_FIELDS = ('id', 'name', 'amount', 'payment_type', 'payee_type', 'date', 'time', 'submitted_by')


@app.route('/api/group-analytics/<group_id>', methods=['GET'])
@login_required
def group_analytics_detail(group_id):
    """All entries of the members who chose to share them with this group"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        # Get group
        group_ref = groups_collection.document(group_id)
        group = group_ref.get()
        
        if not group.exists:
            return jsonify({'success': False, 'message': 'Group not found'})
        
        group_data = group.to_dict()
        
        # Check if user is member
        if not is_active_member(group_data, user_email):
            return jsonify({'success': False, 'message': 'Not a member of this group'})
        
        emails = [m.get('email') for m in group_data.get('members', []) if m.get('status') != 'pending' and m.get('shares_entries') is True]
        entries = [dict(t, submitted_by=email) for email, rows in load_entries(emails).items() for t in rows]
        # Only what the page shows: a UTR identifies a bank transfer, so members do not get each other's
        return jsonify({'success': True, 'transactions': [{key: t[key] for key in GROUP_FIELDS} for t in entries]})
    except Exception as e:
        return problem(e, 'Could not load this group.')


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
    app.run(host='0.0.0.0', port=port, debug=debug)