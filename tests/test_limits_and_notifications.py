"""Notifications, and plans for people whose income is not known. Nothing is really sent and no real database is used."""
import base64
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import http_ece  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

import app  # noqa: E402, F401  (loads every feature)
from features import bills_and_plan, limits_and_notifications  # noqa: E402
from shared import demo_store, ledger, server  # noqa: E402

NOW = datetime(2026, 4, 21, 12, tzinfo=ledger.IST)
KEY = limits_and_notifications.encode((12345).to_bytes(32, "big"))
DEVICE = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "B" * 87, "auth": "A" * 22}}


def pay(day, amount, kind="debit", category="Food"):
    return {"id": f"{day}{amount}", "name": f"Shop {day}{amount}", "amount": float(amount), "payment_type": kind,
            "payee_type": category, "date": day, "time": "09:00", "utr": ""}


PAST = [pay("2026-01-02", 4000), pay("2026-02-10", 5000), pay("2026-03-10", 6000)]  # a usual month is 5000


def keys(rows, **settings):
    return [alert["key"] for alert in limits_and_notifications.find_alerts([*PAST, *rows], settings, NOW)]


class MoneyForTheMonthTests(unittest.TestCase):
    def source(self, rows, **settings):
        money = ledger.month_money(rows, settings, NOW)
        return money["source"], money["amount"]

    def test_only_payments_made_are_compared_with_a_usual_month(self):
        self.assertEqual(self.source([*PAST, pay("2026-04-03", 900)]), ("usual", 5000))

    def test_a_friend_paying_back_is_not_income(self):
        self.assertEqual(self.source([*PAST, pay("2026-04-03", 200, "credit")]), ("usual", 5000))
        self.assertEqual(self.source([*PAST, pay("2026-04-01", 20000, "credit")]), ("income", 20000))

    def test_own_amount_wins(self):
        self.assertEqual(self.source([*PAST, pay("2026-04-01", 20000, "credit")], monthly_money=8000), ("own", 8000))

    def test_a_part_month_is_not_a_usual_month(self):
        self.assertEqual(self.source([pay("2026-03-20", 300), pay("2026-04-03", 900)]), (None, 0))

    def test_plan_without_income(self):
        goal = {"enabled": True, "monthly_target": 2000}
        safe = bills_and_plan.make_plan([*PAST, pay("2026-04-03", 1000)], {"savings_goal": goal}, NOW)["safe"]
        self.assertEqual((safe["source"], safe["goal"], safe["pool"], safe["share"]), ("usual", 0, 4000, 400))
        # What could still be saved cannot be known without an income
        self.assertIsNone(ledger.check_goals(PAST, {"savings_goal": goal}, NOW)[0]["can_save"])
        self.assertEqual(ledger.check_goals(PAST, {"savings_goal": goal, "monthly_money": 9000}, NOW)[0]["can_save"], 9000)


class AlertRuleTests(unittest.TestCase):
    LIMIT = [{"id": "a", "name": "Eating out", "type": "monthly", "limit": 1000, "category": "Food"}]

    def test_limit_near_then_full(self):
        for spent, expected in ((790, []), (800, ["limit:a:2026-04-01:near"]), (1000, ["limit:a:2026-04-01:full"])):
            self.assertEqual(keys([pay("2026-04-05", spent)], spending_alerts=self.LIMIT), expected)

    def test_other_categories_and_old_receipts_do_not_count(self):
        rows = [pay("2026-04-05", 3000, category="Shopping"), pay("2026-03-30", 3000)]
        self.assertEqual(keys(rows, spending_alerts=self.LIMIT), [])

    def test_savings_then_overspent(self):
        goal = {"enabled": True, "monthly_target": 2000}
        self.assertEqual(keys([pay("2026-04-05", 6000)], monthly_money=8000, savings_goal=goal), [])
        self.assertEqual(keys([pay("2026-04-05", 6200)], monthly_money=8000, savings_goal=goal), ["goal:2026-04"])
        self.assertEqual(keys([pay("2026-04-05", 8001)], monthly_money=8000, savings_goal=goal), ["over:2026-04"])

    def test_unusual_spending_needs_no_income(self):
        self.assertEqual(keys([pay("2026-04-05", 6000)]), [])
        self.assertEqual(keys([pay("2026-04-05", 6250)]), ["unusual:2026-04"])

    def test_switches(self):
        off = {"limits": False, "unusual": False, "savings": False}
        self.assertEqual(keys([pay("2026-04-05", 9000)], spending_alerts=self.LIMIT, monthly_money=100, notify=off), [])

    def test_each_alert_is_new_once_per_period(self):
        alerts = [{"key": "limit:a:2026-04-01:full", "title": "t", "text": "x", "url": "/"}]
        new, saved = limits_and_notifications.add_new(alerts, {}, NOW)
        self.assertEqual(len(new), 1)
        self.assertEqual(limits_and_notifications.add_new(alerts, saved, NOW)[0], [])
        alerts[0]["key"] = "limit:a:2026-05-01:full"
        self.assertEqual(len(limits_and_notifications.add_new(alerts, saved, NOW)[0]), 1)

    def test_indian_grouping(self):
        self.assertEqual([limits_and_notifications.rupees(n) for n in (0, 999, 1000, 123456, 12345678)],
                         ["₹0", "₹999", "₹1,000", "₹1,23,456", "₹1,23,45,678"])


class PushTests(unittest.TestCase):
    def test_only_real_push_services_are_accepted(self):
        self.assertEqual(limits_and_notifications.clean_device(DEVICE), DEVICE)
        for bad in ("http://fcm.googleapis.com/a", "https://127.0.0.1/a", "https://fcm.googleapis.com.evil.test/a",
                    "https://fcm.googleapis.com@evil.test/a", "https://fcm.googleapis.com:8080/a", "https://[", None):
            self.assertIsNone(limits_and_notifications.clean_device({**DEVICE, "endpoint": bad}), bad)
        self.assertIsNone(limits_and_notifications.clean_device({"endpoint": DEVICE["endpoint"]}))

    def test_the_browser_can_read_the_message(self):
        browser, secret = ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
        point = browser.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        device = {"endpoint": DEVICE["endpoint"], "keys": {"p256dh": limits_and_notifications.encode(point), "auth": limits_and_notifications.encode(secret)}}
        self.assertEqual(limits_and_notifications.clean_device(device), device)
        with mock.patch.dict(os.environ, {"VAPID_PRIVATE_KEY": KEY}), mock.patch("requests.post") as post:
            post.return_value.status_code = 201
            self.assertEqual(limits_and_notifications.send_push(device, {"key": "k", "title": "Hello ₹", "text": "x", "url": "/plan"}), "sent")
            headers = {k.lower(): v for k, v in post.call_args.kwargs["headers"].items()}
            self.assertIn(limits_and_notifications.public_key(), headers["authorization"])
        message = http_ece.decrypt(post.call_args.kwargs["data"], private_key=browser, auth_secret=secret, version="aes128gcm")
        self.assertIn("Hello", message.decode())

    def test_missing_key_means_not_set_up(self):
        with mock.patch.dict(os.environ, {"VAPID_PRIVATE_KEY": ""}):
            self.assertIsNone(limits_and_notifications.public_key())


class AccountTests(unittest.TestCase):
    """A normal signed-in account, with the in-memory store standing in for Firestore."""
    EMAIL = "someone@example.com"

    def setUp(self):
        self.store = demo_store.MemoryStore()
        self.thread = mock.MagicMock()
        for patcher in (mock.patch.object(server, "real_db", self.store), mock.patch.object(limits_and_notifications, "run_later", self.thread),
                        mock.patch.dict(os.environ, {"SENDER_EMAIL": "app@example.com", "SENDER_APP_PASSWORD": "x", "VAPID_PRIVATE_KEY": KEY})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = server.app.test_client()
        with self.client.session_transaction() as session:
            session["user_email"] = self.EMAIL
        self.today = datetime.now(ledger.IST).strftime("%Y-%m-%d")

    def call(self, method, url, body=None):
        return self.client.open(url, method=method, json=body).get_json()

    def add(self, amount, name="Shop", **more):
        return self.call("POST", "/api/save-transaction", {"name": name, "amount": amount, "payment_type": "debit",
                         "payee_type": "Food", "date": self.today, "time": "00:01", **more})

    def test_reaching_a_limit_notifies_once(self):
        self.call("POST", "/api/user-settings/spending-alerts", {"name": "Food", "limit": 500, "type": "monthly", "category": "Food"})
        self.call("POST", "/api/notifications/devices", DEVICE)
        self.assertEqual(self.add(100, "One")["alerts"], [])
        self.assertEqual(self.add(450, "Two")["alerts"][0]["title"], "Food: limit reached")
        self.assertEqual(self.add(50, "Three")["alerts"], [])
        store, email, alerts, devices, use_email = self.thread.call_args.args[1:]
        self.assertEqual((email, len(alerts), devices, use_email), (self.EMAIL, 1, [DEVICE], False))
        self.assertEqual(self.thread.call_count, 1)
        self.assertEqual(self.call("GET", "/api/notifications")["unread"], 1)
        self.call("POST", "/api/notifications/read")
        self.assertEqual(self.call("GET", "/api/notifications")["unread"], 0)

    def test_email_is_only_sent_when_chosen(self):
        self.assertTrue(self.call("PUT", "/api/user-settings/notify", {"email": True})["success"])
        self.call("PUT", "/api/user-settings/monthly-money", {"amount": 100})
        self.add(150)
        self.assertTrue(self.thread.call_args.args[5])

    def test_devices_that_are_gone_are_removed(self):
        self.call("POST", "/api/notifications/devices", DEVICE)
        alert = {"key": "k", "title": "t", "text": "x", "url": "/"}
        with mock.patch.object(limits_and_notifications, "send_push", return_value="gone"), mock.patch.object(limits_and_notifications, "deliver_email", return_value=True) as mail:
            self.assertEqual(limits_and_notifications.deliver_alerts(self.store, self.EMAIL, [alert], [DEVICE], True), (0, True))
        self.assertEqual(mail.call_args.args[0], self.EMAIL)
        self.assertEqual(self.call("GET", "/api/notifications")["devices"], 0)

    def test_a_failed_check_does_not_fail_the_save(self):
        with mock.patch.object(limits_and_notifications, "find_alerts", side_effect=RuntimeError):
            result = self.add(10)
        self.assertEqual((result["success"], result["alerts"]), (True, []))

    def test_unknown_limit_settings_are_refused(self):
        self.assertFalse(self.call("POST", "/api/user-settings/spending-alerts", {"limit": 5, "type": "hourly"})["success"])

    def test_demo_never_sends(self):
        self.client = server.app.test_client()  # /demo leaves a signed-in account alone
        self.client.get("/demo")
        self.client.get("/api/dashboard-data")
        self.add(90000)
        self.assertGreater(self.call("GET", "/api/notifications")["unread"], 0)
        self.thread.assert_not_called()
        for method, url, body in (("POST", "/api/notifications/devices", DEVICE), ("POST", "/api/notifications/test", {}),
                                  ("PUT", "/api/user-settings/notify", {"email": True})):
            self.assertFalse(self.call(method, url, body)["success"], url)

    def test_newest_features_work_for_entries_saved_by_the_old_version(self):
        """Old entries have text dates, no UTR, and "Bills" as a category."""
        first = date.fromisoformat(self.today)
        for months in (1, 2, 3):
            day = bills_and_plan.add_months(first, -months).isoformat()
            self.store.collection("debit_transactions").add({"submitted_by": self.EMAIL, "name": "FastNet", "amount": 589,
                "payment_type": "debit", "payee_type": "Bills", "date": day if months > 1 else datetime.fromisoformat(day)})
        self.store.collection("debit_transactions").add({"submitted_by": "other@example.com", "name": "Private", "amount": 1})
        plan = self.call("GET", "/api/plan")["plan"]
        self.assertEqual([b["name"] for b in plan["bills"]], ["FastNet"])
        row = {"name": "Fast Net", "amount": 5, "payment_type": "debit", "payee_type": "Other", "date": self.today, "time": "10:00"}
        checked = self.call("POST", "/api/check-entries", {"transactions": [row]})["results"][0]
        self.assertEqual((checked["category"], checked["duplicate"]), ("Utilities", None))
        self.assertTrue(self.add(70, "Cafe", utr="123456789012")["success"])
        self.assertEqual(len(self.add(70, "Cafe", utr="123456789012")["duplicates"]), 1)
        self.assertEqual(len(self.call("GET", "/api/transactions")["transactions"]), 4)
        self.assertEqual(self.client.get("/map").status_code, 200)


if __name__ == "__main__":
    unittest.main()
