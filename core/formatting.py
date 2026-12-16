"""One place that decides how numbers are shown, so screen, PDF and CSV agree."""
from __future__ import annotations

import re
from typing import Iterable

import pandas as pd

# Decision order for an unlabelled float column:
#   1. "%" or "bu/" in the name  -> not dollars (percentages, yields)
#   2. money words (rent, price...) -> dollars, even "rent per acre"
#   3. quantity words (acres, bushels...) -> not dollars
#   4. anything else -> dollars
_NEVER_MONEY = re.compile(r"(?i)%|percent|bu/")
_MONEY_WORDS = re.compile(r"(?i)\$|rent|price|revenue|bonus|cost|amount|paid|value")
_NOT_MONEY = re.compile(r"(?i)qty|quantit|bushel|acre|unit|margin|rate|ratio|count")


def _looks_like_money(name: str) -> bool:
    if _NEVER_MONEY.search(name):
        return False
    return bool(_MONEY_WORDS.search(name)) or not _NOT_MONEY.search(name)


def money(value) -> str:
    """$1,234.50 and -$1,234.50 (always two decimals)."""
    if value is None or pd.isna(value):
        return ""
    return f"-${abs(value):,.2f}" if value < 0 else f"${value:,.2f}"


def money_columns(df: pd.DataFrame, explicit: Iterable[str] | None = None) -> list[str]:
    """Columns to show as dollars.

    A report can name them (ReportResult.money_columns); otherwise every float
    column is treated as dollars unless its name looks like a quantity or ratio.
    """
    if explicit is not None:
        return [str(c) for c in df.columns if str(c) in set(explicit)]
    return [str(c) for c in df.columns
            if pd.api.types.is_float_dtype(df[c]) and _looks_like_money(str(c))]
