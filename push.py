"""
Send a notification to a browser, even when FinAnalyzer is closed (the Web Push standard).

The browser gives us an address at its own push service. Messages are encrypted for that one browser, and signed with
VAPID_PRIVATE_KEY so the push service knows they are ours. Run "python push.py" to make a key.
"""
import base64
import json
import os
import re
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

# The address comes from the browser, so only ever send to real push services
SERVICES = re.compile(r"(fcm\.googleapis\.com|[a-z0-9.-]+\.(push\.services\.mozilla\.com|notify\.windows\.com|push\.apple\.com))")
CONTACT = "https://upi-finanalyzer.onrender.com"


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def private_key():
    return os.getenv("VAPID_PRIVATE_KEY", "").strip()


def public_key():
    """Return the key browsers need, or None when notifications are not set up."""
    try:
        raw = base64.urlsafe_b64decode(private_key() + "=" * (-len(private_key()) % 4))
        key = ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1()).public_key()
    except ValueError:
        return None
    return encode(key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def clean_device(data):
    """Check what a browser sent. Returns None when it is not a real push address."""
    if not isinstance(data, dict) or not isinstance(data.get("keys"), dict):
        return None
    endpoint, keys = data.get("endpoint"), {name: data["keys"].get(name) for name in ("p256dh", "auth")}
    if not isinstance(endpoint, str) or len(endpoint) > 1000:
        return None
    if not all(isinstance(value, str) and re.fullmatch(r"[\w-]{16,120}=*", value) for value in keys.values()):
        return None
    try:
        address = urlsplit(endpoint)
        ok = address.scheme == "https" and not address.username and address.port in (None, 443) and SERVICES.fullmatch(address.hostname or "")
    except ValueError:
        return None
    return {"endpoint": endpoint, "keys": keys} if ok else None


def send(device, alert):
    """Returns "sent", "gone" (this browser no longer wants them) or "failed"."""
    try:
        webpush(device, json.dumps({key: alert[key] for key in ("key", "title", "text", "url")}),
                vapid_private_key=private_key(), vapid_claims={"sub": CONTACT}, ttl=24 * 3600, timeout=10)
        return "sent"
    except WebPushException as e:
        status = getattr(e.response, "status_code", None)
        print(f"Push failed: {status}")
        return "gone" if status in (404, 410) else "failed"
    except Exception as e:
        print(f"Push failed: {type(e).__name__}")
        return "failed"


if __name__ == "__main__":
    number = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
    print("Add this line to .env and keep it private:\n")
    print(f"VAPID_PRIVATE_KEY={encode(number.to_bytes(32, 'big'))}")
