"""Employee payroll from quarterly vouchers: wages, withholding, payments.

A voucher is an invoice lodged against an employee. Its lines are wages and the different kinds of
withholding. Lines are told apart by account code, account name and line description, using ordered rules from
settings (first match wins). A line that matches none is "Unclassified" and is always shown, never dropped.

Withholding is reported as a positive amount whether it was entered as a negative line (reducing what is owed
to the employee) or as a positive line to a liability account. Two lines of the same kind on one voucher are
netted first, so a correction does not count as extra withholding.
"""
from __future__ import annotations

import re
from typing import Sequence

import pandas as pd

WAGES = "Wages"
UNCLASSIFIED = "Unclassified"
WITHHOLDING = ("Social Security", "Medicare", "FICA (combined)", "Federal withholding", "State withholding", "Other deductions")
CATEGORIES = (WAGES, *WITHHOLDING, UNCLASSIFIED)

# (category, regular expression) matched, case-insensitively, against "code name description"
DEFAULT_RULES: tuple[tuple[str, str], ...] = (
    ("Social Security", r"\b54\d*s\b|social security|\bfica\s*ss\b|oasdi"),
    ("Medicare", r"\b54\d*m\b|medicare"),
    ("FICA (combined)", r"\bfica\b"),
    ("Federal withholding", r"federal|\bfed\b|\bfit\b|income tax"),
    ("State withholding", r"\bstate\b|\bsit\b"),
    ("Other deductions", r"withh|deduct|garnish|advance|benefit|insurance"),
    (WAGES, r"\b54\d*\b|wage|salary|payroll|\bpay\b"),
)


def classify(lines: pd.DataFrame, rules: Sequence[tuple[str, str]] = DEFAULT_RULES) -> pd.DataFrame:
    """Add a `category` column: the first rule whose pattern matches the line's account and description."""
    out = lines.copy()
    text = (out["account_code"].fillna("").astype(str) + " " + out["account_name"].fillna("").astype(str) + " "
            + out["description"].fillna("").astype(str)).str.lower()
    out["category"] = UNCLASSIFIED
    open_ = pd.Series(True, index=out.index)
    for category, pattern in rules:
        hit = open_ & text.str.contains(re.compile(pattern, re.I), na=False)
        out.loc[hit, "category"] = category
        open_ &= ~hit
    return out


def voucher_amounts(lines: pd.DataFrame) -> pd.DataFrame:
    """One row per voucher and category, with withholding made positive (net of corrections on the voucher)."""
    g = lines.groupby(["inv_guid", "category"], as_index=False)["amt"].sum()
    withheld = g["category"].isin(WITHHOLDING)
    g.loc[withheld, "amt"] = g.loc[withheld, "amt"].abs()
    return g


def vouchers(lines: pd.DataFrame, payments: pd.DataFrame) -> pd.DataFrame:
    """One row per voucher: wages, withheld, net pay, what the books say is payable, what has been paid."""
    if lines.empty:
        return pd.DataFrame(columns=["Voucher", "Employee", "Date", "Wages", "Withheld", "Net pay", "Payable", "Paid", "Balance", "Status"])
    amounts = voucher_amounts(lines).pivot_table(index="inv_guid", columns="category", values="amt", aggfunc="sum", fill_value=0.0)
    for c in CATEGORIES:
        if c not in amounts:
            amounts[c] = 0.0
    head = lines.groupby("inv_guid").agg(inv_id=("inv_id", "first"), emp_id=("emp_id", "first"), emp_name=("emp_name", "first"),
                                         date_posted=("date_posted", "first"), payable=("amt", "sum")).join(amounts)
    paid = payments.groupby("inv_guid")["amt"].sum() if not payments.empty else pd.Series(dtype=float)
    head["paid"] = paid.reindex(head.index).fillna(0.0)
    head["withheld"] = head[list(WITHHOLDING)].sum(axis=1)
    head["net"] = head[WAGES] - head["withheld"]
    head["balance"] = (head["payable"] - head["paid"]).round(2)
    status = pd.Series("Paid", index=head.index)
    status[head["paid"].abs() < 0.005] = "Unpaid"
    status[(head["paid"].abs() >= 0.005) & (head["balance"].abs() > 0.01)] = "Part paid"
    status[head["date_posted"].isna()] = "Draft (not posted)"
    out = pd.DataFrame({"Voucher": head["inv_id"], "Employee": head["emp_name"].fillna(""), "Date": head["date_posted"].dt.date,
                        "Wages": head[WAGES].round(2), "Withheld": head["withheld"].round(2), "Net pay": head["net"].round(2),
                        "Payable": head["payable"].round(2), "Paid": head["paid"].round(2), "Balance": head["balance"],
                        "Status": status})
    out["_guid"] = out.index
    return out.sort_values(["Date", "Employee", "Voucher"], na_position="last").reset_index(drop=True)


def events(lines: pd.DataFrame, payments: pd.DataFrame, basis: str) -> pd.DataFrame:
    """Voucher amounts placed on a date, by category: columns inv_guid, emp_id, emp_name, category, date, amt.

    basis "posted": each voucher counts on the date it was posted (drafts are left out).
    basis "paid":   each payment brings in its share of the voucher (payment / payable), on the payment date, so
                    a quarter's voucher paid in January counts in January and an unpaid voucher not at all.
    """
    cols = ["inv_guid", "emp_id", "emp_name", "category", "date", "amt"]
    if lines.empty:
        return pd.DataFrame(columns=cols)
    amounts = voucher_amounts(lines)
    who = lines.groupby("inv_guid").agg(emp_id=("emp_id", "first"), emp_name=("emp_name", "first"),
                                        date_posted=("date_posted", "first"), payable=("amt", "sum"))
    base = amounts.join(who, on="inv_guid")
    if basis == "paid":
        if payments.empty:
            return pd.DataFrame(columns=cols)
        pay = payments[["inv_guid", "post_date", "amt"]].rename(columns={"post_date": "date", "amt": "paid"})
        m = base.merge(pay, on="inv_guid")
        share = (m["paid"] / m["payable"].where(m["payable"].abs() > 0.005)).fillna(0.0)
        m["amt"] = m["amt"] * share
        return m[cols]
    posted = base[base["date_posted"].notna()].copy()
    posted["date"] = posted["date_posted"]
    return posted[cols]


def employee_totals(ev: pd.DataFrame, addresses: pd.DataFrame, year: int) -> pd.DataFrame:
    """One row per employee for the year, with a Total row."""
    y = ev[ev["date"].dt.year == year]
    if y.empty:
        return pd.DataFrame()
    p = y.pivot_table(index=["emp_id", "emp_name"], columns="category", values="amt", aggfunc="sum", fill_value=0.0)
    for c in CATEGORIES:
        if c not in p:
            p[c] = 0.0
    p = p.reset_index()
    p["Withheld"] = p[list(WITHHOLDING)].sum(axis=1)
    p["Net pay"] = p[WAGES] - p["Withheld"]
    p = p.merge(addresses, on="emp_id", how="left")
    show = [c for c in WITHHOLDING + (UNCLASSIFIED,) if p[c].abs().sum() > 0.005]
    out = p.rename(columns={"emp_id": "ID", "emp_name": "Employee", "address": "Address"})[
        ["Employee", "ID", "Address", WAGES, *show, "Withheld", "Net pay"]].round(2)
    out = out.sort_values("Employee").reset_index(drop=True)
    total = {"Employee": "Total", "ID": "", "Address": ""}
    total.update({c: round(float(out[c].sum()), 2) for c in out.columns if c not in total})
    return pd.concat([out, pd.DataFrame([total])], ignore_index=True)


def by_quarter(ev: pd.DataFrame, year: int) -> pd.DataFrame:
    y = ev[ev["date"].dt.year == year].copy()
    if y.empty:
        return pd.DataFrame()
    y["Quarter"] = "Q" + y["date"].dt.quarter.astype(str)
    p = y.pivot_table(index="Quarter", columns="category", values="amt", aggfunc="sum", fill_value=0.0)
    for c in CATEGORIES:
        if c not in p:
            p[c] = 0.0
    p["Withheld"] = p[list(WITHHOLDING)].sum(axis=1)
    p["Net pay"] = p[WAGES] - p["Withheld"]
    show = [c for c in WITHHOLDING + (UNCLASSIFIED,) if p[c].abs().sum() > 0.005]
    out = p.reset_index()[["Quarter", WAGES, *show, "Withheld", "Net pay"]].round(2)
    total = {"Quarter": "Total", **{c: round(float(out[c].sum()), 2) for c in out.columns if c != "Quarter"}}
    return pd.concat([out, pd.DataFrame([total])], ignore_index=True)


def classification_table(lines: pd.DataFrame) -> pd.DataFrame:
    """How each kind of voucher line was read, so a wrong rule is easy to spot."""
    if lines.empty:
        return pd.DataFrame(columns=["Category", "Account", "Description", "Lines", "Amount"])
    g = (lines.assign(Account=(lines["account_code"].fillna("").astype(str) + " " + lines["account_name"].fillna("").astype(str)).str.strip(),
                      Description=lines["description"].fillna("").astype(str))
         .groupby(["category", "Account", "Description"], as_index=False).agg(Lines=("amt", "size"), Amount=("amt", "sum")))
    order = {c: i for i, c in enumerate(CATEGORIES)}
    g = g.sort_values(["category", "Account", "Description"], key=lambda s: s.map(order) if s.name == "category" else s)
    return g.rename(columns={"category": "Category"}).reset_index(drop=True).round({"Amount": 2})


# ------------------------------------------------------------ deposits invoiced to the IRS
def deposit_type(code: str, name: str, description: str) -> str:
    """What a deposit line pays, from its payroll account: 545s Social Security, 545m Medicare, the base account federal income tax."""
    text = f"{code} {name} {description}".lower()
    if re.search(r"\b54\d*s\b|social security", text):
        return "Social Security"
    if re.search(r"\b54\d*m\b|medicare", text):
        return "Medicare"
    if re.search(r"\bfica\b", text):
        return "FICA (combined)"
    return "Federal income tax / other"


def employee_of(parent_accounts: str, name: str) -> str:
    """The employee a payroll account belongs to: 'Payroll - Name' is the account itself or one of its parents."""
    for part in [name] + [p for p in str(parent_accounts or "").split(">")]:
        m = re.match(r"^\s*Payroll\s*-\s*(.+?)\s*$", str(part))
        if m:
            return m.group(1)
    return "(not under an employee account)"


def irs_deposits(bills: pd.DataFrame, accounts: pd.DataFrame, year: int, vendor_patterns: Sequence[str],
                 payroll_prefixes: Sequence[str], excluded_codes: Sequence[str] = ()) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(deposit lines, other lines) from posted bills to the IRS in `year`.

    A line is a deposit when it is booked to an employee payroll account (code starting with a payroll prefix). Lines to
    anything else on the same bill come back in the second frame so they can be shown, not counted. Lines booked to the old
    catch-all deposit accounts are left to that account's own query, so nothing is counted twice.
    """
    cols = ["inv_id", "date", "vendor", "employee", "type", "account", "description", "amt"]
    empty = pd.DataFrame(columns=cols)
    if bills.empty:
        return empty, empty
    pats = [re.compile(p, re.I) for p in vendor_patterns]
    vendor = bills["vendor_name"].fillna("").astype(str)
    mine = bills[vendor.map(lambda v: any(p.search(v) for p in pats)) & (bills["date_posted"].dt.year == year)].copy()
    if mine.empty:
        return empty, empty
    code = mine["account_code"].fillna("").astype(str)
    old = code.isin(list(excluded_codes))
    is_deposit = code.str.startswith(tuple(payroll_prefixes)) & ~old
    parents = accounts["parent_accounts"] if "parent_accounts" in accounts else pd.Series(dtype=str)
    mine["parents"] = mine["account_guid"].map(parents).fillna("")
    out = pd.DataFrame({
        "inv_id": mine["inv_id"], "date": mine["date_posted"].dt.date, "vendor": mine["vendor_name"],
        "employee": [employee_of(p, n) for p, n in zip(mine["parents"], mine["account_name"].fillna(""))],
        "type": [deposit_type(c, n, d) for c, n, d in zip(code, mine["account_name"].fillna(""), mine["description"].fillna(""))],
        "account": (code + " " + mine["account_name"].fillna("").astype(str)).str.strip(),
        "description": mine["description"].fillna(""), "amt": mine["amt"].astype(float)})
    return (out[is_deposit.values].sort_values(["employee", "date", "inv_id"]).reset_index(drop=True),
            out[(~is_deposit & ~old).values].reset_index(drop=True))


def deposits_by_employee(deposits: pd.DataFrame) -> pd.DataFrame:
    """One row per employee: each kind of deposit and the total, with a Total row."""
    if deposits.empty:
        return pd.DataFrame()
    p = deposits.pivot_table(index="employee", columns="type", values="amt", aggfunc="sum", fill_value=0.0)
    kinds = [c for c in ("Social Security", "Medicare", "FICA (combined)", "Federal income tax / other") if c in p]
    p = p[kinds]
    p["Total deposited"] = p.sum(axis=1)
    out = p.reset_index().rename(columns={"employee": "Employee"}).round(2).sort_values("Employee").reset_index(drop=True)
    total = {"Employee": "Total", **{c: round(float(out[c].sum()), 2) for c in out.columns if c != "Employee"}}
    return pd.concat([out, pd.DataFrame([total])], ignore_index=True)
