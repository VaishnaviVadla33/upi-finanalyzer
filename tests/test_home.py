"""The real account balance: set once, counted on from there, and the gap from payments never added."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""

import app  # noqa: E402, F401  (loads every feature)
from features import home  # noqa: E402
from shared import ledger, server  # noqa: E402
from tests.test_scan_and_pay import NOW, look, paid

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

    def test_the_payments_behind_the_balance_are_listed_newest_first(self):
        later = [paid("Amma", 500, "2026-12-18", kind="credit"), paid("Chai", 40, "2026-12-19")]
        moves = ledger.savings_moves({"savings_moves": [{"kind": "in", "amount": 100, "date": "2026-12-20", "time": "10:00"}]})
        result = ledger.account(ENTRIES + later, REAL, moves)
        self.assertEqual([(c["name"], c["amount"]) for c in result["changes"]], [("Moved to savings", -100), ("Chai", -40), ("Amma", 500)])
        self.assertEqual(REAL["amount"] + sum(c["amount"] for c in result["changes"]), result["now"])

    def test_a_long_list_is_cut_but_counted(self):
        rows = [paid("Amma", 500, "2026-12-18", kind="credit"), *(paid(f"Shop {n}", 1, f"2026-12-{19 + n}") for n in range(9))]
        result = ledger.account(rows, REAL)
        self.assertEqual((len(result["changes"]), result["change_count"], result["now"]), (6, 10, 691))
        self.assertEqual(result["changes"][-1]["name"], "Amma")  # the big one stays, although nine are newer

    def test_broken_settings_are_ignored(self):
        for settings in ({}, {"real_balance": None}, {"real_balance": {"amount": "200"}}, {"real_balance": {"amount": 5}}):
            self.assertIsNone(ledger.real_balance(settings))


class GoalTests(unittest.TestCase):
    SETTINGS = {"monthly_money": 500, "savings_goal": {"monthly_target": 500, "enabled": True}}

    def test_cannot_offer_to_save_more_than_is_in_the_account(self):
        for amount, expected in ((10.0, 10), (9000.0, 500)):
            options = dict(self.SETTINGS, real_balance={"amount": amount, "at": "2026-03-17 09:00"})
            self.assertEqual(ledger.check_goals([], options, NOW)[0]["can_save"], expected)


class PayTests(unittest.TestCase):
    def test_warns_when_a_payment_is_more_than_the_account(self):
        settings = {"real_balance": {"amount": 200.0, "at": "2026-03-01 09:00"}}  # before the checks' "now"
        self.assertIn("about ₹200 in your account", str(look(300, [], settings)["messages"]))
        self.assertEqual(look(300, [], settings)["level"], "stop")
        self.assertIn("About ₹150 left in your account", str(look(50, [], settings)["messages"]))
        self.assertNotIn("No budget is set", str(look(50, [], settings)))
        self.assertEqual(look(300, [], settings)["in_account"], 200)
        self.assertIsNone(look(300)["in_account"])

    def test_entries_are_the_limit_without_a_real_balance(self):
        entries = [paid("Pay", 40398, "2026-03-01", kind="credit")]
        first = look(50000, entries)
        self.assertEqual((first["messages"][0]["word"], first["level"], first["in_account"]), ("Not enough money", "stop", 40398))
        self.assertIn("set your real balance", first["messages"][0]["text"])
        self.assertNotIn("Not enough money", str(look(40398, entries)))
        # Nothing is known about the account when only payments were added
        self.assertIsNone(look(50000, [paid("Shop", 90, "2026-03-01")])["in_account"])
        # A real balance decides once it is set
        self.assertNotIn("Not enough money", str(look(50000, entries, {"real_balance": {"amount": 60000.0, "at": "2026-03-17 09:00"}})))

    def test_entries_below_zero_are_not_shown(self):
        rows = ledger.with_balance([paid("Pay", 100, "2026-03-01", kind="credit"), paid("Shop", 900, "2026-03-02")])
        self.assertEqual([row["balance"] for row in rows], [100, None])

    def test_a_balance_below_zero_is_not_shown(self):
        rows = ledger.with_balance([paid("Shop", 900, "2026-03-18")], {"amount": 500.0, "at": "2026-03-17 09:00"})
        self.assertIsNone(rows[0]["balance"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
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

    def test_paying_in_the_same_minute_as_setting_the_balance(self):
        self.put("1500")
        at = self.client.post("/api/pay/check", json={"upi_id": "a@bank", "amount": 900}).get_json()["balance_at"]
        first = self.client.post("/api/pay/check", json={"upi_id": "a@bank", "amount": 2000}).get_json()["messages"][0]
        self.assertEqual(first["word"], "Not enough money")
        entry = {"name": "Shop", "amount": 900, "payment_type": "debit", "payee_type": "Other", "upi_id": "a@bank",
                 "date": at[:10], "time": at[11:16], "after_balance": at}
        message = self.client.post("/api/save-transaction", json=entry).get_json()["message"]
        self.assertNotIn("before you set", message)
        account = lambda: self.client.get("/api/dashboard-data").get_json()["data"]["account"]
        self.assertEqual((account()["now"], account()["spent"]), (600, 900))
        self.put("600")  # a newer balance already includes that payment
        self.assertEqual((account()["now"], account()["spent"]), (600, 0))

    def test_a_made_up_balance_time_is_ignored(self):
        self.put("1500")
        entry = {"name": "Shop", "amount": 900, "payment_type": "debit", "payee_type": "Other", "date": "2026-01-01", "time": "10:00",
                 "after_balance": "2026-01-01 10:00:99"}
        self.client.post("/api/save-transaction", json=entry)
        self.assertEqual(self.client.get("/api/dashboard-data").get_json()["data"]["account"]["now"], 1500)

    def test_bad_amounts(self):
        for amount in ("-5", "abc", "1e12", "nan"):
            self.assertFalse(self.put(amount)["success"], amount)


class DaysTests(unittest.TestCase):
    def test_only_money_out_this_month_up_to_today(self):
        rows = [paid("Tea", 20, "2026-03-05"), paid("Lunch", 80.5, "2026-03-05"), paid("Rent", 900, "2026-02-28"),
                paid("Friend", 500, "2026-03-06", kind="credit"), paid("Typed ahead", 70, "2026-03-25")]
        days = home.days_of_month(rows, NOW)
        self.assertEqual(days, {"today": "2026-03-18", "since": "2026-02-28", "out": {"2026-03-05": {"out": 100.5, "count": 2}}})

    def test_nothing_added_yet(self):
        self.assertEqual(home.days_of_month([], NOW), {"today": "2026-03-18", "since": None, "out": {}})


if __name__ == "__main__":
    unittest.main()
