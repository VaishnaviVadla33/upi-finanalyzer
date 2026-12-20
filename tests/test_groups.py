"""Shared expenses: the sums, who may see or change them, guests and leaving. No real database is used."""
import itertools
import os
import random
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import group_expenses  # noqa: E402
from shared import demo_store, server  # noqa: E402

ASHA, RAVI, SARA, STRANGER = "asha@x.com", "ravi@x.com", "sara@x.com", "stranger@x.com"
ALL = [ASHA, RAVI, SARA]


def expense(amount, payer=ASHA, way="equal", people=ALL, values=None, **more):
    rows = [{"email": e, "value": v} for e, v in zip(people, values or [1] * len(people))]
    return {"name": "Pizza", "amount": amount, "paid_by": payer, "category": "Food", "date": "2026-12-01", "split_by": way, "people": rows, **more}


def paid_back(giver, receiver, amount):
    return {"from": giver, "to": receiver, "amount": amount, "date": "2026-12-02"}


class SumTests(unittest.TestCase):
    def shares(self, *args, **kwargs):
        return [s["amount"] for s in group_expenses.clean_expense(expense(*args, **kwargs), ALL)["split"]]

    def test_shares_always_add_up(self):
        self.assertEqual(self.shares(100), [33.34, 33.33, 33.33])
        self.assertEqual(self.shares(0.01), [0.01, 0, 0])
        self.assertEqual(self.shares(900, way="parts", values=[1, 1, 2]), [225, 225, 450])
        self.assertEqual(self.shares(900, way="parts", values=[0, 1, 2]), [300, 600])
        self.assertEqual(self.shares(90, way="amounts", values=[50, 40, 0]), [50, 40])
        rng = random.Random(1)
        for _ in range(500):
            total, parts = rng.randint(1, 10**7), [rng.randint(0, 9) for _ in range(rng.randint(1, 8))]
            if sum(parts):
                got = group_expenses.divide(total, parts)
                self.assertEqual(sum(got), total)
                self.assertTrue(all(share == 0 for share, part in zip(got, parts) if not part))

    def test_bad_expenses_are_refused(self):
        bad = [expense(0), expense(-5), expense("nan"), expense("inf"), expense("x"), expense(10**9), expense(10, name=" "),
               expense(10, payer=STRANGER), expense(10, people=[ASHA, STRANGER]), expense(10, people=[ASHA, ASHA]), expense(10, people=[]),
               expense(10, way="other"), expense(90, way="amounts", values=[50, 30, 0]), expense(90, way="amounts", values=[100, -10, 0]),
               expense(90, way="parts", values=[0, 0, 0]), expense(90, way="parts", values=[-1, 2, 2]), expense(10, date="2999-01-01"),
               expense(10, date="x"), dict(expense(10), people=["x"]), dict(expense(10), people=None), dict(expense(10), people=[{"email": ["x"]}])]
        for data in bad:
            with self.assertRaises(ValueError, msg=data):
                group_expenses.clean_expense(data, ALL)

    def test_repayments_settle_everything(self):
        rng = random.Random(2)
        for _ in range(300):
            people = [f"p{i}" for i in range(rng.randint(2, 7))]
            rows = [group_expenses.clean_expense(expense(rng.randint(1, 99999) / 100, rng.choice(people),
                                                people=rng.sample(people, rng.randint(1, len(people)))), people)
                    for _ in range(rng.randint(1, 12))]
            totals = group_expenses.group_balances(rows)
            self.assertEqual(sum(totals.values()), 0)
            payments = group_expenses.repayments(totals)
            self.assertLess(len(payments), len(people))
            self.assertTrue(all(p["amount"] > 0 for p in payments))
            paid = [group_expenses.clean_repayment(paid_back(p["from"], p["to"], p["amount"]), people) for p in payments]
            self.assertFalse(any(group_expenses.group_balances(rows + paid).values()))

    def test_linking_a_guest_keeps_the_totals(self):
        for payer, people in itertools.product(["guest:1", ASHA], [["guest:1", ASHA, RAVI], ["guest:1", RAVI]]):
            row = group_expenses.clean_expense(expense(100, payer, people=people), ["guest:1", *ALL])
            before, after = group_expenses.group_balances([row]), group_expenses.group_balances([group_expenses.replace_person(row, "guest:1", ASHA)])
            self.assertEqual(after.get(ASHA, 0), before.get(ASHA, 0) + before.get("guest:1", 0))
            self.assertNotIn("guest:1", after)


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.store = demo_store.MemoryStore()
        for patch in (mock.patch.object(server, "real_db", self.store), mock.patch.object(group_expenses, "run_later", lambda f, *args: f(*args))):
            patch.start()
            self.addCleanup(patch.stop)
        server._attempts.clear()
        self.asha, self.ravi, self.sara, self.stranger = map(self.login, (ASHA, RAVI, SARA, STRANGER))
        group = self.asha.post("/api/create-group", json={"name": "Flat", "auto_approve": True}).get_json()["group"]
        self.id, self.url, self.code = group["id"], f"/api/group/{group['id']}", group["invite_code"]
        for client in (self.ravi, self.sara):
            client.post("/api/join-group", json={"invite_code": self.code})

    def login(self, email):
        client = server.app.test_client()
        with client.session_transaction() as session:
            session["user_email"], session["user_name"] = email, email.split("@")[0].title()
        return client

    def post(self, client, path, data=None, **more):
        return client.post(self.url + path, json={**(data or {}), **more}).get_json()

    def money(self, client=None):
        return (client or self.asha).get(self.url + "/money").get_json()

    def owed(self):
        return {b["email"]: b["amount"] for b in self.money()["balances"]}

    def test_expense_then_paid_back(self):
        self.assertTrue(self.post(self.asha, "/expenses", expense(900))["success"])
        self.assertEqual(self.owed(), {ASHA: 600, RAVI: -300, SARA: -300})
        self.assertEqual([g["owed"] for g in self.ravi.get("/api/groups").get_json()["groups"]], [-300])
        self.assertFalse(self.post(self.sara, "/repaid", paid_back(RAVI, ASHA, 300))["success"])
        self.assertTrue(self.post(self.ravi, "/repaid", paid_back(RAVI, ASHA, 300))["success"])
        self.assertEqual(self.owed(), {ASHA: 300, RAVI: 0, SARA: -300})
        self.assertEqual(self.money()["repayments"], [{"from": SARA, "to": ASHA, "amount": 300}])

    def test_strangers_and_waiting_people_get_nothing(self):
        added = self.post(self.asha, "/expenses", expense(900))["id"]
        self.asha.put(self.url + "/settings", json={"auto_approve": False})
        waiting = self.login("waiting@x.com")
        waiting.post("/api/join-group", json={"invite_code": self.code})
        for client in (self.stranger, waiting):
            self.assertNotIn("expenses", self.money(client))
            for path, data in (("/expenses", expense(5)), ("/repaid", paid_back(RAVI, ASHA, 1)), ("/guests", {"name": "X"}),
                               ("/guests/guest:1/link", {"email": ASHA}), ("/remind", {"email": RAVI})):
                self.assertFalse(self.post(client, path, data)["success"], path)
            self.assertFalse(client.delete(f"{self.url}/expenses/{added}").get_json()["success"])
            self.assertFalse(client.put(self.url + "/share-entries", json={"on": True}).get_json()["success"])
        self.assertTrue(self.post(waiting, "/leave")["success"])
        # An expense cannot be reached through another group
        other = self.stranger.post("/api/create-group", json={"name": "Mine"}).get_json()["group"]["id"]
        self.assertFalse(self.stranger.delete(f"/api/group/{other}/expenses/{added}").get_json()["success"])
        self.assertEqual(len(self.money()["expenses"]), 1)

    def test_who_can_change_an_expense(self):
        url = f"{self.url}/expenses/{self.post(self.ravi, '/expenses', expense(90, RAVI))['id']}"
        self.assertFalse(self.sara.put(url, json=expense(10, RAVI)).get_json()["success"])
        self.assertFalse(self.sara.delete(url).get_json()["success"])
        self.assertEqual([self.money(c)["expenses"][0]["can_change"] for c in (self.asha, self.ravi, self.sara)], [True, True, False])
        self.assertTrue(self.ravi.put(url, json=expense(120, RAVI)).get_json()["success"])
        self.assertEqual(self.owed()[RAVI], 80)
        self.assertTrue(self.asha.delete(url).get_json()["success"])  # the group admin
        self.assertEqual(self.owed()[RAVI], 0)

    def test_own_entries_stay_private_until_shared(self):
        self.store.collection("debit_transactions").add({"submitted_by": RAVI, "name": "Clinic", "amount": 500, "date": "2026-12-01"})

        def seen():
            return self.asha.get(f"/api/group-analytics/{self.id}").get_json()["transactions"]
        self.assertEqual(seen(), [])
        self.ravi.put(self.url + "/share-entries", json={"on": True})
        self.assertEqual([t["name"] for t in seen()], ["Clinic"])
        self.ravi.put(self.url + "/share-entries", json={"on": False})
        self.assertEqual(seen(), [])
        self.post(self.ravi, "/expenses", expense(90, RAVI, entry_id="secret-entry"))
        self.assertEqual([self.money(c)["expenses"][0]["entry_id"] for c in (self.ravi, self.asha)], ["secret-entry", None])

    def test_guest_joins_later(self):
        guest = self.post(self.ravi, "/guests", name="Kabir")["email"]
        self.assertFalse(self.post(self.ravi, "/guests", name="kabir")["success"])
        self.post(self.asha, "/expenses", expense(200, people=[ASHA, guest]))
        self.assertEqual(self.owed()[guest], -100)
        self.assertFalse(self.asha.put(self.url + "/member/role", json={"member_email": guest, "role": "admin"}).get_json()["success"])
        self.assertFalse(self.post(self.asha, "/transfer-ownership", new_admin_email=guest)["success"])
        self.stranger.post("/api/join-group", json={"invite_code": self.code})
        link = f"/guests/{guest}/link"
        self.assertFalse(self.post(self.ravi, link, email=STRANGER)["success"])  # not an admin
        self.assertFalse(self.post(self.asha, link, email=guest)["success"])
        self.assertTrue(self.post(self.asha, link, email=STRANGER)["success"])
        self.assertEqual((self.owed()[STRANGER], guest in self.owed()), (-100, False))

    def test_nobody_leaves_with_an_open_balance(self):
        self.post(self.asha, "/expenses", expense(900))
        self.assertFalse(self.post(self.ravi, "/leave")["success"])
        self.assertFalse(self.asha.delete(f"{self.url}/member/{SARA}").get_json()["success"])
        self.post(self.ravi, "/repaid", paid_back(RAVI, ASHA, 300))
        self.assertTrue(self.post(self.ravi, "/leave")["success"])
        self.assertEqual(self.money()["names"][RAVI], "Ravi")  # older expenses still show the name
        self.assertNotIn("expenses", self.money(self.ravi))
        self.asha.delete(self.url + "/delete")
        self.assertEqual(self.store.collection("group_expenses").get(), [])

    def test_viewer_and_put_away_group_cannot_add(self):
        self.asha.put(self.url + "/member/role", json={"member_email": RAVI, "role": "viewer"})
        self.assertFalse(self.post(self.ravi, "/expenses", expense(9))["success"])
        self.assertTrue(self.money(self.ravi)["success"])
        self.post(self.asha, "/archive", archive=True)
        self.assertFalse(self.post(self.sara, "/expenses", expense(9))["success"])

    def test_messages_and_reminders(self):
        def inbox(client):
            return [i["text"] for i in client.get("/api/notifications").get_json()["items"]]
        self.sara.put("/api/user-settings/notify", json={"groups": False})
        self.post(self.asha, "/expenses", expense(100))
        self.assertIn("Your share is ₹33.33.", inbox(self.ravi)[0])
        self.assertEqual(inbox(self.sara), [])
        self.assertFalse(any("share" in text for text in inbox(self.asha)))
        self.assertFalse(self.post(self.ravi, "/remind", email=ASHA)["success"])  # owes, is not owed
        self.assertTrue(self.post(self.asha, "/remind", email=RAVI)["success"])
        self.assertIn("You owe Asha ₹33.33", inbox(self.ravi)[0])
        self.assertFalse(self.post(self.asha, "/remind", email=RAVI)["success"])  # once a day

    def test_invite_link(self):
        self.assertEqual(self.stranger.get(f"/join/{self.code}").location, f"/group?join={self.code}")
        new = server.app.test_client()
        reply = new.get("/join/ab<script>")
        self.assertEqual((reply.location, "join=ABSCRIPT;" in reply.headers["Set-Cookie"]), ("/auth", True))
        with new.session_transaction() as session:
            session["user_email"] = STRANGER
        self.assertEqual(new.get("/dashboard").location, "/group?join=ABSCRIPT")
        self.assertEqual(new.get("/dashboard").status_code, 200)

    def test_the_demo_tells_nobody(self):
        demo = server.app.test_client()
        demo.get("/demo")
        people = [demo_store.DEMO_EMAIL, "ravi@demo.example"]
        with mock.patch.object(group_expenses, "run_later") as later:
            reply = demo.post("/api/group/demo-flat/expenses", json=expense(90, people[0], people=people))
        self.assertTrue(reply.get_json()["success"])
        later.assert_not_called()


if __name__ == "__main__":
    unittest.main()
