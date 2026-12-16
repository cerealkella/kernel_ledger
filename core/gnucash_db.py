"""Read-only access to GnuCash SQLite books. Replaces pd_db_wrangler.

Design rules:
  * The database is opened with SQLite's read-only mode AND query_only, so a
    bug (or a bad query) can never modify your books.
  * Values reach SQL only as bound parameters (:name), never via str.format or
    f-strings. Lists go through in_clause().
  * SQL files are loaded only from one fixed folder; the file name can't escape it.
  * Nothing is written to disk as a side effect.
  * A new connection is opened per query, which is cheap for SQLite and safe
    with Streamlit's multi-threaded script runs.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping

import pandas as pd

DateSpec = str | Mapping[str, Any]   # a strptime format, or kwargs for pd.to_datetime


class GnuCashDB:
    def __init__(self, db_path: str | Path, sql_dir: str | Path):
        self.db_path = Path(db_path).expanduser().resolve()
        self.sql_dir = Path(sql_dir).resolve()
        if not self.db_path.is_file():
            raise FileNotFoundError("GnuCash database file not found. Check the configured path.")
        if not self.sql_dir.is_dir():
            raise FileNotFoundError("SQL folder not found.")

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            conn.execute("PRAGMA query_only = ON")
            yield conn
        finally:
            conn.close()

    def sql(self, name: str) -> str:
        """Load a .sql file from the SQL folder."""
        path = (self.sql_dir / name).resolve()
        if path.suffix != ".sql" or self.sql_dir not in path.parents:
            raise ValueError(f"Not an allowed SQL file: {name!r}")
        return path.read_text(encoding="utf-8")

    def df(
        self,
        query: str,
        params: Mapping[str, Any] | None = None,
        parse_dates: Mapping[str, DateSpec] | None = None,
    ) -> pd.DataFrame:
        """Run a SELECT and return a DataFrame. Use :name placeholders with params."""
        with self._connect() as conn:
            frame = pd.read_sql_query(query, conn, params=dict(params or {}))
        for column, spec in (parse_dates or {}).items():
            if column in frame.columns:
                kwargs = {"format": spec} if isinstance(spec, str) else dict(spec)
                frame[column] = pd.to_datetime(frame[column], **kwargs)
        return frame

    def df_from_file(self, name: str, params=None, parse_dates=None) -> pd.DataFrame:
        return self.df(self.sql(name), params, parse_dates)

    def version(self) -> int:
        """Changes whenever the book file is saved (used to refresh caches)."""
        return self.db_path.stat().st_mtime_ns

    def lock_holders(self) -> pd.DataFrame:
        """Who has the book open in GnuCash right now (the gnclock table)."""
        return self.df("SELECT * FROM gnclock")


def in_clause(values: Iterable[Any], prefix: str = "v") -> tuple[str, dict[str, Any]]:
    """Build a safe `IN (...)` fragment.

        frag, params = in_clause(guids, "g")
        db.df(f"SELECT * FROM accounts WHERE guid IN {frag}", params)

    An empty list yields `(NULL)`, which matches nothing.
    """
    values = list(values)
    if not values:
        return "(NULL)", {}
    params = {f"{prefix}{i}": v for i, v in enumerate(values)}
    return "(" + ", ".join(f":{k}" for k in params) + ")", params
