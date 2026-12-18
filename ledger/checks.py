"""Data validation: things that quietly make a report wrong, found before you trust the numbers.

Each check returns a Check with a status:
  Fail    the numbers in some report are almost certainly wrong
  Review  something looks off and deserves a look
  Info    worth knowing, often perfectly normal
  Pass    nothing found
Every check is read-only and runs on its own, so one failing to run never hides the others.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from ledger.books import Books

STATUS_ORDER = {"Fail": 0, "Review": 1, "Info": 2, "Pass": 3}
TOLERANCE = 0.01


@dataclass
class Check:
    name: str
    status: str
    items: int
    meaning: str
    detail: pd.DataFrame | None = None


def _found(name: str, rows: pd.DataFrame, status: str, ok: str, problem: str) -> Check:
    if rows is None or rows.empty:
        return Check(name, "Pass", 0, ok)
    return Check(name, status, len(rows), problem, rows.reset_index(drop=True))


def _day(series: pd.Series) -> pd.Series:
    return series.dt.date


# ------------------------------------------------------------------ the checks
def cash_reconciliation(b: Books, year: int) -> Check:
    name = "Cash reconciles to the books"
    ok, table = b.sanity_check(year)
    if ok:
        return Check(name, "Pass", 0, "Cash-basis activity plus last year's balances equals the cash balances in the book.")
    difference = float(table.iloc[-1, 1])
    ex = b.excluded_transactions(year)
    harvest = float(ex["Harvest income posted to grain inventory"]["Amount"].sum())
    market = float(ex["Market depreciation on sold equipment"]["Amount"].sum())
    rows = [("Cash activity on harvest income accounts (left out on purpose)", harvest)]
    if abs(market) > 0:
        rows.append(("Market depreciation on sold equipment (left out on purpose)", market))
    rows.append(("Difference not explained", difference + harvest + market))
    shown = pd.concat([table, pd.DataFrame(rows, columns=table.columns)], ignore_index=True)
    if abs(difference + harvest + market) < TOLERANCE:
        extra = (f" and the market-depreciation entries on sold equipment ({', '.join(b.s.market_depreciation_codes)}), which are a non-cash write-off"
                 if abs(market) > 0 else "")
        return Check(name, "Review", 1, "The whole difference is cash received or paid through harvest income accounts "
                     f"({', '.join(b.s.harvest_income_codes)}), which the cash-basis reports leave out because harvest is recorded in "
                     f"grain inventory{extra}. See Excluded transactions. If those entries belong in cash-basis income, they need a different account.", shown)
    return Check(name, "Fail", 1, "Cash-basis activity does not add up to the cash balances in the book, even after allowing for harvest "
                 "income accounts. Look for a transaction dated in the wrong year, an unposted invoice, or an entry in Excluded transactions "
                 "that should not be there.", shown)


def counted_once(b: Books, year: int) -> Check:
    """A transaction touching two or more cash-type accounts lists each income or expense line once per cash
    account. The cash-basis reports keep only the first, so every line counts once. This lists those entries
    (so you can see them) and fails if any line were ever counted more than once."""
    name = "Each entry is counted once"
    farm = b.farm_cash_transactions(year)
    if farm.duplicated("split_guid").any():
        again = farm[farm.duplicated("split_guid", keep=False)]
        rows = pd.DataFrame({"Date": _day(again["post_date"]), "Description": again["description"],
                             "Account": again["account_name"], "Amount": again["amt"]})
        return Check(name, "Fail", len(again), "Some entries are counted more than once in the cash-basis reports.", rows)
    repeated = b._cleaned_with_repeats(year)
    repeated = repeated[repeated.duplicated("split_guid", keep=False)]
    repeated = repeated[~repeated["account_code"].astype("string").isin(list(b.s.harvest_income_codes))]
    if repeated.empty:
        return Check(name, "Pass", 0, "No transaction touches more than one cash account, so every entry is naturally counted once.")
    grouped = repeated.groupby("split_guid", sort=False)
    rows = pd.DataFrame({"Date": grouped["post_date"].first().dt.date, "Description": grouped["description"].first(),
                         "Account": grouped["account_name"].first(), "Amount": grouped["amt"].first(),
                         "Cash accounts": grouped.size()}).sort_values("Date").reset_index(drop=True)
    return Check(name, "Info", len(rows), "These entries touch two or more cash accounts (for example checking plus a card). "
                 "Each is counted once in the cash-basis reports; the repeats are listed under Excluded transactions.", rows)


def transactions_balance(b: Books, year: int) -> Check:
    df = b.unbalanced_transactions()
    rows = pd.DataFrame({"Date": _day(df["post_date"]), "Description": df["description"], "Out of balance by": df["imbalance"]})
    return _found("Every transaction balances", rows, "Fail", "All transactions add up to zero.",
                  "These transactions do not add up to zero, so account balances and reports built from them will be off.")


def no_imbalance_accounts(b: Books, year: int) -> Check:
    df = b.imbalance_accounts()
    rows = df.rename(columns={"account": "Account", "account_type": "Type", "splits": "Entries", "balance": "Balance"})
    rows = rows[rows["Balance"].abs() > 0.005] if len(rows) else rows
    return _found("No entries parked in Imbalance or Orphan accounts", rows, "Review", "Nothing is parked in Imbalance or Orphan accounts.",
                  "GnuCash parked entries it could not place in these accounts. Move them to the right accounts.")


def readable_dates(b: Books, year: int) -> Check:
    df = b.transaction_dates()
    bad = df[df["date"].isna()]
    rows = pd.DataFrame({"Date as stored": bad["post_date"].astype("string"), "Description": bad["description"]})
    return _found("Every posting date is readable", rows, "Fail", "All posting dates can be read.",
                  "These dates cannot be read, so the transactions fall outside every year-based report.")


def plausible_dates(b: Books, year: int) -> Check:
    df = b.transaction_dates().dropna(subset=["date"])
    odd = df[(df["date"] > pd.Timestamp(date.today() + timedelta(days=31))) | (df["date"] < pd.Timestamp(2000, 1, 1))]
    rows = pd.DataFrame({"Date": _day(odd["date"]), "Description": odd["description"]}).sort_values("Date")
    return _found("Dates are plausible", rows, "Review", "No transactions dated far in the future or before 2000.",
                  "These dates look like typos (a wrong year is the usual cause), so they land in a year you did not mean.")


def accounts_have_codes(b: Books, year: int) -> Check:
    tx = b.farm_cash_transactions(year)
    tx = tx[tx["account_type"].isin(["INCOME", "EXPENSE", "NF EXPENSE"]) &
            (tx["account_code"].astype("string").fillna("").str.strip() == "")]
    rows = (tx.groupby("account_name", as_index=False).agg(Entries=("amt", "size"), Amount=("amt", "sum"))
            .rename(columns={"account_name": "Account"}))
    return _found("Income and expense accounts have codes", rows, "Review", "Every income and expense account with activity has a code.",
                  "These accounts have activity but no account code, so they group together under a blank code and miss "
                  "the code-based rules (inventory, prepaid, non-farm).")


def possible_duplicates(b: Books, year: int) -> Check:
    tx = b.farm_cash_transactions(year).drop_duplicates("split_guid")      # a split listed once per cash account is not a duplicate entry
    tx = tx[tx["amt"].abs() > 0.005].assign(Date=lambda d: _day(d["post_date"]))
    dup = (tx.groupby(["Date", "description", "account_name", "amt"], as_index=False).size()
           .query("size > 1").rename(columns={"description": "Description", "account_name": "Account", "amt": "Amount", "size": "Times"}))
    return _found("No likely duplicate entries", dup.sort_values("Date"), "Review", "No identical entries on the same day.",
                  "Same date, description, account and amount more than once. Often a double entry; sometimes two real purchases.")


def invoices_posted(b: Books, year: int) -> Check:
    inv = b.invoices(0)
    unposted = inv[inv["date_posted"].isna()]
    rows = (unposted.groupby(["inv_type", "inv_id", "org_name", "operation"], as_index=False)["amt"].sum()
            .rename(columns={"inv_type": "Type", "inv_id": "Number", "org_name": "Owner", "operation": "Field", "amt": "Amount"}))
    return _found("Every invoice and bill is posted", rows, "Review", "All invoices and bills are posted.",
                  "These were never posted, so they have no date and appear in no year-based report (rent, harvest and leases included).")


def balance_signs(b: Books, year: int) -> Check:
    detail = b.balance_sheet_accounts(year)
    body = detail[~detail["Category"].str.startswith("Total")]
    odd = pd.concat([
        body[(body["Category"] == "Cash") & (body["Balance"] < -0.005)].assign(Why="Negative cash, card or receivable balance"),
        body[(body["Category"] == "Liabilities") & (body["Balance"] > 0.005)].assign(Why="Liability with a positive balance (overpaid?)"),
    ])
    rows = odd[["Category", "Account", "Balance", "Why"]] if len(odd) else odd
    return _found("Year-end balances have the expected sign", rows, "Review", "Cash is positive and liabilities are owed at year-end.",
                  "These balances have an unusual sign at year-end. Check for a missing deposit or a payment posted to the wrong account.")


def grain_not_negative(b: Books, year: int) -> Check:
    grain = b.grain_account_values(year)
    grain = grain[grain["qty"] < -0.005]
    names = b.accounts()["name"]
    rows = pd.DataFrame({"Account": grain["account_guid"].map(names), "Bushels": grain["qty"]})
    return _found("Grain on hand is not negative", rows, "Review", "No grain account has a negative bushel count.",
                  "More grain was sold or delivered than was ever put in, so inventory value is understated.")


def reports_agree(b: Books, year: int) -> Check:
    farm = b.farm_cash_transactions(year)["amt"].sum()
    by_account = b.summary_by_account(year)["Amount"].sum()
    by_finpack = b.summary_by_finpack_account(year)["Amount"].sum()
    sheet = b.balance_sheet_accounts(year).set_index("Category")["Balance"]["Total all categories"]
    summary = b.balance_sheet(year)["amt"].sum()
    rows = pd.DataFrame([("Farm cash transactions", farm), ("Summary by account", by_account), ("Summary by finpack category", by_finpack),
                         ("Balance sheet: account balances", sheet), ("Balance sheet: summary", summary)], columns=["Report", "Total"])
    cash_ok = max(abs(farm - by_account), abs(by_account - by_finpack)) < TOLERANCE
    sheet_ok = abs(sheet - summary) < TOLERANCE
    if cash_ok and sheet_ok:
        return Check("Reports agree with each other", "Pass", 0, "The cash-basis summaries and the balance sheet tie out to each other.")
    return Check("Reports agree with each other", "Fail", 1, "Two reports that should show the same total do not. See the totals below.", rows)


def lease_setup(b: Books, year: int) -> Check:
    name = "Lease setup is complete"
    rented, (terms, toml_warnings) = b.rented_acres(year), b.lease_terms(year)
    production = b.production(year)
    field_names = b.invoices(year).drop_duplicates("operation_id").set_index("operation_id")["operation"]
    issues: list[tuple[str, str, str, str, str]] = []      # (kind, issue, field, crop, owner)

    have = set(zip(terms["operation_id"], terms["crop"]))
    rent = set(zip(rented["operation_id"], rented["crop"]))
    for r in rented.itertuples():
        if (r.operation_id, r.crop) not in have:
            issues.append(("info", "Rent paid but no flexible-lease terms (fine for fixed-rent leases)", r.operation, r.crop, r.org_name))
    for r in terms.itertuples():
        if (r.operation_id, r.crop) not in rent:
            issues.append(("review", "Lease terms but no base-rent bill this year", field_names.get(r.operation_id, r.operation_id), r.crop, ""))
    for r in production[production["acres"].isna()].itertuples():
        issues.append(("review", "Harvest recorded but no rented acres (yield cannot be calculated)", r.operation, r.crop, ""))
    bids = b.commodity_bids(year, how="mean")
    for crop in sorted(set(rented["crop"]) | set(production["crop"])):
        if not bids["crop"].str.contains(crop, case=False, regex=False).any():
            issues.append(("review", f"No bid prices recorded in {year}", "", crop, ""))
    for text in toml_warnings:
        issues.append(("review", text, "", "", ""))

    if not issues:
        return Check(name, "Pass", 0, "Every rented field has lease terms, acres and prices.")
    rows = pd.DataFrame([i[1:] for i in issues], columns=["Issue", "Field", "Crop", "Owner"])
    status = "Review" if any(i[0] == "review" for i in issues) else "Info"
    return Check(name, status, len(rows), "Gaps that leave a field out of the flexible lease calculation or blank its bonus.", rows)


def vendors_1099_have_addresses(b: Books, year: int) -> Check:
    rows = b.vendors_missing_1099_address().rename(columns={"name": "Vendor", "id": "Vendor ID"})
    return _found("1099 vendors have an address", rows, "Review", "Every vendor flagged for 1099 has a street address.",
                  "These vendors are flagged for 1099 but have no street address on file.")


def templates_ignored(b: Books, year: int) -> Check:
    t = b.template_splits()
    if t.empty:
        return Check("Scheduled-transaction templates", "Pass", 0, "No scheduled-transaction template entries found.")
    rows = pd.DataFrame({"Entries": [len(t)], "Amount (net)": [t["amount"].sum()]})
    return Check("Scheduled-transaction templates", "Info", len(t), "GnuCash scheduled-transaction templates exist. They are ignored "
                 "because they are not real money.", rows)


def journal_entries_outside_reports(b: Books, year: int) -> Check:
    df = b.transactions_without_cash(year)
    rows = pd.DataFrame({"Date": _day(df["post_date"]), "Description": df["description"], "Accounts": df["accounts"], "Amount": df["amount"]})
    return _found("Entries outside the cash-basis reports", rows, "Info", "Every transaction touches a cash account.",
                  "These touch no bank, cash, card, A/R or A/P account, so cash-basis reports never see them. Usually depreciation "
                  "or adjustments; see Excluded transactions.")


ALL_CHECKS = [cash_reconciliation, counted_once, reports_agree, transactions_balance, no_imbalance_accounts, readable_dates, plausible_dates,
              invoices_posted, accounts_have_codes, possible_duplicates, balance_signs, grain_not_negative, lease_setup,
              vendors_1099_have_addresses, journal_entries_outside_reports, templates_ignored]


def run_checks(books: Books, year: int) -> list[Check]:
    """Run every check, worst first. A check that cannot run is reported, not allowed to stop the rest."""
    results = []
    for check in ALL_CHECKS:
        try:
            results.append(check(books, year))
        except Exception as exc:       # noqa: BLE001 - one broken check must not hide the others
            name = check.__name__.replace("_", " ").capitalize()
            results.append(Check(name, "Review", 0, f"This check could not run ({type(exc).__name__}: {exc})."))
    return sorted(results, key=lambda c: STATUS_ORDER[c.status])     # stable: keeps the defined order within a status
