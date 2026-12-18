"""Building blocks shared by every report."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import pandas as pd


@dataclass(frozen=True)
class Param:
    """One input shown in the dashboard before a report runs.

    kind: "date_range" | "select" | "multiselect" | "number" | "text" | "checkbox"
    default and options may each be a value or a zero-argument function returning one
    (handy for "years found in the book").
    A date_range is passed to your function as a (start, end) tuple of dates.
    """

    key: str
    label: str
    kind: str = "text"
    default: Any = None
    options: Any = ()
    help: str = ""


@dataclass
class ChartSpec:
    """A chart drawn straight from one of the report's tables (screen and PDF)."""
    table: str              # name of a table in ReportResult.tables
    x: str                  # column for the x axis (use sortable labels, e.g. "2026-01")
    y: list[str]            # one or more numeric columns
    kind: str = "bar"       # "bar" | "line" | "area"
    title: str = ""
    where: tuple[str, Any] | None = None   # keep only rows where column == value
    top_n: int | None = 12  # bars: show only the N largest (by the first y column)
    absolute: bool = False  # plot magnitudes (e.g. expenses stored as negatives)


@dataclass
class LineChart:
    """A line chart over time, with one line per series. `data` is in long form."""
    title: str
    data: pd.DataFrame          # columns: x (date), y (number), series (line name)
    x: str = "date"
    y: str = "value"
    series: str = "series"
    y_is_money: bool = True
    x_kind: str = "date"        # "date" (axis labelled by month) or "category" (labels in given order, e.g. years)


@dataclass
class Attachment:
    """An extra file a report offers for download (for example a ZIP of PDFs)."""
    label: str
    filename: str
    data: bytes
    mime: str = "application/octet-stream"


@dataclass
class DrillView:
    """What to show when the person clicks a row: a bar chart by year and any detail tables."""
    title: str
    trend: pd.DataFrame | None = None          # columns: year, amount
    trend_title: str = ""
    tables: dict[str, pd.DataFrame] = field(default_factory=dict)


@dataclass
class Drilldown:
    """Makes rows of one table clickable. `view(row)` gets the clicked row as a dict and returns a DrillView."""
    table: str
    view: Callable[[dict], "DrillView | None"]
    hint: str = "Click a row to see its trend and transactions."


@dataclass
class ReportResult:
    tables: dict[str, pd.DataFrame]
    metrics: dict[str, Any] = field(default_factory=dict)
    chart: ChartSpec | None = None
    notes: str = ""
    # Columns to show as dollars. None = guess: float columns whose names don't
    # look like quantities or percentages (see core/formatting.py).
    money_columns: tuple[str, ...] | None = None
    line_charts: list[LineChart] = field(default_factory=list)
    charts: list[ChartSpec] = field(default_factory=list)      # in addition to `chart`
    attachments: list[Attachment] = field(default_factory=list)
    # A report may supply its own PDF layout (list of core.pdf_export.Section) instead of
    # the automatic one, e.g. a statement that leaves out internal columns.
    pdf_sections: list | None = None
    pdf_title: str | None = None
    drilldown: Drilldown | None = None

    def chart_specs(self) -> list[ChartSpec]:
        return ([self.chart] if self.chart else []) + list(self.charts)

    @classmethod
    def coerce(cls, value: Any) -> "ReportResult":
        """Lets a report simply return a DataFrame (or a dict of them)."""
        if isinstance(value, cls):
            return value
        if isinstance(value, pd.DataFrame):
            return cls(tables={"Report": value})
        if isinstance(value, dict):
            return cls(tables=dict(value))
        raise TypeError(
            "A report must return a DataFrame, a dict of DataFrames, or a ReportResult "
            f"(got {type(value).__name__})."
        )


@dataclass
class Report:
    id: str
    title: str
    category: str
    description: str
    fn: Callable[..., Any]
    params: tuple[Param, ...] = ()
    roles: tuple[str, ...] = ()          # empty = any signed-in user; else only these roles

    def run(self, **params: Any) -> ReportResult:
        return ReportResult.coerce(self.fn(**params))


TOTAL_LABELS = {"total", "totals", "grand total"}


def total_kind(value: Any) -> str | None:
    """"sub" for labels like "Subtotal: 424c Rent", "total" for "Total" / "Total Income", else None."""
    text = str(value).strip().lower()
    if text.startswith("subtotal"):
        return "sub"
    if text in TOTAL_LABELS or text.startswith("total "):
        return "total"
    return None


def is_total_label(value: Any) -> bool:
    """Total and subtotal rows are bolded in PDFs and left out of charts."""
    return total_kind(value) is not None


def chart_frame(spec: ChartSpec, tables: dict[str, pd.DataFrame]) -> pd.DataFrame | None:
    """The rows a ChartSpec should plot (filtered, totals removed, top N), or None if nothing to draw."""
    df = tables.get(spec.table)
    if df is None or df.empty or spec.x not in df.columns:
        return None
    if spec.where:
        column, wanted = spec.where
        df = df[df[column] == wanted]
    df = df[~df[spec.x].map(is_total_label)][[spec.x] + list(spec.y)].copy()
    if spec.absolute:
        df[list(spec.y)] = df[list(spec.y)].abs()
    if spec.kind == "bar" and spec.top_n and len(df) > spec.top_n:
        order = df[spec.y[0]].abs().sort_values(ascending=False).index[: spec.top_n]
        df = df.loc[order]
    return df if len(df) else None
