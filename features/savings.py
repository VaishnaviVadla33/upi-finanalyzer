"""
Money the person says they moved to savings, or took back out.

Moves are kept apart from entries (in "savings_moves" of user_settings), so spending, categories, limits and the money
map never count them. Only the account balance and the savings goal do. Where the money went is not asked.
"""
import math
import secrets
from datetime import datetime

from flask import jsonify, request, session

from features.entries import pay_cache
from features.limits_and_notifications import check_alerts
from shared.server import (
    app, db, load_settings, load_transactions, login_required, problem, send_email_notification, user_settings_collection,
)
from shared import ledger


# ═══ Moves in and out ════════════════════════════════════════════════════════════════════════════════════════════

MAX_MOVES = 2000  # they share one Firestore document, which has a size limit


def new_move(data, settings, now=None):
    """Check a move from the browser. Raises ValueError with a message that is safe to show."""
    now = now or datetime.now(ledger.IST)
    kind = data.get("kind")
    if kind not in ("in", "out"):
        raise ValueError("Choose to move money to savings or take it out.")
    try:
        amount = round(float(str(data.get("amount") or "").replace(",", "")), 2)
    except ValueError:
        amount = 0
    if not math.isfinite(amount) or not 0 < amount < 1e9:
        raise ValueError("Enter an amount above zero.")
    today = now.strftime("%Y-%m-%d")
    try:
        day = datetime.strptime(str(data.get("date") or today), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError("Enter the date you moved the money.")
    if not "2000-01-01" <= day <= today:
        raise ValueError("The date cannot be in the future.")
    moves = ledger.savings_moves(settings)
    if len(moves) >= MAX_MOVES:
        raise ValueError("Your savings list is full.")
    saved = ledger.moved(moves)
    if kind == "out" and amount > saved:
        raise ValueError(f"You have ₹{saved:,.0f} in savings, so you cannot take out more than that.")
    clock = "00:00"  # the time of a past day is not known
    if day == today:
        # A move made now comes after the last real balance, even in the same instant, or it would look already included
        clock, real = now.strftime("%H:%M:%S.%f"), ledger.real_balance(settings)
        if real and real["at"].startswith(today) and clock <= real["at"][11:]:
            clock = real["at"][11:] + "1"
    return {"id": secrets.token_hex(6), "kind": kind, "amount": amount, "date": day, "time": clock}


def without_move(moves, move_id):
    """Return the moves with one undone, or raise ValueError."""
    left = [move for move in moves if move["id"] != move_id]
    if len(left) == len(moves):
        raise ValueError("That was already undone.")
    if ledger.moved(left) < 0:
        raise ValueError("Some of this money was taken out later. Undo that first.")
    return left


def savings_settings(moves):
    return [{key: move[key] for key in ("id", "kind", "amount", "date", "time")} for move in moves]


def savings_summary(settings, now=None):
    """Return the totals for this month, this year and since the start, with every month that had a move."""
    now = now or datetime.now(ledger.IST)
    moves, months = ledger.savings_moves(settings), {}
    for move in moves:
        month = months.setdefault(move["date"][:7], {"month": move["date"][:7], "in": 0, "out": 0})
        month[move["kind"]] = round(month[move["kind"]] + move["amount"], 2)
    goal = settings.get("savings_goal") or {}
    target = float(goal.get("monthly_target") or 0) if goal.get("enabled") else 0
    return {
        "total": ledger.moved(moves),
        "put": round(sum(m["in"] for m in months.values()), 2),
        "taken": round(sum(m["out"] for m in months.values()), 2),
        "month": ledger.moved(moves, now.strftime("%Y-%m")),
        "year": ledger.moved(moves, now.strftime("%Y-")), "year_target": target * 12,
        "months": [months[key] for key in sorted(months, reverse=True)],
        "moves": [{key: move[key] for key in ("id", "kind", "amount", "date")} for move in reversed(moves)][:50],
    }


# ═══ Requests and the email report ═══════════════════════════════════════════════════════════════════════════════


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
            moves, message = without_move(moves, move_id), 'Undone.'
        else:
            move = new_move(request.get_json(silent=True) or {}, settings)
            moves.append(move)
            message = f"₹{move['amount']:,.10g} {'moved to' if move['kind'] == 'in' else 'taken out of'} savings."
        user_settings_collection.document(email).set({'savings_moves': savings_settings(moves)}, merge=True)
        pay_cache.pop(session.get('demo_id') or email, None)
        return jsonify({'success': True, 'message': message})
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)})
    except Exception as e:
        return problem(e, 'Could not save that. Please try again.')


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
