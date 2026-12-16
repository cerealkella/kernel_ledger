"""Example reports built on made-up data.

Replace `_transactions()` with your real data, or delete this file and register
your own reports. The pattern for each report is: take the parameters, filter
or aggregate your DataFrame, then return it (optionally with metrics and a chart).
"""
from __future__ import annotations

from datetime import date
from functools import lru_cache

import numpy as np
import pandas as pd

from reports import ChartSpec, Param, ReportResult, register

ENTERPRISES = ("Vegetables", "Eggs", "Beef", "Hay")
EXPENSE_CATEGORIES = ("Feed", "Labor", "Fuel", "Supplies", "Repairs")


@lru_cache(maxsize=1)
def _transactions() -> pd.DataFrame:
    """Made-up ledger. REPLACE with your own data loader."""
    rng = np.random.default_rng(7)
    size = {"Vegetables": (1800, 1100), "Eggs": (900, 520), "Beef": (2600, 1900), "Hay": (700, 380)}
    rows = []
    for d in pd.date_range("2025-01-01", date.today(), freq="D"):
        for name, (rev, exp) in size.items():
            if rng.random() < 0.35:
                rows.append((d, name, "Revenue", "Sales", round(rng.normal(rev, rev * 0.25), 2)))
            if rng.random() < 0.3:
                cat = str(rng.choice(EXPENSE_CATEGORIES))
                rows.append((d, name, "Expense", cat, round(abs(rng.normal(exp, exp * 0.3)), 2)))
    return pd.DataFrame(rows, columns=["date", "enterprise", "type", "category", "amount"])


def _year_to_date() -> tuple[date, date]:
    today = date.today()
    return date(today.year, 1, 1), today


def _money(x: float) -> str:
    return f"${x:,.0f}"


@register(
    "Profit & loss by enterprise",
    category="Financial statements",
    description="Revenue, expenses and net income for each enterprise over a period.",
    params=[Param("period", "Period", "date_range", default=_year_to_date)],
)
def profit_and_loss(period):
    start, end = period
    df = _transactions()
    df = df[(df.date.dt.date >= start) & (df.date.dt.date <= end)]

    pivot = df.pivot_table(index="enterprise", columns="type", values="amount", aggfunc="sum", fill_value=0)
    pivot = pivot.reindex(columns=["Revenue", "Expense"], fill_value=0)
    pivot["Net income"] = pivot["Revenue"] - pivot["Expense"]
    table = pivot.reset_index().rename(columns={"enterprise": "Enterprise", "Expense": "Expenses"})

    t = table[["Revenue", "Expenses", "Net income"]].sum()
    table = pd.concat([table, pd.DataFrame([{"Enterprise": "Total", **t.to_dict()}])], ignore_index=True)
    table["Margin %"] = (table["Net income"] / table["Revenue"].replace(0, np.nan) * 100).round(1)

    return ReportResult(
        tables={"Profit & loss": table},
        metrics={"Revenue": _money(t["Revenue"]), "Expenses": _money(t["Expenses"]), "Net income": _money(t["Net income"])},
        chart=ChartSpec(table="Profit & loss", x="Enterprise", y=["Revenue", "Expenses"], kind="bar"),
    )


@register(
    "Monthly cash flow",
    category="Financial statements",
    description="Money in, money out and the running balance, month by month.",
    params=[
        Param("year", "Year", "select", options=(2025, 2026), default=2026),
        Param("enterprises", "Enterprises", "multiselect", options=ENTERPRISES, default=ENTERPRISES),
    ],
)
def monthly_cash_flow(year, enterprises):
    df = _transactions()
    df = df[(df.date.dt.year == year) & (df.enterprise.isin(enterprises))].copy()
    df["Month"] = df.date.dt.strftime("%Y-%m")
    m = df.pivot_table(index="Month", columns="type", values="amount", aggfunc="sum", fill_value=0)
    m = m.reindex(columns=["Revenue", "Expense"], fill_value=0).reset_index()
    m = m.rename(columns={"Revenue": "Cash in", "Expense": "Cash out"})
    m["Net"] = m["Cash in"] - m["Cash out"]
    m["Running balance"] = m["Net"].cumsum()

    return ReportResult(
        tables={"Cash flow": m},
        metrics={"Cash in": _money(m["Cash in"].sum()), "Cash out": _money(m["Cash out"].sum()),
                 "Net": _money(m["Net"].sum())},
        chart=ChartSpec(table="Cash flow", x="Month", y=["Cash in", "Cash out"], kind="line"),
    )


@register(
    "Expense breakdown",
    category="Expenses",
    description="Spending by category, with a second table showing the split by enterprise.",
    params=[
        Param("period", "Period", "date_range", default=_year_to_date),
        Param("categories", "Categories", "multiselect", options=EXPENSE_CATEGORIES, default=EXPENSE_CATEGORIES),
    ],
)
def expense_breakdown(period, categories):
    start, end = period
    df = _transactions()
    df = df[(df.type == "Expense") & df.category.isin(categories)
            & (df.date.dt.date >= start) & (df.date.dt.date <= end)]

    by_cat = df.groupby("category", as_index=False)["amount"].sum().rename(columns={"category": "Category", "amount": "Spent"})
    by_cat["% of total"] = (by_cat["Spent"] / by_cat["Spent"].sum() * 100).round(1)
    by_cat = by_cat.sort_values("Spent", ascending=False, ignore_index=True)

    by_ent = df.pivot_table(index="enterprise", columns="category", values="amount", aggfunc="sum", fill_value=0)
    by_ent["Total"] = by_ent.sum(axis=1)
    by_ent = by_ent.reset_index().rename(columns={"enterprise": "Enterprise"})

    return ReportResult(
        tables={"By category": by_cat, "By enterprise": by_ent},
        metrics={"Total spent": _money(by_cat["Spent"].sum())},
        chart=ChartSpec(table="By category", x="Category", y=["Spent"], kind="bar"),
        notes="Amounts are shown before any tax adjustments.",
    )
