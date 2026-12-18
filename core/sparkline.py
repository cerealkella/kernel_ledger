"""Helpers for the little in-cell bar charts ("sparklines") that show a year-over-year trend.

A trend cell holds a plain list of numbers (oldest year first). Each row is scaled to its own
largest year, so the bars show the shape of the trend, not the size. The real numbers are always
in the "Amounts by year" table next to it.
"""
from __future__ import annotations

from typing import Any, Sequence

import base64
from html import escape

import pandas as pd

POS, POS_SOFT = "#3F6B3A", "#A9C3A2"        # positive (income): green, the chosen year darker
NEG, NEG_SOFT = "#B23A2E", "#E5ADA6"        # negative (expenses): red, drawn below the axis
ZERO = "#C5CCC0"                            # a year with nothing in it: neutral grey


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
    """Scale to the row's own largest magnitude, keeping signs: positive bars go up, negative bars go down."""
    vals = [float(v) for v in values]
    top = max((abs(v) for v in vals), default=0.0)
    if top == 0:
        return [0.0 for _ in vals]
    return [v / top for v in vals]


def layout(scaled: Sequence[float], height: float, pad: float = 1.0) -> tuple[float, float]:
    """(baseline y measured up from the bottom, room for a full-height bar) so bars use the whole cell:
    all positive -> baseline at the bottom; all negative -> at the top; mixed -> in the middle."""
    lo, hi = min(scaled), max(scaled)
    if lo >= 0:
        return pad, height - 2 * pad
    if hi <= 0:
        return height - pad, height - 2 * pad
    return height / 2, height / 2 - pad


def svg_bars(values: Sequence[float], width: int = 96, height: int = 30) -> str:
    """The trend as a small bar chart (one bar per year, oldest first) in an inline image for a table cell.
    Green above the axis for positive years, red below it for negative years; the last bar, the chosen
    year, is the dark one."""
    scaled = scale_row(values)
    n = len(scaled)
    base_up, room = layout(scaled, height)
    base = height - base_up                      # SVG y grows downward
    slot = width / n
    bar = max(min(slot * 0.7, 12), 2)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    if min(scaled) < 0 < max(scaled):
        parts.append(f'<line x1="0" y1="{base:.1f}" x2="{width}" y2="{base:.1f}" stroke="#9AA296" stroke-width="0.6"/>')
    for i, v in enumerate(scaled):
        h = max(abs(v) * room, 0.8)
        x = i * slot + (slot - bar) / 2
        y = base - h if v >= 0 else base
        last = i == n - 1
        fill = ZERO if v == 0 else (POS if last else POS_SOFT) if v > 0 else (NEG if last else NEG_SOFT)
        title = escape(f"{values[i]:,.2f}")
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar:.1f}" height="{h:.1f}" fill="{fill}"><title>{title}</title></rect>')
    parts.append("</svg>")
    return "data:image/svg+xml;base64," + base64.b64encode("".join(parts).encode()).decode()
