"""Turn report results into tidy PDFs (one report, or several in one pack)."""
from __future__ import annotations

import io
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any
from xml.sax.saxutils import escape

import numpy as np
import pandas as pd
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.charts.legends import Legend
from reportlab.graphics.charts.lineplots import LinePlot
from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.graphics.widgets.markers import makeMarker
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (BaseDocTemplate, CondPageBreak, Frame, PageBreak,
                                PageTemplate, Paragraph, Spacer, Table, TableStyle)

from core.formatting import money, money_columns
from core.sparkline import NEG, NEG_SOFT, POS, POS_SOFT, ZERO, is_series, layout, scale_row
from reports.base import chart_frame, is_total_label, total_kind

GREEN = colors.HexColor("#3F6B3A")
TINT = colors.HexColor("#EEF2E8")
INK = colors.HexColor("#1E2A1D")
MUTED = colors.HexColor("#6B7568")
RULE = colors.HexColor("#CBD3C2")

MAX_ROWS = 10000
MARGIN = 0.6 * inch


@dataclass
class Section:
    title: str
    description: str = ""
    params: dict[str, Any] = field(default_factory=dict)   # label -> value
    generated_at: datetime = field(default_factory=datetime.now)
    metrics: dict[str, Any] = field(default_factory=dict)
    tables: dict[str, pd.DataFrame] = field(default_factory=dict)
    notes: str = ""
    money_columns: tuple[str, ...] | None = None   # None = guess (see core/formatting.py)
    line_charts: list = field(default_factory=list)   # reports.base.LineChart
    chart_specs: list = field(default_factory=list)   # reports.base.ChartSpec, drawn from `tables`


# ---------------------------------------------------------------- formatting


def without_tables(section: "Section", names) -> "Section":
    """A copy of the section with the named tables, and the charts drawn from them, left out (for a PDF of only some of a report)."""
    names = set(names)
    if not names:
        return section
    return replace(section, tables={k: v for k, v in section.tables.items() if k not in names},
                   chart_specs=[c for c in section.chart_specs if getattr(c, "table", None) not in names])

def format_value(v: Any) -> str:
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(v, (bool, np.bool_)):
        return "Yes" if v else "No"
    if isinstance(v, (int, np.integer)):
        return f"{int(v):,}"
    if isinstance(v, (float, np.floating)):
        return f"{float(v):,.2f}"
    if isinstance(v, pd.Timestamp):
        return v.strftime("%Y-%m-%d") if v == v.normalize() else v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return str(v)


def format_param(v: Any) -> str:
    if isinstance(v, (tuple, list)):
        if len(v) == 2 and all(isinstance(x, date) for x in v):
            return f"{v[0].isoformat()} to {v[1].isoformat()}"
        return ", ".join(format_param(x) for x in v) or "None"
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def _clean_frame(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if not isinstance(df.index, pd.RangeIndex):
        df = df.reset_index()
    df.columns = [" / ".join(map(str, c)) if isinstance(c, tuple) else str(c) for c in df.columns]
    return df


def _is_numeric(series: pd.Series) -> bool:
    return pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series)


# -------------------------------------------------------------------- styles
def _p(name: str, **kw) -> ParagraphStyle:
    base = dict(fontName="Helvetica", fontSize=9, leading=12, textColor=INK)
    base.update(kw)
    return ParagraphStyle(name, **base)


STYLES = {
    "title": _p("title", fontName="Helvetica-Bold", fontSize=20, leading=24, spaceAfter=4),
    "subtitle": _p("subtitle", textColor=MUTED, spaceAfter=10),
    "h1": _p("h1", fontName="Helvetica-Bold", fontSize=15, leading=19, spaceBefore=4, spaceAfter=3, textColor=GREEN),
    "h2": _p("h2", fontName="Helvetica-Bold", fontSize=11, leading=14, spaceBefore=10, spaceAfter=4),
    "body": _p("body", textColor=INK, spaceAfter=4),
    "muted": _p("muted", textColor=MUTED, fontSize=8.5, spaceAfter=3),
    "metric_label": _p("metric_label", fontSize=8, leading=10, textColor=MUTED),
    "metric_value": _p("metric_value", fontName="Helvetica-Bold", fontSize=15, leading=19),
}


def _cell_styles(font_size: float) -> dict[str, ParagraphStyle]:
    lead = font_size + 2.5
    return {
        "cell": _p("cell", fontSize=font_size, leading=lead),
        "cell_r": _p("cell_r", fontSize=font_size, leading=lead, alignment=2),
        "cell_b": _p("cell_b", fontName="Helvetica-Bold", fontSize=font_size, leading=lead),
        "cell_br": _p("cell_br", fontName="Helvetica-Bold", fontSize=font_size, leading=lead, alignment=2),
        "head": _p("head", fontName="Helvetica-Bold", fontSize=font_size, leading=lead, textColor=colors.white),
        "head_r": _p("head_r", fontName="Helvetica-Bold", fontSize=font_size, leading=lead,
                     textColor=colors.white, alignment=2),
    }



# ------------------------------------------------------------------- charts
_PALETTE = [GREEN, colors.HexColor("#B7791F"), colors.HexColor("#2B6CB0"), colors.HexColor("#9B2C2C"),
            colors.HexColor("#6B46C1"), colors.HexColor("#2C7A7B")]


def _nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    """Round axis values (1, 2, 2.5, 5 x 10^k) that cover lo..hi."""
    span = max(hi - lo, 1e-9)
    raw = span / (n - 1)
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    value, end = math.floor(lo / step) * step, math.ceil(hi / step) * step
    ticks = []
    while value <= end + step * 1e-6:
        ticks.append(round(value, 10))
        value += step
    return ticks


def _line_chart_drawing(chart, width: float) -> Drawing | None:
    """Draw a LineChart (reports.base) as a reportlab Drawing, x axis labelled by month."""
    data = chart.data.dropna(subset=[chart.y])
    if data.empty:
        return None
    categories = chart.x_kind == "category"
    if categories:
        labels = list(dict.fromkeys(data[chart.x].astype(str)))
        position = {label: i for i, label in enumerate(labels)}
        data = data.assign(xdate=data[chart.x].astype(str).map(position))
    else:
        data = data.assign(xdate=pd.to_datetime(data[chart.x]).dt.date)
    names = list(dict.fromkeys(data[chart.series]))
    height = 2.7 * inch
    d = Drawing(width, height)
    d.add(String(0, height - 11, chart.title, fontName="Helvetica-Bold", fontSize=10, fillColor=INK))

    plot = LinePlot()
    plot.x, plot.y = 52, 34
    plot.width, plot.height = width - 70, height - 88
    to_x = (lambda v: float(v)) if categories else (lambda v: v.toordinal())
    plot.data = [[(to_x(row.xdate), float(getattr(row, chart.y)))
                  for row in data[data[chart.series] == name].sort_values("xdate").itertuples()] for name in names]
    for i in range(len(names)):          # plot.lines creates entries on demand: never iterate it directly
        colour = _PALETTE[i % len(_PALETTE)]
        line = plot.lines[i]
        line.strokeColor, line.strokeWidth = colour, 1.8
        line.symbol = makeMarker("FilledCircle", size=3.5, fillColor=colour, strokeColor=colour)

    ax = plot.xValueAxis
    if categories:
        count = len(labels)
        ax.valueMin, ax.valueMax = 0, max(count - 1, 1)
        ax.valueSteps = list(range(count)) if count > 1 else [0, 1]
        ax.labelTextFormat = lambda v: labels[int(round(v))] if 0 <= int(round(v)) < count else ""
    else:
        first, last = data["xdate"].min(), data["xdate"].max()
        start, end = date(first.year, 1, 1), date(last.year, 12, 31)
        months = [date(y, m, 1) for y in range(start.year, end.year + 1) for m in range(1, 13)]
        ax.valueMin, ax.valueMax = start.toordinal(), end.toordinal()
        ax.valueSteps = [m.toordinal() for m in months]
        ax.labelTextFormat = lambda v: date.fromordinal(int(v)).strftime("%b")
    ax.labels.fontName, ax.labels.fontSize = "Helvetica", 7.5
    ax.strokeColor = RULE
    ax.joinAxisMode = "bottom"             # x labels stay at the bottom when lines go negative

    lo, hi = float(data[chart.y].min()), float(data[chart.y].max())
    pad = (hi - lo) * 0.12 or max(abs(hi) * 0.05, 0.5)
    ticks = _nice_ticks(lo - pad if lo < 0 else max(0.0, lo - pad), hi + pad)   # extend below zero only if the data does
    ay = plot.yValueAxis
    ay.valueMin, ay.valueMax = ticks[0], ticks[-1]
    ay.valueSteps = ticks
    whole = all(abs(t - round(t)) < 1e-9 for t in ticks)
    ay.labelTextFormat = (lambda v: money(v)) if chart.y_is_money else (lambda v: f"{v:,.0f}" if whole else f"{v:,.2f}")
    ay.labels.fontName, ay.labels.fontSize = "Helvetica", 7.5
    ay.visibleGrid, ay.gridStrokeColor, ay.gridStrokeWidth = True, RULE, 0.4
    ay.strokeColor = RULE
    d.add(plot)

    legend = Legend()
    legend.x, legend.y = 52, height - 26
    legend.alignment, legend.fontName, legend.fontSize = "right", "Helvetica", 8
    legend.columnMaximum, legend.deltax, legend.deltay = (1 if len(names) <= 4 else 2), 0, 11     # wrap long legends
    legend.colorNamePairs = [(_PALETTE[i % len(_PALETTE)], str(n)) for i, n in enumerate(names)]
    legend.boxAnchor = "nw"
    legend.strokeWidth = 0
    d.add(legend)
    return d

def _short(label: str, limit: int = 18) -> str:
    return label if len(label) <= limit else label[: limit - 1] + "…"


def _bar_chart_drawing(spec, frame: pd.DataFrame, width: float, dollars: bool = True) -> Drawing | None:
    """Grouped bars from a ChartSpec's rows: one group per x value, one bar per y column."""
    if frame is None or frame.empty:
        return None
    labels = [_short(str(v)) for v in frame[spec.x]]
    series = [[float(v) if pd.notna(v) else 0.0 for v in frame[col]] for col in spec.y]
    many = len(labels) > 6
    height = 2.9 * inch if many else 2.6 * inch
    d = Drawing(width, height)
    if spec.title:
        d.add(String(0, height - 11, spec.title, fontName="Helvetica-Bold", fontSize=10, fillColor=INK))

    chart = VerticalBarChart()
    chart.x, chart.y = 52, 52 if many else 34
    chart.width, chart.height = width - 70, height - (96 if many else 78)
    chart.data = series
    flat = [v for row in series for v in row]
    ticks = _nice_ticks(min(0.0, min(flat)), max(0.0, max(flat)))
    chart.valueAxis.valueMin, chart.valueAxis.valueMax = ticks[0], ticks[-1]
    chart.valueAxis.valueSteps = ticks
    whole = all(abs(t - round(t)) < 1e-9 for t in ticks)           # no decimals on the axis if every tick is a whole number
    chart.valueAxis.labelTextFormat = (lambda v: money(v)) if dollars else (lambda v: f"{v:,.0f}" if whole else f"{v:,.2f}")
    chart.valueAxis.labels.fontName, chart.valueAxis.labels.fontSize = "Helvetica", 7.5
    chart.valueAxis.visibleGrid, chart.valueAxis.gridStrokeColor, chart.valueAxis.gridStrokeWidth = True, RULE, 0.4
    chart.valueAxis.strokeColor = RULE
    axis = chart.categoryAxis
    axis.categoryNames = labels
    axis.joinAxisMode = "bottom"           # keep labels at the bottom even when bars go negative
    axis.labels.fontName, axis.labels.fontSize = "Helvetica", 7.5
    axis.strokeColor = RULE
    if many:
        axis.labels.angle, axis.labels.boxAnchor, axis.labels.dx, axis.labels.dy = 35, "ne", 0, -2
    chart.groupSpacing, chart.barSpacing = 6, 1
    for i in range(len(series)):           # chart.bars creates entries on demand: never iterate it directly
        chart.bars[i].fillColor = _PALETTE[i % len(_PALETTE)]
        chart.bars[i].strokeColor = None
    d.add(chart)

    if len(spec.y) > 1:
        legend = Legend()
        legend.x, legend.y = 52, height - 26
        legend.alignment, legend.fontName, legend.fontSize = "right", "Helvetica", 8
        legend.columnMaximum, legend.deltax, legend.deltay = 1, 0, 11
        legend.colorNamePairs = [(_PALETTE[i % len(_PALETTE)], str(c)) for i, c in enumerate(spec.y)]
        legend.boxAnchor, legend.strokeWidth = "nw", 0
        d.add(legend)
    return d


def _spec_drawing(spec, tables: dict, width: float, explicit_money=None) -> Drawing | None:
    """Draw a ChartSpec from the section's tables (bar, or line/area as a category line chart)."""
    frame = chart_frame(spec, tables)
    if frame is None:
        return None
    dollars = set(spec.y) <= set(money_columns(frame, explicit_money))     # same rule as the tables
    if spec.kind == "bar":
        return _bar_chart_drawing(spec, frame, width, dollars)
    from reports.base import LineChart
    long = frame.melt(id_vars=spec.x, value_vars=list(spec.y), var_name="series", value_name="value")
    return _line_chart_drawing(LineChart(spec.title or "", long, x=spec.x, y="value", series="series",
                                         x_kind="category", y_is_money=dollars), width)


# ------------------------------------------------------------------- tables
SPARK_W, SPARK_H = 54, 14


def _sparkline(values) -> Drawing:
    """A tiny bar chart, one bar per year (oldest first). Green above the axis for positive years, red below it
    for negative years; the last bar, the chosen year, is the dark one."""
    scaled = scale_row(values)
    n = len(scaled)
    d = Drawing(SPARK_W, SPARK_H)
    base, room = layout(scaled, SPARK_H)
    slot = SPARK_W / n
    bar = max(min(slot * 0.7, 9), 1.5)
    if min(scaled) < 0 < max(scaled):
        d.add(Line(0, base, SPARK_W, base, strokeColor=MUTED, strokeWidth=0.3))
    for i, v in enumerate(scaled):
        h = max(abs(v) * room, 0.4)
        last = i == n - 1
        color = ZERO if v == 0 else (POS if last else POS_SOFT) if v > 0 else (NEG if last else NEG_SOFT)
        d.add(Rect(i * slot + (slot - bar) / 2, base if v >= 0 else base - h, bar, h,
                   fillColor=colors.HexColor(color), strokeColor=None))
    return d


def _series_cols(df: pd.DataFrame) -> set:
    return {c for c in df.columns if df[c].dtype == object and len(df) and df[c].map(is_series).all()}


def _measure(df: pd.DataFrame, dollars) -> list[tuple[int, int, int]]:
    """Per column: (share weight, longest header word, longest value) in characters."""
    out = []
    bars = _series_cols(df)
    for col in df.columns:
        if col in bars:
            out.append((10, max((len(w) for w in str(col).split()), default=1), 10))
            continue
        fmt = money if col in dollars else format_value     # measure the text that will actually print
        values = [fmt(v) for v in df[col].head(200)]
        longest_value = max((len(v) for v in values), default=1)
        header_word = max((len(w) for w in str(col).split()), default=1)
        weight = min(max(max(longest_value, len(str(col))), 5), 36)
        out.append((weight, header_word, longest_value))
    return out


def _floors(measures, font_size: float, pad: float) -> list[float]:
    """Narrowest width that keeps each value on one line and each header word unbroken."""
    char = font_size * 0.6
    return [max(hw * 1.15, min(lv, 24)) * char + 2 * pad + 2 for _, hw, lv in measures]   # bold headers run wider


def _fit_layout(df: pd.DataFrame, available: float, dollars) -> tuple[float, float, list[float]]:
    """Pick the largest font (and padding) whose minimum column widths fit the page."""
    measures = _measure(df, dollars)
    ncols = max(len(df.columns), 1)
    base = 9 if ncols <= 5 else 8 if ncols <= 8 else 7
    sizes = [base] + [f for f in (7, 6.5, 6, 5.5) if f < base]
    for font_size in sizes:
        pad = 5 if ncols <= 8 else 3
        floors = _floors(measures, font_size, pad)
        if sum(floors) <= available or font_size == sizes[-1]:
            break
    weights = [m[0] for m in measures]
    widths = [0.0] * len(weights)
    free, remaining = list(range(len(weights))), available
    while free:     # lock columns that hit their floor, share the rest by content length
        total = sum(weights[i] for i in free)
        share = {i: remaining * weights[i] / total for i in free}
        tight = [i for i in free if share[i] < floors[i]]
        if not tight:
            for i in free:
                widths[i] = share[i]
            break
        for i in tight:
            widths[i] = floors[i]
            remaining -= floors[i]
            free.remove(i)
    scale = available / sum(widths)
    return font_size, pad, [w * scale for w in widths]


def _build_table(df: pd.DataFrame, available: float, explicit_money=None) -> list:
    df = _clean_frame(df)
    dollars = set(money_columns(df, explicit_money))
    flow: list = []
    truncated = len(df) > MAX_ROWS
    if truncated:
        df = df.head(MAX_ROWS)

    font_size, pad, widths = _fit_layout(df, available, dollars)
    st = _cell_styles(font_size)
    numeric = [_is_numeric(df[c]) for c in df.columns]
    bars = _series_cols(df)

    header = [Paragraph(escape(str(c)), st["head_r" if n else "head"]) for c, n in zip(df.columns, numeric)]
    rows = [header]
    total_rows, subtotal_rows = [], []
    for i, rec in enumerate(df.itertuples(index=False), start=1):
        kind = total_kind(rec[0]) if len(rec) > 0 else None
        is_total = kind is not None
        if kind == "total":
            total_rows.append(i)
        elif kind == "sub":
            subtotal_rows.append(i)
        cells = []
        for value, n, col in zip(rec, numeric, df.columns):
            if col in bars:
                cells.append(_sparkline(value) if is_series(value) else "")
                continue
            key = ("cell_br" if n else "cell_b") if is_total else ("cell_r" if n else "cell")
            text = money(value) if col in dollars else format_value(value)
            cells.append(Paragraph(escape(text), st[key]))
        rows.append(cells)

    table = Table(rows, colWidths=widths, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), GREEN),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), pad),
        ("RIGHTPADDING", (0, 0), (-1, -1), pad),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, RULE),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, TINT]),
    ]
    for r in subtotal_rows:
        style += [("LINEABOVE", (0, r), (-1, r), 0.6, INK), ("BACKGROUND", (0, r), (-1, r), colors.white)]
    for r in total_rows:
        style += [("LINEABOVE", (0, r), (-1, r), 1, INK), ("BACKGROUND", (0, r), (-1, r), colors.HexColor("#DDE6D3"))]
    table.setStyle(TableStyle(style))
    flow.append(table)

    if truncated:
        flow.append(Paragraph(f"Showing the first {MAX_ROWS:,} rows. Download the CSV for the full table.", STYLES["muted"]))
    elif df.empty:
        flow.append(Paragraph("No rows for the selected options.", STYLES["muted"]))
    return flow


def _metric_row(metrics: dict[str, Any], available: float) -> Table:
    items = list(metrics.items())
    per_row = min(4, len(items))
    width = available / per_row
    data = []
    for i in range(0, len(items), per_row):
        chunk = items[i:i + per_row]
        row = []
        for label, value in chunk:
            text = value if isinstance(value, str) else format_value(value)
            row.append([Paragraph(escape(str(label)), STYLES["metric_label"]),
                        Paragraph(escape(text), STYLES["metric_value"])])
        row += [""] * (per_row - len(row))
        data.append(row)
    t = Table(data, colWidths=[width] * per_row)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), TINT),
        ("LINEAFTER", (0, 0), (-2, -1), 2, colors.white),
        ("LINEBELOW", (0, 0), (-1, -2), 2, colors.white),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    return t


def _section_flow(section: Section, available: float) -> list:
    flow: list = [Paragraph(escape(section.title), STYLES["h1"])]
    if section.description:
        flow.append(Paragraph(escape(section.description), STYLES["body"]))
    meta = [f"{escape(k)}: {escape(format_param(v))}" for k, v in section.params.items()]
    meta.append(f"Prepared {section.generated_at:%b %d, %Y}")
    flow.append(Paragraph("  |  ".join(meta), STYLES["muted"]))
    flow.append(Spacer(1, 6))

    if section.metrics:
        flow += [_metric_row(section.metrics, available), Spacer(1, 6)]
    if section.notes:
        flow.append(Paragraph(escape(section.notes), STYLES["body"]))

    drawings = [_spec_drawing(spec, section.tables, available, section.money_columns) for spec in section.chart_specs]
    drawings += [_line_chart_drawing(chart, available) for chart in section.line_charts]
    for drawing in drawings:
        if drawing is not None:
            flow += [CondPageBreak(3.2 * inch), drawing, Spacer(1, 8)]

    show_names = len(section.tables) > 1 or any(n != "Report" for n in section.tables)
    for name, df in section.tables.items():
        if show_names:
            flow += [CondPageBreak(1.2 * inch), Paragraph(escape(name), STYLES["h2"])]
        flow += _build_table(df, available, section.money_columns)
        flow.append(Spacer(1, 8))
    return flow


# ----------------------------------------------------------------- document
def _numbered_canvas(footer_left: str):
    class NumberedCanvas(rl_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved: list[dict] = []

        def showPage(self):
            self._saved.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved)
            for state in self._saved:
                self.__dict__.update(state)
                width = self._pagesize[0]
                self.setStrokeColor(RULE)
                self.line(MARGIN, 0.55 * inch, width - MARGIN, 0.55 * inch)
                self.setFont("Helvetica", 8)
                self.setFillColor(MUTED)
                self.drawString(MARGIN, 0.38 * inch, footer_left)
                self.drawRightString(width - MARGIN, 0.38 * inch, f"Page {self._pageNumber} of {total}")
                super().showPage()
            super().save()

    return NumberedCanvas


def build_pdf(sections: list[Section], *, business: str, title: str | None = None) -> bytes:
    """Render one or more sections to PDF bytes."""
    if not sections:
        raise ValueError("Nothing to export.")

    widest = max((len(_clean_frame(df).columns) for s in sections for df in s.tables.values()), default=0)
    pagesize = landscape(letter) if widest > 7 else letter
    width, height = pagesize
    available = width - 2 * MARGIN
    doc_title = title or (sections[0].title if len(sections) == 1 else "Report pack")

    def header(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(GREEN)
        canvas.rect(0, height - 0.4 * inch, width, 0.4 * inch, stroke=0, fill=1)
        canvas.setFillColor(colors.white)
        canvas.setFont("Helvetica-Bold", 10)
        canvas.drawString(MARGIN, height - 0.26 * inch, business)
        canvas.setFont("Helvetica", 8.5)
        canvas.drawRightString(width - MARGIN, height - 0.26 * inch, doc_title)
        canvas.restoreState()

    buffer = io.BytesIO()
    doc = BaseDocTemplate(buffer, pagesize=pagesize, title=doc_title, author=business,
                          leftMargin=MARGIN, rightMargin=MARGIN, topMargin=0.75 * inch, bottomMargin=0.8 * inch)
    frame = Frame(MARGIN, 0.8 * inch, available, height - 1.55 * inch, id="body",
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=header)])

    story: list = []
    if len(sections) > 1:
        story += [Paragraph(escape(doc_title), STYLES["title"]),
                  Paragraph(f"Prepared {datetime.now():%B %d, %Y}. Includes {len(sections)} reports:", STYLES["subtitle"])]
        story += [Paragraph(f"&bull;&nbsp; {escape(s.title)}", STYLES["body"]) for s in sections]
        story.append(PageBreak())

    for i, section in enumerate(sections):
        if i:
            story.append(PageBreak())
        story += _section_flow(section, available)

    doc.build(story, canvasmaker=_numbered_canvas(f"{business}  |  Confidential"))
    return buffer.getvalue()
