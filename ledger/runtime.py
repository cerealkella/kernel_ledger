"""Streamlit glue: loads settings from secrets and shares one Books per book file."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

import streamlit as st

from core.gnucash_db import GnuCashDB
from ledger.books import Books
from ledger.depreciation import DepreciationStore
from ledger.settings import Settings

SQL_DIR = Path(__file__).resolve().parent / "sql"


def _plain(obj):
    return {k: _plain(v) for k, v in obj.items()} if isinstance(obj, Mapping) else (
        [_plain(v) for v in obj] if isinstance(obj, list) else obj)


def configured() -> bool:
    try:
        return bool(st.secrets["books"]["business_path"])
    except Exception:
        return False


def _secrets_key() -> str:
    """A fingerprint of the current secrets, so the cached settings and books are rebuilt when secrets.toml changes
    (without it an edit would not show until the server was restarted)."""
    return hashlib.sha256(json.dumps(_plain(st.secrets), sort_keys=True, default=str).encode()).hexdigest()


@st.cache_resource
def _settings(key: str) -> Settings:
    return Settings.from_mapping(_plain(st.secrets))


def get_settings() -> Settings:
    return _settings(_secrets_key())


@st.cache_resource
def _books(path: str, key: str) -> Books:
    return Books(GnuCashDB(path, SQL_DIR), _settings(key))


def business() -> Books:
    return _books(str(get_settings().business_path), _secrets_key())


def personal() -> Books | None:
    path = get_settings().personal_path
    return _books(str(path), _secrets_key()) if path else None


@st.cache_resource
def _store(path: str) -> DepreciationStore:
    return DepreciationStore(path)


def depreciation() -> DepreciationStore | None:
    """The depreciation register, or None if [depreciation] db_path is not set."""
    path = get_settings().depreciation_path
    return _store(str(path)) if path else None
