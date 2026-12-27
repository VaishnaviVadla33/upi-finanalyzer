"""Sign-in safety, group loading and error handling. No real database is used."""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402, F401  (loads every feature)
from features import account, groups  # noqa: E402
from shared import demo_store, server  # noqa: E402

ME, FRIEND = "me@example.com", "friend@example.com"


class Base(unittest.TestCase):
    def setUp(self):
        self.store = demo_store.MemoryStore()
        patcher = mock.patch.object(server, "real_db", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        server._attempts.clear()
        self.client = self.signed_in(ME)

    def signed_in(self, email):
        client = server.app.test_client()
        with client.session_transaction() as session:
            session["user_email"] = email
        return client


class SafetyTests(Base):
    def test_the_key_that_was_public_is_never_used(self):
        code = "import os, app; print(app.app.secret_key == 'finanalyzer_secret_key_2024', len(app.app.secret_key) > 20, app.app.secret_key == os.getenv('SECRET_KEY'))"
        for key, same in (("", False), ("k" * 40, True)):
            out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                                 env={**os.environ, "SECRET_KEY": key, "PYTHONIOENCODING": "utf-8"}).stdout
            self.assertEqual(out.split("\n")[-2], f"False True {same}")

    def test_guessing_a_password_is_stopped(self):
        self.store.collection("users").document(ME).set({"password": account.hash_password("the-right-one")})
        client = server.app.test_client()
        with mock.patch.object(account.auth, "get_user_by_email", side_effect=account.auth.UserNotFoundError("none")):
            login = lambda password: client.post("/login", json={"email": ME, "password": password}).get_json()
            self.assertTrue(login("the-right-one")["success"])
            replies = [login("wrong-guess")["message"] for _ in range(11)]
            self.assertIn("Wrong password", replies[9])
            self.assertIn("Too many", replies[10])
            self.assertFalse(login("the-right-one")["success"])

    def test_errors_do_not_show_private_text(self):
        with mock.patch.object(groups, "find_groups", side_effect=RuntimeError("secret detail")):
            reply = self.client.get("/api/groups")
        self.assertFalse(reply.get_json()["success"])
        self.assertNotIn("secret", reply.get_data(as_text=True))
        self.assertEqual(self.client.get("/api/nothing").get_json()["success"], False)
        self.assertEqual(self.client.get("/nothing").status_code, 404)
        self.assertEqual(set(self.client.get("/health").get_json()), {"status"})

    def test_files_are_kept_until_they_change(self):
        page = self.client.get("/dashboard").get_data(as_text=True)
        self.assertRegex(page, r"main\.css\?v=\d+")
        self.assertIn("immutable", self.client.get("/static/css/main.css?v=1").headers["Cache-Control"])
        self.assertEqual(self.client.get("/sw.js").headers["Cache-Control"], "no-cache")
        self.assertEqual(self.client.get("/api/transactions").headers["Cache-Control"], "no-store")


class GroupTests(Base):
    def test_old_groups_are_found_once_then_searched(self):
        groups = self.store.collection("groups")
        groups.document("old").set({"name": "Old", "admin_email": FRIEND, "members": [{"email": FRIEND}, {"email": ME}]})
        groups.document("other").set({"name": "Other", "admin_email": FRIEND, "members": [{"email": FRIEND}]})
        self.assertEqual([g["id"] for g in self.client.get("/api/groups").get_json()["groups"]], ["old"])
        self.assertNotIn("member_emails", groups.document("other").get().to_dict())  # not ours to change
        with mock.patch.object(demo_store.Collection, "stream", side_effect=AssertionError("read every group")):
            self.assertEqual([g["id"] for g in self.client.get("/api/groups").get_json()["groups"]], ["old"])

    def test_join_approve_remove_keeps_the_search_right(self):
        created = self.client.post("/api/create-group", json={"name": "Trip"}).get_json()["group"]
        friend = self.signed_in(FRIEND)
        friend.get("/api/groups")
        self.assertTrue(friend.post("/api/join-group", json={"invite_code": created["invite_code"].lower()}).get_json()["success"])
        self.assertTrue(friend.get("/api/groups").get_json()["groups"][0]["waiting"])
        url = f"/api/group/{created['id']}/member/{FRIEND}"
        self.assertFalse(self.client.post(f"/api/group/{created['id']}/transfer-ownership", json={"new_admin_email": FRIEND}).get_json()["success"])
        self.client.post(f"{url}/approve", json={})
        self.assertEqual(len(friend.get("/api/groups").get_json()["groups"][0]["members"]), 2)
        self.client.delete(url)
        self.assertEqual(friend.get("/api/groups").get_json()["groups"], [])

    def test_group_dates_use_indian_time_and_hide_utr(self):
        group = self.client.post("/api/create-group", json={"name": "Trip"}).get_json()["group"]
        self.store.collection("debit_transactions").add({"submitted_by": ME, "name": "Cafe", "amount": 5, "utr": "123456789012",
                                                        "date": datetime(2025, 12, 31, 20, 0, tzinfo=timezone.utc)})
        self.client.put(f"/api/group/{group['id']}/share-entries", json={"on": True})
        reply = self.client.get(f"/api/group-analytics/{group['id']}").get_json()["transactions"][0]
        self.assertEqual((reply["date"], reply["submitted_by"], "utr" in reply), ("2026-01-01", ME, False))


class PageScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_the_scripts_in_every_page_can_be_read(self):
        """One wrong word stops a whole script, and no other test runs the scripts."""
        visitor, demo = server.app.test_client(), server.app.test_client()
        demo.get("/demo")
        pages = [(visitor, "/"), (visitor, "/auth"), (visitor, "/admin")] + [(demo, path) for path in (
            "/dashboard", "/analytics", "/worth", "/map", "/plan", "/pay", "/history", "/upload", "/group", "/settings")]
        scripts = {}
        for client, path in pages:
            reply = client.get(path)
            self.assertEqual(reply.status_code, 200, path)
            found = re.findall(r"<script>(.*?)</script>", reply.get_data(as_text=True), re.S)
            self.assertTrue(found, path)
            scripts.update({f"{path} script {i}": code for i, code in enumerate(found, 1)})
        check = """const vm = require('vm'), bad = [], all = JSON.parse(require('fs').readFileSync(0, 'utf8'));
            for (const [name, code] of Object.entries(all)) try { new vm.Script(code); } catch (e) { bad.push(name + ': ' + e.message); }
            console.log(JSON.stringify(bad));"""
        out = subprocess.run(["node", "-e", check], input=json.dumps(scripts), capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(json.loads(out.stdout), [])


if __name__ == "__main__":
    unittest.main()
