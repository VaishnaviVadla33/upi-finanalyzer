"""Moving money to savings: never spending, always out of the account, and tracked by month and in total."""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""

import app  # noqa: E402, F401  (loads every feature)
from features import bills_and_plan, limits_and_notifications, savings  # noqa: E402
from shared import ledger, server  # noqa: E402
from tests.test_scan_and_pay import NOW, look, paid


def move(kind, amount, day="2026-03-18", time="12:00:00"):
    return {"id": f"{kind}{amount}{day}", "kind": kind, "amount": float(amount), "date": day, "time": time}


def settings(*moves, **more):
    return dict({"monthly_money": 1000, "savings_goal": {"monthly_target": 500, "enabled": True}, "savings_moves": list(moves)}, **more)


REAL = {"amount": 1000.0, "at": "2026-03-17 09:00"}


class GoalTests(unittest.TestCase):
    def goal(self, entries, options):
        return ledger.check_goals(entries, options, NOW)[0]

    def test_the_owners_demo(self):
        # 22,000 in, 16,274 out, 5,000 moved: 5,000 is saved and the other 726 still can be
        entries = [paid("Pay", 22000, "2026-03-01", kind="credit"), paid("Shops", 16274, "2026-03-05")]
        goal = self.goal(entries, settings(move("in", 5000), monthly_money=0, savings_goal={"monthly_target": 6000, "enabled": True}))
        self.assertEqual((goal["current"], goal["can_save"], goal["remaining"]), (5000, 726, 1000))

    def test_can_save_is_limited_by_the_account(self):
        goal = self.goal([], settings(move("in", 5), real_balance={"amount": 10.0, "at": "2026-03-17 09:00"}))
        self.assertEqual((goal["current"], goal["can_save"], goal["remaining"]), (5, 5, 495))

    def test_works_without_knowing_the_months_money(self):
        goal = self.goal([], settings(move("in", 200), monthly_money=0))
        self.assertEqual((goal["current"], goal["can_save"], goal["status"]), (200, None, "in_progress"))

    def test_moved_money_stays_saved_when_overspending(self):
        goal = self.goal([paid("Shop", 900, "2026-03-05")], settings(move("in", 400)))
        self.assertEqual((goal["current"], goal["can_save"]), (400, 0))

    def test_each_month_starts_again(self):
        self.assertEqual(self.goal([], settings(move("in", 400, "2026-02-27")))["current"], 0)


class MoneyTests(unittest.TestCase):
    def test_balance_goes_down_and_up(self):
        moves = ledger.savings_moves(settings(move("in", 300), move("out", 100, time="12:30:00")))
        result = ledger.account([], REAL, moves)
        self.assertEqual((result["now"], result["saved"], result["spent"], result["missing"]), (800, 200, 0, -1000))

    def test_rows_count_moves_but_do_not_show_them(self):
        entries = [paid("Pay", 1000, "2026-03-17", kind="credit"), dict(paid("Chai", 50, "2026-03-18"), time="13:00")]
        rows = ledger.with_balance(entries, moves=ledger.savings_moves(settings(move("in", 300))))
        self.assertEqual([row["balance"] for row in rows], [1000, 650])
        data = ledger.summarise(entries, NOW, moves=ledger.savings_moves(settings(move("in", 300))))
        self.assertEqual((data["balance"], data["total_expenses"], data["transaction_count"]), (650, 50, 2))

    def test_a_move_before_the_real_balance_is_already_in_it(self):
        self.assertEqual(ledger.account([], REAL, ledger.savings_moves(settings(move("in", 300, "2026-03-10"))))["now"], 1000)

    def test_same_minute_as_the_real_balance(self):
        real = {"amount": 10.0, "at": "2026-03-18 12:00:20"}
        early, late = move("in", 5, time="12:00:10"), move("in", 5, time="12:00:30")
        self.assertEqual(ledger.account([], real, ledger.savings_moves(settings(early)))["now"], 10)
        self.assertEqual(ledger.account([], real, ledger.savings_moves(settings(late)))["now"], 5)

    def test_safe_to_spend_sets_savings_aside_once(self):
        pool = lambda *moves: bills_and_plan.make_plan([], settings(*moves), NOW)["safe"]["pool"]
        self.assertEqual((pool(), pool(move("in", 300)), pool(move("in", 700)), pool(move("out", 200))), (500, 500, 300, 700))

    def test_forecast_is_not_more_than_the_account(self):
        entries = [paid("Shop", 10, f"2026-03-{day:02d}") for day in range(1, 18)]
        plan = bills_and_plan.make_plan(entries, settings(real_balance={"amount": 10.0, "at": "2026-03-18 09:00"}), NOW)
        self.assertLessEqual(plan["forecast"]["keep"], 10)

    def test_limits_and_alerts_ignore_moves(self):
        limit = [{"id": "1", "name": "All", "type": "monthly", "limit": 100, "category": "all", "enabled": True}]
        self.assertEqual(limits_and_notifications.find_alerts([], settings(move("in", 900), spending_alerts=limit), NOW), [])

    def test_spending_money_taken_out_is_not_overspending(self):
        entries = [paid("Shop", 1100, "2026-03-05")]
        keys = lambda options: [a["key"] for a in limits_and_notifications.find_alerts(entries, options, NOW)]
        self.assertIn("over:2026-03", keys(settings()))
        self.assertNotIn("over:2026-03", keys(settings(move("in", 500, "2026-02-01"), move("out", 300))))

    def test_pay_check_uses_what_is_left(self):
        options = settings(move("in", 950, time="10:00:00"), real_balance=REAL)
        self.assertIn("about ₹50 in your account", str(look(100, [], options)["messages"]))


class OrderTests(unittest.TestCase):
    def test_a_move_in_the_same_instant_comes_after_the_balance(self):
        options = settings(real_balance={"amount": 10.0, "at": NOW.strftime("%Y-%m-%d %H:%M:%S.%f")})
        options["savings_moves"] = [savings.new_move({"kind": "in", "amount": 4}, options, NOW)]
        self.assertEqual(ledger.account([], options["real_balance"], ledger.savings_moves(options))["now"], 6)


class SummaryTests(unittest.TestCase):
    def test_totals_months_and_year(self):
        result = savings.savings_summary(settings(move("in", 100, "2025-12-30"), move("in", 300, "2026-02-01"), move("out", 50, "2026-02-09"), move("in", 20)), NOW)
        self.assertEqual((result["total"], result["put"], result["taken"], result["month"], result["year"], result["year_target"]), (370, 420, 50, 20, 270, 6000))
        self.assertEqual(result["months"][1], {"month": "2026-02", "in": 300, "out": 50})
        self.assertEqual([m["month"] for m in result["months"]], ["2026-03", "2026-02", "2025-12"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
        self.client.get("/demo")
        self.start = self.data()["savings"]["total"]

    def data(self):
        return self.client.get("/api/dashboard-data").get_json()["data"]

    def post(self, kind, amount, **more):
        return self.client.post("/api/savings", json={"kind": kind, "amount": amount, **more}).get_json()

    def test_move_take_out_and_undo(self):
        self.client.put("/api/user-settings/real-balance", json={"amount": "1000"})
        spent = self.data()["months"][-1]["out"]
        self.assertTrue(self.post("in", 300)["success"])
        self.assertTrue(self.post("out", 100)["success"])
        data = self.data()
        self.assertEqual((data["savings"]["total"], data["account"]["now"]), (self.start + 200, 800))
        self.assertEqual(data["months"][-1]["out"], spent)
        latest = data["savings"]["moves"][0]
        self.assertTrue(self.client.delete(f"/api/savings/{latest['id']}").get_json()["success"])
        self.assertFalse(self.client.delete(f"/api/savings/{latest['id']}").get_json()["success"])
        self.assertEqual(self.data()["account"]["now"], 700)

    def test_cannot_take_out_or_undo_more_than_is_saved(self):
        self.assertFalse(self.post("out", self.start + 1)["success"])
        self.assertTrue(self.post("in", 50)["success"])
        first = self.data()["savings"]["moves"][0]["id"]
        self.assertTrue(self.post("out", self.start + 50)["success"])
        self.assertFalse(self.client.delete(f"/api/savings/{first}").get_json()["success"])

    def test_bad_input(self):
        tomorrow = (datetime.now(ledger.IST) + timedelta(days=1)).strftime("%Y-%m-%d")
        for bad in ({"amount": 0}, {"amount": "-5"}, {"amount": "nan"}, {"amount": "inf"}, {"amount": "x"}, {"amount": 0.001},
                    {"kind": "gift"}, {"date": tomorrow}, {"date": "yesterday"}):
            self.assertFalse(self.post(**dict({"kind": "in", "amount": 10}, **bad))["success"], bad)
        self.assertEqual(self.data()["savings"]["total"], self.start)

    def test_needs_sign_in(self):
        self.assertEqual(server.app.test_client().post("/api/savings", json={"kind": "in", "amount": 5}).status_code, 302)


if __name__ == "__main__":
    unittest.main()
