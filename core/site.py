"""Public-facing business details, read from the [site] section of secrets.toml.

Falls back to placeholders so the public pages still render when no secrets
file is present (for example during a first run).
"""
from __future__ import annotations

import streamlit as st

APP_NAME = "Kernel Ledger"            # the dashboard itself; the farm's own name comes from [site] below
APP_TAGLINE = "A farm dashboard for GnuCash books"

_DEFAULTS = {
    "name": "Your Farm Name",
    "tagline": "Good food, grown close to home.",
    "location": "Your town, State",
    "email": "hello@example.com",
    "phone": "(555) 555-0123",
}


def site() -> dict[str, str]:
    try:
        configured = dict(st.secrets.get("site", {}))
    except Exception:           # no secrets file yet
        configured = {}
    return {**_DEFAULTS, **{k: str(v) for k, v in configured.items() if v}}
