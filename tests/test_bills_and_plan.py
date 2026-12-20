"""Repeating payments and Safe to Spend. No real database is used."""
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import bills_and_plan  # noqa: E402
from shared import demo_store, ledger, server  # noqa: E402


def pay(day, amount=500, name="FastNet", kind="debit"):
    return {"id": f"{name}{day}{amount}", "name": name, "amount": float(amount), "payment_type": kind,
            "payee_type": "Utilities", "date": str(day), "time": "09:00", "utr": ""}


def bills(payments, today):
    return [(b["every"], b["due"]) for b in bills_and_plan.find_bills(payments, date.fromisoformat(today))]


class BillTests(unittest.TestCase):
    def test_monthly_bill(self):
        rows = [pay("2026-01-05"), pay("2026-02-05"), pay("2026-03-06")]
        self.assertEqual(bills(rows, "2026-03-10"), [("month", "2026-04-06")])

    def test_month_end_moves_to_a_real_date(self):
        rows = [pay("2025-12-31"), pay("2026-01-31"), pay("2026-02-28"), pay("2026-03-31")]
        self.assertEqual(bills(rows, "2026-04-01"), [("month", "2026-04-30")])

    def test_28_day_recharge_is_not_called_monthly(self):
        start = date(2026, 1, 10)
        rows = [pay(start + timedelta(days=28 * i), 299) for i in range(4)]
        self.assertEqual(bills(rows, "2026-04-05"), [("28 days", "2026-05-02")])

    def test_one_missing_month_is_allowed(self):
        rows = [pay("2026-01-05"), pay("2026-02-05"), pay("2026-04-05"), pay("2026-05-05")]
        self.assertEqual(bills(rows, "2026-05-10"), [("month", "2026-06-05")])

    def test_changing_amounts_need_four_payments(self):
        rows = [pay("2026-01-05", 400), pay("2026-02-05", 640), pay("2026-03-05", 520), pay("2026-04-05", 590)]
        self.assertEqual(bills(rows[:3], "2026-03-10"), [])
        found = bills_and_plan.find_bills(rows, date(2026, 4, 10))[0]
        self.assertEqual((found["amount"], found["fixed"]), (590, False))

    def test_price_rise_is_reported(self):
        rows = [pay("2026-01-05", 149), pay("2026-02-05", 149), pay("2026-03-05", 160)]
        found = bills_and_plan.find_bills(rows, date(2026, 3, 10))[0]
        self.assertEqual((found["amount"], found["change"]), (160, 11))

    def test_same_amount_is_found_among_other_payments(self):
        rows = [pay(f"2026-0{m}-03", 2000, "Ravi") for m in (1, 2, 3)]
        rows += [pay("2026-01-19", 70, "Ravi"), pay("2026-02-08", 340, "Ravi"), pay("2026-02-21", 55, "Ravi")]
        self.assertEqual(bills(rows, "2026-03-10"), [("month", "2026-04-03")])

    def test_irregular_and_stopped_payments_are_ignored(self):
        self.assertEqual(bills([pay("2026-01-05"), pay("2026-01-19"), pay("2026-03-02")], "2026-03-10"), [])
        rows = [pay("2026-01-05"), pay("2026-02-05"), pay("2026-03-05")]
        self.assertEqual(len(bills(rows, "2026-04-20")), 1)
        self.assertEqual(bills(rows, "2026-06-20"), [])


class SafeToSpendTests(unittest.TestCase):
    NOW = datetime(2026, 4, 21, 12, tzinfo=ledger.IST)  # 10 days left, today included
    RENT = [pay(f"2026-0{m}-25", 3000, "Hostel") for m in (1, 2, 3)]

    def plan(self, rows=(), **settings):
        return bills_and_plan.make_plan([*self.RENT, pay("2026-04-01", 10000, "Job", "credit"), *rows], settings, self.NOW)

    def test_bills_goal_and_spending_are_set_aside(self):
        plan = self.plan([pay("2026-04-10", 1000, "Shop")], savings_goal={"enabled": True, "monthly_target": 2000})
        safe = plan["safe"]  # 10000 - 1000 spent - 3000 rent due on the 25th - 2000 goal = 4000 over 10 days
        self.assertEqual((safe["bills"], safe["pool"], safe["share"], safe["left"]), (3000, 4000, 400, 400))

    def test_todays_spending_comes_out_of_today(self):
        safe = self.plan([pay("2026-04-21", 250, "Shop")])["safe"]  # 7000 over 10 days
        self.assertEqual((safe["share"], safe["left"], safe["tomorrow"]), (700, 450, 750))

    def test_a_bill_paid_today_is_not_everyday_spending(self):
        safe = self.plan([pay("2026-04-21", 3000, "Hostel")])["safe"]
        self.assertEqual((safe["spent_today"], safe["bills"], safe["left"]), (0, 0, 700))

    def test_overspent_month_says_how_much(self):
        safe = self.plan([pay("2026-04-10", 8000, "Shop")])["safe"]
        self.assertEqual((safe["share"], safe["short"]), (0, 1000))

    def test_own_amount_is_used_instead_of_income(self):
        self.assertEqual(self.plan(monthly_money=13000)["safe"]["share"], 1000)
        nothing = bills_and_plan.make_plan([], {}, self.NOW)
        self.assertFalse(nothing["safe"]["ready"])
        self.assertIsNone(nothing["forecast"])

    def test_hidden_bill_becomes_everyday_spending(self):
        plan = self.plan(hidden_bills=[{"id": "hostel", "name": "Hostel"}])
        self.assertEqual((plan["bills"], plan["safe"]["bills"], len(plan["hidden"])), ([], 0, 1))

    def test_forecast(self):
        rows = [pay(date(2026, 4, 1) + timedelta(days=i), 100, f"Shop{i}") for i in range(20)]
        forecast = self.plan(rows)["forecast"]  # 2000 over the last 30 days is 67 a day for 10 days, plus rent
        self.assertEqual((forecast["pace"], forecast["spend"], forecast["keep"]), (67, 5667, 4333))


class PlanApiTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(server, "real_db", demo_store.build_demo())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = server.app.test_client()
        with self.client.session_transaction() as session:
            session["user_email"] = demo_store.DEMO_EMAIL

    def plan(self):
        return self.client.get("/api/plan").get_json()["plan"]

    def test_hide_and_bring_back_a_bill(self):
        bill = self.plan()["bills"][0]
        for hidden in (True, True, False):
            body = {"id": bill["id"], "name": bill["name"], "hidden": hidden}
            self.assertTrue(self.client.put("/api/bills", json=body).get_json()["success"])
            plan = self.plan()
            self.assertEqual(bill["id"] in [b["id"] for b in plan["bills"]], not hidden)
            self.assertEqual(len(plan["hidden"]), int(hidden))

    def test_monthly_money_is_checked(self):
        url = "/api/user-settings/monthly-money"
        for bad in ("-5", "nan", "abc"):
            self.assertFalse(self.client.put(url, json={"amount": bad}).get_json()["success"], bad)
        self.assertTrue(self.client.put(url, json={"amount": "30000"}).get_json()["success"])
        self.assertEqual(self.plan()["safe"]["source"], "own")
        self.client.put(url, json={"amount": ""})
        self.assertEqual(self.plan()["safe"]["source"], "income")

    def test_dashboard_includes_the_plan(self):
        self.assertIn("safe", self.client.get("/api/dashboard-data").get_json()["data"]["plan"])


if __name__ == "__main__":
    unittest.main()
