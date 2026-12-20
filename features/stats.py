"""Stats: the Spending and People pages. Their charts are drawn in the browser (templates/stats.html and money_map.html)."""
from flask import render_template, session

from shared.server import app, login_required


@app.route('/analytics')
@login_required
def analytics():
    return render_template('stats.html',
                           user_name=session.get('user_name'),
                           active_page='analytics')


@app.route('/map')
@login_required
def map_page():
    return render_template('money_map.html',
                           user_name=session.get('user_name'),
                           active_page='map')
