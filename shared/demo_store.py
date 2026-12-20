"""
Demo mode: made-up data held in memory, so visitors never touch the real database.

MemoryStore copies the small part of the Firestore client this app uses. Each
visitor gets their own store, and edits disappear when the server restarts.
"""
import copy
import random
import secrets
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace


IST = timezone(timedelta(hours=5, minutes=30))
DEMO_EMAIL = "asha@demo.example"
DEMO_NAME = "Asha Rao"
MAX_VISITORS = 100


class Snapshot:
    def __init__(self, reference, data):
        self.reference, self.id = reference, reference.id
        self.exists = data is not None
        self._data = copy.deepcopy(data)

    def to_dict(self):
        return copy.deepcopy(self._data)


class Document:
    def __init__(self, rows, doc_id):
        self._rows, self.id = rows, doc_id

    def get(self):
        return Snapshot(self, self._rows.get(self.id))

    def set(self, data, merge=False):
        current = self._rows.get(self.id, {}) if merge else {}
        self._rows[self.id] = merge_dicts(current, copy.deepcopy(data))

    def update(self, data):
        if self.id not in self._rows:
            raise KeyError("No document to update")
        self._rows[self.id].update(copy.deepcopy(data))

    def delete(self):
        self._rows.pop(self.id, None)


class Query:
    def __init__(self, rows, filters=()):
        self._rows, self._filters = rows, filters

    def where(self, filter):
        if filter.op_string not in ("==", "array_contains"):
            raise NotImplementedError(f"Demo mode cannot filter with {filter.op_string}")
        return Query(self._rows, (*self._filters, filter))

    def get(self):
        return [
            Snapshot(Document(self._rows, doc_id), data) for doc_id, data in list(self._rows.items())
            if all(f.value in (data.get(f.field_path) or []) if f.op_string == "array_contains" else data.get(f.field_path) == f.value
                   for f in self._filters)
        ]

    def stream(self):
        return iter(self.get())


class Collection(Query):
    def document(self, doc_id):
        return Document(self._rows, doc_id)

    def add(self, data):
        reference = self.document(secrets.token_hex(10))
        reference.set(data)
        return datetime.now(timezone.utc), reference


class MemoryStore:
    def __init__(self):
        self._collections = {}

    def collection(self, name):
        return Collection(self._collections.setdefault(name, {}))


def merge_dicts(old, new):
    result = dict(old)
    for key, value in new.items():
        both_dicts = isinstance(value, dict) and isinstance(result.get(key), dict)
        result[key] = merge_dicts(result[key], value) if both_dicts else value
    return result


# ── One store per visitor ─────────────────────────────────────────────────────
_stores = OrderedDict()
_lock = threading.Lock()


def store_for(visitor_id):
    """Return this visitor's store. The least recently used ones are dropped."""
    with _lock:
        if visitor_id not in _stores:
            _stores[visitor_id] = build_demo()
        _stores.move_to_end(visitor_id)
        while len(_stores) > MAX_VISITORS:
            _stores.popitem(last=False)
        return _stores[visitor_id]


# ── Made-up data ──────────────────────────────────────────────────────────────

# name, category, lowest and highest amount, payments per month
EVERYDAY = [
    ("Meena Tiffin Centre", "Food", 60, 180, 7),
    ("Green Basket Grocers", "Food", 240, 900, 4),
    ("Chai Corner", "Food", 20, 60, 6),
    ("City Metro", "Transport", 40, 120, 6),
    ("Quick Auto", "Transport", 70, 220, 3),
    ("Paper Plane Books", "Shopping", 180, 650, 1),
    ("Lotus Fashions", "Shopping", 500, 1900, 1),
    ("Galaxy Cinemas", "Entertainment", 220, 520, 1),
    ("Kiran Medicals", "Other", 90, 420, 1),
    ("Ravi", "Other", 100, 600, 1),
]
# name, category, amount, day of the month
MONTHLY = [
    ("Sunrise Hostel", "Other", 6500, 3),
    ("State Electricity Board", "Utilities", 640, 11),
    ("FastNet Broadband", "Utilities", 589, 7),
    ("StreamBox", "Entertainment", 149, 15),
]
FRIENDS = [("ravi@demo.example", "Ravi Nair"), ("sara@demo.example", "Sara Khan")]


def demo_answers(store, today):
    """Asha mostly regrets evening food from one place. A finished test: warned payments often did not happen."""
    rng, rows = random.Random(11), store.collection("debit_transactions").get()
    paid = sorted(((d.to_dict()["date"], d.id, d.to_dict()) for d in rows if d.to_dict()["submitted_by"] == DEMO_EMAIL), key=lambda p: p[0])
    everyday = {name for name, *_ in EVERYDAY}
    asked = [p for p in paid if p[2]["name"] in everyday and today - timedelta(days=100) < p[0] < today - timedelta(days=4)][-70:]
    worth = [{"id": doc_id, "at": (when + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
              "answer": "no" if rng.random() < (0.85 if row["name"] == "Meena Tiffin Centre" and when.hour >= 17 else 0.08) else "yes"}
             for when, doc_id, row in asked]
    evening = [p for p in paid if p[2]["name"] == "Meena Tiffin Centre" and p[0].hour >= 17][:17]
    trials = [{"id": f"demo-paid-{i}", "upi_id": "", "name": row["name"], "category": "", "amount": row["amount"],
               "at": (when - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S"), "shown": i % 4 == 0} for i, (when, _, row) in enumerate(evening)]
    trials += [{"id": f"demo-left-{i}", "upi_id": "", "name": "Night Bites", "category": "", "amount": 150.0,
                "at": (today - timedelta(days=5 + 3 * i, hours=-20)).strftime("%Y-%m-%d %H:%M:%S"), "shown": i % 5 != 0} for i in range(11)]
    return worth, trials


def build_demo(now=None):
    from features.group_expenses import GUEST  # not at the top: that file needs this one
    now = now or datetime.now(IST)
    store, rng = MemoryStore(), random.Random(7)  # fixed seed: the same demo every time
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def add(email, kind, name, category, amount, when):
        if when <= now:
            store.collection(f"{kind}_transactions").add({
                "submitted_by": email, "name": name, "amount": float(amount), "payment_type": kind,
                "payee_type": category, "date": when, "time": when.strftime("%H:%M"), "created_at": when,
            })

    month = today.replace(day=1)
    months = []
    for _ in range(6):
        months.append(month)
        month = (month - timedelta(days=1)).replace(day=1)

    for start in reversed(months):
        add(DEMO_EMAIL, "credit", "Brightwave Internship", "Other", 18000, start.replace(hour=10))
        add(DEMO_EMAIL, "credit", "Amma", "Other", rng.choice([3000, 4000, 5000]), start.replace(day=2, hour=19, minute=20))
        for name, category, amount, day in MONTHLY:
            change = rng.randint(-90, 160) if name == "State Electricity Board" else 0
            add(DEMO_EMAIL, "debit", name, category, amount + change, start.replace(day=day, hour=9, minute=12))
        for email, scale in [(DEMO_EMAIL, 1), (FRIENDS[0][0], 0.5), (FRIENDS[1][0], 0.4)]:
            for name, category, low, high, times in EVERYDAY:
                for _ in range(max(1, round(times * scale))):
                    when = start.replace(day=rng.randint(1, 28), hour=rng.choice([8, 9, 13, 17, 19, 20, 21]),
                                         minute=rng.randint(0, 59))
                    add(email, "debit", name, category, rng.randint(low, high), when)
    # Phone recharges repeat every 28 days, not monthly
    for cycle in range(6):
        add(DEMO_EMAIL, "debit", "Airwave Prepaid", "Utilities", 299, today - timedelta(days=4 + 28 * cycle) + timedelta(hours=18))

    worth, trials = demo_answers(store, today)
    store.collection("users").document(DEMO_EMAIL).set({"name": DEMO_NAME, "email": DEMO_EMAIL})
    store.collection("user_settings").document(DEMO_EMAIL).set({
        "category_rules": [{"key": "kiranmedicals", "name": "Kiran Medicals", "category": "Other"},
                           {"key": "chaicorner", "name": "Chai Corner", "category": "Food"}],
        "savings_goal": {"monthly_target": 6000, "enabled": True},
        "savings_moves": [
            {"id": f"demo-{days}", "kind": kind, "amount": float(amount), "time": "00:00",
             "date": (today - timedelta(days=days)).strftime("%Y-%m-%d")}
            for days, kind, amount in ((128, "in", 2000), (97, "in", 2500), (66, "out", 1200), (35, "in", 3000))
        ],
        "unspent": [
            {"id": f"demo-not-{days}", "upi_id": upi_id, "name": name, "amount": float(amount),
             "at": (today - timedelta(days=days)).strftime("%Y-%m-%d") + " 18:20:00"}
            for days, upi_id, name, amount in ((40, "lotusfashions@demo", "Lotus Fashions", 1499), (2, "galaxycinemas@demo", "Galaxy Cinemas", 620))
        ],
        "worth": worth, "worth_trials": trials, "worth_test": True,
        "spending_alerts": [
            {"id": "demo-food", "name": "Food budget", "type": "monthly", "limit": 2500.0,
             "category": "Food", "enabled": True, "created_at": today - timedelta(days=60)},
            {"id": "demo-fun", "name": "Entertainment", "type": "monthly", "limit": 900.0,
             "category": "Entertainment", "enabled": True, "created_at": today - timedelta(days=60)},
        ],
    })
    members = [SimpleNamespace(email=DEMO_EMAIL, name=DEMO_NAME, role="admin", status="active")]
    members += [SimpleNamespace(email=email, name=name, role="member", status="active") for email, name in FRIENDS]
    members.append(SimpleNamespace(email=GUEST + "kabir", name="Kabir", role="guest", status="active"))
    members.append(SimpleNamespace(email="dev@demo.example", name="Dev Patel", role="member", status="pending"))
    store.collection("groups").document("demo-flat").set({
        "name": "Flat 4B", "description": "Food, bills and everything we share", "type": "Roommates",
        "color": "#1f4e8c", "currency": "INR", "privacy": "private", "auto_approve": False,
        "invite_code": "FLAT4B", "admin_email": DEMO_EMAIL, "is_archived": False,
        "created_at": months[-1], "updated_at": today,
        "members": [dict(vars(m), joined_at=months[-1], shares_entries=m.email == FRIENDS[1][0]) for m in members],
    })
    add_demo_expenses(store, today)
    return store


def add_demo_expenses(store, today):
    """What Flat 4B shared."""
    from features.group_expenses import clean_expense, clean_repayment, GUEST  # not at the top: that file needs this one
    asha, ravi, sara, kabir = DEMO_EMAIL, FRIENDS[0][0], FRIENDS[1][0], GUEST + "kabir"
    everyone, flat = [asha, ravi, sara, kabir], [(asha, 1), (ravi, 1), (sara, 1)]
    shared = [  # days ago, name, category, amount, who paid, who shares it and in how many parts
        (1, "Pizza night", "Food", 1240, asha, [*flat, (kabir, 1)]),
        (3, "Vegetables and milk", "Food", 486, sara, flat),
        (6, "Broadband", "Utilities", 589, asha, flat),
        (9, "Cab to the station", "Transport", 350, ravi, [(asha, 1), (ravi, 1)]),
        (12, "Electricity", "Utilities", 1710, ravi, [(asha, 1), (ravi, 1), (sara, 2)]),
        (34, "Movie tickets", "Entertainment", 960, sara, flat),
        (38, "Gas cylinder", "Utilities", 905, ravi, flat),
        (41, "Kitchen things", "Shopping", 1380, asha, flat),
    ]
    day = lambda days: (today - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = [(days, payer, clean_expense({
        "name": name, "category": category, "amount": amount, "paid_by": payer, "date": day(days),
        "split_by": "equal" if len({part for _, part in people}) == 1 else "parts",
        "people": [{"email": email, "value": part} for email, part in people]}, everyone)) for days, name, category, amount, payer, people in shared]
    rows.append((30, sara, clean_repayment({"from": sara, "to": asha, "amount": 140, "date": day(30)}, everyone)))
    for days, email, row in rows:
        store.collection("group_expenses").document(f"demo-{days}").set(
            dict(row, group_id="demo-flat", added_by=email, created_at=today - timedelta(days=days)))
