"""Remembered categories and duplicate payments. No real database is used."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import entries, receipt_readers  # noqa: E402
from shared import demo_store, server  # noqa: E402


def payment(**changes):
    return {"id": "x", "name": "Asha Stores", "amount": 20.0, "payment_type": "debit", "payee_type": "Food",
            "date": "2026-01-02", "time": "10:00", "utr": "", **changes}


class UtrTests(unittest.TestCase):
    def test_found_in_each_app_style(self):
        for text in ("UTR: 123456789012 (copy)", "UPI transaction ID\n123456789012", "UPI Ref No: 1234 5678 9012",
                     "UPITransactionID:123456789012"):
            self.assertEqual(receipt_readers.find_utr(text), "123456789012", text)

    def test_other_numbers_are_ignored(self):
        for text in ("Transaction ID\nT2408111937123456789012", "UTR: 12345678901", "UTR: 1234567890123", "+91 9876543210"):
            self.assertEqual(receipt_readers.find_utr(text), "", text)

    def test_typed_number_is_checked(self):
        self.assertEqual(entries.clean_utr(" 1234 5678 9012 "), "123456789012")
        self.assertEqual(entries.clean_utr(None), "")
        for wrong in ("123", "12345678901a"):
            self.assertRaises(ValueError, entries.clean_utr, wrong)


class DuplicateRuleTests(unittest.TestCase):
    def check(self, expected, new, old):
        self.assertEqual(entries.compare(payment(**new), payment(**old)), expected)

    def test_same_utr_is_the_same_payment(self):
        self.check("same", {"utr": "111111111111", "name": "Misread", "amount": 26.0}, {"utr": "111111111111"})

    def test_two_teas_on_one_day_are_different(self):
        self.check(None, {"utr": "111111111111"}, {"utr": "222222222222", "time": "16:00"})
        self.check(None, {"utr": "111111111111"}, {"utr": "222222222222"})

    def test_one_misread_digit_is_still_noticed(self):
        self.check("maybe", {"utr": "111111111118"}, {"utr": "111111111111"})

    def test_without_a_utr_the_details_are_compared(self):
        self.check("maybe", {"utr": "111111111111", "name": "ASHA  STORES", "time": "18:00"}, {})
        self.check("maybe", {"name": "Asha St0res", "time": "10:01"}, {})
        self.check(None, {"name": "Ravi", "time": "12:00"}, {})
        self.check(None, {"amount": 21.0}, {})
        self.check(None, {"date": "2026-01-03"}, {})

    def test_own_account_transfer_is_not_a_duplicate(self):
        self.check(None, {"utr": "111111111111", "payment_type": "credit"}, {"utr": "111111111111"})


class CategoryRuleTests(unittest.TestCase):
    def test_rule_wins_over_history(self):
        rules = entries.set_rule([], "Asha Stores", "Shopping")
        self.assertEqual(entries.suggest_category("ashastores", rules, [payment()]), ("Shopping", "rule"))
        self.assertEqual(entries.suggest_category("Asha-Stores", [], [payment()]), ("Food", "history"))

    def test_unknown_names_learn_nothing(self):
        self.assertEqual(entries.set_rule([], "Unknown", "Food"), [])
        self.assertEqual(entries.suggest_category("Asha Stores", [], [payment(payee_type="Other")]), (None, None))

    def test_rule_is_replaced_and_forgotten(self):
        rules = entries.set_rule(entries.set_rule([], "Asha", "Food"), "ASHA", "Shopping")
        self.assertEqual([r["category"] for r in rules], ["Shopping"])
        self.assertEqual(entries.set_rule(rules, "asha", None), [])


class ApiTests(unittest.TestCase):
    ROW = {"name": "New Shop", "amount": "75", "payment_type": "debit", "payee_type": "Shopping",
           "date": "2026-01-02", "time": "10:00", "utr": "123456789012"}

    def setUp(self):
        self.store = demo_store.build_demo()
        patcher = mock.patch.object(server, "real_db", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.login(demo_store.DEMO_EMAIL)

    def login(self, email):
        client = server.app.test_client()
        with client.session_transaction() as session:
            session["user_email"] = email
        return client

    def save(self, *rows, client=None):
        return (client or self.client).post("/api/save-transactions-bulk", json={"transactions": list(rows)}).get_json()

    def entries(self, name):
        return [t for t in self.client.get("/api/transactions").get_json()["transactions"] if t["name"] == name]

    def test_second_save_needs_permission(self):
        self.assertTrue(self.save(self.ROW)["success"])
        again = self.save(dict(self.ROW, name="Another", utr="999999999999"), self.ROW)
        self.assertFalse(again["success"])
        self.assertEqual([(d["index"], d["certainty"]) for d in again["duplicates"]], [(1, "same")])
        self.assertEqual((len(self.entries("New Shop")), len(self.entries("Another"))), (1, 0))
        self.assertTrue(self.save(dict(self.ROW, allow_duplicate=True))["success"])
        self.assertEqual(len(self.entries("New Shop")), 2)

    def test_repeat_in_one_batch_is_noticed(self):
        result = self.save(self.ROW, self.ROW)
        self.assertEqual([(d["index"], d["in_list"]) for d in result["duplicates"]], [(1, True)])

    def test_other_peoples_payments_are_not_compared(self):
        self.save(self.ROW)
        self.assertTrue(self.save(self.ROW, client=self.login("ravi@demo.example"))["success"])

    def test_correction_is_remembered_and_can_be_forgotten(self):
        def suggestion():
            rows = [{"name": "NEW SHOP"}]
            return self.client.post("/api/check-entries", json={"transactions": rows}).get_json()["results"][0]
        self.assertIsNone(suggestion()["category"])
        self.save(dict(self.ROW, remember=True))
        self.assertEqual((suggestion()["category"], suggestion()["reason"]), ("Shopping", "rule"))
        self.client.put("/api/category-rules", json={"name": "New Shop", "category": None})
        self.assertEqual(suggestion()["reason"], "history")
        settings = self.client.get("/api/user-settings").get_json()["settings"]
        self.assertEqual(settings["savings_goal"]["monthly_target"], 6000)  # other settings are untouched

    def test_older_entries_change_only_when_asked(self):
        first, *others = self.entries("Chai Corner")
        url = f"/api/transaction/{first['id']}"
        self.client.put(url, json=dict(first, payee_type="Other"))
        self.assertEqual({t["payee_type"] for t in self.entries("Chai Corner")}, {"Other", "Food"})
        result = self.client.put(url, json=dict(first, payee_type="Entertainment", update_older=True, remember=True)).get_json()
        self.assertIn(f"{len(others)} others", result["message"])
        self.assertEqual({t["payee_type"] for t in self.entries("Chai Corner")}, {"Entertainment"})
        friends = self.login("ravi@demo.example").get("/api/transactions").get_json()["transactions"]
        self.assertEqual({t["payee_type"] for t in friends if t["name"] == "Chai Corner"}, {"Food"})

    def test_editing_keeps_the_utr_and_groups_never_see_it(self):
        self.save(self.ROW)
        entry = self.entries("New Shop")[0]
        changes = {key: entry[key] for key in entry if key != "utr"}
        self.client.put(f"/api/transaction/{entry['id']}", json=dict(changes, amount=80))
        self.assertEqual(self.entries("New Shop")[0]["utr"], self.ROW["utr"])
        self.assertNotIn(self.ROW["utr"], self.client.get("/api/group-analytics/demo-flat").get_data(as_text=True))

    def test_bad_rule_or_utr_is_refused(self):
        self.assertFalse(self.client.put("/api/category-rules", json={"name": "A", "category": "Nope"}).get_json()["success"])
        self.assertFalse(self.save(dict(self.ROW, utr="12"))["success"])


if __name__ == "__main__":
    unittest.main()
