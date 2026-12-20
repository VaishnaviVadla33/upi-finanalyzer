"""Make the key that signs phone and computer notifications. Usage: python tools/make_notification_key.py"""
import base64

from cryptography.hazmat.primitives.asymmetric import ec

number = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
key = base64.urlsafe_b64encode(number.to_bytes(32, "big")).rstrip(b"=").decode()
print("Add this line to .env and keep it private:\n")
print(f"VAPID_PRIVATE_KEY={key}")
