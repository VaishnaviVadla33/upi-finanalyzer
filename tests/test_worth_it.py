"""Worth it?: the questions, learning what someone regrets, the warning, and the test of warnings."""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""

import app  # noqa: E402, F401  (loads every feature)
from features import entries, scan_and_pay, worth_it  # noqa: E402
from shared import server  # noqa: E402
from tests.test_scan_and_pay import NOW, look, paid, texts

LATE = NOW.replace(hour=23)


def entry(number, name="Cafe", day=1, time="23:10", amount=200, category="Food"):
    return dict(paid(name, amount, f"2026-03-{day:02d}", category), id=str(number), time=time)


def replies(*pairs):
    return {"worth": [{"id": str(i), "answer": a, "at": f"2026-03-17 10:{int(i):02d}:00"} for i, a in pairs]}


# Late food is regretted 6 times in 7, food at lunch never
HISTORY = [entry(i, f"Cafe {i}", i + 1) for i in range(7)] + [entry(i, "Mess", i, "13:00", 80) for i in range(7, 15)]
REPLIES = replies(*((i, "no" if i < 6 else "yes") for i in range(15)))


class QuestionTests(unittest.TestCase):
    def ask(self, entries, settings=None, bills=(), **options):
        return [q["id"] for q in worth_it.worth_questions(entries, settings, bills, NOW, **options)]

    def test_newest_first_and_different_shops_first(self):
        entries = [entry(1, "Cafe", 10), entry(2, "Cafe", 12), entry(3, "Mess", 11)]
        self.assertEqual(self.ask(entries), ["2", "3", "1"])

    def test_what_is_never_asked(self):
        entries = [entry(1, day=18), entry(2, amount=5), entry(3, category="Utilities"), entry(4, "Sunrise Hostel"),
                   dict(entry(5), payment_type="credit"), dict(entry(6), date="2026-01-02"), entry(7, "Mess", 17)]
        self.assertEqual(self.ask(entries, bills=["Sunrise  hostel"]), ["7"])

    def test_three_a_day_unless_asked_for_more(self):
        entries = [entry(i, f"Shop {i}", i + 1) for i in range(8)]
        today = {"worth": [{"id": str(i), "answer": "yes", "at": "2026-03-18 09:00:00"} for i in (6, 7)]}
        self.assertEqual(self.ask(entries, today), ["5"])
        self.assertEqual(self.ask(entries, today, more=True), ["5", "4", "3"])

    def same_shop(self, *given, at="2026-03-17", **new):
        """Four or more answers about one cafe, then a new payment there."""
        entries = [entry(i, "Cafe", i + 1) for i in range(len(given))] + [dict(entry("new", "Cafe", 17), **new)]
        return self.ask(entries, {"worth": [{"id": str(i), "answer": a, "at": f"{at} 10:0{i}:00"} for i, a in enumerate(given)]}, more=True)

    def test_stops_asking_once_it_is_sure(self):
        self.assertEqual(self.same_shop("yes", "yes", "yes"), ["new"])
        self.assertEqual(self.same_shop("yes", "yes", "yes", "yes"), [])
        self.assertEqual(self.same_shop("no", "no", "no", "no", "yes"), [])
        self.assertEqual(self.same_shop("yes", "no", "yes", "no"), ["new"])

    def test_asks_again_when_something_is_different(self):
        sure = ["yes"] * 5
        self.assertEqual(self.same_shop(*sure, amount=900.0), ["new"])
        self.assertEqual(self.same_shop(*sure, at="2026-02-10"), ["new"])  # over a month since the last answer

    def test_one_a_day_and_the_hardest_to_guess_once_it_knows_them(self):
        entries = [entry(i, f"Shop {i % 7}", 1 + i % 9, "13:00", 80, "Transport") for i in range(12)]
        entries += [entry(12 + i, "Grill", 1 + i, amount=300) for i in range(8)]
        known = {"worth": [{"id": str(i), "answer": "no" if i >= 12 and i % 2 else "yes", "at": f"2026-03-16 10:{i:02d}:00"} for i in range(20)]}
        entries += [entry("bus", "Bus", 17, "13:00", 80, "Transport"), entry("grill", "Grill", 16, amount=300)]
        self.assertEqual(self.ask(entries, known), ["grill"])  # older than the bus, but less certain
        today = {"worth": known["worth"] + [{"id": "grill", "answer": "yes", "at": "2026-03-18 08:00:00"}]}
        self.assertEqual(self.ask(entries, today), [])

    def test_skipping_someone_twice_stops_the_questions(self):
        entries = [entry(i, "Ravi", i + 1, category="Other") for i in range(4)]
        self.assertEqual(self.ask(entries, replies((0, "skip"), (1, "skip"))), [])
        self.assertEqual(self.ask(entries, replies((0, "skip"))), ["3", "2", "1"])


class WarningTests(unittest.TestCase):
    def warn(self, now=LATE, settings=REPLIES, history=HISTORY, **changes):
        payment = dict({"upi_id": "", "name": "New Cafe", "amount": 200.0, "payee_type": "Food"}, **changes)
        return worth_it.regret_warning(payment, history, settings, now)

    def test_says_the_pattern_with_true_numbers(self):
        self.assertEqual(self.warn(), "You regretted 6 of your last 7 late-night food payments. Those 6 cost ₹1,200.")

    def test_quiet_when_it_does_not_fit(self):
        self.assertIsNone(self.warn(NOW.replace(hour=13)))
        self.assertIsNone(self.warn(payee_type="Transport"))
        self.assertIsNone(self.warn(payee_type="Other"))

    def test_quiet_until_there_are_enough_answers(self):
        self.assertIsNone(self.warn(settings=replies(*((i, "no") for i in range(worth_it.ENOUGH - 1)))))
        self.assertIsNone(self.warn(settings={}))

    def test_deleted_entries_and_skips_do_not_count(self):
        self.assertEqual(len(worth_it.rated(HISTORY[3:], REPLIES)), 12)
        self.assertEqual(worth_it.rated(HISTORY, replies((0, "skip"))), [])

    def test_all_answers_the_same(self):
        self.assertIsNone(self.warn(settings=replies(*((i, "yes") for i in range(15)))))
        self.assertIsNotNone(self.warn(settings=replies(*((i, "no") for i in range(15)))))

    def test_how_well_uses_only_earlier_answers(self):
        seen = []
        real = worth_it.RegretModel
        with mock.patch.object(worth_it, "RegretModel", side_effect=lambda rows: seen.append(len(rows)) or real(rows)):
            result = worth_it.how_well(worth_it.rated(HISTORY, REPLIES))
        self.assertEqual((seen, result["tested"]), ([10, 11, 12, 13, 14], 5))

    def test_the_check_shows_it_and_not_now_counts(self):
        payee = {"upi_id": "", "name": "", "mc": "", "category": "Food"}
        result = scan_and_pay.check_payment_rules(payee, 50, [], {"monthly_money": 90000}, NOW, regret=lambda name, category: f"Regret {category}")
        self.assertTrue(result["warned"])
        self.assertIn("Regret Food", texts(result, "careful"))
        self.assertNotIn("UPI ID", str(result["messages"]))  # nothing was scanned
        self.assertFalse(look(5, settings={"monthly_money": 90000})["warned"])
        # The page shows the first message and the personal one, so a budget warning must come first
        limit = {"spending_alerts": [{"id": "1", "name": "Food budget", "type": "monthly", "limit": 100, "category": "Food", "enabled": True}]}
        both = scan_and_pay.check_payment_rules(payee, 85, [], limit, NOW, regret=lambda name, category: "Regret")["messages"]
        self.assertEqual([both[0]["level"], both[0]["personal"]], ["careful", False])
        self.assertTrue(any(m["personal"] for m in both))


class TrialTests(unittest.TestCase):
    PAYMENT = {"upi_id": "cafe@bank", "name": "Cafe", "amount": 200.0, "payee_type": "Food"}

    def test_checking_again_keeps_the_first_decision(self):
        trials, shown = worth_it.assign_to_test({}, self.PAYMENT, NOW, coin=False)
        again, still = worth_it.assign_to_test({"worth_trials": trials}, dict(self.PAYMENT, amount=150.0), NOW + timedelta(hours=5), coin=True)
        self.assertEqual((shown, still, len(again), again[0]["amount"]), (False, False, 1, 150.0))
        later, _ = worth_it.assign_to_test({"worth_trials": trials}, self.PAYMENT, NOW + timedelta(hours=25), coin=True)
        self.assertEqual(len(later), 2)

    def test_results_wait_a_day_and_count_what_was_paid(self):
        trials = [{"id": str(i), "upi_id": "", "name": f"Cafe {i}", "category": "", "amount": 200, "at": f"2026-03-{i + 1:02d} 23:00:00", "shown": i % 2 == 0}
                  for i in range(7)] + [{"id": "new", "upi_id": "", "name": "X", "category": "", "amount": 1, "at": "2026-03-18 09:00:00", "shown": True}]
        result = worth_it.results(HISTORY[:3], {"worth_trials": trials}, NOW)
        self.assertEqual((result["shown"], result["hidden"]), ({"checked": 4, "paid": 2, "average": 100}, {"checked": 3, "paid": 1, "average": 66.67}))
        self.assertFalse(result["ready"])

    def test_the_chance(self):
        self.assertAlmostEqual(worth_it.chance_lower(5, 5, 5, 5), 0.5)
        self.assertAlmostEqual(worth_it.chance_lower(0, 0, 0, 0), 0.5)
        self.assertGreater(worth_it.chance_lower(2, 18, 15, 5), 0.99)
        self.assertLess(worth_it.chance_lower(15, 5, 2, 18), 0.01)
        # One side certain to pay less: P(a < b) for Beta(1,2) and Beta(2,1) is 5/6
        self.assertAlmostEqual(worth_it.chance_lower(0, 1, 1, 0), 5 / 6)


class QuickCheckTests(unittest.TestCase):
    def test_without_a_name_the_category_links_it_for_three_hours(self):
        item = {"upi_id": "", "name": "", "category": "Food", "amount": 200, "at": "2026-03-18 13:00:00"}
        self.assertEqual(entries.paid_after(item, [dict(entry(1, "Unknown", 18), time="14:00")]), 200)
        self.assertEqual(entries.paid_after(item, [dict(entry(1, "Cafe", 18), time="17:00")]), 0)
        self.assertEqual(entries.paid_after(item, [dict(entry(1, "Cafe", 18, category="Transport"), time="14:00")]), 0)

    def test_two_checks_for_different_things_both_stay(self):
        payee = {"upi_id": "", "name": "", "category": "Food"}
        first = scan_and_pay.add_not_spent({}, payee, 100.0, NOW)
        both = scan_and_pay.add_not_spent({"unspent": first}, dict(payee, category="Shopping"), 900.0, NOW)
        self.assertEqual([i["amount"] for i in scan_and_pay.add_not_spent({"unspent": both}, payee, 120.0, NOW)], [900, 120])
        self.assertEqual(scan_and_pay.not_spent_summary([], {"unspent": both}, NOW)["items"][0]["name"], "Shopping payment")

    def test_its_receipt_is_seen_as_the_same_payment(self):
        nameless, receipt = dict(entry(1, "Unknown"), time="13:00"), dict(entry(2, "Chai Corner"), time="13:03")
        self.assertEqual(entries.compare(receipt, nameless), "maybe")
        self.assertIsNone(entries.compare(dict(receipt, time="13:20"), nameless))


class RouteTests(unittest.TestCase):
    def setUp(self):
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
        self.client.get("/demo")

    def data(self, url="/api/worth"):
        return self.client.get(url).get_json()["data"]

    def send(self, **body):
        return self.client.post("/api/worth", json=body).get_json()

    def check(self, **changes):
        return self.client.post("/api/pay/check", json=dict({"quick": True, "name": "Meena Tiffin Centre", "category": "Food", "amount": 120}, **changes)).get_json()

    def test_answer_change_and_remove(self):
        before = self.data()
        entry_id = before["questions"][0]["id"]
        self.assertTrue(self.send(id=entry_id, answer="no")["success"])
        after = self.data()
        self.assertEqual((after["count"], after["regretted"]), (before["count"] + 1, before["regretted"] + 1))
        self.assertNotIn(entry_id, [q["id"] for q in self.data("/api/worth?more=1")["questions"]])
        self.send(id=entry_id, answer="yes")
        self.assertEqual((self.data()["count"], self.data()["regretted"]), (before["count"] + 1, before["regretted"]))
        self.send(id=entry_id, answer=None)
        self.assertEqual(self.data()["count"], before["count"])

    def test_bad_answers(self):
        entry_id = self.data()["questions"][0]["id"]
        for body in ({"id": "someone-elses", "answer": "no"}, {"id": entry_id, "answer": "maybe"}, {"id": {"a": 1}, "answer": "no"}, {}):
            self.assertFalse(self.send(**body)["success"], body)

    def test_held_back_only_while_the_test_is_on(self):
        personal = lambda result: any(m["personal"] for m in result["messages"])
        with mock.patch.object(scan_and_pay, "regret_warning", return_value="You regretted 6 of 7."):
            with mock.patch.object(worth_it.random, "random", return_value=0.9):  # held back
                self.assertFalse(personal(self.check()))
            self.assertFalse(personal(self.check(amount=130)))  # checking again changes nothing
            self.client.put("/api/worth/test", json={"on": False})
            self.assertTrue(personal(self.check()))
        self.assertFalse(self.client.put("/api/worth/test", json={"on": "yes"}).get_json()["success"])

    def test_a_broken_answer_list_does_not_stop_the_budget_check(self):
        with mock.patch.object(scan_and_pay, "regret_warning", side_effect=ValueError):
            self.assertTrue(self.check()["success"])

    def test_a_scan_still_needs_a_upi_id(self):
        self.assertFalse(self.check(quick=False)["success"])
        self.assertTrue(self.check()["success"])

    def test_needs_sign_in(self):
        for method, url in (("get", "/api/worth"), ("post", "/api/worth"), ("put", "/api/worth/test"), ("get", "/worth")):
            self.assertNotEqual(getattr(server.app.test_client(), method)(url).status_code, 200, url)


if __name__ == "__main__":
    unittest.main()
