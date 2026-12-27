"""Home: the landing page, the main page after signing in, and the real balance."""
from datetime import datetime

from flask import jsonify, redirect, render_template, request, session, url_for

from features.bills_and_plan import make_plan
from features.entries import pay_cache
from features.limits_and_notifications import check_alerts
from features.savings import savings_summary
from features.scan_and_pay import not_spent_summary
from features.worth_it import worth_questions
from shared.server import app, db, is_demo, load_settings, load_transactions, login_required, problem, user_settings_collection
from shared import ledger


def days_of_month(transactions, now):
    """What went out on each day of this month, for the calendar. "since" is the first entry: days before it are unknown."""
    today, days = now.strftime('%Y-%m-%d'), {}
    for t in transactions:
        if t['payment_type'] == 'debit' and today[:7] == t['date'][:7] and t['date'] <= today:
            day = days.setdefault(t['date'], {'out': 0.0, 'count': 0})
            day['out'], day['count'] = round(day['out'] + t['amount'], 2), day['count'] + 1
    return {'today': today, 'since': min((t['date'] for t in transactions if t['date']), default=None), 'out': days}


@app.route('/')
def index():
    return render_template('landing.html')


@app.route('/dashboard')
@login_required
def dashboard():
    code = request.cookies.get('join')
    if code and not is_demo():  # they came from an invite link and had to sign in first
        response = redirect(url_for('group', join=code))
        response.delete_cookie('join')
        return response
    return render_template('home.html',
                           user_name=session.get('user_name'),
                           active_page='dashboard')


@app.route('/api/dashboard-data')
@login_required
def dashboard_data():
    if not db:
        return jsonify({'success': False, 'message': 'Database not available.'})
    try:
        transactions = load_transactions(session['user_email'])
        settings = load_settings(session['user_email'])
        data = ledger.summarise(transactions, real=ledger.real_balance(settings), moves=ledger.savings_moves(settings))
        data['days'] = days_of_month(transactions, datetime.now(ledger.IST))
        data['savings'] = savings_summary(settings)
        data['unspent'] = not_spent_summary(transactions, settings)
        data['plan'] = make_plan(transactions, settings)
        data['worth'] = worth_questions(transactions, settings, [bill['name'] for bill in data['plan']['bills']])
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
    pay_cache.pop(session.get('demo_id') or session['user_email'], None)
    return jsonify({'success': True, 'message': 'Balance saved.' if real else 'Balance removed. Totals come from your entries again.'})
