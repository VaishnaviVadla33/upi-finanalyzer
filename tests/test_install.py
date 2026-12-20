"""Installing the app: the manifest, shared receipts and staying signed in."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""

import app  # noqa: E402, F401  (loads every feature)
from features import account  # noqa: E402
from shared import demo_store, server  # noqa: E402


class InstallTests(unittest.TestCase):
    def setUp(self):
        server.app.config["TESTING"] = True
        self.client = server.app.test_client()
        self.addCleanup(setattr, server, "real_db", server.real_db)
        self.addCleanup(server.forget_attempts, "login", "me@example.com")

    def test_every_address_in_the_manifest_works(self):
        manifest = self.client.get("/static/manifest.json").get_json()
        self.client.get("/demo")
        pages = [manifest["start_url"], *(s["url"] for s in manifest["shortcuts"]),
                 *(i["src"] for i in manifest["icons"] + manifest["screenshots"])]
        for url in pages:
            with self.client.get(url) as response:
                self.assertEqual(response.status_code, 200, url)

    def test_shared_receipt_without_the_background_script(self):
        target = self.client.get("/static/manifest.json").get_json()["share_target"]
        response = self.client.post(target["action"], data={"receipts": "x"})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["Location"].endswith("/upload#share-failed"))

    def test_saving_a_receipt_says_the_new_balance(self):
        self.client.get("/demo")
        self.client.put("/api/user-settings/real-balance", json={"amount": 10})
        at = self.client.get("/api/dashboard-data").get_json()["data"]["account"]["at"]
        row = {"payment_type": "credit", "name": "Asha", "amount": 500, "date": at[:10], "time": at[11:16], "payee_type": "Other",
               "after_balance": at}
        result = self.client.post("/api/save-transactions-bulk", json={"transactions": [row]}).get_json()
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(result["account"]["now"], 510)

    def test_signing_in_lasts_but_the_demo_does_not(self):
        server.real_db = demo_store.MemoryStore()
        server.real_db.collection("users").document("me@example.com").set({
            "name": "Me", "email": "me@example.com", "password": account.hash_password("a-long-password"),
            "verified": True, "email_verified": True, "is_verified": True})
        with mock.patch.object(account.auth, "get_user_by_email", side_effect=account.auth.UserNotFoundError("none")):
            response = self.client.post("/login", json={"email": "me@example.com", "password": "a-long-password"})
        self.assertTrue(response.get_json()["success"])
        self.assertIn("Expires=", response.headers["Set-Cookie"])
        self.assertIn("HttpOnly", response.headers["Set-Cookie"])
        self.assertNotIn("Expires=", server.app.test_client().get("/demo").headers["Set-Cookie"])


if __name__ == "__main__":
    unittest.main()
