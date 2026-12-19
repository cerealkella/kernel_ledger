"""Plan draft bonus-rent bills for the flexible leases. Read-only: it writes files, never touches the book.

    python tools/lease_invoices.py /path/to/business.gnucash --year 2026 --out ~/lease-bills
    python tools/lease_invoices.py books.gnucash --year 2026 --out out --owner "Smith Family Farms" --date 2026-12-31

Writes into --out:
    lease_invoices.csv            every bill line that will be created (review this first)
    lease_invoices_skipped.csv    lease rows that get no bill, and why
    apply_lease_invoices.sql      creates the DRAFT bills (unposted); each is a copy of the landowner's base-rent bill
    undo_lease_invoices.sql       removes those drafts again (only while they are still unposted)

Then: close GnuCash, run the SQL on a COPY of the book, open the copy, check the drafts, post them in GnuCash.

    --date YYYY-MM-DD    bill date (default today)
    --owner NAME         only this landowner
    --credits            also make a bill line for a NEGATIVE bonus (a credit)
    --include-billed     bill the bonus even when non-base rent is already on a posted bill for that field and crop this year
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.gnucash_db import GnuCashDB                      # noqa: E402
from ledger import lease_invoices as li                     # noqa: E402
from ledger.books import Books                              # noqa: E402
from ledger.settings import Settings                        # noqa: E402

NAMES = ["lease_invoices.csv", "lease_invoices_skipped.csv", "apply_lease_invoices.sql", "undo_lease_invoices.sql"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("book", help="GnuCash file (SQLite format); opened read-only")
    ap.add_argument("--year", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--date", help="bill date, YYYY-MM-DD (default today)")
    ap.add_argument("--owner")
    ap.add_argument("--credits", action="store_true")
    ap.add_argument("--include-billed", action="store_true")
    ap.add_argument("--force", action="store_true", help="overwrite files already in --out")
    args = ap.parse_args(argv)
    try:
        when = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        print("--date must look like 2026-12-31", file=sys.stderr)
        return 2
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    if not args.force and any((out / n).exists() for n in NAMES):
        print(f"{out} already has plan files. Use --force to replace them.", file=sys.stderr)
        return 2

    books = Books(GnuCashDB(args.book, ROOT / "ledger" / "sql"), Settings.from_mapping({"books": {"business_path": args.book}}))
    if len(books.db.lock_holders()):
        print("Note: GnuCash has this book open. The plan is still valid, but close GnuCash before you run the SQL.", file=sys.stderr)
    lp = books.lease_invoice_plan(args.year, when, owner=args.owner, include_credits=args.credits, include_billed=args.include_billed)
    if lp.problems:
        print("Not safe to plan:\n  " + "\n  ".join(lp.problems), file=sys.stderr)
        return 1
    lp.skipped.to_csv(out / "lease_invoices_skipped.csv", index=False)
    if lp.empty:
        print(f"No bonus bills to create for {args.year}. See lease_invoices_skipped.csv for why ({len(lp.skipped)} lease rows).")
        return 0
    lp.lines.drop(columns=["bill_guid", "entry_guid", "tmpl_entry"]).to_csv(out / "lease_invoices.csv", index=False)
    (out / "apply_lease_invoices.sql").write_text(li.apply_sql(lp))
    (out / "undo_lease_invoices.sql").write_text(li.undo_sql(lp))
    print(f"{len(lp.bills)} draft bill(s), {len(lp.lines)} line(s), ${lp.bills['Total'].sum():,.2f} in all; {len(lp.skipped)} lease row(s) skipped.")
    print(f"Files are in {out}. Review lease_invoices.csv, then see the instructions at the top of apply_lease_invoices.sql.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
