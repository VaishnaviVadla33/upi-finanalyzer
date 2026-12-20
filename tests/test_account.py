"""Password reset and login tests. No network or real database is used."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

# Must be set before importing app so it never connects to the real project.
os.environ["FIREBASE_KEY_PATH"] = "does-not-exist.json"
os.environ["FIREBASE_CREDENTIALS_JSON"] = ""
os.environ["FIREBASE_API_KEY"] = "test-key"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402, F401  (loads every feature)
from features import account  # noqa: E402
from shared import server  # noqa: E402


def google_reply(status, body):
    return mock.Mock(status_code=status, json=mock.Mock(return_value=body))


class PasswordTestCase(unittest.TestCase):
    def setUp(self):
        self.users = mock.MagicMock()
        self.auth = mock.patch.object(account, "auth").start()
        self.auth.UserNotFoundError = type("UserNotFoundError", (Exception,), {})
        self.post = mock.patch("requests.post").start()
        mock.patch.object(account, "users_collection", self.users).start()
        mock.patch.object(account, "db", mock.MagicMock()).start()
        self.addCleanup(mock.patch.stopall)
        self.client = server.app.test_client()


class PasswordResetTests(PasswordTestCase):
    def reset(self, **body):
        return self.client.post("/reset-password", json=body).get_json()

    def forgot(self, email="user@example.com"):
        return self.client.post("/api/forgot-password", json={"email": email}).get_json()

    def test_password_cannot_be_changed_without_a_reset_code(self):
        result = self.reset(email="victim@example.com", password="attacker-pass")
        self.assertFalse(result["success"])
        self.users.document.return_value.update.assert_not_called()

    def test_invalid_code_does_not_change_password(self):
        self.post.return_value = google_reply(400, {"error": {"message": "INVALID_OOB_CODE"}})
        result = self.reset(oobCode="bad", password="new-password")
        self.assertFalse(result["success"])
        self.users.document.return_value.update.assert_not_called()

    def test_valid_code_changes_only_the_account_it_was_issued_for(self):
        self.post.return_value = google_reply(200, {"email": "Owner@example.com"})
        result = self.reset(oobCode="good", password="new-password", email="victim@example.com")
        self.assertTrue(result["success"])
        self.users.document.assert_called_once_with("owner@example.com")
        saved = self.users.document.return_value.update.call_args.args[0]["password"]
        self.assertTrue(account.verify_password("new-password", saved))

    def test_forgot_password_asks_firebase_to_send_the_email(self):
        self.users.document.return_value.get.return_value.exists = True
        self.post.return_value = google_reply(200, {"email": "user@example.com"})
        self.assertTrue(self.forgot()["success"])
        self.assertEqual(
            self.post.call_args.kwargs["json"],
            {"requestType": "PASSWORD_RESET", "email": "user@example.com"},
        )

    def test_forgot_password_reports_when_the_email_was_not_sent(self):
        self.users.document.return_value.get.return_value.exists = True
        self.post.return_value = google_reply(400, {"error": {"message": "TOO_MANY_ATTEMPTS_TRY_LATER"}})
        self.assertFalse(self.forgot()["success"])

    def test_forgot_password_does_not_reveal_unknown_emails(self):
        self.users.document.return_value.get.return_value.exists = False
        self.assertTrue(self.forgot("nobody@example.com")["success"])
        self.post.assert_not_called()


class LoginTests(PasswordTestCase):
    """The app database holds 'old-password'; Firebase may hold a newer one."""

    def setUp(self):
        super().setUp()
        record = self.users.document.return_value.get.return_value
        record.exists = True
        record.to_dict.return_value = {"name": "User", "password": account.hash_password("old-password")}

    def firebase_user(self, verified=True, provider="password"):
        self.auth.get_user_by_email.return_value = mock.Mock(
            email_verified=verified, provider_data=[mock.Mock(provider_id=provider)]
        )

    def login(self, password):
        return self.client.post("/login", json={"email": "user@example.com", "password": password}).get_json()

    def saved_password(self):
        for call in self.users.document.return_value.update.call_args_list:
            if "password" in call.args[0]:
                return call.args[0]["password"]

    def test_password_from_firebase_reset_page_works_and_is_saved(self):
        self.firebase_user()
        self.post.return_value = google_reply(200, {"idToken": "x"})
        self.assertTrue(self.login("new-password")["success"])
        self.assertTrue(account.verify_password("new-password", self.saved_password()))

    def test_old_password_stops_working_after_a_reset(self):
        self.firebase_user()
        self.post.return_value = google_reply(400, {"error": {"message": "INVALID_LOGIN_CREDENTIALS"}})
        self.assertFalse(self.login("old-password")["success"])

    def test_account_that_never_reset_uses_the_app_password(self):
        self.auth.get_user_by_email.side_effect = self.auth.UserNotFoundError
        self.assertTrue(self.login("old-password")["success"])
        self.assertFalse(self.login("wrong-password")["success"])
        self.post.assert_not_called()

    def test_unverified_firebase_user_cannot_take_over_the_account(self):
        # Anyone can create a Firebase user for an email they do not own
        self.firebase_user(verified=False)
        self.post.return_value = google_reply(200, {"idToken": "x"})
        self.assertFalse(self.login("attacker-password")["success"])
        self.assertTrue(self.login("old-password")["success"])

    def test_firebase_outage_does_not_fall_back_to_the_old_password(self):
        self.firebase_user()
        self.post.side_effect = ConnectionError
        self.assertFalse(self.login("old-password")["success"])


if __name__ == "__main__":
    unittest.main()
