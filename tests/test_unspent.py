"""Money not spent after a warning on Scan and pay."""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""

import app as app_module
import unspent
from tests.test_prepay import NOW, look, paid

SHOP = {"upi_id": "shop@bank", "name": "Big Shop"}


def left(amount=500, at="2026-03-18 10:00:00", **changes):
    return dict({"id": at, "upi_id": "shop@bank", "name": "Big Shop", "amount": amount, "at": at}, **changes)


class SummaryTests(unittest.TestCase):
    def kept(self, entries, *items):
        return unspent.summary(entries, {"unspent": list(items)}, datetime(2026, 3, 20, 12))

    def test_month_and_total(self):
        result = self.kept([], left(500), left(200, "2026-02-10 09:00:00"))
        self.assertEqual((result["month"], result["total"], result["count"]), (500, 700, 2))

    def test_paying_after_all_takes_it_off(self):
        later = dict(paid("Anything", 500, "2026-03-19", upi_id="shop@bank"), time="09:00")
        self.assertEqual(self.kept([later], left(500))["total"], 0)
        self.assertEqual(self.kept([dict(later, amount=300.0)], left(500))["total"], 200)

    def test_a_receipt_without_upi_id_matches_by_name(self):
        receipt = dict(paid("BIG SHOP", 500, "2026-03-18"), time="11:00")
        self.assertEqual(self.kept([receipt], left(500))["total"], 0)

    def test_other_payments_do_not_count(self):
        before = dict(paid("Big Shop", 500, "2026-03-18", upi_id="shop@bank"), time="09:59")
        much_later = dict(before, date="2026-03-19", time="10:01")
        other = dict(before, upi_id="other@bank", time="11:00")
        money_in = dict(before, payment_type="credit", time="11:00")
        self.assertEqual(self.kept([before, much_later, other, money_in], left(500))["total"], 500)

    def test_scanning_again_replaces_for_a_day(self):
        again = unspent.add({"unspent": [left(500)]}, SHOP, 450.0, datetime(2026, 3, 18, 20))
        self.assertEqual([i["amount"] for i in again], [450])
        next_week = unspent.add({"unspent": [left(500)]}, SHOP, 450.0, datetime(2026, 3, 25, 20))
        self.assertEqual([i["amount"] for i in next_week], [500, 450])


class WarnedTests(unittest.TestCase):
    """look() checks a payment with no budget set unless settings say otherwise."""

    def test_only_budget_warnings_count(self):
        self.assertFalse(look(55)["warned"])  # only "no budget" and "no earlier payment"
        self.assertTrue(look(900, settings={"monthly_money": 500})["warned"])
        self.assertFalse(look(5, settings={"monthly_money": 30000})["warned"])

    def test_money_they_never_had_does_not_count(self):
        real = {"amount": 100.0, "at": "2026-03-17 09:00"}
        self.assertFalse(look(900, settings={"monthly_money": 500, "real_balance": real})["warned"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()
        self.client.get("/demo")
        self.client.put("/api/user-settings/real-balance", json={"amount": 50000})
        self.start = self.data()

    def data(self):
        return self.client.get("/api/dashboard-data").get_json()["data"]

    def leave(self, amount):
        return self.client.post("/api/pay/not-now", json={"upi_id": "Big@Bank", "name": "Big Shop", "amount": amount}).get_json()

    def test_counted_shown_and_removed(self):
        self.assertTrue(self.leave(15000)["counted"])
        self.leave(15000)  # the same QR again
        after = self.data()
        self.assertEqual(after["unspent"]["total"] - self.start["unspent"]["total"], 15000)
        self.assertEqual((after["account"]["now"], after["savings"], after["total_expenses"]),
                         (50000, self.start["savings"], self.start["total_expenses"]))
        self.client.delete(f"/api/pay/not-now/{after['unspent']['items'][0]['id']}")
        self.assertEqual(self.data()["unspent"]["total"], self.start["unspent"]["total"])

    def test_not_counted(self):
        for amount in (0, 1, 90000):  # nothing typed, no budget warning, more than the account holds
            self.assertFalse(self.leave(amount)["counted"], amount)
        self.assertFalse(self.leave("nan")["success"])

    def test_needs_sign_in(self):
        self.assertNotEqual(app_module.app.test_client().post("/api/pay/not-now", json={}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
