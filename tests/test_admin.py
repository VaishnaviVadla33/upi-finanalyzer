"""The admin page: who may open it, what it may show, and what happens to the data. No real database is used."""
import os
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import account, admin, group_expenses  # noqa: E402
from shared import demo_store, server  # noqa: E402
from tools import make_admin_password  # noqa: E402

BOSS, SECRET = "boss@example.com", "a-long-admin-password"
RAVI, SARA, KIRAN = "ravi@example.com", "sara@example.com", "kiran@example.com"
CODE = account.hash_password(SECRET)
ROUTES = [("get", "/api/admin/users"), ("post", "/api/admin/users"), ("put", "/api/admin/users"), ("delete", "/api/admin/users"),
          ("post", "/api/admin/balances"), ("post", "/api/admin/users/password")]


class AdminTestCase(unittest.TestCase):
    def setUp(self):
        self.store = demo_store.MemoryStore()
        self.firebase = mock.Mock(UserNotFoundError=account.auth.UserNotFoundError)
        self.firebase.get_user_by_email.side_effect = account.auth.UserNotFoundError("none")
        for patch in (mock.patch.object(server, "real_db", self.store), mock.patch.object(account, "auth", self.firebase),
                      mock.patch.object(admin, "auth", self.firebase),
                      mock.patch.dict(os.environ, ADMIN_EMAIL=BOSS, ADMIN_PASSWORD_HASH=CODE)):
            patch.start()
            self.addCleanup(patch.stop)
        for memory in (server._attempts, server._ended, admin._balances):
            memory.clear()
        for email, name in ((RAVI, "Ravi"), (SARA, "Sara"), (KIRAN, "Kiran")):
            self.table("users").document(email).set({"name": name, "email": email, "password": account.hash_password("their-password"),
                                                     "created_at": datetime(2026, 12, 1), "last_login": datetime(2026, 12, 20)})
        self.client = server.app.test_client()
        self.assertTrue(self.sign_in(self.client)["success"])

    def table(self, name):
        return self.store.collection(name)

    def sign_in(self, client, email=BOSS, password=SECRET):
        return client.post("/admin/sign-in", json={"email": email, "password": password}).get_json()

    def call(self, method, url="/api/admin/users", **body):
        return getattr(self.client, method)(url, json=body).get_json()

    def login(self, password="their-password", email=RAVI, client=None):
        return (client or server.app.test_client()).post("/login", json={"email": email, "password": password}).get_json()

    def entry(self, kind, email, amount, name="Secret Clinic"):
        self.table(f"{kind}_transactions").add({"submitted_by": email, "name": name, "amount": amount, "date": datetime(2026, 12, 5)})


class WhoMayOpenIt(AdminTestCase):
    def assert_closed(self, client):
        for method, url in ROUTES:
            reply = getattr(client, method)(url, json={"email": RAVI, "confirm": RAVI, "name": "Changed", "paused": True})
            self.assertEqual(reply.status_code, 401, (method, url))
            self.assertNotIn(RAVI, reply.get_data(as_text=True))
        self.assertNotIn("People using FinAnalyzer", client.get("/admin").get_data(as_text=True))
        self.assertEqual(self.table("users").document(RAVI).get().to_dict()["name"], "Ravi")

    def test_strangers_users_and_demo_visitors_are_refused(self):
        self.assert_closed(server.app.test_client())
        user = server.app.test_client()
        with user.session_transaction() as session:
            session["user_email"] = BOSS  # a normal account with the admin's email is still a normal account
        self.assert_closed(user)
        demo = server.app.test_client()
        demo.get("/demo")
        self.assert_closed(demo)

    def test_wrong_details_and_guessing(self):
        client = server.app.test_client()
        self.assertFalse(self.sign_in(client, password="nope")["success"])
        self.assertFalse(self.sign_in(client, email=RAVI)["success"])
        self.assertFalse(self.sign_in(client, email=RAVI, password="their-password")["success"])
        self.assert_closed(client)
        for _ in range(8):
            self.sign_in(client, password="nope")
        self.assertIn("Too many", self.sign_in(client)["message"])

    def test_without_a_setup_nobody_gets_in(self):
        for name in ("ADMIN_EMAIL", "ADMIN_PASSWORD_HASH"):
            with mock.patch.dict(os.environ, {name: ""}):
                client = server.app.test_client()
                self.assertFalse(self.sign_in(client, email="", password="")["success"])
                self.assertFalse(self.sign_in(client)["success"])
                self.assert_closed(client)
                self.assert_closed(self.client)
                self.assertTrue(self.sign_in(self.client) is not None)
            self.sign_in(self.client)

    def test_it_ends_after_30_minutes_a_new_password_or_signing_out(self):
        with mock.patch.object(admin.time, "time", return_value=time.time() + admin.IDLE + 1):
            self.assertEqual(self.client.get("/api/admin/users").status_code, 401)
        self.sign_in(self.client)
        with mock.patch.dict(os.environ, ADMIN_PASSWORD_HASH=account.hash_password("another-password")):
            self.assertEqual(self.client.get("/api/admin/users").status_code, 401)
        self.sign_in(self.client)
        self.client.post("/admin/sign-out")
        self.assert_closed(self.client)

    def test_opening_the_demo_does_not_swap_the_users(self):
        self.client.get("/demo")
        self.assertEqual(len(self.call("get")["users"]), 3)

    def test_the_page_is_never_stored_or_listed(self):
        reply = self.client.get("/admin")
        self.assertEqual((reply.headers["Cache-Control"], reply.headers["X-Robots-Tag"]), ("no-store", "noindex"))


class WhatItShows(AdminTestCase):
    def test_only_the_agreed_fields_are_sent(self):
        self.entry("credit", RAVI, 1000)
        self.entry("debit", RAVI, 300)
        self.table("user_settings").document(RAVI).set({"category_rules": {"secretclinic": "Other"}})
        reply = self.client.get("/api/admin/users")
        self.assertEqual(set(reply.get_json()["users"][0]), {"email", "name", "joined", "last_seen", "paused", "temporary"})
        balances = self.client.post("/api/admin/balances", json={"emails": [RAVI, SARA, "nobody@example.com", 5, "a/b@c.de"]})
        self.assertEqual(balances.get_json(), {"success": True, "balances": {RAVI: 700, SARA: None, "nobody@example.com": None}})
        text = reply.get_data(as_text=True) + balances.get_data(as_text=True)
        for private in ("Secret", "secretclinic", self.table("users").document(RAVI).get().to_dict()["password"]):
            self.assertNotIn(private, text)

    def test_balance_is_the_one_on_home_and_is_kept_for_a_while(self):
        self.entry("credit", RAVI, 1000)
        self.table("user_settings").document(RAVI).set({"real_balance": {"amount": 200, "at": "2026-12-10 10:00:00"}})
        ask = lambda **more: self.call("post", "/api/admin/balances", emails=[RAVI], **more)["balances"][RAVI]
        self.assertEqual(ask(), 200)
        self.table("user_settings").document(RAVI).set({"real_balance": {"amount": 50, "at": "2026-12-10 10:00:00"}})
        self.assertEqual((ask(), ask(fresh=True)), (200, 50))

    def test_old_accounts_without_dates_are_listed(self):
        self.table("users").document("old@example.com").set({"password": "x"})
        self.assertIn({"email": "old@example.com", "name": "old", "joined": "", "last_seen": "", "paused": False, "temporary": False},
                      self.call("get")["users"])


class Changes(AdminTestCase):
    def test_added_user_signs_in_and_must_choose_a_password(self):
        added = self.call("post", name=" New  Person ", email="New@Example.com")
        self.assertRegex(added["password"], r"^([a-z2-9]{4}-){2}[a-z2-9]{4}$")
        self.assertNotIn(added["password"], str(self.table("users").document("new@example.com").get().to_dict()))
        client = server.app.test_client()
        self.assertEqual(self.login(added["password"], "new@example.com", client)["next"], "/settings#password")
        self.assertIn("temporary password", client.get("/settings").get_data(as_text=True))
        self.assertTrue(client.put("/api/account/password", json={"current": added["password"], "new": "my-own-password"}).get_json()["success"])
        self.assertNotIn("temporary password", client.get("/settings").get_data(as_text=True))
        self.assertEqual(self.login("my-own-password", "new@example.com")["next"], "/dashboard")

    def test_bad_new_users_are_refused(self):
        for name, email in (("A", "a@example.com"), ("Asha", "not-an-email"), ("Asha", "a/b@example.com"), ("Asha", RAVI), (None, None)):
            self.assertFalse(self.call("post", name=name, email=email)["success"], (name, email))
        self.assertEqual(self.table("users").document(RAVI).get().to_dict()["name"], "Ravi")

    def test_name_changes_and_nothing_else(self):
        before = self.table("users").document(RAVI).get().to_dict()
        self.assertTrue(self.call("put", email=RAVI, name="Ravi Nair", password="hack", role="admin")["success"])
        self.assertEqual(self.table("users").document(RAVI).get().to_dict(), {**before, "name": "Ravi Nair"})
        self.assertFalse(self.call("put", email="nobody@example.com", name="Nobody")["success"])

    def test_pausing_signs_out_and_resuming_lets_them_back(self):
        client = server.app.test_client()
        self.login(client=client)
        self.assertEqual(client.get("/settings").status_code, 200)
        self.call("put", email=RAVI, paused=True)
        self.assertEqual(client.get("/settings").status_code, 302)
        self.assertIn("paused", self.login()["message"])
        self.assertIn("Wrong password", self.login("a-guess")["message"])  # strangers do not learn that it is paused
        self.call("put", email=RAVI, paused=False)
        self.assertTrue(self.login(client=client)["success"])
        self.assertEqual(client.get("/settings").status_code, 200)

    def test_a_sign_in_at_the_very_moment_of_pausing_ends_too(self):
        client, now = server.app.test_client(), time.time()
        with mock.patch.object(server.time, "time", return_value=now):  # computer clocks move in small steps, so times can be equal
            self.login(client=client)
            self.assertEqual(client.get("/settings").status_code, 200)
            server.end_sessions(RAVI)
            self.assertEqual(client.get("/settings").status_code, 302)

    def test_temporary_password_replaces_the_old_one_everywhere(self):
        client = server.app.test_client()
        self.login(client=client)
        self.firebase.get_user_by_email.side_effect = None
        self.firebase.get_user_by_email.return_value = mock.Mock(uid="u1", email_verified=False, provider_data=[])
        password = self.call("post", "/api/admin/users/password", email=RAVI, way="temporary")["password"]
        self.firebase.update_user.assert_called_once_with("u1", password=password)
        self.assertEqual(client.get("/settings").status_code, 302)
        self.assertFalse(self.login()["success"])
        self.assertTrue(self.login(password)["success"])

    def test_reset_link(self):
        with mock.patch.object(account, "call_firebase_auth") as firebase:
            self.assertTrue(self.call("post", "/api/admin/users/password", email=RAVI, way="link")["success"])
            firebase.assert_called_once_with("sendOobCode", {"requestType": "PASSWORD_RESET", "email": RAVI})
            firebase.side_effect = RuntimeError("private")
            reply = self.call("post", "/api/admin/users/password", email=RAVI, way="link")
        self.assertIn("temporary password", reply["message"])
        self.assertTrue(self.login()["success"])  # a link alone changes nothing

    def test_the_log_hides_emails(self):
        self.call("put", email=RAVI, paused=True)
        log = self.call("get")["log"]
        self.assertEqual((log[0]["action"], log[0]["who"]), ("Paused", "ra***@example.com"))


class Removing(AdminTestCase):
    def member(self, email, role="member", **more):
        return {"email": email, "name": email.split("@")[0].title(), "role": role, "status": "active", **more}

    def group(self, owner, members, **more):
        return self.table("groups").add({"name": "Flat", "admin_email": owner, **group_expenses.member_list(members), **more})[1].id

    def expense(self, group_id, payer, **shares):
        people = {"ravi": RAVI, "sara": SARA, "kiran": KIRAN}
        self.table("group_expenses").add({"group_id": group_id, "kind": "expense", "name": "Rent", "amount": sum(shares.values()), "paid_by": payer,
                                          "added_by": payer, "split_by": "amounts", "split": [{"email": people[k], "amount": v, "part": None} for k, v in shares.items()]})

    def balances(self, group_id):
        rows = [d.to_dict() for d in self.table("group_expenses").get() if d.to_dict()["group_id"] == group_id]
        return group_expenses.group_balances(rows)

    def everything(self):
        return str({name: [(d.id, d.to_dict()) for d in rows.get()] for name, rows in
                    ((name, self.table(name)) for name in list(self.store._collections))})

    def test_it_needs_the_email_typed(self):
        for confirm in ("", "yes", SARA):
            self.assertFalse(self.call("delete", email=RAVI, confirm=confirm)["success"])
        self.assertTrue(self.login()["success"])

    def test_nothing_of_the_person_is_left_and_others_keep_theirs(self):
        for email in (RAVI, SARA):
            self.entry("debit", email, 50)
            self.entry("credit", email, 500)
            self.table("user_settings").document(email).set({"savings_goal": {"amount": 5}})
            self.table("notifications").document(email).set({"items": [1]})
        group_id = self.group(RAVI, [self.member(RAVI, "admin"), self.member(SARA), self.member(KIRAN)], past_members=[])
        self.expense(group_id, RAVI, ravi=100, sara=100, kiran=100)
        self.expense(group_id, SARA, ravi=30, sara=30)
        before = self.balances(group_id)
        client = server.app.test_client()
        self.login(client=client)

        self.assertTrue(self.call("delete", email=RAVI, confirm=RAVI)["success"])
        self.assertNotIn(RAVI, self.everything())
        self.assertEqual(client.get("/dashboard").status_code, 302)
        self.assertIn("not registered", self.login()["message"])
        after = self.balances(group_id)
        guest = next(e for e in after if e.startswith("guest:"))
        self.assertEqual(after, {guest: before[RAVI], SARA: before[SARA], KIRAN: before[KIRAN]})
        group = self.table("groups").document(group_id).get().to_dict()
        self.assertEqual(group["admin_email"], SARA)
        self.assertEqual({m["email"]: (m["name"], m["role"]) for m in group["members"]},
                         {SARA: ("Sara", "admin"), KIRAN: ("Kiran", "member"), guest: ("Ravi", "guest")})
        self.assertCountEqual(group["member_emails"], [SARA, KIRAN, guest])
        for name in ("debit_transactions", "credit_transactions", "user_settings", "notifications"):
            self.assertEqual(len(self.table(name).get()), 1, name)

    def test_groups_nobody_else_uses_are_deleted_and_past_ones_cleaned(self):
        alone = self.group(RAVI, [self.member(RAVI, "admin"), self.member("guest:1", "guest"), self.member(SARA, status="pending")])
        self.expense(alone, RAVI, ravi=10)
        left = self.group(SARA, [self.member(SARA, "admin")], past_members=[{"email": RAVI, "name": "Ravi"}])
        self.expense(left, RAVI, sara=20)
        other = self.group(SARA, [self.member(SARA, "admin"), self.member(KIRAN)])
        untouched = self.table("groups").document(other).get().to_dict()
        self.call("delete", email=RAVI, confirm=RAVI)
        self.assertFalse(self.table("groups").document(alone).get().exists)
        self.assertNotIn(RAVI, self.everything())
        self.assertEqual(self.balances(left)[SARA], -2000)
        past = self.table("groups").document(left).get().to_dict()["past_members"][0]
        self.assertEqual(list(self.balances(left)), [past["email"], SARA])  # the old name still shows on the expense
        self.assertEqual(self.table("groups").document(other).get().to_dict(), untouched)

    def test_a_failure_leaves_the_account_paused_and_listed_to_try_again(self):
        self.entry("debit", RAVI, 50)
        with mock.patch.object(admin, "delete_entries", side_effect=RuntimeError("private")):
            reply = self.call("delete", email=RAVI, confirm=RAVI)
        self.assertFalse(reply["success"])
        self.assertNotIn("private", reply["message"])
        self.assertTrue(next(u for u in self.call("get")["users"] if u["email"] == RAVI)["paused"])
        self.assertTrue(self.call("delete", email=RAVI, confirm=RAVI)["success"])

    def test_the_same_email_can_join_again(self):
        self.call("delete", email=RAVI, confirm=RAVI)
        client = server.app.test_client()
        self.assertTrue(client.post("/register", json={"name": "Ravi", "email": RAVI, "password": "brand-new-one"}).get_json()["success"])
        self.assertEqual(client.get("/settings").status_code, 200)


class EndedSessions(AdminTestCase):
    def test_older_sign_ins_end_also_when_another_server_ended_them(self):
        client = server.app.test_client()
        with client.session_transaction() as session:
            session["user_email"] = RAVI  # from before sign-ins had a time
        self.assertEqual(client.get("/settings").status_code, 200)
        server.end_sessions(RAVI)
        server._ended.clear()
        self.assertEqual(client.get("/settings").status_code, 302)

    def test_a_database_problem_does_not_sign_people_out(self):
        client = server.app.test_client()
        self.login(client=client)
        server._ended.clear()
        with mock.patch.object(server, "ended_sessions", side_effect=RuntimeError):
            self.assertEqual(client.get("/settings").status_code, 200)


class SetupTool(unittest.TestCase):
    def test_other_settings_stay(self):
        before = "SECRET_KEY=abc\nADMIN_EMAIL=old@example.com\n# note\nADMIN_PASSWORD_HASH=old\nLAST=1"
        self.assertEqual(make_admin_password.with_admin(before, BOSS, "new"),
                         f"SECRET_KEY=abc\n# note\nLAST=1\nADMIN_EMAIL={BOSS}\nADMIN_PASSWORD_HASH=new\n")


if __name__ == "__main__":
    unittest.main()
