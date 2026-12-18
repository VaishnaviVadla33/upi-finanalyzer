"""The real account balance: set once, counted on from there, and the gap from payments never added."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""

import app as app_module
import ledger
from tests.test_prepay import NOW, look, paid

# Like the owner's account: the entries add up to 10,982, but the bank says 200
ENTRIES = [paid("Salary", 11981, "2026-03-01", kind="credit"), paid("Wonderla", 999, "2026-03-20"),
           paid("Laddu Bhai", 200, "2026-12-16", kind="credit")]
REAL = {"amount": 200.0, "at": "2026-12-17 09:00"}


class AccountTests(unittest.TestCase):
    def test_nothing_without_a_real_balance(self):
        self.assertIsNone(ledger.account(ENTRIES, None))
        self.assertEqual(ledger.summarise(ENTRIES, NOW)["balance"], 11182)

    def test_gap_and_balance_now(self):
        result = ledger.account(ENTRIES, REAL)
        self.assertEqual((result["now"], result["missing"]), (200, 10982))

    def test_later_entries_count_from_the_real_balance(self):
        later = ENTRIES + [paid("Chai", 40, "2026-12-17"), paid("Amma", 500, "2026-12-18", kind="credit")]
        later[-2]["time"] = "09:30"
        result = ledger.account(later, REAL)
        self.assertEqual((result["now"], result["added"], result["spent"]), (660, 500, 40))
        self.assertEqual([row["balance"] for row in ledger.with_balance(later, REAL)], [None, None, None, 160, 660])

    def test_an_old_receipt_shrinks_the_gap_but_not_the_balance(self):
        result = ledger.account(ENTRIES + [paid("Forgotten", 782, "2026-05-01")], REAL)
        self.assertEqual((result["now"], result["missing"]), (200, 10200))

    def test_an_entry_in_the_same_minute_was_already_in_the_balance(self):
        same = dict(paid("Chai", 40, "2026-12-17"), time="09:00")
        self.assertEqual(ledger.account(ENTRIES + [same], REAL)["now"], 200)

    def test_broken_settings_are_ignored(self):
        for settings in ({}, {"real_balance": None}, {"real_balance": {"amount": "200"}}, {"real_balance": {"amount": 5}}):
            self.assertIsNone(ledger.real_balance(settings))


class GoalTests(unittest.TestCase):
    SETTINGS = {"monthly_money": 500, "savings_goal": {"monthly_target": 500, "enabled": True}}

    def test_cannot_keep_more_than_is_in_the_account(self):
        goal = ledger.check_goals([], dict(self.SETTINGS, real_balance={"amount": 10.0, "at": "2026-03-17 09:00"}), NOW)[0]
        self.assertEqual((goal["current"], goal["capped"], goal["status"]), (10, True, "in_progress"))

    def test_entries_decide_when_the_account_has_enough(self):
        goal = ledger.check_goals([], dict(self.SETTINGS, real_balance={"amount": 9000.0, "at": "2026-03-17 09:00"}), NOW)[0]
        self.assertEqual((goal["current"], goal["capped"], goal["status"]), (500, False, "achieved"))
        self.assertFalse(ledger.check_goals([], self.SETTINGS, NOW)[0]["capped"])


class PayTests(unittest.TestCase):
    def test_warns_when_a_payment_is_more_than_the_account(self):
        settings = {"real_balance": {"amount": 200.0, "at": "2026-03-01 09:00"}}  # before the checks' "now"
        self.assertIn("about ₹200 in your account", str(look(300, [], settings)["messages"]))
        self.assertEqual(look(300, [], settings)["level"], "stop")
        self.assertIn("About ₹150 left in your account", str(look(50, [], settings)["messages"]))
        self.assertNotIn("No budget is set", str(look(50, [], settings)))


class RouteTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()
        self.client.get("/demo")

    def put(self, amount):
        return self.client.put("/api/user-settings/real-balance", json={"amount": amount}).get_json()

    def test_set_show_and_forget(self):
        self.assertTrue(self.put("1,234.5")["success"])
        data = self.client.get("/api/dashboard-data").get_json()["data"]
        self.assertEqual(data["account"]["now"], 1234.5)
        self.assertIsNone(data["recent_transactions"][0]["balance"])
        self.assertTrue(self.put("")["success"])
        self.assertIsNone(self.client.get("/api/dashboard-data").get_json()["data"]["account"])

    def test_saving_says_when_the_balance_already_includes_it(self):
        self.put("10")
        old = {"name": "Laddu Bhai", "amount": 200, "payment_type": "credit", "payee_type": "Other", "date": "2026-01-05", "time": "13:37"}
        message = self.client.post("/api/save-transaction", json=old).get_json()["message"]
        self.assertIn("It is from before you set your balance", message)
        self.assertEqual(self.client.get("/api/dashboard-data").get_json()["data"]["account"]["now"], 10)
        new = dict(old, date="2099-01-01")  # after the balance was set
        self.assertNotIn("before you set", self.client.post("/api/save-transaction", json=new).get_json()["message"])
        self.assertEqual(self.client.get("/api/dashboard-data").get_json()["data"]["account"]["now"], 210)

    def test_bad_amounts(self):
        for amount in ("-5", "abc", "1e12", "nan"):
            self.assertFalse(self.put(amount)["success"], amount)


if __name__ == "__main__":
    unittest.main()
