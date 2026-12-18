"""Depreciation: the calculations, and the small register database that holds the assets.

GnuCash has no good place for a depreciation schedule, so assets live in their own SQLite file
(settings: [depreciation] db_path). It is a different file from your books and the dashboard never
writes to the books. Reports read both; the editor page writes only this register.

Methods (per asset):
  macrs_200       MACRS declining balance at 200%, switching to straight line (3/5/7/10-year property)
  macrs_150       MACRS at 150% (15/20-year property, and anything you elect 150% for)
  straight_line   even write-off over a chosen life, monthly, with optional salvage (book figures)
  building        straight line over 27.5 or 39 years, mid-month convention
  expensed        the whole business-use cost is taken as Section 179 in the year placed in service
  fully_depreciated  already written off in earlier years: no deductions now or later (the default for
                  assets brought in from GnuCash; switch the method if the asset is still depreciating)
Section 179 and bonus (% of what is left after 179) are entered per asset, because the law and your
elections change. Business use % reduces the cost first.

Everything here is plain arithmetic on numbers you entered. It is a working schedule, not tax advice:
check it against your return and with your preparer, especially disposals and mid-quarter years.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import date, datetime
from pathlib import Path

import pandas as pd

log = logging.getLogger("audit")

METHODS = {
    "macrs_200": "MACRS 200% declining balance",
    "macrs_150": "MACRS 150% declining balance",
    "straight_line": "Straight line (book)",
    "building": "Building, straight line mid-month",
    "expensed": "Expensed (Section 179)",
    "fully_depreciated": "Already fully depreciated",
}
CONVENTIONS = {"half_year": "Half-year", "mid_quarter": "Mid-quarter", "mid_month": "Mid-month (buildings)"}
MACRS_CLASSES = (3, 5, 7, 10, 15, 20)
BUILDING_LIVES = (27.5, 39.0)
_MQ_FIRST_YEAR = (0.875, 0.625, 0.375, 0.125)        # share of a full year by quarter placed in service
_MQ_DISPOSAL = (0.125, 0.375, 0.625, 0.875)          # share of the year's depreciation in the year of disposal, by quarter


@dataclass
class Asset:
    name: str
    cost: float
    date_in_service: date
    method: str = "fully_depreciated"
    recovery_years: float = 7.0
    convention: str = "half_year"
    business_use_pct: float = 100.0
    section_179: float = 0.0
    bonus_pct: float = 0.0
    salvage: float = 0.0
    account_guid: str = ""
    account_code: str = ""
    category: str = ""
    disposed_date: date | None = None
    sale_price: float = 0.0
    notes: str = ""
    id: int | None = None


EDITABLE = [f.name for f in fields(Asset) if f.name != "id"]


# ------------------------------------------------------------------ validation
def validate(a: Asset) -> list[str]:
    """Plain-language problems with an asset, empty if it is fine to save."""
    problems = []
    if not a.name.strip():
        problems.append("Give the asset a name.")
    if a.cost is None or a.cost <= 0:
        problems.append("Cost must be more than zero.")
    if not isinstance(a.date_in_service, date):
        problems.append("Enter the date placed in service.")
    if a.method not in METHODS:
        problems.append("Pick a depreciation method.")
        return problems
    if a.convention not in CONVENTIONS:
        problems.append("Pick a convention.")
    if not 0 < a.business_use_pct <= 100:
        problems.append("Business use must be between 0 and 100 percent.")
    base = (a.cost or 0) * (a.business_use_pct or 0) / 100
    if a.section_179 < 0 or a.section_179 > base + 0.005:
        problems.append("Section 179 can't be negative or more than the business-use cost.")
    if not 0 <= a.bonus_pct <= 100:
        problems.append("Bonus percent must be between 0 and 100.")
    if a.method == "fully_depreciated" and a.section_179 > 0:
        problems.append("An asset that is already fully depreciated can't also take Section 179.")
    if a.method in ("macrs_200", "macrs_150"):
        if a.recovery_years not in MACRS_CLASSES:
            problems.append(f"MACRS class must be one of {', '.join(map(str, MACRS_CLASSES))} years.")
        if a.convention == "mid_month":
            problems.append("Mid-month is for buildings. Use half-year or mid-quarter for MACRS property.")
    if a.method == "building":
        if a.recovery_years not in BUILDING_LIVES:
            problems.append("A building is depreciated over 27.5 or 39 years.")
    if a.method == "straight_line":
        if not a.recovery_years or a.recovery_years <= 0:
            problems.append("Enter a useful life in years.")
        if a.salvage < 0 or a.salvage >= base:
            problems.append("Salvage value must be at least zero and less than the cost.")
    if a.disposed_date:
        if isinstance(a.date_in_service, date) and a.disposed_date < a.date_in_service:
            problems.append("The disposal date is before the date placed in service.")
        if a.sale_price < 0:
            problems.append("Sale price can't be negative.")
    return problems


# ----------------------------------------------------------------- calculation
def _macrs_rates(method: str, years: int, convention: str, month: int) -> list[float]:
    """Annual rates (share of depreciable basis) for MACRS property, built the way the IRS tables are."""
    rate = (2.0 if method == "macrs_200" else 1.5) / years
    frac = 0.5 if convention == "half_year" else _MQ_FIRST_YEAR[(month - 1) // 3]
    balance, out, k = 1.0, [], 1
    while balance > 1e-9 and k < 60:
        if k == 1:
            dep = rate * frac
        else:
            remaining = years - frac - (k - 2)
            dep = max(balance * rate, balance * min(1.0, 1.0 / remaining) if remaining > 0 else balance)
        dep = min(dep, balance)
        out.append(dep)
        balance -= dep
        k += 1
    return out


def _straight_line_months(life: float, first_months: float) -> list[float]:
    """Months of depreciation in each year, first year partial, last year takes what is left."""
    total, out, left = life * 12.0, [], life * 12.0
    take = min(first_months, left)
    while left > 1e-9:
        out.append(take)
        left -= take
        take = min(12.0, left)
    return [m / total for m in out]


def _disposal_factor(a: Asset) -> float:
    m = a.disposed_date.month
    if a.method == "straight_line":
        return m / 12.0
    if a.method == "building":
        return (m - 0.5) / 12.0
    if a.convention == "mid_quarter":
        return _MQ_DISPOSAL[(m - 1) // 3]
    return 0.5


def schedule(a: Asset, through_year: int | None = None) -> pd.DataFrame:
    """Year-by-year deductions for one asset from the year placed in service through `through_year`."""
    start = a.date_in_service.year
    end = max(through_year or start, start)
    base = a.cost * a.business_use_pct / 100.0
    s179 = base if a.method == "expensed" else min(a.section_179, base)
    after179 = base - s179
    bonus = after179 * a.bonus_pct / 100.0 if a.method != "expensed" else 0.0
    depreciable = after179 - bonus

    month = a.date_in_service.month
    if a.method in ("macrs_200", "macrs_150"):
        shares = _macrs_rates(a.method, int(a.recovery_years), a.convention, month)
    elif a.method == "building":
        shares = _straight_line_months(a.recovery_years, 12 - month + 0.5)
    elif a.method == "straight_line":
        shares = _straight_line_months(a.recovery_years, 12 - month + 1.0)
    else:
        shares = []
    regular = [depreciable * s for s in shares]
    if a.method == "straight_line":
        regular = [(depreciable - a.salvage) * s for s in shares]

    rows, accumulated = [], (base if a.method == "fully_depreciated" else 0.0)    # already written off earlier
    for i, year in enumerate(range(start, end + 1)):
        reg = regular[i] if i < len(regular) else 0.0
        if a.disposed_date:
            if year > a.disposed_date.year:
                reg = 0.0
            elif year == a.disposed_date.year:
                reg *= _disposal_factor(a)
        first = year == start
        sec, bon = (s179 if first else 0.0), (bonus if first else 0.0)
        if a.disposed_date and year > a.disposed_date.year:
            sec = bon = 0.0
        if a.method == "fully_depreciated":
            sec = bon = reg = 0.0
        total = sec + bon + reg
        accumulated += total
        rows.append({"Year": year, "Section 179": sec, "Bonus": bon, "Regular": reg, "Total": total,
                     "Accumulated": accumulated, "Remaining basis": base - accumulated})
    return pd.DataFrame(rows).round(2)


def business_cost(a: Asset) -> float:
    return a.cost * a.business_use_pct / 100.0


def year_row(a: Asset, year: int) -> dict | None:
    """The asset's figures for `year`, or None if it was not yet in service (or was disposed of earlier)."""
    if year < a.date_in_service.year or (a.disposed_date and year > a.disposed_date.year):
        return None
    sched = schedule(a, year)
    row = sched[sched["Year"] == year].iloc[0].to_dict()
    row["Prior"] = round(row["Accumulated"] - row["Total"], 2)
    return row


def register_for_year(assets: list[Asset], year: int) -> pd.DataFrame:
    cols = ["Asset", "Account", "Category", "In service", "Method", "Class", "Business cost", "Prior depreciation",
            "Section 179", "Bonus", "Regular", "This year", "Accumulated", "Remaining basis"]
    rows = []
    for a in assets:
        r = year_row(a, year)
        if r is None:
            continue
        rows.append({"Asset": a.name, "Account": a.account_code, "Category": a.category or "Uncategorized",
                     "In service": a.date_in_service, "Method": METHODS[a.method],
                     "Class": f"{a.recovery_years:g}-yr", "Business cost": round(business_cost(a), 2),
                     "Prior depreciation": r["Prior"], "Section 179": r["Section 179"], "Bonus": r["Bonus"],
                     "Regular": r["Regular"], "This year": r["Total"], "Accumulated": r["Accumulated"],
                     "Remaining basis": r["Remaining basis"]})
    return pd.DataFrame(rows, columns=cols)


def total_for_year(assets: list[Asset], year: int) -> float:
    return float(round(sum((year_row(a, year) or {"Total": 0.0})["Total"] for a in assets), 2))


def forecast(assets: list[Asset], year: int, years: int) -> pd.DataFrame:
    """Total deduction per category for `year` and the following years (assets still on the books)."""
    rows = []
    for y in range(year, year + years):
        for a in assets:
            r = year_row(a, y)
            if r and r["Total"]:
                rows.append({"Year": str(y), "Category": a.category or "Uncategorized", "Amount": r["Total"]})
    if not rows:
        return pd.DataFrame(columns=["Year", "Category", "Amount"])
    df = pd.DataFrame(rows).groupby(["Year", "Category"], as_index=False)["Amount"].sum()
    return df.round(2)


def dispositions(assets: list[Asset], year: int) -> pd.DataFrame:
    """Assets sold or retired in `year`, with gain or loss against adjusted basis."""
    rows = []
    for a in assets:
        if a.disposed_date and a.disposed_date.year == year:
            r = year_row(a, year)
            adjusted = business_cost(a) - r["Accumulated"]
            rows.append({"Asset": a.name, "Disposed": a.disposed_date, "Business cost": round(business_cost(a), 2),
                         "Depreciation taken": r["Accumulated"], "Adjusted basis": round(adjusted, 2),
                         "Sale price": a.sale_price, "Gain or loss": round(a.sale_price * a.business_use_pct / 100 - adjusted, 2)})
    return pd.DataFrame(rows, columns=["Asset", "Disposed", "Business cost", "Depreciation taken", "Adjusted basis",
                                       "Sale price", "Gain or loss"])


def capital_summary(assets: list[Asset], year: int) -> dict:
    """The year's capital activity and depreciation, split the way the executive summary shows it.

    purchased      full cost of assets placed in service this year (a capital outlay, not an expense)
    sold           sale price of assets sold or retired this year; gain_loss is that less their adjusted basis (cost less depreciation taken)
    carried_over   depreciation this year on assets placed in service in earlier years
    new            deductions this year on assets placed in service this year: Section 179, bonus and regular
    An asset bought and sold in the same year counts in both purchased and sold.
    """
    bought = [a for a in assets if a.date_in_service.year == year]
    rows = [(a, year_row(a, year)) for a in assets]
    carried = sum(r["Total"] for a, r in rows if r and a.date_in_service.year < year)
    new_rows = [r for a, r in rows if r and a.date_in_service.year == year]
    sold = dispositions(assets, year)
    return {
        "purchased": round(sum(a.cost for a in bought), 2), "purchased_count": len(bought),
        "sold": round(float(sold["Sale price"].sum()), 2), "sold_count": len(sold),
        "gain_loss": round(float(sold["Gain or loss"].sum()), 2),
        "adjusted_basis": round(float(sold["Adjusted basis"].sum()), 2),
        "carried_over": round(carried, 2),
        "new": round(sum(r["Total"] for r in new_rows), 2),
        "new_179": round(sum(r["Section 179"] for r in new_rows), 2),
        "new_bonus": round(sum(r["Bonus"] for r in new_rows), 2),
        "new_regular": round(sum(r["Regular"] for r in new_rows), 2),
        "total": round(carried + sum(r["Total"] for r in new_rows), 2),
        "unscheduled": [a.name for a in bought if a.method == "fully_depreciated"],
    }


def mid_quarter_test(assets: list[Asset], year: int) -> tuple[float, bool]:
    """The 40% test: share of the year's depreciable basis (not buildings, after Section 179) placed in service in
    the fourth quarter. Over 40% means every asset placed in service that year must use mid-quarter."""
    total = q4 = 0.0
    for a in assets:
        if a.date_in_service.year != year or a.method in ("building", "fully_depreciated"):
            continue
        basis = business_cost(a) - (business_cost(a) if a.method == "expensed" else min(a.section_179, business_cost(a)))
        total += basis
        if a.date_in_service.month >= 10:
            q4 += basis
    share = q4 / total if total else 0.0
    return round(share, 4), share > 0.40


def convention_problems(assets: list[Asset]) -> pd.DataFrame:
    """Years where the 40% rule applies but some MACRS assets are set to half-year (or the reverse)."""
    rows = []
    for y in sorted({a.date_in_service.year for a in assets}):
        share, applies = mid_quarter_test(assets, y)
        for a in assets:
            if a.date_in_service.year != y or a.method not in ("macrs_200", "macrs_150"):
                continue
            if applies and a.convention != "mid_quarter":
                rows.append({"Year": y, "Asset": a.name, "Q4 share": share, "Problem": "More than 40% was placed in service in the fourth quarter, so this asset must use mid-quarter."})
            elif not applies and a.convention == "mid_quarter":
                rows.append({"Year": y, "Asset": a.name, "Q4 share": share, "Problem": "Under the 40% test this asset can use half-year."})
    return pd.DataFrame(rows, columns=["Year", "Asset", "Q4 share", "Problem"])


# --------------------------------------------------------------------- storage
_SCHEMA = """
CREATE TABLE IF NOT EXISTS assets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, cost REAL NOT NULL, date_in_service TEXT NOT NULL,
  method TEXT NOT NULL, recovery_years REAL NOT NULL, convention TEXT NOT NULL,
  business_use_pct REAL NOT NULL DEFAULT 100, section_179 REAL NOT NULL DEFAULT 0, bonus_pct REAL NOT NULL DEFAULT 0,
  salvage REAL NOT NULL DEFAULT 0, account_guid TEXT NOT NULL DEFAULT '', account_code TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '', disposed_date TEXT, sale_price REAL NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, user TEXT NOT NULL, asset_id INTEGER, action TEXT NOT NULL, detail TEXT NOT NULL);
"""


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _from_row(r: sqlite3.Row) -> Asset:
    kw = {k: r[k] for k in EDITABLE}
    kw["date_in_service"] = date.fromisoformat(r["date_in_service"])
    kw["disposed_date"] = date.fromisoformat(r["disposed_date"]) if r["disposed_date"] else None
    return Asset(id=r["id"], **kw)


class DepreciationStore:
    """The register. Every value reaches SQL as a bound parameter; every change is recorded in `changes`."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        new = not self.path.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con:
            con.executescript(_SCHEMA)
            con.commit()
        if new:
            os.chmod(self.path, 0o600)       # owner read/write only

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def version(self) -> float:
        """Changes whenever the register is edited (used to refresh cached reports)."""
        try:
            return max(os.path.getmtime(self.path), os.path.getmtime(f"{self.path}-wal") if os.path.exists(f"{self.path}-wal") else 0)
        except OSError:
            return 0.0

    def assets(self) -> list[Asset]:
        with closing(self._connect()) as con:
            return [_from_row(r) for r in con.execute("SELECT * FROM assets ORDER BY date_in_service, name")]

    def get(self, asset_id: int) -> Asset | None:
        with closing(self._connect()) as con:
            r = con.execute("SELECT * FROM assets WHERE id = ?", (int(asset_id),)).fetchone()
        return _from_row(r) if r else None

    def _log(self, con, user: str, asset_id, action: str, detail: str) -> None:
        con.execute("INSERT INTO changes(at, user, asset_id, action, detail) VALUES (?,?,?,?,?)",
                    (datetime.now().isoformat(timespec="seconds"), user, asset_id, action, detail))
        log.info("user=%s depreciation action=%s asset=%s", user, action, asset_id)

    def _values(self, a: Asset) -> list:
        vals = []
        for k in EDITABLE:
            v = getattr(a, k)
            vals.append(_iso(v) if k in ("date_in_service", "disposed_date") else v)
        return vals

    def add(self, a: Asset, user: str) -> int:
        problems = validate(a)
        if problems:
            raise ValueError(" ".join(problems))
        now = datetime.now().isoformat(timespec="seconds")
        cols = ",".join(EDITABLE)
        with closing(self._connect()) as con:
            cur = con.execute(f"INSERT INTO assets({cols}, created_at, updated_at) VALUES ({','.join('?' * len(EDITABLE))}, ?, ?)",
                              self._values(a) + [now, now])
            self._log(con, user, cur.lastrowid, "add", f"{a.name} cost {a.cost:.2f}")
            con.commit()
            return int(cur.lastrowid)

    def update(self, a: Asset, user: str) -> None:
        if a.id is None:
            raise ValueError("This asset has not been saved yet.")
        problems = validate(a)
        if problems:
            raise ValueError(" ".join(problems))
        old = self.get(a.id)
        if old is None:
            raise ValueError("That asset no longer exists.")
        changed = [k for k in EDITABLE if getattr(old, k) != getattr(a, k)]
        sets = ", ".join(f"{k} = ?" for k in EDITABLE)
        with closing(self._connect()) as con:
            con.execute(f"UPDATE assets SET {sets}, updated_at = ? WHERE id = ?",
                        self._values(a) + [datetime.now().isoformat(timespec="seconds"), a.id])
            self._log(con, user, a.id, "update", "changed: " + (", ".join(changed) or "nothing"))
            con.commit()

    def delete(self, asset_id: int, user: str) -> None:
        old = self.get(asset_id)
        with closing(self._connect()) as con:
            con.execute("DELETE FROM assets WHERE id = ?", (int(asset_id),))
            self._log(con, user, int(asset_id), "delete", old.name if old else "")
            con.commit()

    def history(self, limit: int = 200) -> pd.DataFrame:
        with closing(self._connect()) as con:
            rows = con.execute("SELECT at, user, asset_id, action, detail FROM changes ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return pd.DataFrame([dict(r) for r in rows], columns=["at", "user", "asset_id", "action", "detail"])
