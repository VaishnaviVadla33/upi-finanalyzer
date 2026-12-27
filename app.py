"""
FinAnalyzer starts here: python app.py

Each feature has one file in features/, named like its page in templates/ and its guide in docs/.
Importing a feature adds its pages to the app. The map of the whole project is docs/PROJECT_MAP.md.
"""
import os

from shared.server import app
from features import (  # noqa: F401  (importing them is what adds their pages)
    account, admin, bills_and_plan, entries, group_expenses, groups, home, limits_and_notifications, receipts, savings,
    scan_and_pay, stats, worth_it,
)

if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
    app.run(host='0.0.0.0', port=port, debug=debug)
