"""Minimal username/password authentication backed by st.secrets.

Passwords are never stored in plain text: secrets.toml holds PBKDF2 hashes.
Login state lives in st.session_state, so it ends when the browser tab is
refreshed or closed. Serve the app over HTTPS in production.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time

import streamlit as st

_ITERATIONS = 240_000
_MAX_FAILURES = 5
_LOCKOUT_SECONDS = 300


def hash_password(password: str, salt: bytes | None = None, iterations: int = _ITERATIONS) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"pbkdf2_sha256${iterations}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_b64, digest_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


# Used so unknown usernames take as long to reject as wrong passwords.
_DUMMY_HASH = hash_password("not-a-real-password")


def _users() -> dict:
    try:
        return {name: dict(cfg) for name, cfg in st.secrets["users"].items()}
    except Exception:
        return {}


def users_configured() -> bool:
    return bool(_users())


def current_user() -> dict | None:
    return st.session_state.get("auth_user")


def attempt_login(username: str, password: str) -> tuple[bool, str]:
    ss = st.session_state
    locked_until = ss.get("locked_until", 0)
    if time.time() < locked_until:
        mins = int((locked_until - time.time()) // 60) + 1
        return False, f"Too many failed attempts. Try again in about {mins} min."

    user = _users().get(username.strip())
    stored = user.get("password_hash", "") if user else _DUMMY_HASH
    ok = verify_password(password, stored) and user is not None

    if ok:
        ss["auth_user"] = {"username": username.strip(), "name": user.get("name", username),
                           "role": user.get("role", "staff")}   # anything not marked owner is "staff"
        ss["login_failures"] = 0
        ss["just_logged_in"] = True
        return True, ""

    ss["login_failures"] = ss.get("login_failures", 0) + 1
    if ss["login_failures"] >= _MAX_FAILURES:
        ss["locked_until"] = time.time() + _LOCKOUT_SECONDS
        ss["login_failures"] = 0
    time.sleep(1)  # slows down guessing
    return False, "Username or password is incorrect."


def logout() -> None:
    for key in ("auth_user", "run_results", "pack"):
        st.session_state.pop(key, None)


def require_login() -> None:
    """Call at the top of any private page."""
    if not current_user():
        st.error("Please sign in to see this page.")
        st.stop()
