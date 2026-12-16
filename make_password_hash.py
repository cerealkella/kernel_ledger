"""Create a password hash to paste into .streamlit/secrets.toml.

    python make_password_hash.py
"""
import getpass

from core.auth import hash_password

if __name__ == "__main__":
    pw = getpass.getpass("New password: ")
    if pw != getpass.getpass("Repeat password: "):
        raise SystemExit("Passwords did not match.")
    if len(pw) < 10:
        raise SystemExit("Please use at least 10 characters.")
    print("\npassword_hash = \"" + hash_password(pw) + "\"")
