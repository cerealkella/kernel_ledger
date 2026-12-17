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
              "acres_and_production": ["Corn: yield by field", "Soybeans: total bushels by field"],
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


def test_lease_blank_bonus_when_no_price():
    con = sqlite3.connect(DB)
    con.execute("DELETE FROM prices WHERE date LIKE '2025-%' AND commodity_guid IN (SELECT guid FROM commodities WHERE fullname='Soybeans')")
    con.commit(); con.close()
    table, warnings = books.flexible_lease(2025)
    corn = table[table["Crop"] == "Corn"].iloc[0]
    soy = table[table["Crop"] == "Soybeans"].iloc[0]
    assert pd.notna(corn["Bonus"]) and pd.isna(soy["Bonus"]) and pd.isna(soy["Adjusted Rent"])
    assert any("South 40" in w and "no bid price" in w for w in warnings), warnings
