"""
Choose the one email and password that open /admin. Usage: python tools/make_admin_password.py

The password is not shown while you type and is never stored: .env only gets a code that can check it.
"""
import contextlib
import getpass
import io
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# This only needs the function that makes the code, so do not connect to the live database
os.environ.update(FIREBASE_KEY_PATH="not-needed", FIREBASE_CREDENTIALS_JSON="")


def with_admin(text, email, code):
    """Return the text of .env with the two admin lines replaced or added."""
    lines = [line for line in text.splitlines() if not line.startswith(("ADMIN_EMAIL=", "ADMIN_PASSWORD_HASH="))]
    return "\n".join([*lines, f"ADMIN_EMAIL={email}", f"ADMIN_PASSWORD_HASH={code}", ""])


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        from features.account import hash_password
        from shared.server import valid_email

    email = input("Admin email: ").strip().lower()
    if not valid_email(email):
        sys.exit("That is not an email address. Nothing was changed.")
    print("Now type a password with at least 12 characters. You will not see it while you type.")
    password = getpass.getpass("Admin password: ")
    if len(password) < 12:
        sys.exit("That is too short. Nothing was changed.")
    if password != getpass.getpass("The same password again: "):
        sys.exit("The two passwords are different. Nothing was changed.")

    env = ROOT / ".env"
    env.write_text(with_admin(env.read_text(encoding="utf-8") if env.exists() else "", email, hash_password(password)), encoding="utf-8")
    print("\nSaved. Restart the app, then open http://localhost:5000/admin")


if __name__ == "__main__":
    main()
