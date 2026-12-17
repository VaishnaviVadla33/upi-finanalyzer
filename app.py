from flask import Flask, request, jsonify, render_template, session, redirect, url_for, has_request_context
from werkzeug.local import LocalProxy
from PIL import Image
import pytesseract
import re
import random
import string
import hashlib
import secrets
from datetime import datetime
import os
import threading
import time
import json                          # ← REQUIRED for load_firebase_config()
import firebase_admin
from firebase_admin import credentials, firestore, auth
from google.cloud.firestore_v1.base_query import FieldFilter
from dotenv import load_dotenv
from functools import wraps
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import ssl
import certifi
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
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
import push
from receipt_methods import available_methods, extract_transaction_details

app = Flask(__name__, template_folder='templates', static_folder='static')

# Use environment variable for secret key in production
app.secret_key = os.getenv('SECRET_KEY', 'finanalyzer_secret_key_2024')
app.config['MAX_CONTENT_LENGTH'] = 12 * 1024 * 1024  # one screenshot per request
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# ── Firebase ──────────────────────────────────────────────────────────────────
load_dotenv()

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

if real_db:
    # Auto-fix string dates on startup
    def fix_string_dates():
        """Convert string dates to datetime objects in existing transactions"""
        try:
            for collection_name, collection in [('credit_transactions', credit_collection), ('debit_transactions', debit_collection)]:
                docs = collection.stream()
                fixed_count = 0
                for doc in docs:
                    data = doc.to_dict()
                    date_field = data.get('date')
                    
                    if isinstance(date_field, str):
                        try:
                            parsed_date = datetime.strptime(date_field, '%Y-%m-%d')
                            collection.document(doc.id).update({'date': parsed_date})
                            fixed_count += 1
                        except Exception:
                            pass
                
                if fixed_count > 0:
                    pass
        except Exception as e:
            pass
    
    # Run migration in background
    threading.Thread(target=fix_string_dates, daemon=True).start()

# ── Firebase client config loader ─────────────────────────────────────────────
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
        return h.hex() == stored[32:]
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

def send_alert_triggered_email(user_email, alert_data):
    """Send spending alert email when limit is exceeded"""
    subject = f"⚠️ Spending Alert: {alert_data['name']}"
    
    period_text = alert_data['type'].title()
    category_text = alert_data['category'] if alert_data['category'] != 'all' else 'All Categories'
    
    body = f"""Hi there!

⚠️ Your spending alert has been triggered!

Alert: {alert_data['name']}
Period: {period_text}
Category: {category_text}

💰 Spending Details:
• Limit: ₹{alert_data['limit']:,.0f}
• Current: ₹{alert_data['current']:,.0f}
• Exceeded by: ₹{(alert_data['current'] - alert_data['limit']):,.0f}
• Percentage: {alert_data['percentage']:.1f}%

💡 Suggestion: Review your {category_text.lower()} spending and consider adjusting your budget.

Stay on track with FinAnalyzer!

- FinAnalyzer Team"""
    
    return send_email_notification(user_email, subject, body)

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
    """Health check endpoint for deployment monitoring"""
    try:
        # Basic health checks
        checks = {
            'status': 'healthy',
            'timestamp': datetime.now().isoformat(),
            'tesseract': False,
            'firebase': False,
            'firebase_method': 'none',
            'debug_info': {}
        }
        
        # Check Tesseract
        try:
            version = pytesseract.get_tesseract_version()
            checks['tesseract'] = True
            checks['debug_info']['tesseract_version'] = str(version)
            checks['debug_info']['tesseract_path'] = pytesseract.pytesseract.tesseract_cmd
        except Exception as e:
            checks['debug_info']['tesseract_error'] = str(e)
            checks['debug_info']['tesseract_path'] = pytesseract.pytesseract.tesseract_cmd
            
        # Check Firebase connection with detailed info
        try:
            if 'db' in globals() and db is not None:
                # Try a simple database operation
                test_collection = db.collection('health_check')
                test_collection.limit(1).get()
                checks['firebase'] = True
                
                # Determine which method was used
                if os.path.exists("/etc/secrets/FIREBASE_CREDENTIALS.json"):
                    checks['firebase_method'] = 'secret_file'
                elif os.getenv('FIREBASE_CREDENTIALS_JSON'):
                    checks['firebase_method'] = 'env_variable'
                elif os.path.exists('FIREBASE_CREDENTIALS.json'):
                    checks['firebase_method'] = 'local_file'
                else:
                    checks['firebase_method'] = 'unknown'
            else:
                checks['debug_info']['firebase_error'] = 'db is None or not initialized'
                
        except Exception as e:
            checks['debug_info']['firebase_error'] = str(e)
            
        # Add file existence checks for debugging
        checks['debug_info']['files'] = {
            'secret_file_exists': os.path.exists("/etc/secrets/FIREBASE_CREDENTIALS.json"),
            'local_file_exists': os.path.exists("FIREBASE_CREDENTIALS.json"),
            'env_var_exists': bool(os.getenv('FIREBASE_CREDENTIALS_JSON'))
        }
            
        return jsonify(checks), 200
    except Exception as e:
        return jsonify({
            'status': 'unhealthy',
            'error': str(e),
            'timestamp': datetime.now().isoformat()
        }), 500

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
    return redirect(target if target in ('/upload', '/analytics', '/plan', '/map', '/history', '/group', '/settings') else '/dashboard')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))

@app.route('/dashboard')
@login_required
def dashboard():
    return render_template('dashboard.html',
                           user_name=session.get('user_name'),
                           active_page='dashboard')

@app.route('/group-dashboard')
def group_dashboard():
    return redirect(url_for('group'))

@app.route('/upload')
@login_required
def upload_page():
    return render_template('upload.html',
                           ocr_methods=available_methods(),
                           cloud_available=gemini_ocr.available() and not is_demo(),
                           user_name=session.get('user_name'),
                           active_page='upload')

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

        display_name          = user_data.get('name') or email.split('@')[0].title()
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
        return jsonify({'success': False, 'message': str(e)})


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
    remembered = {entry['name']: entry['payee_type'] for row, entry in zip(rows, entries) if row.get('remember')}
    if remembered and not remember_categories(email, remembered):
        message += ' The category could not be remembered.'
    return jsonify({'success': True, 'saved_count': saved, 'message': message, 'alerts': check_alerts(email, before + adding)})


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


def load_transactions(email):
    """Return everything this person has saved, in the shape the pages use."""
    return [
        ledger.clean_transaction(doc.id, doc.to_dict(), payment_type)
        for payment_type, collection in (('credit', credit_collection), ('debit', debit_collection))
        for doc in collection.where(filter=FieldFilter('submitted_by', '==', email)).get()
    ]


@app.route('/api/dashboard-data')
@login_required
def dashboard_data():
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        transactions = load_transactions(session['user_email'])
        settings = load_settings(session['user_email'])
        data = ledger.summarise(transactions)
        data['plan'] = planner.make_plan(transactions, settings)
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


@app.route('/api/transactions')
@login_required
def get_all_transactions():
    """Return every entry with its running balance, newest first."""
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        entries = ledger.with_balance(load_transactions(session['user_email']))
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

@app.route('/api/groups', methods=['GET'])
@login_required
def get_all_groups():
    """Get all groups where user is a member"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        # Get all groups
        all_groups = groups_collection.stream()
        user_groups = []
        
        for doc in all_groups:
            group_data = doc.to_dict()
            
            if group_data.get('is_archived') and group_data.get('admin_email') == user_email:
                user_groups.append({'id': doc.id, 'name': group_data.get('name'), 'type': group_data.get('type'),
                                    'color': group_data.get('color'), 'archived': True, 'members': []})
                continue
            mine = next((m for m in group_data.get('members', []) if m.get('email') == user_email), None)
            is_member = mine is not None
            if is_member and mine.get('status') == 'pending' and not group_data.get('is_archived', False):
                # Waiting for approval: show that the request exists, but nothing about the group's people
                user_groups.append({'id': doc.id, 'name': group_data.get('name'), 'type': group_data.get('type'),
                                    'color': group_data.get('color'), 'waiting': True, 'members': []})
                continue
            
            if is_member and not group_data.get('is_archived', False):
                group_data['id'] = doc.id
                
                # Convert datetime to ISO format
                if 'created_at' in group_data and isinstance(group_data['created_at'], datetime):
                    group_data['created_at'] = group_data['created_at'].isoformat()
                if 'updated_at' in group_data and isinstance(group_data['updated_at'], datetime):
                    group_data['updated_at'] = group_data['updated_at'].isoformat()
                
                # Convert member dates
                for member in group_data.get('members', []):
                    if 'joined_at' in member and isinstance(member['joined_at'], datetime):
                        member['joined_at'] = member['joined_at'].isoformat()
                
                user_groups.append(group_data)
        
        return jsonify({'success': True, 'groups': user_groups})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
        
        group_data = group.to_dict()
        group_data['id'] = group.id
        
        # Check if user is member
        is_member = is_active_member(group_data, user_email)
        if not is_member:
            return jsonify({'success': False, 'message': 'You are not a member of this group'})
        
        # Convert datetime to ISO format
        if 'created_at' in group_data and isinstance(group_data['created_at'], datetime):
            group_data['created_at'] = group_data['created_at'].isoformat()
        if 'updated_at' in group_data and isinstance(group_data['updated_at'], datetime):
            group_data['updated_at'] = group_data['updated_at'].isoformat()
        
        for member in group_data.get('members', []):
            if 'joined_at' in member and isinstance(member['joined_at'], datetime):
                member['joined_at'] = member['joined_at'].isoformat()
        
        return jsonify({'success': True, 'data': group_data})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/create-group', methods=['POST'])
@login_required
def create_group():
    """Create a new group with enhanced features"""
    try:
        data = request.get_json(silent=True) or {}
        user_email = session.get('user_email')
        user_name = session.get('user_name', user_email.split('@')[0])
        
        # Generate unique invite code
        invite_code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
        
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
        
        if db:
            doc_ref = groups_collection.add(group)
            group['id'] = doc_ref[1].id
            
        return jsonify({'success': True, 'group': group, 'message': 'Group created.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
            updates['name'] = data['name']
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
            updates['invite_code'] = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
        
        group_ref.update(updates)
        
        return jsonify({'success': True, 'message': 'Group settings updated', 'updates': updates})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
        return jsonify({'success': False, 'message': str(e)})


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
        
        # Delete the group
        group_ref.delete()
        
        return jsonify({'success': True, 'message': 'Group deleted successfully'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
        return jsonify({'success': False, 'message': str(e)})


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
        
        # Remove member
        members = group_data.get('members', [])
        members = [m for m in members if m.get('email') != member_email]
        
        group_ref.update({
            'members': members,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Member removed successfully'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
        
        if new_role not in ['admin', 'member', 'viewer']:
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
        return jsonify({'success': False, 'message': str(e)})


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
            if member.get('email') == new_admin_email:
                new_admin_exists = True
                member['role'] = 'admin'
            elif member.get('email') == user_email:
                member['role'] = 'member'
        
        if not new_admin_exists:
            return jsonify({'success': False, 'message': 'New admin must be a group member'})
        
        group_ref.update({
            'admin_email': new_admin_email,
            'members': members,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Ownership transferred successfully'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/group/<group_id>/invite-email', methods=['POST'])
@login_required
def invite_by_email(group_id):
    """Invite member via email"""
    try:
        user_email = session.get('user_email')
        data = request.get_json(silent=True) or {}
        
        invite_email = data.get('email')
        
        if not invite_email:
            return jsonify({'success': False, 'message': 'Email required'})
        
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

        # Send email
        SENDER_EMAIL = os.getenv('SENDER_EMAIL', 'baluvadla444@gmail.com')
        SENDER_PASSWORD = os.getenv('SENDER_APP_PASSWORD', '').strip()
        
        if not SENDER_PASSWORD:
            return jsonify({
                'success': False,
                'message': f'Email password not configured. Share this code manually: {invite_code}'
            })
        
        try:
            # Email message
            message = f"""Hi!

{inviter_name} invited you to join "{group_name}" on FinAnalyzer.

Your invite code: {invite_code}

On the Groups page, choose "Join with a code" and enter it.

- FinAnalyzer Team"""
            
            msg = MIMEText(message)
            msg['Subject'] = f'Join "{group_name}" - Code: {invite_code}'
            msg['From'] = SENDER_EMAIL
            msg['To'] = invite_email
            
            # Send via Gmail
            with smtplib.SMTP('smtp.gmail.com', 587, timeout=10) as server:
                server.starttls()
                server.login(SENDER_EMAIL, SENDER_PASSWORD)
                server.send_message(msg)
            
            return jsonify({
                'success': True,
                'message': f'Invite sent to {invite_email}'
            })
            
        except smtplib.SMTPAuthenticationError:
            return jsonify({
                'success': False,
                'message': f'Gmail authentication failed. Check app password. Code: {invite_code}'
            })
        except Exception as e:
            return jsonify({
                'success': False,
                'message': f'Email error: {str(e)}. Share code manually: {invite_code}'
            })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
        
        groups = groups_collection.where(filter=FieldFilter('invite_code', '==', invite_code)).get()
        if not groups:
            return jsonify({'success': False, 'message': 'Invalid invite code.'})
        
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
            'members': group_data['members'],
            'updated_at': datetime.now()
        })
        
        message = 'Joined group successfully!' if auto_approve else 'Join request sent. Waiting for admin approval.'
        
        return jsonify({
            'success': True,
            'message': message,
            'status': 'active' if auto_approve else 'pending'
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
            return jsonify({'success': False, 'message': 'Admin must transfer ownership before leaving'})
        
        # Remove user from members
        members = [m for m in group_data.get('members', []) if m['email'] != user_email]
        
        group_ref.update({
            'members': members,
            'updated_at': datetime.now()
        })
        
        return jsonify({'success': True, 'message': 'Left group successfully.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


# ═══════════════════════════════════════════════════════════════════════════
# SAVINGS GOALS & ALERTS APIs
# ═══════════════════════════════════════════════════════════════════════════

@app.route('/api/user-settings', methods=['GET'])
@login_required
def get_user_settings():
    """Get user's savings goals and alert settings"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        # Get or create user settings
        settings_ref = user_settings_collection.document(user_email)
        settings_doc = settings_ref.get()
        
        if settings_doc.exists:
            settings = settings_doc.to_dict()
        else:
            # Create default settings
            settings = {
                'savings_goal': {
                    'monthly_target': 0,
                    'enabled': False
                },
                'spending_alerts': [],
                'created_at': datetime.now(),
                'updated_at': datetime.now()
            }
            settings_ref.set(settings)
        
        return jsonify({'success': True, 'settings': settings})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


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
        return jsonify({'success': False, 'message': str(e)})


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
        return jsonify({'success': False, 'message': str(e)})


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
        return jsonify({'success': False, 'message': str(e)})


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
        return jsonify({'success': False, 'message': str(e)})


# ═════════════════════════════ NOTIFICATIONS ══════════════════════════════════

MAX_DEVICES = 8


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
            threading.Thread(target=deliver_alerts, args=(real_db, email, new, saved.get('devices') or [], use_email), daemon=True).start()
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
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/send-alert-email/<alert_id>', methods=['POST'])
@login_required
def send_alert_email(alert_id):
    """Manually send alert email"""
    try:
        user_email = session.get('user_email')
        
        # Get triggered alerts
        response = get_dashboard_alerts()
        data = response.get_json()
        
        if not data.get('success'):
            return jsonify({'success': False, 'message': 'Failed to get alert data'})
        
        # Find the specific alert
        alert_data = None
        for alert in data.get('triggered_alerts', []):
            if alert.get('id') == alert_id:
                alert_data = alert
                break
        
        if not alert_data:
            return jsonify({'success': False, 'message': 'Alert not found'})
        
        # Send email
        if send_alert_triggered_email(user_email, alert_data):
            return jsonify({'success': True, 'message': 'Alert email sent'})
        else:
            return jsonify({'success': False, 'message': 'Failed to send email'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


# ═══════════════════════════════════════════════════════════════════════════
# GROUP ANALYTICS & REPORTS APIs
# ═══════════════════════════════════════════════════════════════════════════

@app.route('/api/group-analytics/summary', methods=['GET'])
@login_required
def group_analytics_summary():
    """Get summary of all user's groups with basic stats"""
    try:
        user_email = session.get('user_email')
        
        if not db:
            return jsonify({'success': False, 'message': 'Database not available'})
        
        # Get all groups where user is a member
        all_groups = groups_collection.get()
        user_groups = []
        
        for group_doc in all_groups:
            group_data = group_doc.to_dict()
            group_data['id'] = group_doc.id
            
            # Check if user is member
            if is_active_member(group_data, user_email) and not group_data.get('is_archived'):
                # Get all member emails
                member_emails = [m.get('email') for m in group_data.get('members', []) if m.get('status') != 'pending']
                
                # Get transactions from all group members
                group_transactions = []
                
                for member_email in member_emails:
                    # Get credit transactions
                    credits = credit_collection.where(filter=FieldFilter('submitted_by', '==', member_email)).get()
                    for t in credits:
                        t_data = t.to_dict()
                        t_data['payment_type'] = 'credit'
                        group_transactions.append(t_data)
                    
                    # Get debit transactions
                    debits = debit_collection.where(filter=FieldFilter('submitted_by', '==', member_email)).get()
                    for t in debits:
                        t_data = t.to_dict()
                        t_data['payment_type'] = 'debit'
                        group_transactions.append(t_data)
                
                # Calculate stats
                total_spending = sum(float(t.get('amount', 0)) for t in group_transactions if t['payment_type'] == 'debit')
                total_income = sum(float(t.get('amount', 0)) for t in group_transactions if t['payment_type'] == 'credit')
                transaction_count = len(group_transactions)
                member_count = len(group_data.get('members', []))
                
                user_groups.append({
                    'id': group_doc.id,
                    'name': group_data.get('name'),
                    'type': group_data.get('type'),
                    'color': group_data.get('color'),
                    'member_count': member_count,
                    'total_spending': total_spending,
                    'total_income': total_income,
                    'transaction_count': transaction_count,
                    'is_admin': group_data.get('admin_email') == user_email
                })
        
        return jsonify({'success': True, 'groups': user_groups})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)})


GROUP_FIELDS = ('id', 'name', 'amount', 'payment_type', 'payee_type', 'date', 'time', 'submitted_by')


@app.route('/api/group-analytics/<group_id>', methods=['GET'])
@login_required
def group_analytics_detail(group_id):
    """Get detailed analytics for a specific group"""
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
        
        # Get all member emails
        member_emails = [m.get('email') for m in group_data.get('members', []) if m.get('status') != 'pending']
        
        # Get all transactions from all group members
        group_transactions = []
        
        for member_email in member_emails:
            # Get credit transactions for this member
            credits = credit_collection.where(filter=FieldFilter('submitted_by', '==', member_email)).get()
            for t in credits:
                t_data = t.to_dict()
                t_data['payment_type'] = 'credit'
                t_data['id'] = t.id
                # Convert datetime to string
                if 'date' in t_data and isinstance(t_data['date'], datetime):
                    t_data['date'] = t_data['date'].strftime('%Y-%m-%d')
                group_transactions.append(t_data)
            
            # Get debit transactions for this member
            debits = debit_collection.where(filter=FieldFilter('submitted_by', '==', member_email)).get()
            for t in debits:
                t_data = t.to_dict()
                t_data['payment_type'] = 'debit'
                t_data['id'] = t.id
                # Convert datetime to string
                if 'date' in t_data and isinstance(t_data['date'], datetime):
                    t_data['date'] = t_data['date'].strftime('%Y-%m-%d')
                group_transactions.append(t_data)
        
        # Calculate analytics
        total_spending = sum(float(t.get('amount', 0)) for t in group_transactions if t['payment_type'] == 'debit')
        total_income = sum(float(t.get('amount', 0)) for t in group_transactions if t['payment_type'] == 'credit')
        
        # Member spending
        member_spending = {}
        for t in group_transactions:
            submitted_by = t.get('submitted_by', 'Unknown')
            if submitted_by not in member_spending:
                member_spending[submitted_by] = {'debit': 0, 'credit': 0, 'count': 0}
            
            if t['payment_type'] == 'debit':
                member_spending[submitted_by]['debit'] += float(t.get('amount', 0))
            else:
                member_spending[submitted_by]['credit'] += float(t.get('amount', 0))
            member_spending[submitted_by]['count'] += 1
        
        # Category breakdown
        category_spending = {}
        for t in group_transactions:
            if t['payment_type'] == 'debit':
                category = t.get('payee_type', 'Other')
                category_spending[category] = category_spending.get(category, 0) + float(t.get('amount', 0))
        
        # Monthly trends
        monthly_spending = {}
        for t in group_transactions:
            if t['payment_type'] == 'debit':
                date_str = t.get('date', '')
                if date_str:
                    try:
                        if isinstance(date_str, str):
                            month_key = date_str[:7]  # YYYY-MM
                        else:
                            month_key = date_str.strftime('%Y-%m')
                        monthly_spending[month_key] = monthly_spending.get(month_key, 0) + float(t.get('amount', 0))
                    except:
                        pass
        
        # Top spenders
        top_spenders = sorted(
            [{'email': k, 'amount': v['debit'], 'count': v['count']} for k, v in member_spending.items()],
            key=lambda x: x['amount'],
            reverse=True
        )[:5]
        
        # Most expensive categories
        top_categories = sorted(
            [{'category': k, 'amount': v} for k, v in category_spending.items()],
            key=lambda x: x['amount'],
            reverse=True
        )[:5]
        
        return jsonify({
            'success': True,
            'group': {
                'id': group_id,
                'name': group_data.get('name'),
                'type': group_data.get('type'),
                'member_count': len(group_data.get('members', []))
            },
            'analytics': {
                'total_spending': total_spending,
                'total_income': total_income,
                'net_balance': total_income - total_spending,
                'transaction_count': len(group_transactions),
                'member_spending': member_spending,
                'category_spending': category_spending,
                'monthly_spending': monthly_spending,
                'top_spenders': top_spenders,
                'top_categories': top_categories
            },
            # Only what the page shows: a UTR identifies a bank transfer, so members do not get each other's
            'transactions': [{key: t.get(key) for key in GROUP_FIELDS} for t in group_transactions]
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)})


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
    app.run(host='0.0.0.0', port=port, debug=debug)