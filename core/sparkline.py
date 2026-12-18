"""Helpers for the little in-cell bar charts ("sparklines") that show a year-over-year trend.

A trend cell holds a plain list of numbers (oldest year first). Each row is scaled to its own
largest year, so the bars show the shape of the trend, not the size. The real numbers are always
in the "Amounts by year" table next to it.
"""
from __future__ import annotations

from typing import Any, Sequence

import pandas as pd


def is_series(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and len(value) > 0 and all(isinstance(v, (int, float)) for v in value)


def series_columns(df: pd.DataFrame) -> list[str]:
    """Columns whose values are lists of numbers."""
    out = []
    for col in df.columns:
        if df[col].dtype == object and len(df) and df[col].map(is_series).all():
            out.append(col)
    return out


def drop_series_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.drop(columns=series_columns(df))


def scale_row(values: Sequence[float]) -> list[float]:
    """Scale to the row's own largest magnitude. All one sign -> 0..1 (magnitudes); mixed signs -> -1..1."""
    vals = [float(v) for v in values]
    top = max((abs(v) for v in vals), default=0.0)
    if top == 0:
        return [0.0 for _ in vals]
    if all(v >= 0 for v in vals) or all(v <= 0 for v in vals):
        return [abs(v) / top for v in vals]
    return [v / top for v in vals]
