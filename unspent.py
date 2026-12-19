"""
Payments someone was warned about on Scan and pay and then left with "Not now".

Only what stayed unspent counts. Paying the same person within a day takes that much off again, which is worked out from
the entries each time, so editing or deleting an entry stays right. It is never money in savings and never changes a balance.
"""
import secrets
from datetime import datetime, timedelta

import ledger
from payees import payee_key

MAX_KEPT = 2000  # they share one Firestore document, which has a size limit
CLOCK = "%Y-%m-%d %H:%M:%S"
CHANGED_MIND = timedelta(hours=24)


def stored(settings):
    return list((settings or {}).get("unspent") or [])


def add(settings, payee, amount, now=None):
    """Return the list with this payment added. Scanning the same QR again within a day replaces the earlier one."""
    now = now or datetime.now(ledger.IST)
    since = (now - CHANGED_MIND).strftime(CLOCK)
    kept = [item for item in stored(settings) if item["upi_id"] != payee["upi_id"] or item["at"] < since]
    item = {"id": secrets.token_hex(6), "upi_id": payee["upi_id"], "name": payee["name"] or payee["upi_id"],
            "amount": amount, "at": now.strftime(CLOCK)}
    return [*kept, item][-MAX_KEPT:]


def paid_after(item, transactions):
    """What was paid to the same person in the day after saying no."""
    until = (datetime.strptime(item["at"], CLOCK) + CHANGED_MIND).strftime(CLOCK)[:16]
    name = payee_key(item["name"])
    return sum(t["amount"] for t in transactions if t["payment_type"] == "debit"
               and item["at"][:16] <= f"{t['date']} {t['time'] or '00:00'}" <= until
               and (t["upi_id"] == item["upi_id"] if t["upi_id"] else name and payee_key(t["name"]) == name))


def summary(transactions, settings, now=None):
    month = (now or datetime.now(ledger.IST)).strftime("%Y-%m")
    items = [dict(item, kept=round(max(0, item["amount"] - paid_after(item, transactions)), 2)) for item in stored(settings)]
    items = [item for item in items if item["kept"]]
    return {"month": round(sum(i["kept"] for i in items if i["at"].startswith(month)), 2),
            "total": round(sum(i["kept"] for i in items), 2), "count": len(items),
            "items": [{key: i[key] for key in ("id", "name", "kept", "at")} for i in reversed(items)][:50]}
