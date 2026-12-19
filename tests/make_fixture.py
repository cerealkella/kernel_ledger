"""Builds a throwaway GnuCash-shaped SQLite file for testing.

Uses an account tree CSV (ALL_ACCOUNTS_W_PARENTS.csv layout) and random but
internally consistent transactions. Contains no real financial data.
"""
from __future__ import annotations

import random
import sqlite3
import uuid
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

SCHEMA = """
CREATE TABLE accounts(guid TEXT, name TEXT, account_type TEXT, commodity_guid TEXT, commodity_scu INT, non_std_scu INT,
  parent_guid TEXT, code TEXT, description TEXT, hidden INT, placeholder INT);
CREATE TABLE slots(id INTEGER PRIMARY KEY, obj_guid TEXT, name TEXT, slot_type INT, int64_val INT, string_val TEXT,
  double_val REAL, timespec_val TEXT);
CREATE TABLE transactions(guid TEXT, currency_guid TEXT, num TEXT, post_date TEXT, enter_date TEXT, description TEXT);
CREATE TABLE splits(guid TEXT, tx_guid TEXT, account_guid TEXT, memo TEXT, action TEXT, reconcile_state TEXT,
  reconcile_date TEXT, value_num INT, value_denom INT, quantity_num INT, quantity_denom INT, lot_guid TEXT);
CREATE TABLE commodities(guid TEXT, namespace TEXT, mnemonic TEXT, fullname TEXT, cusip TEXT, fraction INT,
  quote_flag INT, quote_source TEXT, quote_tz TEXT);
CREATE TABLE prices(guid TEXT, commodity_guid TEXT, currency_guid TEXT, date TEXT, source TEXT, type TEXT,
  value_num INT, value_denom INT);
CREATE TABLE customers(guid TEXT, name TEXT, id TEXT, notes TEXT);
CREATE TABLE vendors(guid TEXT, name TEXT, id TEXT, notes TEXT, addr_addr1 TEXT, addr_addr2 TEXT, addr_addr3 TEXT,
  addr_addr4 TEXT, addr_phone TEXT);
CREATE TABLE jobs(guid TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL, reference TEXT NOT NULL DEFAULT '', active INT NOT NULL DEFAULT 1,
  owner_type INT, owner_guid TEXT);
CREATE TABLE invoices(guid TEXT, id TEXT, date_opened TEXT, date_posted TEXT, notes TEXT, owner_guid TEXT,
  billing_id TEXT, post_txn TEXT, post_lot TEXT, billto_guid TEXT, owner_type INT);
CREATE TABLE entries(guid TEXT, date TEXT, description TEXT, action TEXT, quantity_num INT, quantity_denom INT,
  i_acct TEXT, i_price_num INT, i_price_denom INT, i_discount_num INT, i_discount_denom INT, invoice TEXT,
  i_disc_how TEXT, i_disc_type TEXT, i_taxable INT, i_taxincluded INT, i_taxtable TEXT,
  b_acct TEXT, b_price_num INT, b_price_denom INT, bill TEXT, b_taxable INT, b_taxincluded INT, b_taxtable TEXT,
  b_paytype INT);
CREATE TABLE employees(guid TEXT, id TEXT, addr_name TEXT, addr_addr1 TEXT, addr_addr2 TEXT);
CREATE TABLE gnclock(Hostname TEXT, PID INT);
"""

g = lambda: uuid.uuid4().hex


_prices = random.Random(99)
_frac = random.Random(5)   # separate stream so the main random sequence is unchanged


def build(csv_path: str | Path, out_path: str | Path, seed: int = 11, years=(2024, 2025, 2026)) -> Path:
    rnd = random.Random(seed)
    acc = pd.read_csv(csv_path, dtype=str)
    con = sqlite3.connect(out_path)
    con.executescript(SCHEMA)

    cols = ["guid", "name", "account_type", "commodity_guid", "commodity_scu", "non_std_scu", "parent_guid", "code",
            "description", "hidden", "placeholder"]
    con.executemany(f"INSERT INTO accounts VALUES ({','.join('?' * len(cols))})",
                    acc[cols].astype(object).where(acc[cols].notna(), None).values.tolist())
    for _, r in acc[acc.account_notes.notna()].iterrows():
        con.execute("INSERT INTO slots(obj_guid,name,slot_type,string_val) VALUES (?,?,?,?)",
                    (r.guid, "notes", 4, r.account_notes))

    # Scheduled-transaction templates live under a hidden "Template Root". Real transactions never touch them;
    # only template transactions do (both legs in template accounts). Keep those two worlds separate.
    is_template = acc.parent_accounts.fillna("").str.contains("Template Root")
    templates = acc[is_template].guid.tolist()
    acc = acc[~is_template]

    usd = acc[acc.account_type == "BANK"].commodity_guid.iloc[0]
    stock = acc[acc.account_type == "STOCK"]
    names = {}
    for cg, nm in zip(stock.commodity_guid.unique(), ("Yellow Corn", "Soybeans")):
        names[cg] = nm
        con.execute("INSERT INTO commodities VALUES (?,?,?,?,?,?,?,?,?)", (cg, "COMMODITY", nm[:3].upper(), nm, None, 1, 0, None, None))
        base = _prices.randint(420, 1050)
        for y in years:
            for m in range(1, 13):           # monthly bids drifting around a base price
                base = max(300, base + _prices.randint(-45, 45))
                con.execute("INSERT INTO prices VALUES (?,?,?,?,?,?,?,?)",
                            (g(), cg, usd, f"{y}-{m:02d}-15 10:59:00", "user:price", "bid", base, 100))

    def accounts_of(*types):
        return acc[acc.account_type.isin(types)].guid.tolist()

    bank, cash_like = accounts_of("BANK"), accounts_of("BANK", "CASH", "CREDIT")
    income = acc[(acc.account_type == "INCOME")].guid.tolist()
    expense = acc[(acc.account_type == "EXPENSE")].guid.tolist()
    assets = acc[(acc.account_type == "ASSET") & (acc.placeholder == "0")].guid.tolist()
    liab = acc[(acc.account_type == "LIABILITY") & (acc.placeholder == "0")].guid.tolist()
    ar, ap = accounts_of("RECEIVABLE"), accounts_of("PAYABLE")
    stock_acc = stock.guid.tolist()

    def tx(day, desc, legs, action=None):
        """legs: list of (account_guid, value in cents[, qty]); must sum to zero."""
        assert sum(l[1] for l in legs) == 0, legs
        tid = g()
        messy = _frac.random() < 0.4      # real books mix "...:00" and "...:00.000000"
        suffix = ".000000" if messy else ""
        con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)",
                    (tid, usd, None, f"{day} 10:59:00{suffix if _frac.random() < 0.5 else ''}", f"{day} 12:00:00{suffix}", desc))
        for leg in legs:
            q = leg[2] if len(leg) > 2 else leg[1]
            con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (g(), tid, leg[0], "memo", action, "y" if messy else "n", f"{day} 00:00:00{suffix}" if messy else None, leg[1], 100, q, 100 if len(leg) == 2 else 1, None))
        return tid

    start = date(years[0], 1, 1)
    span = (date(years[-1], 12, 31) - start).days
    for _ in range(900):
        d = start + timedelta(days=rnd.randint(0, span))
        amt = rnd.randint(500, 900_000)
        kind = rnd.random()
        if kind < 0.30:      # expense paid from bank/credit
            tx(d, "Expense", [(rnd.choice(expense), amt), (rnd.choice(cash_like), -amt)])
        elif kind < 0.50:    # income into bank
            tx(d, "Sale", [(rnd.choice(bank), amt), (rnd.choice(income), -amt)])
        elif kind < 0.58:    # transfer between two cash-type accounts
            a, b = rnd.sample(cash_like, 2)
            tx(d, "Transfer", [(a, amt), (b, -amt)])
        elif kind < 0.66:    # asset purchase from bank
            tx(d, "Equipment", [(rnd.choice(assets), amt), (rnd.choice(bank), -amt)])
        elif kind < 0.72:    # loan draw
            tx(d, "Loan", [(rnd.choice(bank), amt), (rnd.choice(liab), -amt)])
        elif kind < 0.80:    # three-way split: two cash accounts + income
            a, b = rnd.sample(cash_like, 2)
            t1, t2 = amt // 3, amt - amt // 3
            tx(d, "Split sale", [(a, t1), (b, t2), (rnd.choice(income), -amt)])
        elif kind < 0.86:    # A/R invoice posted, later A/R payment
            tx(d, "Invoice", [(rnd.choice(ar), amt), (rnd.choice(income), -amt)])
            tx(d + timedelta(days=20), "Pmt", [(rnd.choice(bank), amt), (rnd.choice(ar), -amt)], "Payment")
        elif kind < 0.92:    # A/P bill posted, later paid
            tx(d, "Bill", [(rnd.choice(expense), amt), (rnd.choice(ap), -amt)])
            tx(d + timedelta(days=15), "Pmt", [(rnd.choice(ap), amt), (rnd.choice(bank), -amt)], "Payment")
        else:                # grain into inventory (stock account) from harvest income, with quantity
            bu = rnd.randint(500, 9000)
            tx(d, "Harvest", [(rnd.choice(stock_acc), amt, bu * 100), (rnd.choice(income), -amt, -amt)])

    # template transactions: must be ignored by every report
    if len(templates) >= 2:
        for month in range(2, 8):
            tx(date(2025, month, 10), "Scheduled template", [(templates[0], 12345), (templates[1], -12345)])

    # vendors / invoices / employees so those queries have something to read
    vend, cust, job_v, job_c = g(), g(), g(), g()
    con.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?)", (vend, "Acme Seed Co", "V1", "tracked for 1099", "1 Main St", None, None, None, "555"))
    con.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?)", (g(), "Bare Vendor", "V2", "1099", "9 Elm", "Suite 2", "Town", None, None))
    con.execute("INSERT INTO customers VALUES (?,?,?,?)", (cust, "Coop", "C1", None))
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (job_v, "J1", "North Farm", 2, vend))
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (job_c, "J2", "Elevator", 1, cust))
    exp_acct = expense[0]
    inv_b, inv_i = g(), g()
    con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,notes,owner_guid,billing_id,post_txn,post_lot,billto_guid) VALUES (?,?,?,?,?,?,?,?,?,?)", (inv_b, "B1", "2025-02-01 10:59:00", "2025-02-02 10:59:00", None, job_v, None, None, None, job_v))
    con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,notes,owner_guid,billing_id,post_txn,post_lot,billto_guid) VALUES (?,?,?,?,?,?,?,?,?,?)", (inv_i, "I1", "2025-03-01 10:59:00", "2025-03-02 10:59:00", None, job_c, None, None, None, job_c))
    con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,b_acct,b_price_num,b_price_denom,bill,b_taxable,b_taxincluded,b_taxtable,b_paytype) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (g(), "2025-02-02 10:59:00", "Seed", "Bushels", 10, 1, exp_acct, 5000, 100, inv_b, 0, 0, None, 1))
    con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (g(), "2025-03-02 10:59:00", "Corn", "Bushels", 1000, 1, income[0], 450, 100, 0, 1, inv_i, "", "", 0, 0, None))

    # ---- flexible-lease scenario (2025): 2 landowners, 3 fields -------------------
    code = lambda c: acc[acc.code == c].guid.iloc[0]
    lo_a, lo_b, jlo_a, jlo_b = g(), g(), g(), g()
    terms_ok = "[Vendor_Details]\nReceive_1099 = true\nMin = 150\nMax = 250\nCorn = 33\nSoybeans = 40\n"
    con.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?)", (lo_a, "Landowner A", "LA", terms_ok, "1 Rd", None, None, None, None))
    con.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?)", (lo_b, "Landowner B", "LB", "[Vendor_Details\nbroken = ", "2 Rd", None, None, None, None))
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (jlo_a, "JA", "Lease A", 2, lo_a))
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (jlo_b, "JB", "Lease B", 2, lo_b))
    fields = {}
    for fid, fname in (("F1", "North 80"), ("F2", "South 40"), ("F3", "Bad Lease Field")):
        fields[fid] = g()
        con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (fields[fid], fid, fname, 1, cust))

    def bill(owner_job, field, entries, year=2025):
        guid = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,notes,owner_guid,billing_id,post_txn,post_lot,billto_guid) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (guid, "RB" + guid[:4], f"{year}-03-01 10:59:00", f"{year}-03-01 10:59:00", None, owner_job, None, None, None, fields[field]))
        for action, qty, price, acct in entries:
            con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,b_acct,b_price_num,b_price_denom,bill,b_taxable,b_taxincluded,b_taxtable,b_paytype) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (g(), f"{year}-03-01 10:59:00", "Rent", action, qty, 1, acct, int(price * 100), 100, guid, 0, 0, None, 1))

    def harvest(field, acct, bushels, price, year=2025):
        guid = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,notes,owner_guid,billing_id,post_txn,post_lot,billto_guid) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (guid, "HV" + guid[:4], f"{year}-10-20 10:59:00", f"{year}-10-20 10:59:00", None, fields[field], None, None, None, fields[field]))
        con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (g(), f"{year}-10-20 10:59:00", "Harvest", "Bushels", bushels, 1, acct, int(price * 100), 100, 0, 1, guid, "", "", 0, 0, None))

    bill(jlo_a, "F1", [("Project", 80, 190, code("424c"))], year=2024)        # last year: same field, lower rent
    harvest("F1", code("301c"), 14000, 4.20, year=2024)                        # 175 bu/acre
    bill(jlo_a, "F1", [("Project", 80, 200, code("424c")), ("Material", 1, 500, code("424c"))])   # 2nd entry is not base rent
    bill(jlo_a, "F2", [("Project", 40, 180, code("424b"))])
    bill(jlo_b, "F3", [("Project", 50, 150, code("424c"))])
    harvest("F1", code("301c"), 16000, 4.50)       # 200 bu/acre
    harvest("F2", code("303b"), 2000, 11.00)       # 50 bu/acre

    # a second landowner with her own terms and one corn field
    lo_c, jlo_c = g(), g()
    con.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?)", (lo_c, "Landowner C", "LC",
                "[Vendor_Details]\nMin = 120\nMax = 230\nCorn = 35\n", "3 Rd", None, None, None, None))
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (jlo_c, "JC", "Lease C", 2, lo_c))
    fields["F4"] = g()
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (fields["F4"], "F4", "East 60", 1, cust))
    bill(jlo_c, "F4", [("Project", 60, 190, code("424c"))])
    harvest("F4", code("301c"), 12000, 4.50)       # 200 bu/acre

    # ---- grain contracts (invoices to the elevator on the "Delivered" grain account) ----
    def contract(cid, day, qty, price, deduction=0.0, end=None, paid=0.0):
        total = int(round((qty * price + deduction) * 100))
        post_tx = tx(day, f"Contract {cid}", [(ar[0], total), (income[0], -total)])
        lot = g()
        guid = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,notes,owner_guid,billing_id,post_txn,post_lot,billto_guid) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (guid, cid, f"{day} 08:00:00", f"{day} 10:59:00", None, job_c, None, post_tx, lot, job_c))
        con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (g(), f"{day} 10:59:00", "Corn delivered", "Bushels", int(qty * 100), 100, code("133dc"), int(price * 10000), 10000, 0, 1, guid, "", "", 0, 0, None))
        if deduction:
            con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,i_acct,i_price_num,i_price_denom,i_discount_num,i_discount_denom,invoice,i_disc_how,i_disc_type,i_taxable,i_taxincluded,i_taxtable) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (g(), f"{day} 10:59:00", "Checkoff", "", 1, 1, income[1], int(deduction * 100), 100, 0, 1, guid, "", "", 0, 0, None))
        if end:
            con.execute("INSERT INTO slots(obj_guid,name,slot_type,timespec_val) VALUES (?,?,?,?)", (post_tx, "trans-date-due", 10, f"{end} 10:59:00"))
        con.execute("UPDATE splits SET lot_guid=? WHERE tx_guid=? AND account_guid=?", (lot, post_tx, ar[0]))
        if paid:
            pay = tx(date.fromisoformat(end) if end else day, f"Pmt {cid}", [(bank[0], int(paid * 100)), (ar[0], -int(paid * 100))], "Payment")
            con.execute("UPDATE splits SET lot_guid=? WHERE tx_guid=? AND account_guid=?", (lot, pay, ar[0]))

    contract("C1001", date(2025, 11, 3), 1000, 4.5, deduction=-50.0, end="2025-11-20", paid=4450.0)   # settled
    contract("C1002", date(2025, 12, 1), 500, 4.6)                                                       # open, no delivery end
    contract("C0999", date(2024, 11, 5), 200, 4.0, end="2024-11-15", paid=800.0)

    # ---- asset jobs (for cost of ownership): Job ID = account code ----
    def asset_job(job_id, job_name, owner=cust):
        con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (g(), job_id, job_name, 2, owner))
    asset_job("156p", "GripTrac HD321")                 # two accounts share 156p: the name picks the right one
    asset_job("157a", "Auger  Swinger ")                # same account, name differs only in spacing
    asset_job("156l", "Brent 880 Grain Cart")
    asset_job("old-7", "JD 608c 8-Row Corn Head")       # stale id, matched by name
    asset_job("156qq", "Nothing Matches This")          # looks like an asset code, no account: reported
    emp_acct = acc[acc.code.fillna("").str.startswith("54")].guid.tolist()
    labor = acc[acc.code == "510"].guid.tolist()
    con.execute("INSERT INTO employees VALUES (?,?,?,?,?)", (g(), "E1", "Pat Example", "5 Oak", None))
    for acct in emp_acct[:2]:
        tx(date(2025, 5, 31), "Pat Example", [(acct, 250000), (bank[0], -250000)])
    if labor:
        tx(date(2025, 6, 30), "IRS", [(labor[0], 40000), (bank[0], -40000)])
        state_dep = acc[acc.code == "511"].guid.tolist()
        if state_dep:
            tx(date(2025, 9, 30), "State dept of revenue", [(state_dep[0], 9000), (bank[0], -9000)])

    # Employee vouchers: quarterly invoices lodged against each employee (GnuCash owner type 5)
    emp_pat = con.execute("SELECT guid FROM employees WHERE id = 'E1'").fetchone()[0]
    emp_sam = g()
    con.execute("INSERT INTO employees VALUES (?,?,?,?,?)", (emp_sam, "E2", "Sam Sample", "9 Elm", "Town"))
    by_code = lambda c: acc[acc.code == c].guid.iloc[0]
    payable = acc[acc.account_type == "PAYABLE"].guid.iloc[0]

    def voucher(vid, owner, posted, lines, pay=None):
        inv, lot = g(), (g() if pay else None)
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,post_lot,owner_type) VALUES (?,?,?,?,?,?,5)",
                    (inv, vid, f"{posted or '2025-01-01'} 10:59:00", f"{posted} 10:59:00" if posted else None, owner, lot))
        for desc, code, cents in lines:
            con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,b_acct,b_price_num,b_price_denom,bill)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)", (g(), f"{posted or '2025-01-01'} 10:59:00", desc, "Hours", 1, 1, by_code(code), cents, 100, inv))
        if pay:
            when, cents = pay
            t = g()
            con.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?)", (t, usd, None, f"{when} 10:59:00", f"{when} 12:00:00", f"Payment {vid}"))
            con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (g(), t, bank[0], "", None, "n", None, -cents, 100, -cents, 100, None))
            con.execute("INSERT INTO splits VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (g(), t, payable, "", "Payment", "n", None, cents, 100, cents, 100, lot))

    # Federal deposits invoiced to the IRS, booked to each employee's payroll accounts (542 / 542s / 542m, 545s)
    irs = g()
    con.execute("INSERT INTO vendors VALUES (?,?,?,?,?,?,?,?,?)", (irs, "Internal Revenue Service", "V-IRS", None, "PO Box 1", None, None, None, None))
    irs_job = g()
    con.execute("INSERT INTO jobs(guid,id,name,owner_type,owner_guid) VALUES (?,?,?,?,?)", (irs_job, "J-IRS", "Payroll deposits", 4, irs))

    def vendor_bill(vid, owner, owner_type, posted, lines):
        inv = g()
        con.execute("INSERT INTO invoices(guid,id,date_opened,date_posted,owner_guid,owner_type) VALUES (?,?,?,?,?,?)",
                    (inv, vid, f"{posted or '2025-01-01'} 10:59:00", f"{posted} 10:59:00" if posted else None, owner, owner_type))
        for desc, code, cents in lines:
            con.execute("INSERT INTO entries(guid,date,description,action,quantity_num,quantity_denom,b_acct,b_price_num,b_price_denom,bill)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)", (g(), f"{posted or '2025-01-01'} 10:59:00", desc, "Hours", 1, 1, by_code(code), cents, 100, inv))

    vendor_bill("IRS-Q1", irs, 4, "2025-04-15", [("Social security", "542s", 37200), ("Medicare", "542m", 8700),
                                                 ("Income tax", "542", 30000), ("Leslie SS", "545s", 6200)])
    vendor_bill("IRS-Q2", irs_job, 3, "2025-07-15", [("Social security", "542s", 10000), ("Late penalty", "596", 2500), ("Old style", "510", 7700)])
    vendor_bill("OTHER-1", vend, 4, "2025-05-01", [("Not a deposit", "542s", 99900)])
    vendor_bill("IRS-NEXT", irs, 4, "2026-01-15", [("Medicare", "542m", 1000)])
    vendor_bill("IRS-DRAFT", irs, 4, None, [("Draft", "542s", 500)])

    voucher("Q1-PAT", emp_pat, "2025-03-31", [("Q1 wages", "541", 300000), ("Social security withheld", "545s", -18600),
            ("Medicare withheld", "545m", -4350), ("Federal withholding", "596", -30000), ("State withholding", "220", -9000),
            ("Truck allowance", "502", 5000)], pay=("2025-04-05", 243050))
    voucher("Q4-PAT", emp_pat, "2025-12-31", [("Q4 wages", "541", 300000), ("Social security withheld", "545s", -18600),
            ("Medicare withheld", "545m", -4350)], pay=("2026-01-10", 277050))
    voucher("Q2-SAM", emp_sam, "2025-06-30", [("Q2 wages", "542", 100000), ("Social security withheld", "545s", -6200),
            ("Medicare withheld", "545m", -1450)])
    voucher("DRAFT-SAM", emp_sam, None, [("Q3 wages", "542", 50000)])

    con.commit()
    con.close()
    return Path(out_path)
