"""Account: sign in, sign up, passwords, the demo, and the Settings page."""
import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime

import requests
from firebase_admin import auth
from flask import jsonify, redirect, render_template, request, session, url_for
from google.cloud.firestore_v1.base_query import FieldFilter

from shared.server import (
    app, credit_collection, db, debit_collection, forget_attempts, is_demo, load_settings, login_required,
    notifications_collection, problem, too_many, user_settings_collection, users_collection, valid_email,
)
from shared import demo_store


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


def new_user(name, email, password, **more):
    users_collection.document(email).set({
        'name'              : name,
        'email'             : email,
        'password'          : hash_password(password),
        'created_at'        : datetime.now(),
        'last_login'        : datetime.now(),
        'group_id'          : None,
        'total_transactions': 0,
        'total_spending'    : 0.0,
        **more,
    })


def set_password(email, password, temporary=False):
    # Login checks Firebase first for some accounts, so both places must change
    try:
        auth.update_user(auth.get_user_by_email(email).uid, password=password)
    except auth.UserNotFoundError:
        pass
    users_collection.document(email).update({'password': hash_password(password), 'temporary_password': temporary})


def send_reset_link(email, name):
    # Accounts live in Firestore, so the Firebase Auth user may not exist yet
    try:
        auth.get_user_by_email(email)
    except auth.UserNotFoundError:
        auth.create_user(email=email, display_name=name or None)
    call_firebase_auth('sendOobCode', {'requestType': 'PASSWORD_RESET', 'email': email})


def start_session(email, name):
    session.permanent     = True  # an installed app closes often, and a session that ends with it asks for the password each time
    session['user_email'] = email
    session['user_name']  = name
    session['since']      = time.time()  # see stop_ended_sessions


@app.route('/auth')
def auth_page():
    if 'user_email' in session:
        return redirect(url_for('dashboard'))
    # Pass firebase_config so {{ firebase_config | tojson }} works in sign_in.html
    return render_template('sign_in.html', firebase_config=FIREBASE_CLIENT_CONFIG)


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


@app.route('/settings')
@login_required
def settings():
    return render_template('settings.html',
                           user_name=session.get('user_name'),
                           active_page='settings')


@app.route('/api/firebase-config')
def firebase_config_route():
    """
    Serves Firebase client config as JSON.
    Used by sign_in.html and reset_password.html via fetch() instead of Jinja templating.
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
        if user_data.get('paused') is True:  # said only after the right password, so strangers learn nothing
            return jsonify({'success': False, 'message': 'This account is paused. Please contact the person who runs FinAnalyzer.'})
        display_name = user_data.get('name') or email.split('@')[0].title()
        start_session(email, display_name)
        temporary = user_data.get('temporary_password') is True
        session['temporary_password'] = temporary

        try:
            users_collection.document(email).update({'last_login': datetime.now()})
        except Exception:
            pass

        return jsonify({
            'success': True,
            'message': f'Welcome back, {display_name}!',
            'next'   : '/settings#password' if temporary else '/dashboard',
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
            new_user(name, email, password)
        except Exception as e:
            return jsonify({'success': False, 'message': 'Registration failed. Please try again.'})

        start_session(email, name)

        return jsonify({
            'success': True,
            'message': f'Welcome to FinAnalyzer, {name}! Account created.',
            'user'   : {'email': email, 'name': name}
        })

    except Exception as e:
        return jsonify({'success': False, 'message': 'An unexpected error occurred. Please try again.'})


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
            send_reset_link(email, doc.to_dict().get('name'))

        # Same reply either way, so this cannot be used to find registered emails
        return jsonify({
            'success': True,
            'message': 'If this email has an account, a reset link is on its way. Check your spam folder too.'
        })

    except Exception as e:
        print(f"Password reset email failed: {type(e).__name__} {e if isinstance(e, FirebaseAuthError) else ''}")
        return jsonify({'success': False, 'message': 'Could not send the reset email. Please try again later.'})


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
            'password': hash_password(new_password), 'temporary_password': False,
        })
        return jsonify({'success': True, 'message': 'Password updated. You can now sign in.'})

    except Exception as e:
        return jsonify({'success': False, 'message': 'Something went wrong. Please try again.'})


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
        set_password(email, new)
        session.pop('temporary_password', None)
        return jsonify({'success': True, 'message': 'Password changed.'})
    except Exception as e:
        print(f"Changing password failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Could not change your password. Please try again.'})


@app.route('/api/account/entries', methods=['DELETE'])
@login_required
def delete_all_entries():
    """The account and groups stay."""
    if (request.get_json(silent=True) or {}).get('confirm') != 'DELETE':
        return jsonify({'success': False, 'message': 'Type DELETE to confirm.'})
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    email = session['user_email']
    try:
        deleted = delete_entries(email)
        notifications_collection.document(email).set({'items': [], 'sent': []}, merge=True)
        return jsonify({'success': True, 'message': f'{deleted} entries deleted.'})
    except Exception as e:
        print(f"Deleting entries failed: {type(e).__name__}")
        return jsonify({'success': False, 'message': 'Stopped before everything was deleted. Please try again.'})


def delete_entries(email):
    """Delete someone's entries and settings, and return how many entries there were."""
    deleted = 0
    for collection in (credit_collection, debit_collection):
        for doc in collection.where(filter=FieldFilter('submitted_by', '==', email)).get():
            doc.reference.delete()
            deleted += 1
    user_settings_collection.document(email).delete()
    return deleted


# SAVINGS GOALS & ALERTS APIs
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
