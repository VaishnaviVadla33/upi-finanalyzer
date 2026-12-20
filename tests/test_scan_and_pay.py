"""Scan and pay: reading QRs, the checks before paying, and saving what was paid."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""

import app  # noqa: E402, F401  (loads every feature)
from features import entries, scan_and_pay  # noqa: E402
from shared import ledger, server  # noqa: E402

NOW = datetime(2026, 3, 18, 13, 0, tzinfo=ledger.IST)
SHOP = {"upi_id": "chai@bank", "name": "Chai Corner", "mc": "5812", "category": None}


def paid(name, amount, day, category="Food", upi_id="", kind="debit"):
    return {"id": f"{name}{day}", "name": name, "amount": float(amount), "payment_type": kind, "payee_type": category,
            "date": day, "time": "10:00", "utr": "", "upi_id": upi_id}


def look(amount, entries=(), settings=None, **payee):
    return scan_and_pay.check_payment_rules(dict(SHOP, **payee), amount, list(entries), settings or {}, NOW)


def texts(result, level):
    return " ".join(m["text"] for m in result["messages"] if m["level"] == level)


class CheckTests(unittest.TestCase):
    def test_small_payment_from_an_account_that_has_the_money(self):
        # All of this month's income is spent, but the account still has 5
        entries = [paid("Pay", 500, "2026-03-01", kind="credit"), paid("Shop", 500, "2026-03-02")]
        real = {"real_balance": {"amount": 5.0, "at": "2026-03-17 09:00"}}
        result = look(2, entries, real)
        self.assertEqual(result["level"], "careful")
        self.assertIn("now ₹2 more than the money that came in", texts(result, "careful"))
        self.assertIn("₹3 left in your account", texts(result, "ok"))
        # An amount they chose for the month is still a firm limit
        self.assertEqual(look(2, entries, dict(real, monthly_money=500))["level"], "stop")

    def test_eating_into_the_savings_goal_is_not_over_budget(self):
        goal = {"savings_goal": {"enabled": True, "monthly_target": 300}, "monthly_money": 1000}
        result = look(50, [paid("Shop", 700, "2026-03-02")], goal)
        self.assertEqual(result["level"], "careful")
        self.assertIn("you can save ₹250 more this month. Your goal still needs ₹300", texts(result, "careful"))
        self.assertEqual(look(400, [paid("Shop", 700, "2026-03-02")], goal)["level"], "stop")
        low = dict(goal, real_balance={"amount": 60.0, "at": "2026-03-17 09:00"})
        self.assertIn("you can save ₹10 more", texts(look(50, [paid("Shop", 700, "2026-03-02")], low), "careful"))

    def test_says_when_there_is_no_budget(self):
        result = look(100)
        self.assertEqual(result["level"], "careful")
        self.assertIn("No budget is set", texts(result, "careful"))

    def test_stops_when_the_months_money_runs_out(self):
        result = look(700, [paid("Shop", 400, "2026-03-05")], {"monthly_money": 1000})
        self.assertEqual(result["level"], "stop")
        self.assertIn("₹100 past the money", texts(result, "stop"))

    def test_fits_the_budget(self):
        result = look(40, [paid("Chai Corner", 40, "2026-03-05", upi_id="chai@bank")], {"monthly_money": 10000})
        self.assertEqual(result["level"], "ok")

    def test_category_limit(self):
        limit = {"spending_alerts": [{"id": "1", "name": "Food budget", "type": "monthly", "limit": 500, "category": "Food", "enabled": True}]}
        history = [paid("Cafe", 450, "2026-03-05")]
        self.assertIn("₹50 over your ₹500 limit", texts(look(100, history, limit), "stop"))
        self.assertNotIn("Food budget", str(look(100, history, limit, category="Transport")))
        self.assertIn("already over", texts(look(100, [paid("Cafe", 600, "2026-03-05")], limit), "stop"))

    def test_first_payment_to_a_upi_id(self):
        self.assertIn("no earlier payment", texts(look(50), "careful"))

    def test_same_name_with_a_different_upi_id(self):
        result = look(50, [paid("Chai Corner", 50, "2026-03-01", upi_id="other@bank")])
        self.assertIn("different UPI ID", texts(result, "careful"))
        # Entries from receipts have no UPI ID, so nothing can be said about them
        self.assertNotIn("different UPI ID", str(look(50, [paid("Chai Corner", 50, "2026-03-01")])))

    def test_much_more_than_usual(self):
        history = [paid("Chai Corner", 40, f"2026-03-0{day}", upi_id="chai@bank") for day in range(1, 5)]
        self.assertIn("6 times that", texts(look(240, history), "careful"))
        self.assertNotIn("times that", texts(look(60, history), "careful"))

    def test_paid_again_today(self):
        self.assertIn("already saved ₹40", texts(look(40, [paid("Chai Corner", 40, "2026-03-18")]), "careful"))

    def test_name_and_category_come_from_an_earlier_scan(self):
        result = look(0, [paid("Ravi Stores", 40, "2026-03-01", "Shopping", "chai@bank")], name="", mc="")
        self.assertEqual((result["name"], result["category"]), ("Ravi Stores", "Shopping"))

    def test_category_from_the_shop_code_and_the_rule(self):
        self.assertEqual(look(0, name="Zed", mc="5541")["category"], "Transport")
        rules = {"category_rules": [{"key": "zed", "name": "Zed", "category": "Entertainment"}]}
        self.assertEqual(look(0, settings=rules, name="Zed", mc="5541")["category"], "Entertainment")


class RouteTests(unittest.TestCase):
    def setUp(self):
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
        self.client.get("/demo")

    def entry(self, **changes):
        now = datetime.now(ledger.IST)
        return dict({"name": "New Place", "amount": 55, "payment_type": "debit", "payee_type": "Food", "upi_id": "New@Bank",
                     "date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M")}, **changes)

    def check(self, **changes):
        return self.client.post("/api/pay/check", json=dict({"upi_id": "new@bank", "name": "", "amount": 55}, **changes)).get_json()

    def test_page_opens(self):
        self.assertEqual(self.client.get("/pay").status_code, 200)
        self.assertEqual(server.app.test_client().get("/pay").status_code, 302)

    def test_bad_input(self):
        for bad in ({"upi_id": ""}, {"upi_id": "no-at-sign"}, {"upi_id": "a@b<script>"}, {"amount": -5}, {"amount": "nan"}, {"amount": "x"}):
            self.assertFalse(self.check(**bad)["success"], bad)

    def test_paid_is_saved_and_remembered(self):
        self.assertIn("no earlier payment", str(self.check()))
        self.assertTrue(self.client.post("/api/save-transaction", json=self.entry()).get_json()["success"])
        after = self.check()  # at once, not after the one-minute cache
        self.assertEqual(after["name"], "New Place")
        self.assertNotIn("no earlier payment", str(after))

    def test_pressing_paid_twice_is_caught(self):
        self.client.post("/api/save-transaction", json=self.entry())
        self.assertIn("duplicates", self.client.post("/api/save-transaction", json=self.entry()).get_json())

    def test_bad_upi_id_is_not_saved(self):
        self.assertFalse(self.client.post("/api/save-transaction", json=self.entry(upi_id="<b>")).get_json()["success"])


class DuplicateTests(unittest.TestCase):
    def test_receipt_added_after_scanning(self):
        scanned = paid("PhonePe name", 40, "2026-03-18", upi_id="chai@bank")
        receipt = dict(paid("CHAI CORNER LLP", 40, "2026-03-18"), time="10:03", utr="123456789012")
        self.assertEqual(entries.compare(receipt, scanned), "maybe")
        self.assertIsNone(entries.compare(dict(receipt, time="10:30"), scanned))
        self.assertIsNone(entries.compare(receipt, dict(scanned, upi_id="")))


@unittest.skipUnless(shutil.which("node"), "needs Node.js")
class QrTests(unittest.TestCase):
    def run_js(self, expression):
        script = "const u = require('./static/js/qr.js'); console.log(JSON.stringify(" + expression + "))"
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        done = subprocess.run(["node", "-e", script], cwd=root, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def parse(self, text):
        return self.run_js(f"u.parseQr({json.dumps(text)})")

    def test_shop_qr(self):
        result = self.parse("upi://pay?pa=Q123456@ybl&pn=PhonePeMerchant&mc=0000&mode=02&purpose=00")
        self.assertEqual((result["upi_id"], result["name"], result["shop"], result["amount"]), ("q123456@ybl", "", True, 0))

    def test_personal_qr(self):
        result = self.parse("upi://pay?pa=asha@ybl&pn=Asha%20Rao&cu=INR")
        self.assertEqual((result["name"], result["shop"]), ("Asha Rao", False))

    def test_bharatqr(self):
        tag = lambda number, value: f"{number}{len(value):02d}{value}"
        text = tag("00", "01") + tag("26", tag("00", "A000000524") + tag("01", "shop@bank")) + tag("52", "5411") + tag("53", "356") + tag("59", "Fresh Mart") + "6304ABCD"
        result = self.parse(text)
        self.assertEqual((result["upi_id"], result["name"], result["mc"], result["shop"]), ("shop@bank", "Fresh Mart", "5411", True))

    def test_refuses_anything_else(self):
        for text in ("", "https://example.com", "upi://mandate?pa=a@bank", "upi://pay?pn=NoId", "upi://pay?pa=a@bank&cu=USD", "000201999"):
            self.assertIn("error", self.parse(text), text)

    def test_the_saved_picture_is_the_same_qr(self):
        """Draw QRs of growing length and read them back with the reader the page uses."""
        read = """[40, 90, 160, 300, 600].map(length => {
            const text = ('upi://pay?pa=asha@ybl&pn=Asha%20Rao&sign=' + 'aB3xYz9Q'.repeat(90)).slice(0, length), grid = makeQr(text);
            const size = (grid.length + 8) * 4, pixels = new Uint8ClampedArray(size * size * 4).fill(255);
            for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) {
                if (grid[Math.floor(y / 4) - 4]?.[Math.floor(x / 4) - 4]) pixels.fill(0, (y * size + x) * 4, (y * size + x) * 4 + 3);
            }
            return jsQR(pixels, size, size)?.data === text;
        })"""
        libraries = "{ makeQr } = require('./static/js/qr.js'), jsQR = require('./static/js/vendor/jsQR.js')"
        self.assertEqual(self.run_js(f"(() => {{ const {libraries}; return {read}; }})()"), [True] * 5)
        self.assertIsNone(self.run_js("require('./static/js/qr.js').makeQr('a'.repeat(700))"))

    def test_amount_is_added_and_the_rest_is_kept(self):
        link = self.run_js("u.phonePeLink(u.parseQr('upi://pay?pa=a@bank&pn=A&am=&sign=XyZ%3D'), 240.5, 'android')")
        self.assertEqual(link, "intent://pay?pa=a@bank&pn=A&sign=XyZ%3D&cu=INR&am=240.50#Intent;scheme=upi;package=com.phonepe.app;end")

    def test_fixed_amount_is_not_changed(self):
        # A person is paid from inside PhonePe, so this link must carry no payment
        self.assertEqual(self.run_js("u.phonePeScanner('android')"), "intent://native?id=scanQR#Intent;scheme=phonepe;package=com.phonepe.app;end")
        self.assertEqual(self.run_js("u.parseQr('upi://pay?pa=9000000000@ibl&pn=Asha&mc=0000').shop"), False)
        self.assertEqual(self.run_js("u.payQuery(u.parseQr('upi://pay?pa=a@bank&am=99&cu=INR'), 5)"), "pa=a@bank&am=99&cu=INR")

    def test_qr_cannot_choose_another_app(self):
        link = self.run_js("u.phonePeLink(u.parseQr('upi://pay?pa=a@bank&pn=A;package=evil;end#Intent;package=evil;end'), 1, 'android')")
        self.assertEqual(link.split("#Intent;")[1], "scheme=upi;package=com.phonepe.app;end")
        self.assertNotIn(";", link.split("#Intent;")[0])


# ═══ Not spent: warned, then left ═══

BIG_SHOP = {"upi_id": "shop@bank", "name": "Big Shop"}


def left(amount=500, at="2026-03-18 10:00:00", **changes):
    return dict({"id": at, "upi_id": "shop@bank", "name": "Big Shop", "amount": amount, "at": at}, **changes)


class NotSpentTests(unittest.TestCase):
    def kept(self, entries, *items):
        return scan_and_pay.not_spent_summary(entries, {"unspent": list(items)}, datetime(2026, 3, 20, 12))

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
        again = scan_and_pay.add_not_spent({"unspent": [left(500)]}, BIG_SHOP, 450.0, datetime(2026, 3, 18, 20))
        self.assertEqual([i["amount"] for i in again], [450])
        next_week = scan_and_pay.add_not_spent({"unspent": [left(500)]}, BIG_SHOP, 450.0, datetime(2026, 3, 25, 20))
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


class NotSpentRouteTests(unittest.TestCase):
    def setUp(self):
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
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
        self.client.put("/api/user-settings/monthly-money", json={"amount": 90000})  # on some days the demo has no money left
        for amount in (0, 1, 90000):  # nothing typed, no budget warning, more than the account holds
            self.assertFalse(self.leave(amount)["counted"], amount)
        self.assertFalse(self.leave("nan")["success"])

    def test_needs_sign_in(self):
        self.assertNotEqual(server.app.test_client().post("/api/pay/not-now", json={}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
