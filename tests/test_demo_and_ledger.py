"""Demo mode, totals, account actions and group privacy. No real database is used."""
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import account, receipts  # noqa: E402
from shared import demo_store, ledger, server  # noqa: E402


def entry(date, amount, kind="debit", category="Food", time="10:00"):
    return {"id": date, "name": "Asha Stores", "amount": amount, "payment_type": kind,
            "payee_type": category, "date": date, "time": time}


class LedgerTests(unittest.TestCase):
    NOW = datetime(2026, 1, 15, tzinfo=ledger.IST)

    def test_running_balance_follows_payment_time(self):
        rows = ledger.with_balance([entry("2026-01-02", 30), entry("2026-01-01", 100, "credit")])
        self.assertEqual([row["balance"] for row in rows], [100, 70])

    def test_summary_uses_real_totals(self):
        result = ledger.summarise([entry("2026-01-02", 30), entry("2025-12-31", 20, category="Transport"),
                                   entry("2026-01-01", 100, "credit")], self.NOW, months=2)
        self.assertEqual(result["months"], [{"month": "2025-12", "in": 0, "out": 20},
                                            {"month": "2026-01", "in": 100, "out": 30}])
        self.assertEqual((result["balance"], result["transaction_count"]), (50, 3))
        self.assertEqual(result["month_categories"], {"Food": 30})

    def test_new_person_starts_at_zero(self):
        self.assertEqual(ledger.summarise([], self.NOW)["balance"], 0)

    def test_utc_dates_are_shown_in_indian_time(self):
        stored = {"amount": 5, "date": datetime(2025, 12, 31, 20, 0, tzinfo=timezone.utc)}
        self.assertEqual(ledger.clean_transaction("a", stored, "debit")["date"], "2026-01-01")

    def test_goal_and_limits(self):
        settings = {"savings_goal": {"enabled": True, "monthly_target": 100},
                    "spending_alerts": [{"id": "a", "type": "monthly", "limit": 30, "category": "Food"},
                                        {"id": "b", "type": "daily", "limit": 1, "category": "all"},
                                        {"id": "c", "type": "monthly", "limit": 1, "category": "Food", "enabled": False}]}
        rows = [entry("2026-01-02", 30), entry("2025-12-31", 500), entry("2025-12-30", 500, "credit"), entry("2026-01-01", 80, "credit")]
        progress, reached, has_income = ledger.check_goals(rows, settings, self.NOW)
        self.assertEqual((progress["current"], progress["can_save"], progress["status"]), (0, 50, "in_progress"))
        self.assertEqual([a["id"] for a in reached], ["a"])
        self.assertTrue(has_income)

    def test_old_bills_category_becomes_utilities(self):
        self.assertEqual(ledger.clean_transaction("a", {"payee_type": "Bills"}, "debit")["payee_type"], "Utilities")


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.real = mock.MagicMock()
        patcher = mock.patch.object(server, "real_db", self.real)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = server.app.test_client()
        self.client.get("/demo")

    def test_demo_never_touches_the_real_database(self):
        urls = ["/api/dashboard-data", "/api/transactions", "/api/dashboard-alerts", "/api/user-settings",
                "/api/groups", "/api/group/demo-flat", "/api/group-analytics/demo-flat"]
        for url in urls:
            self.assertTrue(self.client.get(url).get_json()["success"], url)
        changes = [("post", "/api/save-transaction", {"name": "A", "amount": 5, "payment_type": "debit", "date": "2026-01-02", "time": "10:00"}),
                   ("put", "/api/account", {"name": "Someone"}),
                   ("put", "/api/user-settings/savings-goal", {"monthly_target": 100}),
                   ("post", "/api/create-group", {"name": "Trip"}),
                   ("delete", "/api/account/entries", {"confirm": "DELETE"})]
        for method, url, body in changes:
            self.assertTrue(getattr(self.client, method)(url, json=body).get_json()["success"], url)
        self.real.collection.assert_not_called()

    def test_every_page_opens(self):
        for url in ("/dashboard", "/upload", "/history", "/analytics", "/map", "/plan", "/group", "/settings"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.client.get("/logout")
        for url in ("/", "/auth", "/reset-password"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_bad_entries_are_refused(self):
        good = {"name": "A", "amount": "5", "payment_type": "debit", "date": "2026-01-02", "time": "10:00"}
        bad = [{"amount": "nan"}, {"amount": -5}, {"amount": ""}, {"date": ""}, {"time": ""}, {"payment_type": "x"}]
        for change in bad:
            rows = {"transactions": [good, dict(good, **change)]}
            self.assertFalse(self.client.post("/api/save-transactions-bulk", json=rows).get_json()["success"], change)
        names = [t["name"] for t in self.client.get("/api/transactions").get_json()["transactions"]]
        self.assertNotIn("A", names)  # the good one in the same batch was not saved either

    def test_entry_can_move_between_in_and_out(self):
        first = self.client.get("/api/transactions").get_json()["transactions"][0]
        before = self.client.get("/api/dashboard-data").get_json()["data"]
        flipped = dict(first, payment_type="credit" if first["payment_type"] == "debit" else "debit")
        self.assertTrue(self.client.put(f"/api/transaction/{first['id']}", json=flipped).get_json()["success"])
        after = self.client.get("/api/dashboard-data").get_json()["data"]
        self.assertEqual(after["transaction_count"], before["transaction_count"])
        self.assertEqual(abs(after["balance"] - before["balance"]), 2 * first["amount"])

    def test_demo_link_only_opens_our_pages(self):
        for target, expected in [("/group", "/group"), ("/plan", "/plan"), ("https://evil.example", "/dashboard"), ("//evil.example", "/dashboard")]:
            self.assertEqual(self.client.get("/demo", query_string={"to": target}).location, expected)

    def test_visitors_do_not_share_changes(self):
        other = server.app.test_client()
        other.get("/demo")
        self.client.delete("/api/account/entries", json={"confirm": "DELETE"})
        count = [c.get("/api/dashboard-data").get_json()["data"]["transaction_count"] for c in (self.client, other)]
        self.assertEqual(count[0], 0)
        self.assertGreater(count[1], 50)

    def test_demo_sends_no_email_and_no_cloud_requests(self):
        with mock.patch.object(server.smtplib, "SMTP") as smtp, \
                mock.patch.dict(os.environ, {"SENDER_EMAIL": "app@example.com", "SENDER_APP_PASSWORD": "x", "GEMINI_API_KEY": "x"}), \
                mock.patch.object(receipts, "extract_transaction_details", return_value={}) as read:
            self.client.post("/api/group/demo-flat/invite-email", json={"email": "someone@example.com"})
            self.client.post("/api/send-savings-email", json={})
            self.client.post("/api/upload", data={"file": (__import__("io").BytesIO(b"x"), "a.png"), "allow_cloud": "true"})
        smtp.assert_not_called()
        self.assertFalse(read.call_args.kwargs["allow_cloud"])

    def test_signing_in_leaves_the_demo(self):
        self.real.collection.return_value.document.return_value.get.return_value.exists = False
        self.client.post("/login", json={"email": "real@example.com", "password": "secret-pass"})
        self.real.collection.assert_called_with("users")

    def test_demo_link_does_not_replace_a_real_login(self):
        client = server.app.test_client()
        with client.session_transaction() as session:
            session["user_email"] = "real@example.com"
        client.get("/demo")
        with client.session_transaction() as session:
            self.assertNotIn("demo_id", session)

    def test_deleting_needs_confirmation(self):
        self.assertFalse(self.client.delete("/api/account/entries", json={}).get_json()["success"])


class RealAccountTests(unittest.TestCase):
    """Use an in-memory store as the real database."""

    def setUp(self):
        self.store = demo_store.build_demo()
        for patcher in (mock.patch.object(server, "real_db", self.store), mock.patch.object(account, "auth")):
            self.auth = patcher.start()
            self.addCleanup(patcher.stop)
        self.auth.UserNotFoundError = type("UserNotFoundError", (Exception,), {})

    def login(self, email):
        client = server.app.test_client()
        with client.session_transaction() as session:
            session["user_email"] = email
            session["user_name"] = "Test"
        return client

    def test_waiting_person_cannot_see_the_group_until_approved(self):
        waiting, admin = self.login("dev@demo.example"), self.login(demo_store.DEMO_EMAIL)
        urls = ["/api/group/demo-flat", "/api/group/demo-flat/members", "/api/group/demo-flat/invite-link",
                "/api/group-analytics/demo-flat"]
        for url in urls:
            self.assertFalse(waiting.get(url).get_json()["success"], url)
        self.assertEqual(waiting.get("/api/groups").get_json()["groups"][0]["members"], [])
        self.assertNotIn("invite_code", waiting.get("/api/groups").get_json()["groups"][0])

        approve = "/api/group/demo-flat/member/dev@demo.example/approve"
        self.assertFalse(waiting.post(approve).get_json()["success"])
        self.assertTrue(admin.post(approve).get_json()["success"])
        for url in urls:
            self.assertTrue(waiting.get(url).get_json()["success"], url)

    def test_password_change_needs_the_current_password(self):
        users = self.store.collection("users").document("ravi@demo.example")
        users.set({"password": account.hash_password("old-password")})
        self.auth.get_user_by_email.side_effect = self.auth.UserNotFoundError()
        client = self.login("ravi@demo.example")
        for body, expected in [({"current": "wrong", "new": "new-password"}, False),
                               ({"current": "old-password", "new": "short"}, False),
                               ({"current": "old-password", "new": "new-password"}, True)]:
            self.assertEqual(client.put("/api/account/password", json=body).get_json()["success"], expected)
        self.assertTrue(account.verify_password("new-password", users.get().to_dict()["password"]))

    def test_deleting_entries_leaves_other_people_alone(self):
        self.login(demo_store.DEMO_EMAIL).delete("/api/account/entries", json={"confirm": "DELETE"})
        left = {d.to_dict()["submitted_by"] for d in self.store.collection("debit_transactions").get()}
        self.assertEqual(left, {"ravi@demo.example", "sara@demo.example"})


if __name__ == "__main__":
    unittest.main()
