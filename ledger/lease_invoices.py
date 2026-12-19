"""Turn the flexible-lease bonus into draft bills in GnuCash, as SQL you run yourself.

Nothing here writes to the book. It plans from read-only data and produces text:

  apply_lease_invoices.sql   creates one DRAFT (unposted) bill per landowner and field, one line per crop
  undo_lease_invoices.sql    removes those drafts again, but only while they are still unposted

Each bill and each line is a copy of the landowner's own base-rent bill for that field, so the owner, the field job, the currency, the
terms and the tax settings are exactly what you already use. Only the number, date, description, type and amount change. The bonus goes on
the same rent account as the base rent, as a line that is not of the "Project" type (Hours by default), which is how the reports tell bonus from base rent.
Open the drafts in GnuCash, check them, and post them there: GnuCash then makes the transaction, due date and A/P entry itself.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd

from ledger.code_normalizer import _comment, _q

NAMESPACE = uuid.UUID("5d0a8c8e-6f0e-4d57-9a50-5c6b1a7d1e11")        # fixed, so the same plan always gives the same ids

# Columns of a copied bill or line that are always set here (the rest are copied from the base-rent bill)
BILL_NULLS = ("date_posted", "post_txn", "post_lot", "post_acc")


def _guid(*parts) -> str:
    return uuid.uuid5(NAMESPACE, "|".join(str(p) for p in parts)).hex


def _slug(text: str, n: int = 8) -> str:
    return (re.sub(r"[^A-Za-z0-9]+", "", str(text)) or "owner")[:n].upper()


@dataclass
class LeasePlan:
    year: int
    bill_date: date
    bills: pd.DataFrame = field(default_factory=pd.DataFrame)      # one row per bill
    lines: pd.DataFrame = field(default_factory=pd.DataFrame)      # one row per bonus line (what will be created)
    skipped: pd.DataFrame = field(default_factory=pd.DataFrame)    # lease rows that get no bill, and why
    problems: list = field(default_factory=list)
    entry_action: str = "Hours"
    invoice_columns: list = field(default_factory=list)
    entry_columns: list = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return self.lines.empty


def plan(rows: pd.DataFrame, templates: pd.DataFrame, existing: pd.DataFrame, existing_ids: set, invoice_columns, entry_columns,
         year: int, bill_date: date, owner: str | None = None, include_credits: bool = False, include_billed: bool = False,
         entry_action: str = "Hours", base_action: str = "Project") -> LeasePlan:
    """Plan the bills.

    rows       lease rows for the year: org_name, operation, operation_id, crop, acres, bonus, base_rent
    templates  base-rent entries: org_name, operation_id, crop, inv_guid, entry_guid, owner_guid, billto_guid, when (to pick the latest)
    existing   non-base rent entries already posted this year: org_name, operation_id, crop, amt  (bonus already billed)
    """
    lp = LeasePlan(year=year, bill_date=bill_date, entry_action=entry_action, invoice_columns=list(invoice_columns),
                   entry_columns=list(entry_columns))
    if entry_action.strip().lower() == base_action.strip().lower():
        lp.problems.append(f"The bonus line type is '{entry_action}', the same as the base-rent type, so the reports would count the bonus as base "
                           "rent and the acres would double. Choose a different [lease] bonus_entry_type (Hours or Material).")
    for needed, cols in (("bill", ["id", "guid", "owner_guid", "billto_guid", "date_posted"]),
                         ("line", ["guid", "bill", "description", "action", "quantity_num", "b_price_num", "b_price_denom", "b_acct", "date"])):
        missing = [c for c in cols if c not in (lp.invoice_columns if needed == "bill" else lp.entry_columns)]
        if missing:
            lp.problems.append(f"This book's {'invoices' if needed == 'bill' else 'entries'} table has no column(s) {', '.join(missing)}; "
                               "I do not know how to write a bill for it.")
    if lp.problems:
        return lp
    skipped, lines = [], []
    rows = rows.copy()
    if owner:
        rows = rows[rows["org_name"] == owner]
    for r in rows.itertuples():
        base = {"Owner": r.org_name, "Field": r.operation, "Crop": r.crop, "Acres": r.acres}
        if pd.isna(r.bonus):
            skipped.append({**base, "Bonus": None, "Reason": "bonus not calculated (no bid price or no harvest yet)"})
            continue
        bonus = round(float(r.bonus), 2)
        if bonus == 0:
            skipped.append({**base, "Bonus": bonus, "Reason": "no bonus"})
            continue
        if bonus < 0 and not include_credits:
            skipped.append({**base, "Bonus": bonus, "Reason": "negative bonus: that is a credit, not a bill (use --credits to include it)"})
            continue
        t = templates[(templates["org_name"] == r.org_name) & (templates["operation_id"] == r.operation_id) & (templates["crop"] == r.crop)]
        if t.empty:
            skipped.append({**base, "Bonus": bonus, "Reason": "no base-rent bill found for this field and crop to copy from"})
            continue
        t = t.sort_values("when").iloc[-1]
        e = existing[(existing["org_name"] == r.org_name) & (existing["operation_id"] == r.operation_id) & (existing["crop"] == r.crop)]
        billed = round(float(e["amt"].sum()), 2) if not e.empty else 0.0
        if billed and not include_billed:
            skipped.append({**base, "Bonus": bonus, "Reason": f"${billed:,.2f} of non-base rent is already on a posted bill this year "
                                                              "(use --include-billed to bill the bonus anyway)"})
            continue
        lines.append({**base, "Bonus": bonus, "operation_id": r.operation_id, "base_rent": r.base_rent,
                      "tmpl_inv": t["inv_guid"], "tmpl_entry": t["entry_guid"], "owner_guid": t["owner_guid"], "billto_guid": t["billto_guid"]})
    lp.skipped = pd.DataFrame(skipped, columns=["Owner", "Field", "Crop", "Acres", "Bonus", "Reason"])
    if not lines:
        return lp
    df = pd.DataFrame(lines)
    bills, out = [], []
    for (org, op_id, own, bto), part in df.groupby(["Owner", "operation_id", "owner_guid", "billto_guid"], sort=True):
        inv_id = f"{year}-BONUS-{op_id}-{_slug(org)}"
        inv_guid = _guid("bill", year, org, op_id, own, bto)
        if inv_id in existing_ids:
            for p in part.itertuples():
                lp.skipped.loc[len(lp.skipped)] = [p.Owner, p.Field, p.Crop, p.Acres, p.Bonus, f"a bill with the number {inv_id} already exists"]
            continue
        part = part.sort_values("Crop")
        bills.append({"Bill number": inv_id, "Owner": org, "Field": part["Field"].iloc[0], "Lines": len(part),
                      "Total": round(float(part["Bonus"].sum()), 2), "bill_guid": inv_guid, "template_bill": part["tmpl_inv"].iloc[0]})
        for p in part.itertuples():
            per = p.Bonus / p.Acres if p.Acres else np.nan
            out.append({"Bill number": inv_id, "Owner": org, "Field": p.Field, "Crop": p.Crop, "Acres": p.Acres, "Base rent / acre": p.base_rent,
                        "Bonus": p.Bonus,
                        "Description": f"{year} flexible lease bonus rent: {p.Crop}, {p.Acres:,.2f} ac" + (f" ({per:,.2f}/ac)" if per == per else ""),
                        "bill_guid": inv_guid, "entry_guid": _guid("entry", inv_guid, p.Crop), "tmpl_entry": p.tmpl_entry})
    lp.bills = pd.DataFrame(bills)
    lp.lines = pd.DataFrame(out)
    return lp


def _stamp(d: date, hh: str = "10:59:00") -> str:
    """GnuCash keeps a date-only value as 10:59:00 UTC."""
    return f"{d.isoformat()} {hh}"


def apply_sql(lp: LeasePlan, now: str | None = None) -> str:
    now = now or pd.Timestamp.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    ic, ec = lp.invoice_columns, lp.entry_columns

    def select_from(table, columns, overrides, where):
        exprs = [overrides.get(c, f'"{c}"') for c in columns]
        return f'SELECT {", ".join(exprs)} FROM {table} WHERE {where}'

    out = ["-- Kernel Ledger: draft bonus-rent bills for the flexible leases.",
           f"-- {len(lp.bills)} bill(s), {len(lp.lines)} line(s), {lp.bills['Total'].sum() if len(lp.bills) else 0:,.2f} in all. Nothing is posted.",
           "-- 1. Close GnuCash.  2. Work on a COPY of the .gnucash file (sqlite3 copy.gnucash < apply_lease_invoices.sql).",
           "-- 3. Open the copy in GnuCash: the bills are drafts under Business > Vendor > Find Bill (unposted). Check them and post them there.",
           "-- Every bill and line is a copy of the landowner's own base-rent bill; each statement checks first, so a repeat run adds nothing.",
           "BEGIN;"]
    for b in lp.bills.to_dict("records"):
        bid = b["Bill number"]
        ov = {"guid": _q(b["bill_guid"]), "id": _q(bid), "date_opened": _q(_stamp(lp.bill_date)), "notes": _q(f"Flexible lease bonus rent {lp.year}"),
              "active": "1", "billing_id": "''", "charge_amt_num": "0", "charge_amt_denom": "1"}
        ov.update({c: "NULL" for c in BILL_NULLS if c in ic})
        out.append(f"-- {_comment(b['Owner'])}: {_comment(b['Field'])}")
        out.append(f'INSERT INTO invoices ({", ".join(chr(34) + c + chr(34) for c in ic)}) '
                   + select_from("invoices", ic, ov, f"guid = {_q(b['template_bill'])} AND NOT EXISTS (SELECT 1 FROM invoices WHERE id = {_q(bid)})") + ";")
        for ln in lp.lines[lp.lines["bill_guid"] == b["bill_guid"]].itertuples():
            cents = int(round(ln.Bonus * 100))
            eo = {"guid": _q(ln.entry_guid), "date": _q(_stamp(lp.bill_date)), "date_entered": _q(now), "description": _q(ln.Description),
                  "action": _q(lp.entry_action), "notes": "''", "quantity_num": "1", "quantity_denom": "1",
                  "b_price_num": str(cents), "b_price_denom": "100", "bill": _q(b["bill_guid"]), "invoice": "NULL", "order_guid": "NULL"}
            eo = {k: v for k, v in eo.items() if k in ec}
            out.append(f'INSERT INTO entries ({", ".join(chr(34) + c + chr(34) for c in ec)}) '
                       + select_from("entries", ec, eo, f"guid = {_q(ln.tmpl_entry)} AND EXISTS (SELECT 1 FROM invoices WHERE guid = {_q(b['bill_guid'])}) "
                                                          f"AND NOT EXISTS (SELECT 1 FROM entries WHERE guid = {_q(ln.entry_guid)})") + f";  -- {_comment(ln.Crop)} {ln.Bonus:,.2f}")
    ids = ", ".join(_q(i) for i in lp.bills["Bill number"]) if len(lp.bills) else "''"
    out += ["COMMIT;", "", f"-- Check: expect {len(lp.bills)} bills and {len(lp.lines)} lines",
            f"SELECT (SELECT COUNT(*) FROM invoices WHERE id IN ({ids})) AS bills, "
            f"(SELECT COUNT(*) FROM entries WHERE bill IN (SELECT guid FROM invoices WHERE id IN ({ids}))) AS lines;"]
    return "\n".join(out) + "\n"


def undo_sql(lp: LeasePlan) -> str:
    guids = ", ".join(_q(g) for g in lp.bills["bill_guid"]) if len(lp.bills) else "''"
    return "\n".join([
        "-- Kernel Ledger: remove the draft bonus bills this plan created. A bill you have already posted is left alone.",
        "BEGIN;",
        f"DELETE FROM entries WHERE bill IN (SELECT guid FROM invoices WHERE guid IN ({guids}) AND post_txn IS NULL AND date_posted IS NULL);",
        f"DELETE FROM invoices WHERE guid IN ({guids}) AND post_txn IS NULL AND date_posted IS NULL;",
        "COMMIT;", ""])
