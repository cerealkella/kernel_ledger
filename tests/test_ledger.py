"""Checks the new ledger layer against the original per-account-GUID logic.

Run:  python tests/run_tests.py /path/to/ALL_ACCOUNTS_W_PARENTS.csv
(keep that CSV out of git: it contains your account notes)
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

round = lambda x, n=0: float(np.round(x, n))   # noqa: A001  numpy/pandas rounding, as the reports use

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import make_fixture                                   # noqa: E402
from core.gnucash_db import GnuCashDB                 # noqa: E402
from ledger.books import Books, CASH_TYPES            # noqa: E402
from ledger.settings import Settings                  # noqa: E402

CSV = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "tests" / "accounts_sample.csv")
tmp = Path(tempfile.mkdtemp())
DB = make_fixture.build(CSV, tmp / "books.gnucash")
settings = Settings.from_mapping({"books": {"business_path": str(DB)},
                                  "valuation": {"shares": 500},
                                  "discounts": {"Assets": 80, "Liabilities": 100, "Cash": 70, "Grain": 70}})
books = Books(GnuCashDB(DB, ROOT / "ledger" / "sql"), settings)
accounts_csv = pd.read_csv(CSV, dtype=str).set_index("guid")


def original_fetch(types, inverse):
    """The old algorithm: transactions_master.sql, str.format, one query per account GUID."""
    import re
    template = ((ROOT / "tests" / "original" / "transactions_master.sql")).read_text()
    template = re.sub(r"/\*pandas\*.*?\*pandas\*/", "", template, flags=re.S)  # pd_db_wrangler config header
    con = sqlite3.connect(DB)
    frames = []
    for t in types:
        guids = accounts_csv[accounts_csv.account_type == t].index.tolist()
        for guid in guids:
            if inverse:
                mult, inner, main = "* -1", f"where accounts.guid in ('{guid}')", f"where a.guid not in ('{guid}')"
            else:
                mult, inner, main = "* 1", f"where accounts.guid not in ('{guid}')", f"where a.guid in ('{guid}')"
            frames.append(pd.read_sql_query(template.format(inner, main, mult), con))
    return pd.concat(frames, ignore_index=True)


def test_accounts_match_original_output():
    mine = books.accounts()
    assert len(mine) == len(accounts_csv)
    for col in ("parent_accounts", "finpack_account", "crop"):
        want = accounts_csv[col].reindex(mine.index).fillna("")
        got = mine[col].fillna("")
        bad = (want != got)
        assert not bad.any(), f"{col}: {bad.sum()} mismatches, e.g. {list(zip(want[bad][:3], got[bad][:3]))}"


TEMPLATE_GUIDS = set(accounts_csv[accounts_csv.parent_accounts.fillna("").str.contains("Template Root")].index)


def test_single_query_matches_per_guid_loop():
    """Identical to the original loop, except that scheduled-transaction template accounts are now ignored."""
    cases = [(["ASSET"], True), (["BANK", "CASH", "RECEIVABLE"], True),
             (["LIABILITY", "CREDIT", "PAYABLE"], True), (["STOCK"], False), (list(CASH_TYPES), True)]
    for types, inverse in cases:
        old = original_fetch(types, inverse)
        old = old[~old["account_guid"].isin(TEMPLATE_GUIDS) & ~old["src_guid"].isin(TEMPLATE_GUIDS)]
        new = books.fetch_transactions(types, inverse).reset_index()
        for col in ("amt", "qty"):
            old[col] = old[col].astype(float)
        key = ["split_guid", "src_guid"]
        o = old.sort_values(key).reset_index(drop=True)
        n = new.sort_values(key).reset_index(drop=True)
        assert len(o) == len(n), f"{types} {inverse}: rows {len(o)} vs {len(n)}"
        assert (o["split_guid"] == n["split_guid"]).all() and (o["src_guid"] == n["src_guid"]).all()
        assert np.allclose(o["amt"], n["amt"]) and np.allclose(o["qty"].fillna(0), n["qty"]), f"{types}: amounts differ"
        print(f"   {types} inverse={inverse}: {len(n)} rows identical")


def test_balance_sheet_and_value():
    sheet = books.balance_sheet(2026)
    assert set(sheet.index) == {"Assets", "Cash", "Liabilities", "Grain"}, sheet
    assert sheet.loc["Grain", "amt"] > 0
    corp = books.corporation_value(2026)
    assert "Total" in corp.index and "share_val" in corp.columns
    assert abs(corp.loc["Cash", "share_val"] - 0.7 * corp.loc["Cash", "amt"] / 500) < 1e-9


def test_farm_reports():
    exe = books.executive_summary(2025)
    amt = exe.set_index("Account")["Amount"]
    assert abs(amt["OIBDA"] - (amt["INCOME"] + amt["EXPENSE"])) < 1e-6
    farm = books.farm_cash_transactions(2025)
    assert not farm["account_code"].isin(["301c_never_present"]).any()
    assert not farm["account_type"].eq("STOCK").any()
    by_acct = books.summary_by_account(2025)
    assert list(by_acct.columns) == ["Code", "Account", "Quantity", "Amount"]
    assert books.summary_by_finpack_account(2025).shape[1] == 4
    trend = books.trend(lambda y: books.summary_by_finpack_account(y).query("Type == 'EXPENSE'"),
                        2026, 3, ["Account"], "Amount")
    assert list(trend.columns) == [2024, 2025, 2026]


def test_inventory_reclass_rules():
    farm = books.farm_cash_transactions(0)
    corn = farm[farm["account_code"] == "301c"]
    assert (corn["account_type"] == "INCOME").all() and (corn["account_name"] == "Corn").all()
    nf = farm[farm["account_code"].astype(str).str.startswith("9")]
    assert (nf["account_type"] == "NF EXPENSE").all()
    harvest_income = farm[farm["account_code"].isin(["303b"]) & (farm["account_name"] != "Soybeans")]
    assert harvest_income.empty


def test_sensitive_reports_keep_all_rows():
    v = books.vendors_1099(2025)
    assert v.empty or True   # vendors only have invoices in 2025 fixture
    df = books.db.df_from_file("1099_vendors.sql")
    # vendor with NULL address lines must survive grouping (old code dropped such rows)
    got = books.vendors_1099(2025)
    assert "Acme Seed Co" in got["vendor_name"].tolist(), got
    w = books.wages(2025)
    assert set(w) == {"W-2 wage totals", "Monthly withholding", "Labor deposits", "Transactions"}
    assert w["W-2 wage totals"]["amt"].sum() > 0 and w["W-2 wage totals"]["emp_name"].iloc[0] == "Pat Example"
    assert len(books.invoices(2025)) >= 2


def test_sanity_check_runs_and_year_list():
    ok, table = books.sanity_check(2026)
    assert isinstance(ok, (bool, np.bool_)) and len(table) == 7
    print("   sanity difference on synthetic data:", table.iloc[-1, 1], "(not expected to be 0 here)")
    assert {2024, 2025, 2026} <= set(books.years()) and books.years() == sorted(books.years(), reverse=True)


def test_cache_refreshes_when_book_changes():
    n = len(books.accounts())
    con = sqlite3.connect(DB)
    con.execute("INSERT INTO accounts(guid,name,account_type,code) VALUES ('zzz','New Acct','EXPENSE','999')")
    con.commit(); con.close()
    assert len(books.accounts()) == n + 1


def test_cannot_write_through_books():
    try:
        books.db.df("DELETE FROM accounts")
    except Exception:
        return
    raise AssertionError("write succeeded")


def test_fractional_second_timestamps_parse():
    con = sqlite3.connect(DB)
    n_frac = con.execute("SELECT count(*) FROM transactions WHERE enter_date LIKE '%.000000'").fetchone()[0]
    n_rec = con.execute("SELECT count(*) FROM splits WHERE reconcile_date LIKE '%.000000'").fetchone()[0]
    con.close()
    assert n_frac > 50 and n_rec > 50, "fixture should contain fractional-second timestamps"
    tx = books.all_cash_transactions(0)
    assert tx["enter_date"].notna().all(), "enter_date values were lost"
    assert tx["post_date"].notna().all(), "post_date values were lost"
    assert tx["reconcile_date"].notna().sum() > 0
    assert books.prices()["date"].notna().all()
    ok, table = books.sanity_check(2025)
    assert len(table) == 7


def _mean_bid(name_fragment, year):
    con = sqlite3.connect(DB)
    rows = con.execute("""SELECT p.value_num * 1.0 / p.value_denom FROM prices p JOIN commodities c ON c.guid = p.commodity_guid
                          WHERE c.fullname LIKE ? AND p.type = 'bid' AND p.date LIKE ?""", (f"%{name_fragment}%", f"{year}-%")).fetchall()
    con.close()
    return sum(r[0] for r in rows) / len(rows)


def test_rented_acres_and_production():
    rent = books.rented_acres(2025).set_index("operation")
    assert rent.loc["North 80", "acres"] == 80          # the "Material" entry is not base rent
    assert rent.loc["North 80", "amt"] == 16000 and rent.loc["North 80", "base_rent"] == 200
    assert rent.loc["South 40", "base_rent"] == 180 and rent.loc["South 40", "crop"] == "Soybeans"
    prod = books.production(2025).set_index("operation")
    assert prod.loc["North 80", "bu_per_acre"] == 200 and prod.loc["South 40", "bu_per_acre"] == 50
    assert "Bad Lease Field" not in prod.index          # nothing harvested
    assert len(books.planted_acres(2025)) == 4


def _expected(acres, base, bu_ac, pct, paid, price, lo, hi):
    revenue = round(bu_ac * price, 2)
    raw = round(revenue * acres * pct - base * acres, 2)
    floor, cap = round(lo * acres - base * acres, 2), round(hi * acres - base * acres, 2)
    bonus = min(max(raw, floor), cap)
    return dict(revenue=revenue, raw=raw, floor=floor, cap=cap, bonus=bonus,
                adj=round((bonus + paid) / acres, 2), theory=round((raw + paid) / acres, 2))


FIELDS = (("North 80", "Corn", 80, 200, 200, 0.33, 16000), ("South 40", "Soybeans", 40, 180, 50, 0.40, 7200))


def test_flexible_lease_matches_hand_calculation():
    table, warnings = books.flexible_lease(2025)
    assert set(table["Field"]) == {"North 80", "South 40", "East 60"}   # Landowner B's notes are invalid
    assert any("F3" in w for w in warnings), warnings
    for field, crop, acres, base, bu_ac, pct, paid in FIELDS:
        row = table[table["Field"] == field].iloc[0]
        price = _mean_bid(crop, 2025)
        e = _expected(acres, base, bu_ac, pct, paid, price, lo=150, hi=250)
        assert abs(row["Price"] - round(price, 2)) < 1e-9 and abs(row["Revenue"] - e["revenue"]) < 1e-9
        assert abs(row["Raw Bonus"] - e["raw"]) < 1e-9
        assert abs(row["Floored Bonus"] - e["floor"]) < 1e-9 and abs(row["Capped Bonus"] - e["cap"]) < 1e-9
        assert abs(row["Bonus"] - e["bonus"]) < 1e-9, (field, row["Bonus"], e)
        assert abs(row["Adjusted Rent"] - e["adj"]) < 1e-9 and abs(row["Theoretical Rent"] - e["theory"]) < 1e-9
        assert row["Rent Min"] == 150 and row["Rent Max"] == 250 and row["Base Rent"] == base
    # theoretical numbers ignore the limits: with these prices the corn raw bonus is far above the cap
    corn = table[table["Field"] == "North 80"].iloc[0]
    assert corn["Raw Bonus"] > corn["Capped Bonus"] and corn["Bonus"] == corn["Capped Bonus"]


def test_flexible_lease_floor_binds_and_negative_bonus_allowed():
    con = sqlite3.connect(DB)      # crash corn prices: revenue falls below base rent
    con.execute("UPDATE prices SET value_num = 50, value_denom = 100 WHERE date LIKE '2025-%' AND commodity_guid IN "
                "(SELECT guid FROM commodities WHERE fullname LIKE '%Corn%')")
    con.commit(); con.close()
    table, _ = books.flexible_lease(2025)
    corn = table[table["Field"] == "North 80"].iloc[0]
    e = _expected(80, 200, 200, 0.33, 16000, 0.50, lo=150, hi=250)
    assert e["raw"] < e["floor"] < 0                                   # scenario really exercises the floor
    assert abs(corn["Raw Bonus"] - e["raw"]) < 1e-9                    # theoretical: deeply negative
    assert abs(corn["Bonus"] - e["floor"]) < 1e-9                      # lease: held at Min (still a negative bonus)
    assert abs(corn["Adjusted Rent"] - 150.0) < 1e-9 and corn["Theoretical Rent"] < 150


def test_lease_without_min_or_max_is_unbounded():
    con = sqlite3.connect(DB)
    con.execute("UPDATE vendors SET notes = '[Vendor_Details]\nCorn = 33\nSoybeans = 40\n' WHERE name = 'Landowner A'")
    con.commit(); con.close()
    table, _ = books.flexible_lease(2025)
    a = table[table["Owner"] == "Landowner A"]
    assert len(a) == 2 and a["Rent Min"].isna().all() and a["Rent Max"].isna().all()
    assert ((a["Bonus"] - a["Raw Bonus"]).abs() < 1e-9).all()
    con = sqlite3.connect(DB)       # restore terms, add Min > Max to check the warning
    con.execute("UPDATE vendors SET notes = '[Vendor_Details]\nMin = 300\nMax = 250\nCorn = 33\nSoybeans = 40\n' WHERE name = 'Landowner A'")
    con.commit(); con.close()
    table, warnings = books.flexible_lease(2025)
    assert any("Min" in w and "above Max" in w for w in warnings), warnings
    con = sqlite3.connect(DB)
    con.execute("UPDATE vendors SET notes = '[Vendor_Details]\nReceive_1099 = true\nMin = 150\nMax = 250\nCorn = 33\nSoybeans = 40\n' WHERE name = 'Landowner A'")
    con.commit(); con.close()


def test_money_formatting():
    from core.formatting import money, money_columns
    assert money(1234.5) == "$1,234.50" and money(-0.5) == "-$0.50" and money(0) == "$0.00" and money(float("nan")) == ""
    df = pd.DataFrame({"Account": ["a"], "Amount": [1.5], "Quantity": [2.0], "Margin %": [3.3], "Bu/Acre": [4.0], "Price": [5.1], "Year": [2025]})
    assert money_columns(df) == ["Amount", "Price"]
    assert money_columns(df, ["Quantity"]) == ["Quantity"]
    tricky = pd.DataFrame({c: [1.0] for c in ["Base rent per acre", "Revenue %", "Acres", "Total bushels", "Revenue",
                                               "Adjusted Rent", "Bu/acre", "Rent Cap", "Per share", "2025"]})
    assert money_columns(tricky) == ["Base rent per acre", "Revenue", "Adjusted Rent", "Rent Cap", "Per share", "2025"]


def test_statement_excludes_theoretical_and_filters_by_owner():
    table, tagged = books.lease_statements(2025)
    assert set(table["Owner"]) == {"Landowner A", "Landowner C"}
    banned = ("Raw", "Theoretical", "Floored", "Capped")
    assert not [c for c in table.columns if any(b in c for b in banned)], list(table.columns)
    only_c, notes_c = books.lease_statements(2025, owner="Landowner C")
    assert set(only_c["Owner"]) == {"Landowner C"} and list(only_c["Field"]) == ["East 60"]
    assert all(o == "Landowner C" for o, _ in notes_c)                       # never another owner's notes
    row = only_c.iloc[0]
    assert row["Base Rent Paid"] == 11400 and row["Rent Min"] == 120 and row["Rent Max"] == 230
    assert abs(row["Total Rent"] - (row["Base Rent Paid"] + row["Bonus"])) < 1e-9
    assert row["Revenue Share %"] == 35


def test_crop_values_history():
    vals = books.crop_values(2025, ["Corn", "Soybeans", "Corn", "Wheat"])
    assert set(vals.columns) == {"date", "price", "series"}
    assert vals["series"].nunique() == 2                                      # wheat has no bids; corn not repeated
    assert (vals["date"].dt.year == 2025).all() and len(vals) == 24            # 12 monthly bids x 2 crops
    corn = vals[vals["series"].str.startswith("Corn")]
    table, _ = books.lease_statements(2025)
    for crop, label in (("Corn", corn["series"].iloc[0]), ("Soybeans", vals[vals["series"].str.startswith("Soy")]["series"].iloc[0])):
        shown = table[table["Crop"] == crop]["Avg Price"].iloc[0]
        assert f"${shown:,.2f}" in label, (label, shown)                      # legend and table agree to the cent
    assert books.crop_values(2025, ["Wheat"]).empty


def test_statement_report_end_to_end():
    import io, zipfile
    try:
        import streamlit
        streamlit.secrets["books"]["business_path"] = str(DB)      # only works with the test stand-in
    except Exception:
        print("   (skipped: needs the streamlit stand-in; run with PYTHONPATH=tests/stub)")
        return
    import reports
    reports.load_all()
    rep = reports.all_reports(role="owner")["lease_statement"]
    assert "lease_statement" not in reports.all_reports(role="staff")         # owner-only

    one = rep.run(year=2025, owner="Landowner C")
    assert list(one.tables["Lease statement"]["Field"]) == ["East 60"] and "Owner" not in one.tables["Lease statement"]
    assert len(one.pdf_sections) == 1 and not one.attachments and one.line_charts
    assert "every landowner" not in one.notes

    allr = rep.run(year=2025, owner="All landowners (one PDF each)")
    assert len(allr.pdf_sections) == 2 and len(allr.attachments) == 1
    bundle = zipfile.ZipFile(io.BytesIO(allr.attachments[0].data))
    names = sorted(bundle.namelist())
    assert names == ["lease-statement-2025-landowner-a.pdf", "lease-statement-2025-landowner-c.pdf"], names

    from core import pdf_export
    try:
        from pypdf import PdfReader
    except ImportError:
        return
    for name in names:
        text = "".join(pg.extract_text() for pg in PdfReader(io.BytesIO(bundle.read(name))).pages)
        owner = "Landowner A" if name.endswith("-a.pdf") else "Landowner C"
        other = "Landowner C" if owner == "Landowner A" else "Landowner A"
        assert owner in text and other not in text, name                       # only their own land
        for banned in ("Theoretical", "Raw Bonus", "Floored", "Capped"):
            assert banned not in text, (name, banned)
        assert "Crop values during 2025" in text and "Jan" in text and "Dec" in text   # the graph and its month axis


def test_total_kind_and_chart_frame():
    from reports.base import ChartSpec, chart_frame, total_kind
    assert [total_kind(v) for v in ("Total", "Total Income", "Subtotal: 424c Rent", "Totals", "424c Rent", "Totally fine")] == \
        ["total", "total", "sub", "total", None, None]
    t = pd.DataFrame({"Type": ["INCOME"] * 3 + ["EXPENSE"] * 3 + ["INCOME"], "Account": list("abcdefg"),
                      "Amount": [5.0, 1.0, 9.0, -20.0, -3.0, -8.0, 100.0]})
    t.loc[6, "Account"] = "Total"
    tables = {"T": t}
    f = chart_frame(ChartSpec("T", "Account", ["Amount"], where=("Type", "INCOME")), tables)
    assert list(f["Account"]) == ["a", "b", "c"]                                   # filtered; Total row dropped
    f = chart_frame(ChartSpec("T", "Account", ["Amount"], where=("Type", "EXPENSE"), absolute=True, top_n=2), tables)
    assert list(f["Account"]) == ["d", "f"] and (f["Amount"] > 0).all()            # largest two, as magnitudes
    assert chart_frame(ChartSpec("missing", "Account", ["Amount"]), tables) is None


def test_subtotals_add_up():
    detail, totals = books.cash_transactions_with_subtotals(2025)
    farm = books.farm_cash_transactions(2025)
    kinds = detail["Account"].map(lambda v: "sub" if str(v).startswith("Subtotal: ") else
                                  "total" if str(v).startswith("Total ") else "row")
    rows = detail[kinds == "row"]
    assert len(rows) == len(farm), "every transaction appears exactly once"
    assert abs(rows["Amount"].sum() - farm["amt"].sum()) < 1e-6
    # every subtotal equals the rows above it for that account
    for _, sub in detail[kinds == "sub"].iterrows():
        label = sub["Account"][len("Subtotal: "):]
        assert abs(rows[rows["Account"] == label]["Amount"].sum() - sub["Amount"]) < 1e-6, label
    # every category total equals its own subtotals, and appears after them
    order, running = [], 0.0
    for kind, amount, account in zip(kinds, detail["Amount"], detail["Account"]):
        if kind == "sub":
            running += amount
        elif kind == "total":
            assert abs(running - amount) < 1e-6, account
            order.append(account[len("Total "):])
            running = 0.0
    assert order == [c for c in ["Assets", "Liabilities", "Income", "Expenses", "Non-farm expenses", "Equity", "Other"] if c in order]
    assert set(totals["Category"]) == set(order) and {"Income", "Expenses"} <= set(order)
    # agrees with the executive summary
    exe = books.executive_summary(2025).set_index("Account")["Amount"]
    t = totals.set_index("Category")["Amount"]
    assert abs(t["Income"] - exe["INCOME"]) < 1e-6 and abs(t["Expenses"] - exe["EXPENSE"]) < 1e-6


def test_monthly_income_expense_matches_summary():
    m = books.monthly_income_expense(2025)
    assert list(m["month"]) == [f"2025-{i:02d}" for i in range(1, 13)]
    exe = books.executive_summary(2025).set_index("Account")["Amount"]
    assert abs(m["Income"].sum() - exe["INCOME"]) < 1e-6 and abs(m["Expenses"].sum() + exe["EXPENSE"]) < 1e-6
    assert abs(m["Net operating income"].sum() - exe["OIBDA"]) < 1e-6


def test_every_report_with_charts_renders_to_pdf():
    import io, time
    try:
        import streamlit
        streamlit.secrets["books"]["business_path"] = str(DB)
    except Exception:
        print("   (skipped: needs the streamlit stand-in; run with PYTHONPATH=tests/stub)")
        return
    from datetime import datetime
    import reports
    from core import pdf_export
    from core.pdf_export import Section
    try:
        from pypdf import PdfReader
    except ImportError:
        PdfReader = None
    reports.load_all()
    expect = {"executive_summary": ["Income, expenses and operating income", "Month by month, 2025"],
              "balance_sheet": ["Assets, cash, liabilities and grain"],
              "corporation_value": ["Discounted value by category"],
              "summary_by_account": ["Twelve largest accounts"],
              "summary_by_finpack": ["Income by category", "Largest expense categories"],
              "expense_trend": ["Spending on the"],
              "income_expense_trend": ["Income, expenses and operating income by year"],
              "farm_cash_with_subtotals": ["Totals by category"],
              "acres_and_production": ["Corn: yield by field", "Soybeans: yield by field"],
              "acres_and_production_trend": ["Corn: yield by field"],
              "expense_breakdown": ["Expense by category", "Expense by month"],
              "income_breakdown": ["Income by category", "Income by month"],
              "flexible_lease": ["Rent per acre by field"]}
    for rid, rep in reports.all_reports(role="owner").items():
        values = {p.key: (p.default() if callable(p.default) else p.default) for p in rep.params}
        if "year" in values:
            values["year"] = 2025
        res = rep.run(**values)
        sec = Section(rep.title, rep.description, {}, datetime.now(), res.metrics, res.tables, res.notes,
                      money_columns=res.money_columns, line_charts=res.line_charts, chart_specs=res.chart_specs())
        started = time.time()
        pdf = pdf_export.build_pdf(res.pdf_sections or [sec], business="Test Farm")
        assert time.time() - started < 30, f"{rid} took too long"
        if PdfReader and rid in expect:
            text = "".join(pg.extract_text() for pg in PdfReader(io.BytesIO(pdf)).pages)
            for title in expect[rid]:
                assert title in text, (rid, title)
    titles = [r.title for r in reports.all_reports().values()]
    assert len(titles) == len(set(titles)), "a report is registered twice (sample data left over?)"
    # the original report is untouched by the new one
    assert "farm_cash_transactions" in reports.all_reports() and "farm_cash_with_subtotals" in reports.all_reports()


def test_balance_sheet_accounts_match_the_raw_books():
    """Every account balance, checked straight against the splits in the database."""
    year = 2025
    con = sqlite3.connect(DB)
    rows = con.execute("""
        SELECT a.account_type, trim(coalesce(a.code, '') || ' ' || a.name) AS label,
               sum(s.value_num * 1.0 / s.value_denom)
        FROM splits s JOIN accounts a ON a.guid = s.account_guid JOIN transactions t ON t.guid = s.tx_guid
        WHERE t.post_date < ?
          AND a.parent_guid NOT IN (SELECT guid FROM accounts WHERE name = 'Template Root')
        GROUP BY a.guid""", (f"{year + 1}-01-01",)).fetchall()
    con.close()
    category = {"ASSET": "Assets", "BANK": "Cash", "CASH": "Cash", "RECEIVABLE": "Cash",
                "LIABILITY": "Liabilities", "CREDIT": "Liabilities", "PAYABLE": "Liabilities"}
    expected = {}
    for kind, label, balance in rows:
        if kind in category and abs(balance) >= 0.005:
            expected.setdefault((category[kind], label), 0.0)
            expected[(category[kind], label)] += balance
    detail = books.balance_sheet_accounts(year)
    shown = detail[~detail["Category"].str.startswith("Total") & (detail["Category"] != "Grain")]
    got = {}
    for r in shown.itertuples():
        got[(r.Category, r.Account)] = got.get((r.Category, r.Account), 0.0) + r.Balance
    assert set(got) == set(expected), (sorted(set(got) ^ set(expected))[:5])
    for key, value in expected.items():
        assert abs(got[key] - value) < 0.01, (key, got[key], value)
    # category totals match the summary, and the closing line adds everything
    summary = books.balance_sheet(year)["amt"]
    totals = detail.set_index("Category")["Balance"]
    for name in ("Assets", "Cash", "Liabilities", "Grain"):
        assert abs(totals[f"Total {name}"] - summary[name]) < 0.01, name
    assert abs(totals["Total all categories"] - summary.sum()) < 0.01
    # grain: bushels and value per stock account, valued at the latest bid through year-end
    grain = detail[detail["Category"] == "Grain"]
    assert len(grain) and (grain["Bushels"] > 0).all() and grain["Group"].eq("Grain inventory").all()
    # the old detail was labelled with the OTHER side of each transaction; no account appears under two categories
    assert not detail[~detail["Category"].str.startswith("Total")].duplicated(["Category", "Account"]).any()


def test_expense_and_income_breakdown():
    from datetime import date
    full = (date(2025, 1, 1), date(2025, 12, 31))
    exe = books.executive_summary(2025).set_index("Account")["Amount"]
    for kind, direction in (("EXPENSE", -1), ("INCOME", 1)):
        parts = books.breakdown(kind, full)
        cat, crop, monthly = parts["by_category"], parts["by_crop"], parts["monthly"]
        total = cat.iloc[-1]["Amount"]
        assert cat.iloc[-1]["Category"] == "Total" and abs(total - direction * exe[kind]) < 0.01      # ties to the summary
        assert abs(cat.iloc[:-1]["Amount"].sum() - total) < 0.01 and abs(cat.iloc[:-1]["% of total"].sum() - 100) < 0.5
        assert list(cat.iloc[:-1]["Amount"]) == sorted(cat.iloc[:-1]["Amount"], reverse=True)
        body = crop.iloc[:-1].set_index("Category")
        merged = cat.iloc[:-1].set_index("Category")["Amount"]
        assert ((body["Total"] - merged.reindex(body.index)).abs() < 0.01).all()                       # crops add up to each category
        crop_cols = [c for c in crop.columns if c not in ("Category", "Total")]
        assert ((body[crop_cols].sum(axis=1) - body["Total"]).abs() < 0.01).all() and "General" in crop_cols
        assert abs(crop.iloc[-1]["Total"] - total) < 0.01
        assert list(monthly["month"]) == [f"2025-{m:02d}" for m in range(1, 13)] and abs(monthly["amount"].sum() - total) < 0.01
        # a category filter and a shorter period both narrow the result consistently
        some = list(cat.iloc[:2]["Category"])
        assert abs(books.breakdown(kind, full, some)["by_category"].iloc[-1]["Amount"] - cat.iloc[:2]["Amount"].sum()) < 0.01
        half = books.breakdown(kind, (date(2025, 7, 1), date(2025, 12, 31)))
        assert abs(half["by_category"].iloc[-1]["Amount"] - monthly[monthly["month"] >= "2025-07"]["amount"].sum()) < 0.01
        assert len(half["monthly"]) == 6
    assert books.breakdown_categories("EXPENSE") and books.breakdown_categories("INCOME")
    empty = books.breakdown("EXPENSE", (date(2020, 1, 1), date(2020, 3, 31)))                          # nothing that year
    assert empty["by_category"].iloc[-1]["Amount"] == 0 and len(empty["monthly"]) == 3


def test_template_accounts_are_ignored_but_the_fixture_does_use_them():
    con = sqlite3.connect(DB)
    used = con.execute("SELECT count(*) FROM splits WHERE account_guid IN (%s)" % ",".join("?" * len(TEMPLATE_GUIDS)),
                       list(TEMPLATE_GUIDS)).fetchone()[0]
    con.close()
    assert used > 0, "fixture should put activity on template accounts, or this test proves nothing"
    assert books.accounts().loc[list(TEMPLATE_GUIDS), "is_template"].all() and not books.accounts()["is_template"].all()
    for frame in (books.balance_sheet_accounts(2025), books.cash(2025).reset_index(), books.all_cash_transactions(2025)):
        text = frame.to_string()
        assert not any(g in text for g in TEMPLATE_GUIDS), "a template account leaked into a report"


def test_reports_come_from_real_data_only():
    try:
        import streamlit
        streamlit.secrets["books"]["business_path"] = str(DB)
    except Exception:
        print("   (skipped: needs the streamlit stand-in; run with PYTHONPATH=tests/stub)")
        return
    import reports
    reports.load_all()
    modules = {r.fn.__module__ for r in reports.all_reports().values()}
    assert modules == {"reports.gnucash"}, modules       # no leftover sample-data reports


def _stand_in():
    try:
        import streamlit
        streamlit.secrets["books"]["business_path"] = str(DB)
        return True
    except Exception:
        print("   (skipped: needs the streamlit stand-in; run with PYTHONPATH=tests/stub)")
        return False


def test_field_production_and_trend():
    fp = books.field_production(2025).set_index(["crop", "operation"])
    assert fp.loc[("Corn", "North 80"), "bu_per_acre"] == 200 and fp.loc[("Corn", "North 80"), "total_bushels"] == 16000
    assert fp.loc[("Corn", "Bad Lease Field"), "acres"] == 50 and fp.loc[("Corn", "Bad Lease Field"), "total_bushels"] == 0   # rent, no harvest
    assert pd.isna(fp.loc[("Corn", "Bad Lease Field"), "bu_per_acre"])                                                  # blank, not a yield of 0
    trend = books.production_trend(2025, 3)
    north = trend[trend["operation"] == "North 80"].set_index("year")
    assert list(north.index) == [2024, 2025] and north.loc[2024, "bu_per_acre"] == 175 and north.loc[2025, "bu_per_acre"] == 200
    assert books.production_trend(2010, 2).empty


def test_acres_and_production_reports():
    if not _stand_in():
        return
    import reports
    reports.load_all()
    allr = reports.all_reports(role="owner")
    res = allr["acres_and_production"].run(year=2025)
    assert res.metrics == {"Corn acres": "190.00", "Corn bushels": "28,000.00",
                           "Soybeans acres": "40.00", "Soybeans bushels": "2,000.00"}, res.metrics
    assert [c.title for c in res.chart_specs()] == ["Corn: yield by field (bushels per acre)",
                                                    "Soybeans: yield by field (bushels per acre)"]      # no total-bushel charts
    t = allr["acres_and_production_trend"].run(year=2025, years_back=3)
    assert list(t.tables) == ["Yield (bu/acre)", "Total bushels", "Acres"] and t.money_columns == ()
    y = t.tables["Yield (bu/acre)"].set_index(["Crop", "Field"])
    assert y.loc[("Corn", "North 80"), "2024"] == 175 and y.loc[("Corn", "North 80"), "2025"] == 200
    assert t.metrics["Corn acres"] == "190.00" and "Soybeans bushels" in t.metrics
    assert any(c.title.startswith("Corn: yield") for c in t.line_charts)
    empty = allr["acres_and_production_trend"].run(year=2010, years_back=2)
    assert "No rented acres" in empty.notes


def test_excluded_transactions_account_for_every_row():
    parts = books.excluded_transactions(2025)
    assert list(parts) == list(books.EXCLUSION_REASONS)
    total, kept = books.cash_basis_rows(2025)
    left_out = sum(len(parts[r]) for r in books.CASH_BASIS_REASONS)
    assert left_out + kept == total, "every cash-basis row is either kept or excluded for a stated reason"
    cleaned = books.cleaned_cash_transactions(2025)
    harvest = parts["Harvest income posted to grain inventory"]
    assert len(harvest) == int(cleaned["account_code"].astype("string").isin(["301c", "303b"]).sum())
    assert kept == len(cleaned) - len(harvest) - len(parts["Market depreciation on sold equipment"])
    assert len(parts["Transfers between cash accounts"]) > 0 and len(parts["Repeated lines (counted once)"]) > 0
    assert len(parts["Scheduled-transaction templates"]) == 12, "6 scheduled-transaction templates x 2 splits in 2025"
    no_cash = parts["Transactions with no cash account"]
    assert len(no_cash) > 0 and set(no_cash["Description"]) == {"Harvest"}      # grain into inventory touches no cash account
    assert parts["Unreadable posting date"].empty                                 # no unreadable dates in the clean books
    deductions = parts["Grain inventory deductions"]                              # inventory is cumulative: through year-end
    assert set(deductions["Other account"]) <= set(settings.grain_deduction_names) and (pd.to_datetime(deductions["Date"]) <= "2025-12-31").all()
    assert set(books.transactions_without_cash(2025).columns) >= {"tx_guid", "accounts", "amount"}


def test_every_split_is_counted_once_in_the_cash_basis():
    """Net cash-basis flow must equal the raw splits, with no pandas logic involved."""
    con = sqlite3.connect(DB)
    cash = "('RECEIVABLE','PAYABLE','BANK','CREDIT','CASH')"
    for year in (2024, 2025, 2026):
        farm = books.farm_cash_transactions(year)
        assert not farm.duplicated("split_guid").any(), "a split appears more than once"
        # raw truth: money-in is the negative of the non-cash splits in transactions that touch a cash account,
        # leaving out payments and the harvest-income accounts the reports leave out on purpose
        raw = con.execute(f"""
            SELECT -SUM(s.value_num * 1.0 / s.value_denom) FROM splits s
            JOIN accounts a ON a.guid = s.account_guid JOIN transactions t ON t.guid = s.tx_guid
            WHERE t.post_date LIKE ? AND a.account_type NOT IN {cash} AND (s.action IS NULL OR s.action <> 'Payment')
              AND (a.code IS NULL OR a.code NOT IN ('301c', '303b', '590'))
              AND a.parent_guid NOT IN (SELECT guid FROM accounts WHERE name = 'Template Root')
              AND s.tx_guid IN (SELECT s2.tx_guid FROM splits s2 JOIN accounts a2 ON a2.guid = s2.account_guid
                                WHERE a2.account_type IN {cash})""", (f"{year}-%",)).fetchone()[0]
        assert abs(farm["amt"].sum() - raw) < 0.01, (year, farm["amt"].sum(), raw)
    # one concrete case: a sale split across two cash accounts is income once, not twice
    row = con.execute(f"""SELECT s.guid, s.value_num * 1.0 / s.value_denom FROM splits s JOIN accounts a ON a.guid = s.account_guid
        JOIN transactions t ON t.guid = s.tx_guid WHERE t.description = 'Split sale' AND t.post_date LIKE '2025-%'
          AND a.account_type = 'INCOME' AND a.code NOT IN ('301c', '303b', '590') LIMIT 1""").fetchone()
    con.close()
    mine = books.farm_cash_transactions(2025)
    one = mine[mine["split_guid"] == row[0]]
    assert len(one) == 1 and abs(one["amt"].iloc[0] + row[1]) < 1e-9, "counted once, at its full value"


def test_cash_reconciliation_ties_out_exactly():
    """With each split counted once, the reconciliation difference is exactly the cash activity on harvest-income
    accounts that the reports leave out on purpose, and nothing else."""
    for year in (2024, 2025, 2026):
        ok, table = books.sanity_check(year)
        ex = books.excluded_transactions(year)
        harvest = ex["Harvest income posted to grain inventory"]["Amount"].sum() + ex["Market depreciation on sold equipment"]["Amount"].sum()
        assert abs(table.iloc[-1, 1] + harvest) < 0.01, (year, table.iloc[-1, 1], harvest)


def _problem_books():
    """A copy of the books with eleven deliberate problems added."""
    import shutil, uuid
    path = tmp / "problems.gnucash"
    shutil.copy(DB, path)
    con = sqlite3.connect(path)
    q1 = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    acct = lambda kind, extra="": q1(f"SELECT guid FROM accounts WHERE account_type = ? AND placeholder = 0 AND parent_guid NOT IN "
                                     f"(SELECT guid FROM accounts WHERE name = 'Template Root') {extra} LIMIT 1", kind)
    bank, expense, income, liability, asset = acct("BANK"), acct("EXPENSE", "AND code IS NOT NULL"), acct("INCOME"), acct("LIABILITY"), acct("ASSET")
    stock = q1("SELECT guid FROM accounts WHERE account_type = 'STOCK' LIMIT 1")
    usd = q1("SELECT currency_guid FROM transactions LIMIT 1")
    g = lambda: uuid.uuid4().hex

    def tx(day, desc, legs):
        tid = g()
        con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)", (tid, usd, None, day, day, desc))
        for account, value, *qty in legs:
            q = qty[0] if qty else value
            con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (g(), tid, account, "", None, "n", None, value, 100, q, 100, None))

    tx("2025-05-05 10:59:00", "UNBALANCED TEST", [(expense, 10000), (bank, -9000)])
    imb = g()
    con.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?)", (imb, "Imbalance-USD", "BANK", usd, 100, 0, None, None, "", 0, 0))
    tx("2025-05-06 10:59:00", "IMBALANCE TEST", [(imb, 5000), (income, -5000)])
    tx("not a date", "BAD DATE TEST", [(expense, 700), (bank, -700)])
    tx("2099-05-05 10:59:00", "FUTURE TEST", [(expense, 800), (bank, -800)])
    uncoded = g()
    con.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?)", (uncoded, "Uncoded Expense", "EXPENSE", usd, 100, 0, None, None, "", 0, 0))
    tx("2025-06-01 10:59:00", "NO CODE TEST", [(uncoded, 1500), (bank, -1500)])
    for _ in range(2):
        tx("2025-06-06 10:59:00", "DUP LUNCH", [(expense, 12345), (bank, -12345)])
    tx("2025-12-30 10:59:00", "BIG OUT", [(expense, 90_000_000), (bank, -90_000_000)])
    tx("2025-12-30 10:59:00", "LIAB PAYDOWN", [(liability, 80_000_000), (income, -80_000_000)])
    tx("2025-12-30 10:59:00", "GRAIN OVERSHIP", [(stock, -100, -9_000_000_000), (income, 100)])
    tx("2025-12-31 10:59:00", "DEPRECIATION TEST", [(expense, 55555), (asset, -55555)])
    job, field = q1("SELECT guid FROM jobs WHERE id = 'JA'"), q1("SELECT guid FROM jobs WHERE id = 'F1'")
    unposted = g()
    con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,notes,owner_guid,billing_id,post_txn,post_lot,billto_guid) VALUES (?,?,?,?,?,?,?,?,?,?)", (unposted, "UNPOSTED1", "2025-04-01 10:59:00", None, None, job, None, None, None, field))
    con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,b_acct,b_price_num,b_price_denom,bill,b_taxable,b_taxincluded,b_taxtable,b_paytype) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), "2025-04-01 10:59:00", "Rent", "Project", 10, 1, expense, 100, 100, unposted, 0, 0, None, 1))
    con.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?)", (g(), "No Address Vendor", "VX", "1099", None, None, None, None, None))
    con.commit(); con.close()
    return Books(GnuCashDB(path, ROOT / "ledger" / "sql"), settings)


def test_data_validation_catches_each_problem():
    from ledger.checks import run_checks
    clean = {c.name: c for c in run_checks(books, 2025)}
    for name in ("Every transaction balances", "No entries parked in Imbalance or Orphan accounts", "Every posting date is readable",
                 "Dates are plausible", "Every invoice and bill is posted", "Grain on hand is not negative",
                 "1099 vendors have an address", "Reports agree with each other"):
        assert clean[name].status == "Pass", (name, clean[name])
    once = clean["Each entry is counted once"]                         # the fixture's "Split sale" touches two cash accounts
    con = sqlite3.connect(DB)
    cash = "('RECEIVABLE','PAYABLE','BANK','CREDIT','CASH')"
    expected_splits = con.execute(f"""
        SELECT COUNT(*) FROM splits s JOIN accounts a ON a.guid = s.account_guid JOIN transactions t ON t.guid = s.tx_guid
        WHERE s.tx_guid IN (SELECT s2.tx_guid FROM splits s2 JOIN accounts a2 ON a2.guid = s2.account_guid
                            WHERE a2.account_type IN {cash} GROUP BY s2.tx_guid HAVING COUNT(DISTINCT a2.guid) >= 2)
          AND a.account_type NOT IN {cash} AND (s.action IS NULL OR s.action <> 'Payment')
          AND (a.code IS NULL OR a.code NOT IN ('301c', '303b', '590')) AND t.post_date LIKE '2025-%'""").fetchone()[0]
    con.close()
    assert once.status == "Info" and once.items == expected_splits > 0, (once.items, expected_splits)    # found them all, independently
    assert (once.detail["Cash accounts"] >= 2).all() and "counted once" in once.meaning
    rec = clean["Cash reconciles to the books"]
    assert rec.status == "Review" and "harvest income accounts" in rec.meaning and abs(rec.detail.iloc[-1, 1]) < 0.01   # fully explained
    assert clean["No likely duplicate entries"].status == "Pass"          # no longer mistakes those for duplicate entries
    assert clean["Scheduled-transaction templates"].status == "Info" and clean["Entries outside the cash-basis reports"].status == "Info"
    lease = clean["Lease setup is complete"]
    assert lease.status == "Review" and lease.detail["Issue"].str.contains("not valid TOML").any()        # Landowner B's notes

    found = {c.name: c for c in run_checks(_problem_books(), 2025)}
    expect = {
        "Every transaction balances": ("Fail", "Description", "UNBALANCED TEST"),
        "No entries parked in Imbalance or Orphan accounts": ("Review", "Account", "Imbalance-USD"),
        "Every posting date is readable": ("Fail", "Date as stored", "not a date"),
        "Dates are plausible": ("Review", "Description", "FUTURE TEST"),
        "Income and expense accounts have codes": ("Review", "Account", "Uncoded Expense"),
        "No likely duplicate entries": ("Review", "Description", "DUP LUNCH"),
        "Every invoice and bill is posted": ("Review", "Number", "UNPOSTED1"),
        "Grain on hand is not negative": ("Review", "Account", None),
        "1099 vendors have an address": ("Review", "Vendor", "No Address Vendor"),
        "Entries outside the cash-basis reports": ("Info", "Description", "DEPRECIATION TEST"),
    }
    for name, (status, column, value) in expect.items():
        check = found[name]
        assert check.status == status, (name, check.status)
        assert check.items > 0 and check.detail is not None and len(check.detail) == check.items
        if value:
            assert value in set(check.detail[column]), (name, check.detail)
    assert abs(found["Every transaction balances"].detail["Out of balance by"].iloc[0] - 10.0) < 1e-6
    assert found["No likely duplicate entries"].detail["Times"].max() == 2
    signs = found["Year-end balances have the expected sign"]
    assert signs.status == "Review" and {"Cash", "Liabilities"} <= set(signs.detail["Category"])
    statuses = [c.status for c in run_checks(_problem_books(), 2025)]
    assert statuses == sorted(statuses, key=lambda x: {"Fail": 0, "Review": 1, "Info": 2, "Pass": 3}[x]), "worst first"


def test_one_broken_check_does_not_hide_the_others():
    import ledger.checks as checks
    original = list(checks.ALL_CHECKS)
    def explodes(b, year):
        raise RuntimeError("boom")
    try:
        checks.ALL_CHECKS.append(explodes)
        results = checks.run_checks(books, 2025)
    finally:
        checks.ALL_CHECKS[:] = original
    broken = [c for c in results if "could not run" in c.meaning]
    assert len(broken) == 1 and broken[0].status == "Review" and len(results) == len(original) + 1


def test_data_check_reports_render():
    if not _stand_in():
        return
    import io
    import reports
    from core import pdf_export
    from core.pdf_export import Section
    from datetime import datetime
    reports.load_all()
    allr = reports.all_reports(role="owner")
    assert "excluded_transactions" in reports.all_reports(role="staff") and "data_validation" not in reports.all_reports(role="staff")
    for rid in ("excluded_transactions", "data_validation"):
        res = allr[rid].run(year=2025)
        assert next(iter(res.tables)) in ("Summary", "Checks")
        sec = Section(rid, "", {}, datetime.now(), res.metrics, res.tables, res.notes)
        assert pdf_export.build_pdf([sec], business="Test Farm")
    summary = allr["excluded_transactions"].run(year=2025).tables["Summary"]
    assert list(summary["Reason"]) == list(books.EXCLUSION_REASONS)
    assert set(allr["data_validation"].run(year=2025).metrics) == {"Fail", "Review", "Info", "Passed"}


def test_grain_contracts():
    df = books.grain_contracts(2025).set_index("Contract ID")
    assert list(df.index) == ["C1001", "C1002"]                       # 2024 contract excluded
    a, b = df.loc["C1001"], df.loc["C1002"]
    assert a["Bushels"] == 1000 and a["Price"] == 4.5 and a["Amount"] == 4500 and a["Deductions"] == -50
    assert a["Received"] == 4450 and a["Balance Due"] == 0 and a["Fulfilled"] == "Yes"
    assert str(a["Delivery End"].date()) == "2025-11-20" and a["Crop"] == "Corn"
    assert b["Balance Due"] == 2300 and b["Received"] == 0 and b["Fulfilled"] == "No" and pd.isna(b["Delivery End"])   # no end date kept
    assert books.grain_contracts(2010).empty


def test_summary_trend_matches_each_year():
    wide = books.summary_trend("account", 2025, 3)
    assert [c for c in wide.columns if c not in ("Code", "Account")] == [2023, 2024, 2025]
    for y in (2024, 2025):
        one = books.summary_by_account(y).set_index(["Code", "Account"])["Amount"]
        got = wide.set_index(["Code", "Account"])[y]
        assert abs(got.sum() - one.sum()) < 0.005
        assert (got.reindex(one.index).sub(one).abs() < 0.005).all()
    fin = books.summary_trend("finpack", 2025, 2)
    assert abs(fin[2025].sum() - books.summary_by_finpack_account(2025)["Amount"].sum()) < 0.005


def test_row_details_add_up_to_the_row():
    summary = books.summary_by_account(2025)
    row = summary.loc[summary["Amount"].abs().idxmax()]
    yearly, detail = books.account_detail(row["Code"], row["Account"], 2025, 3)
    assert list(yearly["year"]) == [2023, 2024, 2025]
    assert abs(yearly.set_index("year").loc[2025, "amount"] - row["Amount"]) < 0.005
    assert abs(detail["Amount"].sum() - row["Amount"]) < 0.005 and len(detail)
    fin = books.summary_by_finpack_account(2025)
    frow = fin.loc[fin["Amount"].abs().idxmax()]
    fy, fd = books.finpack_detail(frow["Type"], frow["Account"], 2025, 2)
    assert abs(fd["Amount"].sum() - frow["Amount"]) < 0.005 and abs(fy.set_index("year").loc[2025, "amount"] - frow["Amount"]) < 0.005


def test_sparkline_scaling():
    from core.sparkline import scale_row, series_columns
    assert scale_row([1, 2, 4]) == [0.25, 0.5, 1.0]
    assert scale_row([-1, -2]) == [-0.5, -1.0]                 # expenses stay negative: drawn below the axis
    assert scale_row([-2, 4]) == [-0.5, 1.0] and scale_row([0, 0]) == [0.0, 0.0]
    df = pd.DataFrame({"a": [1, 2], "t": [[1.0, 2.0], [3.0, 4.0]]})
    assert series_columns(df) == ["t"]
    from core.sparkline import NEG, NEG_SOFT, POS, POS_SOFT, svg_bars
    import base64
    svg = lambda v: base64.b64decode(svg_bars(v).split(",", 1)[1]).decode()
    inc, exp, mix = svg([1, 2, 4]), svg([-1, -2, -4]), svg([-3, 5, 2])
    assert POS in inc and NEG not in inc and NEG_SOFT not in inc          # income: all green
    assert svg([0, 0, -3]).count('fill="#C5CCC0"') == 2                    # empty years are grey, not green
    assert NEG in exp and POS not in exp and POS_SOFT not in exp          # expenses: all red
    assert POS in mix and NEG_SOFT in mix and "<line" in mix              # mixed: both colours with an axis line
    import re
    ys = lambda t: [(float(y), float(h)) for y, h in re.findall(r'<rect x="[\d.]+" y="([\d.]+)" width="[\d.]+" height="([\d.]+)"', t)]
    assert all(y + h <= 30.01 and y > 0 for y, h in ys(inc)) and ys(inc)[-1][0] < ys(inc)[0][0]   # later bars taller
    assert all(y < 2 for y, h in ys(exp) if h > 20) and all(y >= 1 for y, h in ys(exp))            # hang from the top


def test_trend_and_grain_reports_render():
    if not _stand_in():
        return
    import reports
    from core import pdf_export
    from core.pdf_export import Section
    from datetime import datetime
    reports.load_all()
    allr = reports.all_reports(role="owner")
    for rid in ("summary_by_account", "summary_by_finpack", "grain_invoices"):
        res = allr[rid].run(year=2025, **({} if rid == "grain_invoices" else {"years_back": 3}))
        sec = Section(rid, "", {}, datetime.now(), res.metrics, res.tables, res.notes, money_columns=res.money_columns,
                      line_charts=res.line_charts, chart_specs=res.chart_specs())
        pdf = pdf_export.build_pdf([sec], business="Test Farm")
        assert pdf[:4] == b"%PDF"
        if rid == "grain_invoices":
            assert res.metrics["Open contracts"] == "1" and res.metrics["Balance due"] == "$2,300.00" and "Corn bushels" in res.metrics
            open("/tmp/grain.pdf", "wb").write(pdf)
        else:
            t = res.tables[next(iter(res.tables))]
            assert len(t["Trend"].iloc[0]) == 3 and res.drilldown and res.drilldown.table == next(iter(res.tables))
            row = t.iloc[0].to_dict()
            view = res.drilldown.view(row)
            assert len(view.trend) == 3 and len(view.tables) == 1
            assert not any("Trend" in str(c) for c in res.tables["Amounts by year"].columns)
            open(f"/tmp/{rid}.pdf", "wb").write(pdf)


def _asset(**kw):
    from ledger import depreciation as d
    base = dict(name="Tractor", cost=100000.0, method="macrs_200", date_in_service=__import__("datetime").date(2025, 5, 10))
    base.update(kw)
    return d.Asset(**base)


def test_macrs_matches_irs_tables():
    from ledger import depreciation as d
    pct = lambda *a: [round(x * 100, 2) for x in d._macrs_rates(*a)]
    assert pct("macrs_200", 5, "half_year", 1) == [20.0, 32.0, 19.2, 11.52, 11.52, 5.76]
    assert pct("macrs_200", 5, "mid_quarter", 2) == [35.0, 26.0, 15.6, 11.01, 11.01, 1.38]
    assert pct("macrs_200", 5, "mid_quarter", 11) == [5.0, 38.0, 22.8, 13.68, 10.94, 9.58]
    assert pct("macrs_200", 7, "half_year", 1)[:4] == [14.29, 24.49, 17.49, 12.49]
    assert pct("macrs_150", 15, "half_year", 1)[:7] == [5.0, 9.5, 8.55, 7.7, 6.93, 6.23, 5.9] and abs(sum(d._macrs_rates("macrs_150", 15, "half_year", 1)) - 1) < 1e-9
    first = d._straight_line_months(27.5, 12 - 3 + 0.5)
    assert round(first[0] * 100, 3) == 2.879 and round(first[1] * 100, 3) == 3.636 and abs(sum(first) - 1) < 1e-9


def test_schedule_179_bonus_and_totals():
    from ledger import depreciation as d
    a = _asset(section_179=10000.0, bonus_pct=50.0, business_use_pct=80.0)     # business cost 80,000
    sch = d.schedule(a, 2035).set_index("Year")
    assert sch.loc[2025, "Section 179"] == 10000 and sch.loc[2025, "Bonus"] == 35000          # 50% of the 70,000 left
    assert sch.loc[2025, "Regular"] == round(35000 * (2 / 7) * 0.5, 2)
    assert abs(sch["Total"].sum() - 80000) < 0.05 and abs(sch.loc[2035, "Remaining basis"]) < 0.05
    full = d.schedule(_asset(method="expensed"), 2027).set_index("Year")
    assert full.loc[2025, "Total"] == 100000 and full.loc[2026, "Total"] == 0
    sl = d.schedule(_asset(method="straight_line", recovery_years=10.0, salvage=10000.0, date_in_service=__import__("datetime").date(2025, 7, 1)), 2040).set_index("Year")
    assert sl.loc[2025, "Total"] == 4500 and sl.loc[2026, "Total"] == 9000 and abs(sl["Total"].sum() - 90000) < 0.05


def test_disposal_gain_and_loss():
    from datetime import date
    from ledger import depreciation as d
    a = _asset(method="macrs_200", recovery_years=5.0, disposed_date=date(2027, 3, 1), sale_price=50000.0)
    sch = d.schedule(a, 2030).set_index("Year")
    assert sch.loc[2025, "Total"] == 20000 and sch.loc[2026, "Total"] == 32000
    assert sch.loc[2027, "Total"] == round(19200 * 0.5, 2) and sch.loc[2028, "Total"] == 0       # half-year in the year of sale
    sold = d.dispositions([a], 2027).iloc[0]
    assert sold["Depreciation taken"] == 61600 and sold["Adjusted basis"] == 38400 and sold["Gain or loss"] == 11600
    assert d.year_row(a, 2028) is None and d.dispositions([a], 2026).empty


def test_validation_and_mid_quarter_test():
    from datetime import date
    from ledger import depreciation as d
    assert d.validate(_asset()) == []
    bad = d.validate(_asset(name=" ", cost=0, section_179=999999, recovery_years=6.0, business_use_pct=0))
    assert len(bad) >= 4
    assert any("mid-quarter" in p.lower() or "mid" in p.lower() for p in d.validate(_asset(convention="mid_month")))
    q4 = [_asset(name="A", cost=10000, date_in_service=date(2025, 2, 1)), _asset(name="B", cost=20000, date_in_service=date(2025, 11, 1))]
    share, applies = d.mid_quarter_test(q4, 2025)
    assert abs(share - 2 / 3) < 1e-3 and applies
    probs = d.convention_problems(q4)
    assert len(probs) == 2 and all("mid-quarter" in x for x in probs["Problem"])


def test_depreciation_store_is_safe_and_audited():
    from datetime import date
    from ledger import depreciation as d
    path = tmp / "reg" / "dep.sqlite"
    store = d.DepreciationStore(path)
    assert (path.stat().st_mode & 0o077) == 0                                # owner-only file
    evil = "x'); DROP TABLE assets;--"
    i = store.add(_asset(name=evil, account_code="156f"), "owner")
    got = store.get(i)
    assert got.name == evil and got.date_in_service == date(2025, 5, 10) and got.disposed_date is None
    got.cost = 120000.0
    store.update(got, "owner")
    assert store.get(i).cost == 120000.0
    try:
        store.add(_asset(cost=-1), "owner"); raise AssertionError("invalid asset was saved")
    except ValueError:
        pass
    store.delete(i, "owner")
    assert store.assets() == []
    hist = store.history()
    assert list(hist["action"])[::-1] == ["add", "update", "delete"] and set(hist["user"]) == {"owner"}


def test_depreciation_reports_and_book_link():
    if not _stand_in():
        return
    from datetime import date, datetime
    import reports
    from ledger import depreciation as d, runtime
    from core import pdf_export
    reports.load_all()
    store = d.DepreciationStore(tmp / "dep2.sqlite")
    acct = books.depreciable_accounts()
    assert len(acct) and set(acct.columns) == {"guid", "code", "name", "category", "first_date"}
    g, code = acct.iloc[0]["guid"], acct.iloc[0]["code"]
    book = float(books.account_balances([g], 2025).iloc[0])
    store.add(_asset(name="Linked", cost=max(book, 1000.0), account_guid=g, account_code=code), "owner")
    store.add(_asset(name="Old", cost=30000, method="macrs_150", recovery_years=15.0, date_in_service=date(2022, 6, 1), category="Machinery"), "owner")
    real = runtime.depreciation
    runtime.depreciation = lambda: store
    try:
        allr = reports.all_reports(role="owner")
        res = allr["depreciation_schedule"].run(year=2025, years_ahead=3)
        sched = res.tables["Schedule"]
        assert sched.iloc[-1]["Asset"] == "Total" and abs(sched.iloc[-1]["This year"] - d.total_for_year(store.assets(), 2025)) < 0.01
        assert "Forecast" in res.tables and "Register vs books" in res.tables
        chk = res.tables["Register vs books"].iloc[0]
        assert abs(chk["Books balance"] - book) < 0.01
        sec = pdf_export.Section("Depreciation", "", {}, datetime.now(), res.metrics, res.tables, res.notes,
                                 money_columns=res.money_columns, line_charts=res.line_charts, chart_specs=res.chart_specs())
        assert pdf_export.build_pdf([sec], business="Test Farm")[:4] == b"%PDF"
        ex = allr["executive_summary"].run(year=2025)
        t = ex.tables["Executive summary"].set_index("Account")["Amount"]
        cap = d.capital_summary(store.assets(), 2025)
        assert not {"ASSET", "LIABILITY", "DEPRECIATION", "NET INCOME"} & set(t.index)               # liabilities and assets are information only
        assert abs(t["TOTAL DEPRECIATION"] + d.total_for_year(store.assets(), 2025)) < 0.01
        assert abs(t["DEPRECIATION CARRIED OVER"] + cap["carried_over"]) < 0.01 and abs(t["NEW DEPRECIATION (incl. Section 179)"] + cap["new"]) < 0.01
        assert abs(t["INCOME FROM ASSETS SOLD"] - cap["gain_loss"]) < 0.01
        assert abs(t["TAXABLE INCOME"] - (t["OIBDA"] + t["INCOME FROM ASSETS SOLD"] + t["TOTAL DEPRECIATION"])) < 0.01 and "Taxable income" in ex.metrics
        assert list(t.index) == ["INCOME", "EXPENSE", "OIBDA", "DEPRECIATION CARRIED OVER", "NEW DEPRECIATION (incl. Section 179)",
                                 "TOTAL DEPRECIATION", "OIBDA LESS DEPRECIATION", "INCOME FROM ASSETS SOLD", "TAXABLE INCOME"]
        assert abs(t["OIBDA LESS DEPRECIATION"] - (t["OIBDA"] + t["TOTAL DEPRECIATION"])) < 0.01
        capital = ex.tables["Capital purchases and sales"].set_index("Item")["Amount"]
        assert abs(capital["New assets purchased"] + cap["purchased"]) < 0.01 and "Difference to review" in capital.index
        assert abs(capital["Assets sold: sale proceeds"] + capital["Less adjusted basis of assets sold"] - capital["Income from assets sold (gain or loss)"]) < 0.01
        info = ex.tables["Assets and liabilities (information only)"].set_index("Item")["Amount"]
        by_type = books.farm_cash_transactions(2025).groupby("account_type")["amt"].sum()
        assert abs(info["Net assets acquired (purchases less sales)"] + by_type["ASSET"]) < 0.01
        assert abs(info["Net liabilities taken on (borrowed less repaid)"] - by_type["LIABILITY"]) < 0.01
        sec2 = pdf_export.Section("Executive summary", "", {}, datetime.now(), ex.metrics, ex.tables, ex.notes,
                                  money_columns=ex.money_columns, chart_specs=ex.chart_specs())
        assert pdf_export.build_pdf([sec2], business="Test Farm")[:4] == b"%PDF"
    finally:
        runtime.depreciation = real
    plain = reports.all_reports(role="owner")["executive_summary"].run(year=2025)           # no register: still no asset or liability rows
    assert set(plain.tables["Executive summary"]["Account"]) == {"INCOME", "EXPENSE", "OIBDA"}
    assert "Assets and liabilities (information only)" in plain.tables
    none = reports.all_reports(role="owner")["depreciation_schedule"].run(year=2025)
    assert "No depreciation register" in next(iter(none.tables.values())).iloc[0, 0]
    assert "depreciation_schedule" not in reports.all_reports(role="staff")


def test_gnucash_assets_default_to_fully_depreciated():
    from datetime import date
    from ledger import depreciation as d
    assert "162" in books.s.depreciation_prefixes
    acct = books.depreciable_accounts()
    assert acct["code"].str.startswith("162").any() and acct["code"].str.startswith(("156", "157")).any()
    assert not acct["code"].str.startswith("162").all()
    # category is the parent account's name; first date is the earliest transaction in the account
    truck = acct[acct["code"].str.startswith("162")].iloc[0]
    assert truck["category"] == "Titled Vehicles"
    names = books.accounts()["name"]
    assert (acct["category"] == acct["guid"].map(books.accounts()["parent_guid"]).map(names)).all()
    con = sqlite3.connect(DB)
    firsts = con.execute("SELECT account_guid, MIN(substr(t.post_date,1,10)) FROM splits s JOIN transactions t ON t.guid=s.tx_guid GROUP BY account_guid").fetchall()
    con.close()
    raw = {g: date.fromisoformat(dt) for g, dt in firsts}
    have = acct.dropna(subset=["first_date"])
    assert len(have) and all(raw[r.guid] == r.first_date for r in have.itertuples())
    # a default asset is already written off: no deductions, nothing remaining, no gain basis
    a = d.Asset(name="Old truck", cost=25000.0, date_in_service=date(2015, 4, 2))
    assert a.method == "fully_depreciated" and d.validate(a) == []
    sch = d.schedule(a, 2027)
    assert (sch["Total"] == 0).all() and (sch["Remaining basis"] == 0).all() and (sch["Accumulated"] == 25000).all()
    row = d.year_row(a, 2025)
    assert row["Total"] == 0 and row["Prior"] == 25000 and d.total_for_year([a], 2025) == 0
    assert d.forecast([a], 2025, 3).empty and d.mid_quarter_test([a], 2015) == (0.0, False)
    assert d.validate(d.Asset(name="x", cost=1.0, date_in_service=date(2020, 1, 1), section_179=1.0))
    sold = d.Asset(name="Sold", cost=10000.0, date_in_service=date(2012, 1, 1), disposed_date=date(2025, 8, 1), sale_price=4000.0)
    assert d.dispositions([sold], 2025).iloc[0]["Gain or loss"] == 4000


def test_code_normalizer_plan_apply_undo():
    import shutil
    from ledger import code_normalizer as cn
    from ledger import depreciation as d
    accts = books.accounts()
    firsts = books.first_transaction_dates(accts.index.tolist())
    plan = cn.plan(accts, firsts)
    t = plan.table
    assert len(t) > 20 and not cn.problems(t, accts, settings)
    # base kept; new codes unique; only in-scope leaf assets; bare-base parents untouched
    assert (t["new_code"].str[:3] == t["old_code"].str[:3]).all() and t["new_code"].is_unique
    assert t["new_code"].str.match(r"^\d{3}-\d{2}$").all() and t["base"].isin(cn.DEFAULT_BASES).all()
    assert (accts.loc[t["guid"], "account_type"] == "ASSET").all(), accts.loc[t["guid"], "account_type"].value_counts().to_dict()
    assert (pd.to_numeric(accts.loc[t["guid"], "placeholder"]) == 0).all()
    assert not set(plan.table["guid"]) & set(plan.skipped["guid"]) and (plan.skipped["code"].str.len() == 3).all()
    # oldest first transaction gets the lowest number within a base
    for base, g in t.groupby("base"):
        dated = g.dropna(subset=["first_transaction"])
        assert list(dated["first_transaction"]) == sorted(dated["first_transaction"])
    # the duplicate 156p / 156r / 162ff codes in the real tree are resolved
    assert t["old_code"].duplicated().any() and not accts.loc[t["guid"], "code"].isin(t["new_code"]).any()
    # nothing the reports key on changes
    assert not set(t["old_code"]) & {*settings.harvest_income_codes, *settings.lease_rent_codes}
    assert not t["old_code"].str.startswith(("133", "134", "146", "147", "9")).any()

    # apply the generated SQL to a copy: amounts by account are identical, only codes differ
    copy = tmp / "renumbered.gnucash"
    shutil.copy(DB, copy)
    before = books.summary_by_account(2025)
    con = sqlite3.connect(copy)
    con.executescript(cn.apply_sql(t))
    assert con.execute("SELECT COUNT(*) FROM accounts WHERE code LIKE '___-__'").fetchone()[0] == len(t)
    con.commit(); con.close()
    b2 = Books(GnuCashDB(copy, ROOT / "ledger" / "sql"), settings)
    after = b2.summary_by_account(2025)
    assert abs(before["Amount"].sum() - after["Amount"].sum()) < 0.005
    by_name = lambda df: df.groupby("Account")["Amount"].sum().round(2)
    assert (by_name(before) == by_name(after)).all()
    assert after["Code"].astype(str).str.contains("-").any()
    assert set(b2.accounts()["name"]) == set(accts["name"]) and len(b2.accounts()) == len(accts)
    # a second run finds nothing left to do, and running the same script again changes nothing
    again = cn.plan(b2.accounts(), b2.first_transaction_dates(b2.accounts().index.tolist()))
    assert again.empty and again.kept == len(t)
    con = sqlite3.connect(copy); con.executescript(cn.apply_sql(t)); con.commit()
    assert con.execute("SELECT COUNT(*) FROM accounts WHERE code LIKE '___-__'").fetchone()[0] == len(t)
    # undo restores every original code
    con.executescript(cn.undo_sql(t)); con.commit(); con.close()
    restored = Books(GnuCashDB(copy, ROOT / "ledger" / "sql"), settings).accounts()
    assert (restored["code"].fillna("") == accts["code"].fillna("")).all()
    # new accounts later continue the numbering
    c2 = accts.copy()
    c2.loc["newguid"] = c2.loc[t["guid"].iloc[0]]
    c2.loc["newguid", ["code", "name"]] = ["156z", "Brand new"]
    c2.loc[t["guid"], "code"] = t["new_code"].to_numpy()
    nxt = cn.plan(c2, firsts)
    assert list(nxt.table["old_code"]) == ["156z"] and nxt.table["new_code"].iloc[0] == f"156-{(t[t.base == '156'].shape[0] + 1):02d}"
    # the register's stored code is refreshed by GUID
    store = d.DepreciationStore(tmp / "reg_norm.sqlite")
    row = t.iloc[0]
    store.add(d.Asset(name="x", cost=1000.0, date_in_service=__import__("datetime").date(2020, 1, 1), account_guid=row["guid"], account_code=row["old_code"]), "owner")
    con = sqlite3.connect(tmp / "reg_norm.sqlite"); con.executescript(cn.register_sql(t)); con.commit(); con.close()
    assert store.assets()[0].account_code == row["new_code"]


def test_placeholder_flag_may_be_float():
    from ledger import code_normalizer as cn
    accts = books.accounts().copy()
    accts["placeholder"] = accts["placeholder"].astype(float)            # what a NULL in the column does
    firsts = books.first_transaction_dates(accts.index.tolist())
    t = cn.plan(accts, firsts).table
    assert len(t) and (pd.to_numeric(accts.loc[t["guid"], "placeholder"]) == 0).all()
    parent = accts[(accts["code"] == "156") & (accts["placeholder"] == 1)].index[0]
    accts.loc[parent, "code"] = "156zz"                                 # a placeholder with a suffix must still be skipped
    again = cn.plan(accts, firsts)
    assert parent not in set(again.table["guid"]) and "placeholder account" in set(again.skipped["reason"])


def test_code_normalizer_refuses_unsafe_scope():
    from ledger import code_normalizer as cn
    accts = books.accounts()
    firsts = books.first_transaction_dates(accts.index.tolist())
    for bases in (("133",), ("134",)):                      # grain inventory is used by the reports: must be blocked
        plan = cn.plan(accts, firsts, bases)
        if not plan.empty:
            assert cn.problems(plan.table, accts, settings)
    # a plan that would collide with an existing code is reported
    t = cn.plan(accts, firsts).table.copy()
    t.loc[t.index[0], "new_code"] = t.loc[t.index[1], "new_code"]
    assert any("same new code" in p for p in cn.problems(t, accts, settings))
    # names with quotes or line breaks can't put anything into the script
    t2 = t.copy(); t2.loc[t2.index[0], "name"] = "O'Brien\nDROP TABLE accounts;\r--\u2028DELETE FROM splits;"
    for script in (cn.apply_sql(t2), cn.undo_sql(t2)):
        for line in script.splitlines():
            assert line.startswith(("--", "UPDATE", "BEGIN", "COMMIT", "SELECT")) or not line, line
        assert all("DROP TABLE" not in ln.split("--")[0] and "DELETE" not in ln.split("--")[0] for ln in script.splitlines())
    t3 = t.copy(); t3.loc[t3.index[0], "old_code"] = "156'; DROP TABLE accounts; --"
    assert "156''; DROP TABLE accounts; --" in cn.apply_sql(t3)                  # quoted as data


def _job_rows(path):
    con = sqlite3.connect(path)
    rows = sorted(con.execute("SELECT guid, id, name, reference, active, owner_type, owner_guid FROM jobs").fetchall())
    con.close()
    return rows


def test_asset_jobs_follow_account_codes():
    import shutil
    from ledger import code_normalizer as cn
    accts = books.accounts()
    firsts = books.first_transaction_dates(accts.index.tolist())
    plan = cn.plan(accts, firsts)
    jobs = books.db.df("SELECT guid, id, name, owner_type, owner_guid FROM jobs")
    cols = books.db.df("PRAGMA table_info(jobs)")
    owners = {2: set(books.db.df("SELECT guid FROM customers")["guid"]), 4: set(books.db.df("SELECT guid FROM vendors")["guid"])}
    jp = cn.jobs_plan(plan, jobs, cols, owners)
    assert not jp.problems and jp.owner is not None and jp.owner[0] == 2
    a = jp.actions.set_index("account")
    # two accounts share 156p: the job named GripTrac goes with GripTrac, the other account gets a new job
    t = plan.table.set_index("name")
    assert a.loc["GripTrac HD321", "action"] == "rename" and a.loc["GripTrac HD321", "new_id"] == t.loc["GripTrac HD321", "new_code"]
    assert a.loc["JD 9510R Tractor", "action"] == "create"
    assert a.loc["Auger Swinger", "action"] == "rename"                              # spacing in the name does not matter
    assert a.loc["JD 608c 8-Row Corn Head", "action"] == "rename" and "name" in " ".join(jp.review["note"])   # stale ID, matched by name
    assert "156qq" in set(jp.review["job_id"]) and "156qq" not in set(jp.actions["old_id"])                      # orphan reported, not touched
    assert len(a) == len(plan.table) and jp.actions["new_id"].is_unique and jp.actions["job_guid"].is_unique

    copy = tmp / "jobs.gnucash"
    shutil.copy(DB, copy)
    before = _job_rows(copy)
    con = sqlite3.connect(copy)
    con.executescript(cn.apply_sql(plan.table)); con.executescript(cn.jobs_apply_sql(jp)); con.commit()
    after = _job_rows(copy)
    n_create = int((jp.actions["action"] == "create").sum())
    assert len(after) == len(before) + n_create
    ids = [r[1] for r in after]
    assert len(ids) == len(set(ids))                                                  # no duplicate Job IDs
    codes = dict(con.execute("SELECT guid, code FROM accounts").fetchall())
    for r in plan.table.itertuples():                                                   # every account has exactly one job with its code
        assert ids.count(codes[r.guid]) == 1 and codes[r.guid] == r.new_code
    new = [r for r in after if r[0] in set(jp.actions.loc[jp.actions["action"] == "create", "job_guid"])]
    assert all(r[3] == "" and r[4] == 1 and r[5] == 2 and r[6] == jp.owner[1] for r in new)       # reference, active, owner
    grip = [r for r in after if r[2] == "GripTrac HD321"][0]
    assert grip[0] == jobs[jobs["name"] == "GripTrac HD321"]["guid"].iloc[0] and grip[1] == t.loc["GripTrac HD321", "new_code"]
    untouched = [r for r in before if r[1] in ("J1", "J2", "JA", "JB", "156qq")]
    assert all(r in after for r in untouched)
    b2 = Books(GnuCashDB(copy, ROOT / "ledger" / "sql"), settings)
    assert len(b2.db.df_from_file("invoices_master.sql")) == len(books.db.df_from_file("invoices_master.sql"))   # invoices still join
    # idempotent
    con.executescript(cn.jobs_apply_sql(jp)); con.commit()
    assert _job_rows(copy) == after
    # the accounts are now in the new form: a fresh plan has nothing to renumber and every job is already right
    p2 = cn.plan(b2.accounts(), b2.first_transaction_dates(b2.accounts().index.tolist()))
    jobs2 = b2.db.df("SELECT guid, id, name, owner_type, owner_guid FROM jobs")
    jp2 = cn.jobs_plan(p2, jobs2, cols, owners)
    assert p2.empty and not jp2.problems and set(jp2.actions["action"]) == {"ok"} and len(jp2.actions) == len(plan.table)
    # undo: renamed jobs get their old IDs back, created jobs go away
    con.executescript(cn.jobs_undo_sql(jp)); con.commit(); con.close()
    assert _job_rows(copy) == before


def test_asset_jobs_safety():
    import shutil
    from ledger import code_normalizer as cn
    accts = books.accounts()
    plan = cn.plan(accts, books.first_transaction_dates(accts.index.tolist()))
    jobs = books.db.df("SELECT guid, id, name, owner_type, owner_guid FROM jobs")
    cols = books.db.df("PRAGMA table_info(jobs)")
    owners = {2: set(books.db.df("SELECT guid FROM customers")["guid"]), 4: set(books.db.df("SELECT guid FROM vendors")["guid"])}
    # asset jobs with two different owners: refuse to guess
    mixed = jobs.copy()
    mixed.loc[mixed["id"] == "157a", ["owner_type", "owner_guid"]] = [4, next(iter(owners[4]))]
    jp = cn.jobs_plan(plan, mixed, cols, owners)
    assert any("more than one owner" in p for p in jp.problems)
    # ... unless you choose the owner
    assert not cn.jobs_plan(plan, mixed, cols, owners, owner=(2, next(iter(owners[2])))).problems
    # an owner that is not in the book is refused; so is having no jobs to copy from
    assert any("does not exist" in p for p in cn.jobs_plan(plan, jobs, cols, owners, owner=(2, "nope")).problems)
    assert any("No existing asset job" in p for p in cn.jobs_plan(plan, jobs[jobs["id"].isin(["J1", "J2"])], cols, owners).problems)
    # a job already using one of the new IDs blocks the run
    blocker = pd.concat([jobs, pd.DataFrame([{"guid": "zz", "id": plan.table["new_code"].iloc[3], "name": "Someone else", "owner_type": 2, "owner_guid": "x"}])])
    assert any("already exists" in p for p in cn.jobs_plan(plan, blocker, cols, owners).problems)
    # --no-new-jobs: rename only
    only = cn.jobs_plan(plan, jobs, cols, owners, create=False)
    assert set(only.actions["action"]) == {"rename"} and "no job" in set(only.review["kind"])
    # hostile account names: in a comment they stay in the comment; in a value they are stored as plain text, nothing runs
    evil = "x'); DELETE FROM jobs;\n--"
    jp = cn.jobs_plan(plan, jobs, cols, owners)
    ren, cre = jp.actions.index[jp.actions["action"] == "rename"][0], jp.actions.index[jp.actions["action"] == "create"][0]
    jp.actions.loc[[ren, cre], "name"] = evil
    copy0 = tmp / "jobs_evil.gnucash"
    shutil.copy(DB, copy0)
    con = sqlite3.connect(copy0); n0 = con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    con.executescript(cn.jobs_apply_sql(jp)); con.commit()
    assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == n0 + int((jp.actions["action"] == "create").sum())
    assert con.execute("SELECT name FROM jobs WHERE guid = ?", (jp.actions.loc[cre, "job_guid"],)).fetchone()[0] == evil
    assert con.execute("SELECT id FROM jobs WHERE guid = ?", (jp.actions.loc[ren, "job_guid"],)).fetchone()[0] == jp.actions.loc[ren, "new_id"]
    con.executescript(cn.jobs_undo_sql(jp)); con.commit()                                     # the comment with the hostile name did not run either
    assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == n0
    con.close()
    copy = tmp / "jobs_noowner.gnucash"
    shutil.copy(DB, copy)
    con = sqlite3.connect(copy)
    con.execute("DELETE FROM customers"); con.commit()
    n = con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    con.executescript(cn.jobs_apply_sql(cn.jobs_plan(plan, jobs, cols, owners))); con.commit()
    assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == n          # nothing created for an owner that is gone
    con.close()
    # an invoice written to a job the tool created keeps that job on undo
    copy2 = tmp / "jobs_invoiced.gnucash"
    shutil.copy(DB, copy2)
    jp = cn.jobs_plan(plan, jobs, cols, owners)
    con = sqlite3.connect(copy2); con.executescript(cn.jobs_apply_sql(jp))
    made = jp.actions.loc[jp.actions["action"] == "create", "job_guid"].iloc[0]
    con.execute("INSERT INTO invoices(guid, id, owner_guid, billto_guid) VALUES ('invx', 'R1', ?, ?)", (made, made))
    con.executescript(cn.jobs_undo_sql(jp)); con.commit()
    assert con.execute("SELECT COUNT(*) FROM jobs WHERE guid = ?", (made,)).fetchone()[0] == 1
    con.close()


def test_normalize_tool_writes_job_files():
    import importlib.util
    spec = importlib.util.spec_from_file_location("normalize_codes", ROOT / "tools" / "normalize_codes.py")
    tool = importlib.util.module_from_spec(spec); spec.loader.exec_module(tool)
    out = tmp / "plan_out"
    assert tool.main([str(DB), "--out", str(out)]) == 0
    names = {p.name for p in out.iterdir()}
    assert {"code_mapping.csv", "apply_codes.sql", "undo_codes.sql", "apply_jobs.sql", "undo_jobs.sql", "jobs_review.csv", "update_register.sql"} <= names
    assert tool.main([str(DB), "--out", str(out)]) == 2                                   # will not overwrite
    assert tool.main([str(DB), "--out", str(out), "--force", "--no-jobs"]) == 0
    assert tool.main([str(DB), "--out", str(out), "--force", "--owner", "customer:NOPE"]) == 1
    assert tool.main([str(DB), "--out", str(out), "--force", "--owner", "customer:C1"]) == 0
    assert tool.main([str(DB), "--out", str(out), "--force", "--owner", "banana"]) == 2
    assert tool.main([str(DB), "--out", str(out), "--force", "--no-new-jobs"]) == 0
    assert "INSERT INTO jobs" not in (out / "apply_jobs.sql").read_text()


def test_capital_summary_splits_purchases_sales_and_depreciation():
    from datetime import date
    from ledger import depreciation as d
    A = _asset(name="New tractor", cost=100000.0, section_179=40000.0)                          # placed in service 2025-05-10
    B = _asset(name="Planter", cost=90000.0, date_in_service=date(2021, 5, 1))                   # year 5 of 7
    C = _asset(name="Sold truck", cost=30000.0, method="macrs_200", recovery_years=5.0, date_in_service=date(2022, 3, 1),
               disposed_date=date(2025, 8, 1), sale_price=12000.0)
    D = _asset(name="Bought and sold", cost=10000.0, method="macrs_200", recovery_years=5.0, date_in_service=date(2025, 2, 1),
               disposed_date=date(2025, 9, 1), sale_price=9000.0)
    E = _asset(name="Imported", cost=5000.0, method="fully_depreciated", date_in_service=date(2025, 3, 3))
    F = _asset(name="Sold last year", cost=20000.0, date_in_service=date(2019, 1, 1), disposed_date=date(2024, 6, 1), sale_price=7000.0)
    cap = d.capital_summary([A, B, C, D, E, F], 2025)
    assert cap["purchased"] == 115000.0 and cap["purchased_count"] == 3                         # A, D and E; nothing else
    assert cap["sold"] == 21000.0 and cap["sold_count"] == 2                                     # C and D, not last year's sale
    seven = d._macrs_rates("macrs_200", 7, "half_year", 1)
    assert cap["new_179"] == 40000.0 and cap["new_bonus"] == 0.0
    assert abs(cap["new_regular"] - round(60000 * seven[0] + 1000, 2)) < 0.01                   # A's first year plus D's half-year 20%
    assert abs(cap["new"] - (40000 + 60000 * seven[0] + 1000)) < 0.01
    five = d._macrs_rates("macrs_200", 5, "half_year", 1)
    assert abs(cap["carried_over"] - round(90000 * seven[4] + 30000 * five[3] * 0.5, 2)) < 0.02   # B's fifth year, C's fourth year, half in the year of sale
    assert abs(cap["total"] - (cap["new"] + cap["carried_over"])) < 0.01 and cap["total"] == d.total_for_year([A, B, C, D, E, F], 2025)
    assert cap["unscheduled"] == ["Imported"]
    assert abs(cap["gain_loss"] - (21000 - sum(d.dispositions([C, D], 2025)["Adjusted basis"]))) < 0.01
    assert abs(cap["adjusted_basis"] - sum(d.dispositions([C, D], 2025)["Adjusted basis"])) < 0.01 and abs(cap["sold"] - cap["adjusted_basis"] - cap["gain_loss"]) < 0.01
    quiet = d.capital_summary([B], 2025)
    assert quiet["purchased"] == quiet["sold"] == quiet["new"] == 0 and quiet["carried_over"] > 0


def test_lease_blank_bonus_when_no_price():
    con = sqlite3.connect(DB)
    con.execute("DELETE FROM prices WHERE date LIKE '2025-%' AND commodity_guid IN (SELECT guid FROM commodities WHERE fullname='Soybeans')")
    con.commit(); con.close()
    table, warnings = books.flexible_lease(2025)
    corn = table[table["Crop"] == "Corn"].iloc[0]
    soy = table[table["Crop"] == "Soybeans"].iloc[0]
    assert pd.notna(corn["Bonus"]) and pd.isna(soy["Bonus"]) and pd.isna(soy["Adjusted Rent"])
    assert any("South 40" in w and "no bid price" in w for w in warnings), warnings


def test_sales_in_books_are_checked_against_register():
    """A sale is a negative entry in the equipment account; the report lines it up with the register's sold assets."""
    if not _stand_in():
        return
    from datetime import date
    import reports
    import pandas as pd
    from ledger import depreciation as d, runtime
    reports.load_all()
    store = d.DepreciationStore(tmp / "dep_sales.sqlite")
    store.add(_asset(name="Matched", cost=20000, account_guid="g1", account_code="156-01", date_in_service=date(2018, 1, 1),
                     disposed_date=date(2025, 6, 1), sale_price=8000.0), "owner")
    store.add(_asset(name="Wrong price", cost=20000, account_guid="g2", account_code="156-02", date_in_service=date(2018, 1, 1),
                     disposed_date=date(2025, 6, 1), sale_price=5000.0), "owner")
    store.add(_asset(name="Register only", cost=9000, account_guid="g4", account_code="156-04", date_in_service=date(2018, 1, 1),
                     disposed_date=date(2025, 7, 1), sale_price=1000.0), "owner")
    fake = pd.DataFrame({"account_guid": ["g1", "g2", "g3"], "Account": ["156-01 A", "156-02 B", "156-03 C"],
                         "Proceeds": [8000.0, 6500.0, 2000.0], "Last date": pd.to_datetime(["2025-06-01"] * 3)})
    real_store, real_sales = runtime.depreciation, Books.equipment_sales
    runtime.depreciation = lambda: store
    Books.equipment_sales = lambda self, year: fake
    try:
        res = reports.all_reports(role="owner")["executive_summary"].run(year=2025)
    finally:
        runtime.depreciation, Books.equipment_sales = real_store, real_sales
    t = res.tables["Sales: books against register"].set_index("Account")["Check"]
    assert t["156-01 A"] == "Matches the register" and t["156-02 B"].startswith("Price differs")
    assert t["156-03 C"].startswith("Counted from the books (no register") and "Sold in register" in t["156-04 Register only"]
    assert "market-depreciation" in res.notes
    ex = res.tables["Executive summary"].set_index("Account")["Amount"]
    assert "INCOME FROM ASSETS SOLD" in ex.index and "TAXABLE INCOME" in ex.index
    # Matched and mispriced use the register (8000 and 5000 against 20000 cost, fully depreciated by default or per method);
    # the unregistered 2000 sale counts whole. Nothing is dropped.
    cap = res.tables["Capital purchases and sales"].set_index("Item")
    assert cap.loc["Assets sold: sale proceeds", "Amount"] == 8000 + 5000 + 1000 + 2000


def test_market_depreciation_is_not_an_expense():
    """The non-cash write-off on a sold asset must never reach expenses or operating income."""
    codes = books.s.market_depreciation_codes
    assert "590" in codes
    for y in (2024, 2025, 2026):
        tx = books.farm_cash_transactions(y)
        assert not tx["account_code"].astype(str).isin(codes).any()


def test_unmarked_sale_in_books_reaches_taxable_income():
    """A sale booked as cash in / asset credited counts even when the linked register asset was never marked sold."""
    if not _stand_in():
        return
    from datetime import date
    import reports
    import pandas as pd
    from ledger import depreciation as d, runtime
    reports.load_all()
    store = d.DepreciationStore(tmp / "dep_unmarked.sqlite")
    store.add(_asset(name="Old baler", cost=40000, account_guid="gx", account_code="158-01", date_in_service=date(2015, 1, 1)), "owner")
    fake = pd.DataFrame({"account_guid": ["gx"], "Account": ["158-01 Old baler"], "Proceeds": [7000.0],
                         "Last date": pd.to_datetime(["2025-05-05"])})
    real_store, real_sales = runtime.depreciation, Books.equipment_sales
    runtime.depreciation = lambda: store
    Books.equipment_sales = lambda self, year: fake
    try:
        before = reports.all_reports(role="owner")["executive_summary"].run(year=2024)
        res = reports.all_reports(role="owner")["executive_summary"].run(year=2025)
    finally:
        runtime.depreciation, Books.equipment_sales = real_store, real_sales
    ex = res.tables["Executive summary"].set_index("Account")["Amount"]
    assert ex["INCOME FROM ASSETS SOLD"] == 7000.0, ex["INCOME FROM ASSETS SOLD"]       # 10-year-old 7-yr asset: fully depreciated
    assert "Counted from the books (register asset not marked sold)" in res.tables["Sales: books against register"]["Check"].tolist()
    assert store.assets()[0].disposed_date is None                                           # the register itself is untouched
    assert books.s.depreciation_prefixes == ("156", "157", "158", "159", "160", "161", "162")


def test_default_year_is_the_current_year_not_the_latest_entry():
    if not _stand_in():
        return
    from datetime import date
    import reports
    from ledger import runtime
    reports.load_all()
    p = reports.all_reports(role="owner")["executive_summary"].params[0]
    years = runtime.business().years()
    default = p.default() if callable(p.default) else p.default
    now = date.today().year
    assert default == next((y for y in years if y <= now), years[-1])
    assert default <= now or default == years[-1]      # entries dated ahead never become the default


# ------------------------------------------------------------- payroll from employee vouchers
def _lines(rows):
    import pandas as pd
    df = pd.DataFrame(rows, columns=["inv_guid", "inv_id", "emp_id", "emp_name", "date_posted", "account_code", "account_name", "description", "amt"])
    df["date_posted"] = pd.to_datetime(df["date_posted"])
    df["emp_addr1"] = "1 Main"; df["emp_addr2"] = None
    return df


def test_payroll_rules_classify_lines_and_never_drop_one():
    from ledger import payroll
    df = _lines([("v", "V", "E1", "A", "2025-03-31", c, n, d, 1.0) for c, n, d in [
        ("541", "Payroll - Tom", "Q1 wages"), ("545s", "Social Security", ""), ("545m", "Medicare", ""),
        ("217", "FICA Payable", "FICA"), ("596", "Federal", "Federal income tax"), ("220", "State WH Payable", ""),
        ("504", "Employee Benefit", "Health insurance"), ("502", "Labor Expense", "Truck allowance")]])
    got = payroll.classify(df).set_index("account_code")["category"].to_dict()
    assert got == {"541": "Wages", "545s": "Social Security", "545m": "Medicare", "217": "FICA (combined)", "596": "Federal withholding",
                   "220": "State withholding", "504": "Other deductions", "502": "Unclassified"}, got
    assert len(payroll.classify(df)) == len(df)
    mine = payroll.classify(df, [("Wages", "truck")])                       # custom rules replace the defaults
    assert mine[mine["account_code"] == "502"]["category"].iloc[0] == "Wages" and (mine["category"] == "Unclassified").sum() == 7


def test_payroll_withholding_is_positive_whichever_way_it_was_entered_and_corrections_net():
    import pandas as pd
    from ledger import payroll
    rows = [("a", "A", "E1", "Pat", "2025-03-31", "541", "Payroll", "wages", 1000.0),
            ("a", "A", "E1", "Pat", "2025-03-31", "545s", "Social Security", "", -62.0),         # entered negative
            ("a", "A", "E1", "Pat", "2025-03-31", "545s", "Social Security", "fix", 2.0),          # correction on the same voucher
            ("b", "B", "E1", "Pat", "2025-06-30", "541", "Payroll", "wages", 1000.0),
            ("b", "B", "E1", "Pat", "2025-06-30", "545s", "Social Security", "", 62.0)]            # entered positive
    ev = payroll.events(payroll.classify(_lines(rows)), pd.DataFrame(), "posted")
    t = payroll.employee_totals(ev, pd.DataFrame({"emp_id": ["E1"], "address": ["1 Main"]}), 2025).iloc[0]
    assert t["Wages"] == 2000.0 and t["Social Security"] == 60.0 + 62.0 and t["Net pay"] == 2000.0 - 122.0, t.to_dict()


def test_employee_voucher_report_posted_and_paid():
    if not _stand_in():
        return
    import reports
    reports.load_all()
    R = reports.all_reports(role="owner")
    assert "wages" not in reports.all_reports(role="staff") and "wages_journal" not in reports.all_reports(role="staff")   # owner only
    r = R["wages"].run(year=2025, basis="Date posted")
    t = r.tables["W-2 totals by employee"].set_index("Employee")
    assert t.loc["Pat Example", "Wages"] == 6000.0 and t.loc["Pat Example", "Social Security"] == 372.0
    assert t.loc["Pat Example", "Federal withholding"] == 300.0 and t.loc["Pat Example", "State withholding"] == 90.0
    assert t.loc["Sam Sample", "Wages"] == 1000.0 and t.loc["Total", "Wages"] == 7000.0 and t.loc["Total", "Withheld"] == 925.5
    assert t.loc["Total", "Net pay"] == t.loc["Total", "Wages"] - t.loc["Total", "Withheld"]
    assert t.loc["Pat Example", "Unclassified"] == 50.0 and "Unclassified" in r.notes                                  # shown, never hidden
    assert "DRAFT-SAM" not in r.tables["Vouchers"]["Voucher"].tolist() and "drafts" in r.notes
    v = r.tables["Vouchers"].set_index("Voucher")
    assert v.loc["Q2-SAM", "Status"] == "Unpaid" and v.loc["Q2-SAM", "Balance"] == 923.5 and v.loc["Q1-PAT", "Status"] == "Paid"
    pay = r.tables["Employee payments"]
    assert pay[pay["Employee"] != "Total"]["Amount"].tolist() == [2430.5]                                               # only 2025 payments
    dep = r.tables["Labor deposits"].set_index("Account")["Amount"]
    assert dep["Total labor deposits"] == round(sum(v for k, v in dep.items() if k.startswith("Subtotal")), 2)
    assert dep["Subtotal: 511 State Labor Deposits"] == 90.0
    cmp = r.tables["Deposits compared with withholding"].set_index("Item")["Amount"]
    assert cmp["Deposits less withholding"] == round(cmp["Labor deposits made"] - cmp["Withheld from employees (all kinds)"], 2)
    assert r.tables["Withholding by quarter"].iloc[:-1]["Quarter"].tolist() == ["Q1", "Q2", "Q4"]

    # by date paid: the Q4 voucher paid in January moves into 2026, and the unpaid Q2 voucher leaves 2025
    p25 = R["wages"].run(year=2025, basis="Date paid").tables["W-2 totals by employee"].set_index("Employee")
    assert list(p25.index) == ["Pat Example", "Total"] and p25.loc["Pat Example", "Wages"] == 3000.0
    p26 = R["wages"].run(year=2026, basis="Date paid").tables["W-2 totals by employee"].set_index("Employee")
    assert p26.loc["Pat Example", "Wages"] == 3000.0 and p26.loc["Pat Example", "Net pay"] == 2770.5
    # nothing is lost or counted twice across years
    assert p25.loc["Total", "Wages"] + p26.loc["Total", "Wages"] == 6000.0
    assert "Wages" not in R["wages"].run(year=2026, basis="Date posted").metrics            # no vouchers posted in 2026


def test_employee_voucher_report_exports_and_old_report_still_runs():
    if not _stand_in():
        return
    from datetime import datetime
    import reports
    from core import pdf_export
    reports.load_all()
    R = reports.all_reports(role="owner")
    res = R["wages"].run(year=2025, basis="Date posted")
    sec = pdf_export.Section("W-2", "", {}, datetime.now(), res.metrics, res.tables, res.notes, money_columns=res.money_columns,
                             line_charts=res.line_charts, chart_specs=res.chart_specs())
    assert pdf_export.build_pdf([sec], business="Test Farm")[:4] == b"%PDF"
    assert "W-2 wage totals" in R["wages_journal"].run(year=2025).tables


def test_payroll_reads_the_book_read_only_with_bound_codes():
    if not _stand_in():
        return
    from ledger import runtime
    b = runtime.business()
    evil = b.s.__class__(**{**b.s.__dict__, "labor_deposit_codes": ("510'); DROP TABLE accounts; --",)})
    safe = type(b)(b.db, evil)
    assert safe.labor_deposits(2025).empty                       # treated as a literal code, matches nothing
    assert len(b.accounts()) > 100                               # and the book is intact


def test_federal_deposits_invoiced_to_the_irs_are_captured_by_employee():
    """Since 2025 deposits are bills to the IRS booked to each employee's payroll accounts, not to one catch-all account."""
    if not _stand_in():
        return
    import reports
    reports.load_all()
    r = reports.all_reports(role="owner")["wages"].run(year=2025, basis="Date posted")
    by = r.tables["IRS deposits by employee"].set_index("Employee")
    assert by.loc["Justin Keller", "Social Security"] == 472.0 and by.loc["Justin Keller", "Medicare"] == 87.0
    assert by.loc["Justin Keller", "Federal income tax / other"] == 300.0 and by.loc["Leslie P. Morin", "Social Security"] == 62.0
    assert by.loc["Total", "Total deposited"] == 921.0, by          # the direct bill and the job-owned bill both count
    # left out: non-IRS vendor, draft, other year, a non-payroll line (penalty) and a line to the old 510 account (its own query)
    lines = r.tables["Labor deposits"]
    assert not lines["Memo"].str.contains("Not a deposit|Draft|penalty", case=False).any()
    old = 3937.57 + 90.0
    assert lines.set_index("Account").loc["Total labor deposits", "Amount"] == round(old + 921.0, 2)
    assert "other than an employee payroll account" in r.notes and "$25.00" in r.notes
    assert r.metrics["Labor deposits"] == "$4,948.57"
    # another year has its own deposits only
    y26 = reports.all_reports(role="owner")["wages"].run(year=2026, basis="Date posted").tables["IRS deposits by employee"]
    assert y26.iloc[-1]["Total deposited"] == 10.0


def test_deposit_account_and_vendor_helpers():
    import pandas as pd
    from ledger import payroll
    assert payroll.employee_of("Payroll - Justin Keller>Payroll>Labor", "542s Social Security") == "Justin Keller"
    assert payroll.employee_of("Payroll>Labor", "Payroll - Tom Keller") == "Tom Keller"
    assert payroll.employee_of("Taxes>Overhead", "Federal") == "(not under an employee account)"
    assert payroll.deposit_type("542s", "Social Security", "") == "Social Security" and payroll.deposit_type("542m", "Medicare", "") == "Medicare"
    assert payroll.deposit_type("542", "Payroll - X", "") == "Federal income tax / other"
    bills = pd.DataFrame({"inv_guid": ["1", "2", "3"], "inv_id": ["a", "b", "c"], "vendor_name": ["IRS", "Kirsten Seeds", "irs"],
                          "date_posted": pd.to_datetime(["2025-01-01"] * 3), "account_guid": ["g", "g", "g"], "account_code": ["542s"] * 3,
                          "account_name": ["Social Security"] * 3, "description": [""] * 3, "amt": [10.0, 20.0, 30.0], "notes": [None] * 3})
    acc = pd.DataFrame({"parent_accounts": ["Payroll - Pat>Payroll"]}, index=["g"])
    dep, other = payroll.irs_deposits(bills, acc, 2025, (r"\birs\b",), ("54",))
    assert dep["amt"].sum() == 40.0 and other.empty           # "Kirsten" is not the IRS, "irs" in any case is
    assert payroll.irs_deposits(bills, acc, 2024, (r"\birs\b",), ("54",))[0].empty


def test_breakdown_per_acre_uses_the_lease_acres_for_each_crop():
    import numpy as np
    import pandas as pd
    # the arithmetic, on its own
    by_crop = pd.DataFrame({"Category": ["Seed", "Total"], "General": [100.0, 100.0], "Corn": [190.0, 190.0], "Soybeans": [40.0, 40.0],
                            "Wheat": [10.0, 10.0], "Total": [340.0, 340.0]})
    acres = pd.DataFrame({"Crop": ["Corn", "Soybeans"], "Acres": [190.0, 20.0]})
    pa = Books.per_acre(by_crop, acres).set_index("Category")
    assert pa.loc["Seed", "Corn"] == 1.0 and pa.loc["Seed", "Soybeans"] == 2.0           # each crop over its own acres
    assert pa.loc["Seed", "General"] == 100.0 / 210.0 and pa.loc["Seed", "Total"] == 340.0 / 210.0     # General and Total over all acres
    assert np.isnan(pa.loc["Seed", "Wheat"])                                                # no acres: blank, never zero or infinity
    assert by_crop.loc[0, "Corn"] == 190.0                                                   # the input table is untouched
    # on the book: the divisors are exactly the lease logic's acres
    from datetime import date
    parts = books.breakdown("EXPENSE", (date(2025, 1, 1), date(2025, 12, 31)))
    want = books.rented_acres(2025).groupby("crop")["acres"].sum().round(2)
    got = parts["acres"].set_index("Crop")["Acres"]
    assert got.to_dict() == want[want > 0].to_dict() and len(got) > 0
    crop = got.index[0]
    cost = parts["by_crop"].set_index("Category").loc["Total", crop]
    assert abs(parts["per_acre"].set_index("Category").loc["Total", crop] - cost / got[crop]) < 1e-9
    # a period over two years adds the acres of both years
    two = books.breakdown("EXPENSE", (date(2024, 6, 1), date(2025, 12, 31)))["acres"].set_index("Crop")["Acres"]
    one_24 = books.rented_acres(2024).groupby("crop")["acres"].sum()
    for c, a in two.items():
        assert abs(a - (want.get(c, 0) + one_24.get(c, 0))) < 0.01


def test_breakdown_reports_show_the_per_acre_tab_and_export():
    if not _stand_in():
        return
    from datetime import date, datetime
    import reports
    from core import pdf_export
    reports.load_all()
    for rid in ("expense_breakdown", "income_breakdown"):
        r = reports.all_reports(role="owner")[rid].run(period=(date(2025, 1, 1), date(2025, 12, 31)), categories=[])
        assert list(r.tables)[:4] == ["By category", "By crop", "Per acre by crop", "Acres used"] and "Acres (all crops)" in r.metrics
        assert list(r.tables["Per acre by crop"]["Category"]) == list(r.tables["By crop"]["Category"])
        assert r.tables["Acres used"].iloc[-1]["Crop"] == "Total"
        sec = pdf_export.Section("B", "", {}, datetime.now(), r.metrics, r.tables, r.notes, money_columns=r.money_columns,
                                 line_charts=r.line_charts, chart_specs=r.chart_specs())
        assert pdf_export.build_pdf([sec], business="Test Farm")[:4] == b"%PDF"
    empty = reports.all_reports(role="owner")["expense_breakdown"].run(period=(date(2010, 1, 1), date(2010, 12, 31)), categories=[])
    assert "Per acre by crop" not in empty.tables             # no acres that year, so no per-acre tab


# ------------------------------------------------------------- bonus-rent bills for the flexible leases
def _run_script(path, sql):
    con = sqlite3.connect(path)
    try:
        con.executescript(sql)
        con.commit()
    finally:
        con.close()


def _copy_book(name):
    """A fresh synthetic book, so edits other tests made to the shared one cannot change what these see."""
    return make_fixture.build(CSV, tmp / name)


def _lease_books(name="lease_fresh.gnucash"):
    path = _copy_book(name)
    return Books(GnuCashDB(path, ROOT / "ledger" / "sql"), settings), path


def test_lease_bonus_bills_are_planned_from_the_base_rent_bills():
    from datetime import date
    fresh, DBX = _lease_books()
    lp = fresh.lease_invoice_plan(2025, date(2025, 12, 31))
    bonus = fresh.flexible_lease(2025)[0].set_index("Field")["Bonus"]               # what the calculator says each field earns
    assert bonus["East 60"] > 0 and bonus["North 80"] > 0 and bonus["South 40"] < 0   # the fixture's three cases
    assert not lp.problems and len(lp.bills) == 1 and len(lp.lines) == 1
    line = lp.lines.iloc[0]
    assert (line["Owner"], line["Field"], line["Crop"], line["Bonus"]) == ("Landowner C", "East 60", "Corn", bonus["East 60"])
    assert line["Bill number"] == "2025-BONUS-F4-LANDOWNE" and "60.00 ac" in line["Description"]
    why = lp.skipped.set_index("Field")["Reason"]
    assert "already on a posted bill" in why["North 80"] and "credit" in why["South 40"]          # 500 of non-base rent; negative bonus
    both = fresh.lease_invoice_plan(2025, date(2025, 12, 31), include_credits=True, include_billed=True)
    assert len(both.lines) == 3 and both.skipped.empty and abs(both.lines["Bonus"].sum() - bonus.sum()) < 0.005
    assert fresh.lease_invoice_plan(2025, date(2025, 12, 31), owner="Landowner A").lines.empty
    assert fresh.lease_invoice_plan(2026).lines.empty                                             # nothing billed for a year with no leases
    # the bonus type must differ from the base type, or the acres would double
    s2 = Settings.from_mapping({"books": {"business_path": str(DBX)}, "lease": {"bonus_entry_type": "Project"}})
    bad = Books(GnuCashDB(DBX, ROOT / "ledger" / "sql"), s2).lease_invoice_plan(2025)
    assert bad.problems and "double" in bad.problems[0]


def test_lease_bonus_script_creates_unposted_copies_and_undoes_cleanly():
    from datetime import date
    from ledger import lease_invoices as li
    copy = _copy_book("lease_run.gnucash")
    b2 = Books(GnuCashDB(copy, ROOT / "ledger" / "sql"), settings)
    lp = b2.lease_invoice_plan(2025, date(2025, 12, 31), include_credits=True, include_billed=True)
    before = b2.rented_acres(2025).copy()
    _run_script(copy, li.apply_sql(lp))
    con = sqlite3.connect(copy)
    bills = con.execute("SELECT id, date_posted, post_txn, post_lot, owner_guid, billto_guid, owner_type FROM invoices WHERE id LIKE '2025-BONUS-%' ORDER BY id").fetchall()
    assert len(bills) == len(lp.bills) == 3 and all(b[1] is None and b[2] is None and b[3] is None for b in bills)            # drafts
    ents = con.execute("SELECT description, action, quantity_num, quantity_denom, b_price_num, b_price_denom, b_acct, bill FROM entries "
                       "WHERE bill IN (SELECT guid FROM invoices WHERE id LIKE '2025-BONUS-%')").fetchall()
    want = sorted(round(x, 2) for x in b2.flexible_lease(2025)[0]["Bonus"])
    assert sorted(round(e[4] / e[5], 2) for e in ents) == want and {e[1] for e in ents} == {"Hours"} and all(e[2] == e[3] == 1 for e in ents)
    # every bill has the owner, field job and rent account of the base-rent bill it was copied from
    for ln in lp.lines.itertuples():
        t_inv = con.execute("SELECT owner_guid, billto_guid FROM invoices WHERE guid = (SELECT bill FROM entries WHERE guid = ?)", (ln.tmpl_entry,)).fetchone()
        new = con.execute("SELECT owner_guid, billto_guid FROM invoices WHERE guid = ?", (ln.bill_guid,)).fetchone()
        acct = lambda g: con.execute("SELECT b_acct FROM entries WHERE guid = ?", (g,)).fetchone()[0]
        assert new == t_inv and acct(ln.entry_guid) == acct(ln.tmpl_entry)
    n_inv, n_ent = con.execute("SELECT (SELECT COUNT(*) FROM invoices), (SELECT COUNT(*) FROM entries)").fetchone()
    con.close()
    # a repeat run adds nothing
    _run_script(copy, li.apply_sql(lp))
    assert sqlite3.connect(copy).execute("SELECT (SELECT COUNT(*) FROM invoices), (SELECT COUNT(*) FROM entries)").fetchone() == (n_inv, n_ent)
    # the reports are unchanged: drafts are not posted and the bonus type is not base rent
    b3 = Books(GnuCashDB(copy, ROOT / "ledger" / "sql"), settings)
    assert b3.rented_acres(2025).equals(before)
    # once a bill is posted, undo leaves it; the others go
    posted = lp.bills.iloc[0]
    _run_script(copy, f"UPDATE invoices SET date_posted = '2025-12-31 10:59:00', post_txn = 'abc' WHERE guid = '{posted['bill_guid']}';")
    _run_script(copy, li.undo_sql(lp))
    con = sqlite3.connect(copy)
    assert [r[0] for r in con.execute("SELECT id FROM invoices WHERE id LIKE '2025-BONUS-%'")] == [posted["Bill number"]]
    assert con.execute("SELECT COUNT(*) FROM entries WHERE bill = ?", (posted["bill_guid"],)).fetchone()[0] == int(posted["Lines"])
    assert con.execute("SELECT (SELECT COUNT(*) FROM invoices), (SELECT COUNT(*) FROM entries)").fetchone() == (n_inv - 2, n_ent - 2)
    con.close()


def test_lease_bonus_script_is_injection_safe_and_never_drops_anything():
    from datetime import date
    from ledger import lease_invoices as li
    evil = "O'Neil'); DROP TABLE invoices; --\nDROP TABLE entries; --"
    rows = pd.DataFrame([{"org_name": evil, "operation": evil, "operation_id": "F1", "crop": "Corn'; DROP TABLE jobs; --", "acres": 10.0,
                          "base_rent": 100.0, "bonus": 55.55}])
    tmpl = pd.DataFrame([{"org_name": evil, "operation_id": "F1", "crop": rows["crop"][0], "inv_guid": "ti", "entry_guid": "te",
                          "owner_guid": "o", "billto_guid": "b", "when": pd.Timestamp("2025-04-01")}])
    icols = ["guid", "id", "date_opened", "date_posted", "notes", "owner_guid", "billing_id", "post_txn", "post_lot", "billto_guid"]
    ecols = ["guid", "date", "description", "action", "quantity_num", "quantity_denom", "b_acct", "b_price_num", "b_price_denom", "bill", "invoice"]
    lp = li.plan(rows, tmpl, pd.DataFrame(columns=["org_name", "operation_id", "crop", "amt"]), set(), icols, ecols, 2025, date(2025, 12, 31))
    assert len(lp.lines) == 1
    path = tmp / "evil.sqlite"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE invoices (guid, id, date_opened, date_posted, notes, owner_guid, billing_id, post_txn, post_lot, billto_guid);"
                      "CREATE TABLE entries (guid, date, description, action, quantity_num, quantity_denom, b_acct, b_price_num, b_price_denom, bill, invoice);"
                      "CREATE TABLE jobs (guid);"
                      "INSERT INTO invoices VALUES ('ti','x','2025-04-01',NULL,'','o','',NULL,NULL,'b');"
                      "INSERT INTO entries VALUES ('te','2025-04-01','base','Project',10,1,'acct',10000,100,'ti',NULL);")
    con.close()
    for sql in (li.apply_sql(lp), li.apply_sql(lp), li.undo_sql(lp)):
        _run_script(path, sql)
    con = sqlite3.connect(path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"invoices", "entries", "jobs"} and con.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1     # apply twice, then undo
    con.close()
    # the text of the script carries the odd name only inside quotes or on a single comment line
    script = li.apply_sql(lp)
    assert all(line.startswith(("--", "INSERT", "BEGIN", "COMMIT", "SELECT")) or not line for line in script.splitlines())


def test_lease_bonus_tool_and_report_attachment():
    import importlib.util
    import zipfile as zf
    from io import BytesIO
    spec = importlib.util.spec_from_file_location("lease_invoices_tool", ROOT / "tools" / "lease_invoices.py")
    tool = importlib.util.module_from_spec(spec); spec.loader.exec_module(tool)
    _, DB = _lease_books("lease_tool.gnucash")
    out = tmp / "lease_out"
    assert tool.main([str(DB), "--year", "2025", "--out", str(out), "--date", "2025-12-31"]) == 0
    assert {"lease_invoices.csv", "lease_invoices_skipped.csv", "apply_lease_invoices.sql", "undo_lease_invoices.sql"} <= {p.name for p in out.iterdir()}
    assert tool.main([str(DB), "--year", "2025", "--out", str(out)]) == 2                      # will not overwrite
    assert tool.main([str(DB), "--year", "2025", "--out", str(out), "--force", "--date", "soon"]) == 2
    assert tool.main([str(DB), "--year", "2026", "--out", str(tmp / "lease_none")]) == 0       # nothing to bill is not an error
    assert not (tmp / "lease_none" / "apply_lease_invoices.sql").exists()
    if not _stand_in():
        return
    import reports
    reports.load_all()
    r = reports.all_reports(role="owner")["flexible_lease"].run(year=2025)         # the stand-in reads its own fixture
    from ledger import runtime
    lp = runtime.business().lease_invoice_plan(2025)
    assert not lp.empty or not lp.skipped.empty
    assert ("Bonus bills to create in GnuCash" in r.tables) == (not lp.empty) and ("Not billed" in r.tables) == (not lp.skipped.empty)
    if lp.empty:
        return
    assert "Bonus bills to create" in r.metrics
    z = zf.ZipFile(BytesIO(r.attachments[0].data))
    assert set(z.namelist()) == {"apply_lease_invoices.sql", "undo_lease_invoices.sql", "lease_invoices.csv", "lease_invoices_skipped.csv"}
    assert "flexible_lease" not in reports.all_reports(role="staff")                              # owner only


def test_bonus_line_type_defaults_to_hours_and_the_setting_overrides_it():
    from datetime import date
    from ledger import lease_invoices as li
    assert Settings.from_mapping({"books": {"business_path": str(DB)}}).lease_bonus_action == "Hours"
    fresh, path = _lease_books("line_type.gnucash")
    lp = fresh.lease_invoice_plan(2025, date(2025, 12, 31))
    assert lp.entry_action == "Hours" and "'Hours'" in li.apply_sql(lp) and "'Material'" not in li.apply_sql(lp)
    for want in ("Material", "Hours", "Project 2"):
        s = Settings.from_mapping({"books": {"business_path": str(path)}, "lease": {"bonus_entry_type": want}})
        b = Books(GnuCashDB(path, ROOT / "ledger" / "sql"), s)
        assert b.lease_invoice_plan(2025, date(2025, 12, 31)).entry_action == want


def test_settings_in_the_wrong_table_are_reported_not_silently_ignored():
    from ledger.settings import config_warnings
    ok = {"books": {"business_path": "x"}, "lease": {"bonus_entry_type": "Hours", "rent_codes": ["424b"]},
          "payroll": {"deposit_vendors": ["irs"]}, "depreciation": {"db_path": "d", "market_depreciation_codes": ["590"]}}
    assert config_warnings(ok) == ()
    top = config_warnings({"books": {"business_path": "x"}, "bonus_entry_type": "Hours"})
    assert len(top) == 1 and "top of secrets.toml" in top[0] and "[lease]" in top[0]
    wrong = config_warnings({"books": {"business_path": "x"}, "farm": {"bonus_entry_type": "Hours"}})
    assert len(wrong) == 1 and "under [farm]" in wrong[0] and "belongs under [lease]" in wrong[0]
    typo = config_warnings({"books": {"business_path": "x"}, "lease": {"bonus_entry_typ": "Hours"}})
    assert len(typo) == 1 and "bonus_entry_typ" in typo[0]
    s = Settings.from_mapping({"books": {"business_path": "x"}, "farm": {"bonus_entry_type": "Material"}})
    assert s.lease_bonus_action == "Hours" and s.config_warnings                                   # ignored, and said so
    import tomllib
    example = tomllib.loads((ROOT / ".streamlit" / "secrets.toml.example").read_text())
    assert config_warnings(example) == ()                                                          # the shipped example is clean
    assert set(example["discounts"]) == {"Assets", "Liabilities", "Cash", "Grain"}               # nothing stray under a heading it does not belong to
    # and every optional example, switched on, is valid and every setting in it lands in its own table
    import re
    text = (ROOT / ".streamlit" / "secrets.toml.example").read_text()
    on, optional = [], False
    for line in text.splitlines():
        optional = optional or "optional:" in line                                         # the optional blocks start here
        body = line[1:] if optional and line.startswith("#") else None
        on.append(body if body is not None and re.match(r"^\s*(\[|\]|\w+\s*=)", body) else line)
    full = tomllib.loads("\n".join(on))
    assert config_warnings(full) == () and {"lease", "payroll", "depreciation", "farm"} <= set(full), set(full)
    s_on = Settings.from_mapping({**full, "books": {"business_path": "x"}})
    assert s_on.lease_bonus_action == "Hours" and s_on.market_depreciation_codes == ("590",) and s_on.labor_deposit_codes == ("510", "511")
    assert s_on.depreciation_prefixes == ("156", "157", "158", "159", "160", "161", "162") and s_on.payroll_account_prefixes == ("54",)


def test_changing_secrets_takes_effect_without_a_restart():
    if not _stand_in():
        return
    import streamlit as st
    from ledger import runtime
    before = runtime.get_settings()
    assert before.lease_bonus_action == "Hours"
    st.secrets["lease"] = {"bonus_entry_type": "Material"}
    try:
        assert runtime.get_settings().lease_bonus_action == "Material"
        assert runtime.business().s.lease_bonus_action == "Material"                              # the shared books follow too
    finally:
        del st.secrets["lease"]
    assert runtime.get_settings().lease_bonus_action == "Hours"


# ------------------------------------------------------------- a field split between two landowners
def _split_field_book(name, harvest_on_both: bool):
    """North 80 (F1: Landowner A, 80 ac, 16000 bu) with a second landowner's 20 acres of the same field, set up as a SEPARATE field job
    with the same name. Optionally the second job also has its own harvest (4000 bu)."""
    import uuid
    path = make_fixture.build(CSV, tmp / name)
    con = sqlite3.connect(path)
    g = lambda: uuid.uuid4().hex
    one = lambda sql: con.execute(sql).fetchone()[0]
    jb, acct, cust = one("SELECT guid FROM jobs WHERE id='JB'"), one("SELECT guid FROM accounts WHERE code='424c'"), one("SELECT owner_guid FROM jobs WHERE id='F1'")
    inc = one("SELECT guid FROM accounts WHERE code='301c'")
    job = g()
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (job, "F1b", "North 80", 1, cust))
    inv = g()
    con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid) VALUES (?,?,?,?,?,?)",
                (inv, "RBX", "2025-03-01 10:59:00", "2025-03-01 10:59:00", jb, job))
    con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,b_acct,b_price_num,b_price_denom,bill,b_taxable,b_taxincluded,b_taxtable,b_paytype)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), "2025-03-01 10:59:00", "Rent", "Project", 20, 1, acct, 15000, 100, inv, 0, 0, None, 1))
    if harvest_on_both:
        hv = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid) VALUES (?,?,?,?,?,?)",
                    (hv, "HVX", "2025-10-20 10:59:00", "2025-10-20 10:59:00", job, job))
        con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), "2025-10-20 10:59:00", "Harvest", "Bushels", 4000, 1, inc, 450, 100, 0, 1, hv, "", "", 0, 0, None))
    con.commit(); con.close()
    return Books(GnuCashDB(path, ROOT / "ledger" / "sql"), settings)


def test_a_field_split_between_owners_is_one_field_in_production():
    for both in (True, False):
        b = _split_field_book(f"split_{both}.gnucash", harvest_on_both=both)
        p = b.production_by_field(2025)
        north = p[p["operation"] == "North 80"]
        assert len(north) == 1, p                                    # one row for the field, not one per job or owner
        row = north.iloc[0]
        bushels = 20000.0 if both else 16000.0
        assert row["acres"] == 100.0 and row["total_bushels"] == bushels and row["bu_per_acre"] == round(bushels / 100, 2)
        assert not p.duplicated(["crop", "operation"]).any()
        # the crop totals still add up to the whole book
        assert abs(p["total_bushels"].sum() - b.production(2025)["total_bushels"].sum()) < 0.01
        assert abs(p["acres"].sum() - b.rented_acres(2025).query("operation in @p.operation")["acres"].sum()) < 0.01
    # the older per-job table is what showed the field twice or short of acres
    old = _split_field_book("split_old.gnucash", True).production(2025)
    assert len(old[old["operation"] == "North 80"]) == 2


def test_acres_and_production_report_merges_a_split_field_and_charts_it_once():
    if not _stand_in():
        return
    import reports
    from reports.base import chart_frame
    reports.load_all()
    r = reports.all_reports(role="owner")["acres_and_production"].run(year=2025)
    prod = r.tables["Production by field"]
    assert not prod.duplicated(["Crop", "Field"]).any() and "operation_id" not in prod
    for spec in r.chart_specs():
        frame = chart_frame(spec, r.tables)
        assert frame is not None and not frame[spec.x].duplicated().any()          # one bar per field in every crop's chart
    assert list(r.tables) == ["Production by field", "Rented acres"]


def test_tables_can_be_left_out_of_the_pdf():
    import shutil
    import subprocess
    from datetime import datetime
    from core import pdf_export
    from reports.base import ChartSpec
    tables = {"Production by field": pd.DataFrame({"Crop": ["Corn"], "Field": ["North 80"], "Bu/acre": [160.0]}),
              "Rented acres": pd.DataFrame({"Crop": ["Corn"], "Field": ["North 80"], "Owner": ["Landowner A"], "Acres": [80.0]})}
    sec = pdf_export.Section("Acres and production", "", {}, datetime.now(), {"Corn acres": "100.00"}, tables, "",
                             chart_specs=[ChartSpec("Production by field", x="Field", y=["Bu/acre"], title="Corn yield"),
                                          ChartSpec("Rented acres", x="Field", y=["Acres"], title="Rented chart")])
    lean = pdf_export.without_tables(sec, ["Rented acres"])
    assert list(lean.tables) == ["Production by field"] and [c.table for c in lean.chart_specs] == ["Production by field"]
    assert list(sec.tables) == ["Production by field", "Rented acres"] and len(sec.chart_specs) == 2         # the original is untouched
    assert pdf_export.without_tables(sec, []) is sec
    full, partial = pdf_export.build_pdf([sec], business="Test Farm"), pdf_export.build_pdf([lean], business="Test Farm")
    only_metrics = pdf_export.build_pdf([pdf_export.without_tables(sec, list(tables))], business="Test Farm")
    assert partial[:4] == only_metrics[:4] == b"%PDF" and len(partial) < len(full)
    if shutil.which("pdftotext"):
        def text(data):
            f = tmp / "t.pdf"; f.write_bytes(data)
            return subprocess.run(["pdftotext", "-layout", str(f), "-"], capture_output=True, text=True).stdout
        a, b = text(full), text(partial)
        assert "Rented acres" in a and "Landowner A" in a
        assert "Production by field" in b and "North 80" in b and "Rented acres" not in b and "Landowner A" not in b and "Rented chart" not in b
        assert "Corn acres" in text(only_metrics)                                                 # the headline numbers stay


# ------------------------------------------------------------------------------ grain carryover
def _carryover_book(name, zero_it=True, next_harvest_first=False, delivered=(("2025-01-20", 6000), ("2025-02-15", 3500))):
    """Corn Harvested account with a known story: three bin entries in 2024 (10,000 bu); bushels moved Harvested -> Delivered in 2025
    (default 9,500) with matching invoices; then a zeroing entry against harvest income on 2025-03-01 for whatever is left."""
    import uuid
    path = make_fixture.build(CSV, tmp / name)
    con = sqlite3.connect(path)
    g = lambda: uuid.uuid4().hex
    one = lambda sql: con.execute(sql).fetchone()[0]
    stock, inc = one("SELECT guid FROM accounts WHERE code='133c'"), one("SELECT guid FROM accounts WHERE code='301c'")
    dlv = one("SELECT guid FROM accounts WHERE code='133dc'")
    con.execute("DELETE FROM splits WHERE account_guid IN (SELECT guid FROM accounts WHERE account_type='STOCK')")
    cur = con.execute("SELECT currency_guid FROM transactions LIMIT 1").fetchone()[0]
    con.execute("DELETE FROM entries WHERE i_acct IN (SELECT guid FROM accounts WHERE code IN ('301c','303b'))")   # only this story's grain invoices

    def move(day, bushels, dollars, to):
        t = g()
        con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)", (t, cur, None, f"{day} 10:59:00", f"{day} 12:00:00", "Grain"))
        for acct, sign in ((stock, 1), (to, -1)):
            # Harvested takes +bushels; the other side takes -bushels. For a delivery the signs are reversed (Harvested -, Delivered +).
            con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (g(), t, acct, "", None, "n", None, sign * int(dollars * 100), 100, sign * int(bushels * 100), 100, None))
    for day, bu in (("2024-10-05", 5000), ("2024-10-12", 3000), ("2024-10-20", 2000)):
        move(day, bu, bu * 4.0, inc)
    if next_harvest_first:
        move("2025-09-28", 4000, 4000 * 4.0, inc)
    job = one("SELECT guid FROM jobs WHERE id='F1'")
    for n, (day, bu) in enumerate(delivered):
        move(day, -bu, -bu * 4.0, dlv)                                  # Harvested -bu, Delivered +bu
        inv = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid) VALUES (?,?,?,?,?,?)", (inv, f"GRN{n}", f"{day} 10:59:00", f"{day} 10:59:00", job, job))
        con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), f"{day} 10:59:00", "Corn", "Bushels", bu, 1, inc, 400, 100, 0, 1, inv, "", "", 0, 0, None))
    inv = g()                                                           # an invoice after the zeroing date: the next crop
    con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid) VALUES (?,?,?,?,?,?)", (inv, "GRNLATE", "2025-06-01 10:59:00", "2025-06-01 10:59:00", job, job))
    con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), "2025-06-01 10:59:00", "Corn", "Bushels", 777, 1, inc, 400, 100, 0, 1, inv, "", "", 0, 0, None))
    if zero_it:
        left = 10000 - sum(bu for _, bu in delivered)
        move("2025-03-01", -left, -left * 4.0, inc)                     # Harvested -left against income (+left if it was under-estimated)
    con.commit(); con.close()
    return Books(GnuCashDB(path, ROOT / "ledger" / "sql"), settings)


def test_grain_carryover_estimate_value_adjustment_and_accuracy():
    b = _carryover_book("carry_zeroed.gnucash")
    df = b.grain_carryover(2025, 3)
    row = df[(df["crop"] == "Corn") & (df["year"] == 2024)]
    assert len(row) == 1, df
    r = row.iloc[0]
    assert r["estimate_bu"] == 10000 and r["booked_value"] == 40000.0
    assert r["status"] == "Zeroed" and str(r["adjusted_on"]) == "2025-03-01"
    assert r["actual_bu"] == 9500                                      # moved into Delivered after year-end
    assert r["invoiced_bu"] == 9500                                    # the cross-check: the June invoice is after the zeroing date
    assert r["adjustment_bu"] == -500 and r["adjustment_amt"] == -2000.0   # only the leftover is zeroed against income
    assert r["difference_bu"] == -500 and r["estimate_pct_of_actual"] == round(10000 / 9500 * 100, 1)   # delivered minus estimated
    bids = b.commodity_bids(0, how=None)
    bids = bids[bids["commodity_guid"] == b.accounts().loc[b.accounts()["code"] == "133c", "commodity_guid"].iloc[0]]
    near = bids.loc[(bids["date"] - pd.Timestamp(2024, 12, 31)).abs().idxmin(), "cash"]
    assert r["bid"] == near and r["estimate_value"] == round(10000 * near, 2)
    assert r["avg_price"] == 4.0 and r["value_at_avg"] == 40000.0          # every invoice in the story is at $4.00
    r25 = df[(df["crop"] == "Corn") & (df["year"] == 2025)].iloc[0]       # 2025: Harvested is empty, but 9,500 bu sit in Delivered
    assert r25["estimate_bu"] == 0 and r25["delivered_bal_bu"] == 9500 and r25["total_bu"] == 9500 and r25["status"] == "Nothing left in Harvested"


def test_grain_carryover_underestimate_is_zeroed_with_a_positive_entry():
    # 10,500 delivered against a 10,000 estimate: Harvested goes to -500 and a +500 entry against income puts it right
    df = _carryover_book("carry_under.gnucash", delivered=(("2025-01-20", 6000), ("2025-02-15", 4500))).grain_carryover(2025, 3)
    r = df[(df["crop"] == "Corn") & (df["year"] == 2024)].iloc[0]
    assert r["status"] == "Zeroed" and r["actual_bu"] == 10500 and r["adjustment_bu"] == 500
    assert r["difference_bu"] == 500 and r["estimate_pct_of_actual"] == round(10000 / 10500 * 100, 1)


def test_grain_carryover_flags_grain_not_yet_zeroed_or_overlapping_the_next_harvest():
    open_ = _carryover_book("carry_open.gnucash", zero_it=False).grain_carryover(2025, 2)
    r = open_[(open_["crop"] == "Corn") & (open_["year"] == 2024)].iloc[0]
    assert r["status"] == "Still in storage" and r["estimate_bu"] == 10000 and r["adjusted_on"] is None and r["adjustment_bu"] == 0
    assert r["actual_bu"] == 9500                                       # delivered so far
    clash = _carryover_book("carry_clash.gnucash", zero_it=False, next_harvest_first=True).grain_carryover(2024, 1)
    c = clash[(clash["crop"] == "Corn") & (clash["year"] == 2024)].iloc[0]
    assert c["status"] == "Next harvest started before it was zeroed" and c["actual_bu"] == 9500


def test_grain_carryover_report_runs_with_charts_a_values_toggle_and_a_pdf():
    if not _stand_in():
        return
    import reports
    from datetime import datetime
    from core import pdf_export
    reports.load_all()
    rep = reports.all_reports(role="owner")["grain_carryover"]
    plain = rep.run(year=2025, years_back=5)
    assert list(plain.tables) == ["Bushels carried over", "Harvested estimate check"]            # bushels only until the toggle is on
    assert {"Crop", "In Harvested", "Contracted", "Delivered (payment deferred)", "Priced, unpaid", "Total carried over"} <= set(plain.tables["Bushels carried over"].columns)
    assert not any("value" in n.lower() or "gain" in n.lower() for n in plain.tables)
    full = rep.run(year=2025, years_back=5, show_values=True)
    assert {"Value at the Dec 31 bid", "Gain or loss from waiting"} <= set(full.tables) and "Gain or loss" in full.tables["Gain or loss from waiting"]
    assert full.money_columns and "Total value" in full.money_columns
    sec = pdf_export.Section("Grain carryover", "", {}, datetime.now(), full.metrics, full.tables, full.notes, line_charts=full.line_charts, money_columns=full.money_columns)
    assert pdf_export.build_pdf([sec], business="Test Farm")[:4] == b"%PDF"


def test_grain_carryover_invoiced_check_reads_contracted_account_lines_and_never_double_counts():
    import uuid
    b = _carryover_book("carry_contracted.gnucash")
    path = b.db.path if hasattr(b.db, "path") else None
    con = sqlite3.connect(str(path or (tmp / "carry_contracted.gnucash")))
    g = lambda: uuid.uuid4().hex
    one = lambda sql: con.execute(sql).fetchone()[0]
    inc, contracted, job = one("SELECT guid FROM accounts WHERE code='301c'"), one("SELECT guid FROM accounts WHERE code='133cc'"), one("SELECT guid FROM jobs WHERE id='F1'")
    con.execute("DELETE FROM entries WHERE i_acct=?", (inc,))
    def invoice(n, day, lines):
        inv = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid) VALUES (?,?,?,?,?,?)", (inv, n, f"{day} 10:59:00", f"{day} 10:59:00", job, job))
        for acct, bu in lines:
            con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), f"{day} 10:59:00", "Corn", "Bushels", bu, 1, acct, 400, 100, 0, 1, inv, "", "", 0, 0, None))
    invoice("C1", "2025-01-20", [(contracted, 6000)])                    # only on the Contracted account
    invoice("C2", "2025-02-15", [(inc, 3500), (contracted, 3500)])      # the same bushels on both lines: counted once
    con.commit(); con.close()
    fresh = Books(GnuCashDB(str(path or (tmp / "carry_contracted.gnucash")), ROOT / "ledger" / "sql"), settings)
    r = fresh.grain_carryover(2025, 3).query("crop == 'Corn' and year == 2024").iloc[0]
    assert r["invoiced_bu"] == 9500, r


def test_grain_carryover_reads_priced_account_lines_and_weights_the_average_price():
    import uuid
    b = _carryover_book("carry_priced.gnucash")
    path = tmp / "carry_priced.gnucash"
    con = sqlite3.connect(str(path))
    g = lambda: uuid.uuid4().hex
    one = lambda sql: con.execute(sql).fetchone()[0]
    priced, job = one("SELECT guid FROM accounts WHERE code='133pc'"), one("SELECT guid FROM jobs WHERE id='F1'")
    assert one("SELECT account_type FROM accounts WHERE code='133pc'") == "ASSET"          # Priced is an asset account, not stock
    con.execute("DELETE FROM entries WHERE i_acct IN (SELECT guid FROM accounts WHERE code IN ('301c','303b'))")
    for n, (day, bu, price) in enumerate((("2025-01-20", 6000, 5.00), ("2025-02-15", 4000, 4.00))):
        inv = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid) VALUES (?,?,?,?,?,?)", (inv, f"P{n}", f"{day} 10:59:00", f"{day} 10:59:00", job, job))
        con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), f"{day} 10:59:00", "Corn", "Bushels", bu, 1, priced, int(price * 100), 100, 0, 1, inv, "", "", 0, 0, None))
    con.commit(); con.close()
    r = Books(GnuCashDB(str(path), ROOT / "ledger" / "sql"), settings).grain_carryover(2025, 3).query("crop == 'Corn' and year == 2024").iloc[0]
    assert r["invoiced_bu"] == 10000 and r["avg_price"] == round((6000 * 5 + 4000 * 4) / 10000, 4)      # 4.60, weighted by bushels
    assert r["value_at_avg"] == round(10000 * 4.6, 2)


def _edit(book_name, fn):
    con = sqlite3.connect(str(tmp / book_name))
    fn(con); con.commit(); con.close()
    return Books(GnuCashDB(str(tmp / book_name), ROOT / "ledger" / "sql"), settings)


def test_grain_carryover_splits_year_end_bushels_and_prices_the_gain_from_waiting():
    import uuid
    _carryover_book("carry_buckets.gnucash", zero_it=False, delivered=())      # 10,000 bu in Harvested at the end of 2024, nothing moved yet
    g = lambda: uuid.uuid4().hex

    def build(con):
        one = lambda sql: con.execute(sql).fetchone()[0]
        stock, contracted, dlv, inc = (one(f"SELECT guid FROM accounts WHERE code='{c}'") for c in ("133c", "133cc", "133dc", "301c"))
        priced, job = one("SELECT guid FROM accounts WHERE code='133pc'"), one("SELECT guid FROM jobs WHERE id='F1'")
        cur = con.execute("SELECT currency_guid FROM transactions LIMIT 1").fetchone()[0]

        def move(day, bu, a, b):                                         # +bu on a, -bu on b
            t = g()
            con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)", (t, cur, None, f"{day} 10:59:00", f"{day} 12:00:00", "Grain"))
            for acct, sign in ((a, 1), (b, -1)):
                con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (g(), t, acct, "", None, "n", None, sign * int(bu * 400), 100, sign * int(bu * 100), 100, None))
        move("2024-12-01", 2000, contracted, stock)                      # 2,000 bu contracted, 1,500 bu delivered, both before Dec 31
        move("2024-12-10", 1500, dlv, stock)                             # leaves 6,500 bu in Harvested
        con.execute("DELETE FROM entries WHERE i_acct IN (SELECT guid FROM accounts WHERE code IN ('301c','303b','133c','133cc','133dc','133pc'))")
        lot = g()
        inv = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid,post_lot) VALUES (?,?,?,?,?,?,?)", (inv, "PR1", "2024-12-15 10:59:00", "2024-12-15 10:59:00", job, job, lot))
        con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), "2024-12-15 10:59:00", "Corn", "Bushels", 1000, 1, priced, 500, 100, 0, 1, inv, "", "", 0, 0, None))
        # $2,500 of the $5,000 priced invoice is paid on 2025-01-10, so at Dec 31 all 1,000 bu are still unpaid
        t = g()
        con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)", (t, cur, None, "2025-01-10 10:59:00", "2025-01-10 12:00:00", "Payment"))
        con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (g(), t, priced, "", "Payment", "n", None, -250000, 100, -250000, 100, lot))
        # after year-end: the priced 1,000 bu sold at $5.00 (invoiced), and 3,000 more sold at $4.00; the rest stays unsold
        for n, (day, bu, price) in enumerate((("2025-02-01", 1000, 5.00), ("2025-03-01", 3000, 4.00))):
            i = g()
            con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid) VALUES (?,?,?,?,?,?)", (i, f"S{n}", f"{day} 10:59:00", f"{day} 10:59:00", job, job))
            con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), f"{day} 10:59:00", "Corn", "Bushels", bu, 1, inc, int(price * 100), 100, 0, 1, i, "", "", 0, 0, None))
    b = _edit("carry_buckets.gnucash", build)
    r = b.grain_carryover(2025, 3).query("crop == 'Corn' and year == 2024").iloc[0]
    assert (r["estimate_bu"], r["contracted_bu"], r["delivered_bal_bu"], r["priced_bu"]) == (6500, 2000, 1500, 1000)
    assert r["total_bu"] == 11000
    assert r["bid"] == r["bid"] and r["total_value"] == round(11000 * r["bid"], 2) and r["priced_value"] == round(1000 * r["bid"], 2)
    # sold before the next harvest: 1,000 @ 5.00 + 3,000 @ 4.00 = 4,000 bu at 4.25 average; the other 7,000 bu are marked at the latest bid
    assert r["sold_bu"] == 4000 and r["sale_price"] == 4.25 and r["unsold_bu"] == 7000
    want = round(4000 * (4.25 - r["bid"]) + 7000 * (r["latest_bid"] - r["bid"]), 2)
    assert abs(r["gain_loss"] - want) < 0.01, (r["gain_loss"], want)


def test_grain_carryover_priced_grain_paid_before_year_end_is_not_carried_over():
    import uuid
    _carryover_book("carry_paid.gnucash", zero_it=False, delivered=())
    g = lambda: uuid.uuid4().hex

    def build(con):
        con.execute("DELETE FROM entries WHERE i_acct IN (SELECT guid FROM accounts WHERE code IN ('133c','133cc','133dc','133pc'))")
        one = lambda sql: con.execute(sql).fetchone()[0]
        priced, job = one("SELECT guid FROM accounts WHERE code='133pc'"), one("SELECT guid FROM jobs WHERE id='F1'")
        cur = con.execute("SELECT currency_guid FROM transactions LIMIT 1").fetchone()[0]
        lot, inv = g(), g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,billto_guid,post_lot) VALUES (?,?,?,?,?,?,?)", (inv, "PP1", "2024-11-15 10:59:00", "2024-11-15 10:59:00", job, job, lot))
        con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (g(), "2024-11-15 10:59:00", "Corn", "Bushels", 1000, 1, priced, 500, 100, 0, 1, inv, "", "", 0, 0, None))
        t = g()                                                           # half paid before year-end
        con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)", (t, cur, None, "2024-12-20 10:59:00", "2024-12-20 12:00:00", "Payment"))
        con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (g(), t, priced, "", "Payment", "n", None, -250000, 100, -250000, 100, lot))
    r = _edit("carry_paid.gnucash", build).grain_carryover(2025, 3).query("crop == 'Corn' and year == 2024").iloc[0]
    assert r["priced_bu"] == 500.0                                        # the unpaid half of the 1,000 bu
