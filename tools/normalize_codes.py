"""Plan an account-code tidy-up from your books. Read-only: it writes files, never touches the book.

    python tools/normalize_codes.py /path/to/business.gnucash --out ~/code-plan
    python tools/normalize_codes.py books.gnucash --out plan --bases 156 157 158 159 160 161 162

Writes into --out:
    code_mapping.csv      old -> new code for every account that changes (review this first)
    skipped.csv           accounts in those bases that were left alone, and why
    apply_codes.sql       the UPDATEs (guarded by the old code)
    undo_codes.sql        puts every old code back
    update_register.sql   refreshes the code shown beside linked assets in the depreciation register
    apply_jobs.sql        renames each asset's job to the new code (Job ID = account code) and creates the missing jobs
    undo_jobs.sql         undoes that
    jobs_review.csv       every job that was matched loosely, could not be decided, or belongs to no account

New jobs get the owner your existing asset jobs have (stops and asks if they disagree). Override with
    --owner customer:ID    or    --owner vendor:ID      (the Customer or Vendor ID you see in GnuCash)
    --no-new-jobs          only rename existing jobs, create nothing
    --no-jobs              leave the jobs table out entirely
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.gnucash_db import GnuCashDB                      # noqa: E402
from ledger import code_normalizer as cn                    # noqa: E402
from ledger.books import Books                              # noqa: E402
from ledger.settings import Settings                        # noqa: E402


def plan_jobs(books: Books, plan, args):
    """Plan the job changes, or return an exit code if it is not safe."""
    db = books.db
    cols = db.df("PRAGMA table_info(jobs)")
    if cols.empty:
        print("This book has no jobs table; skipping jobs.", file=sys.stderr)
        return None
    jobs = db.df("SELECT guid, id, name, owner_type, owner_guid FROM jobs")
    owners = {2: set(db.df("SELECT guid FROM customers")["guid"]), 4: set(db.df("SELECT guid FROM vendors")["guid"])}
    owner = None
    if args.owner:
        kind, _, ident = args.owner.partition(":")
        table = {"customer": "customers", "vendor": "vendors"}.get(kind.lower())
        if not table or not ident:
            print("--owner must look like customer:ID or vendor:ID", file=sys.stderr)
            return 2
        found = db.df(f"SELECT guid FROM {table} WHERE id = :id", {"id": ident})
        if len(found) != 1:
            print(f"Found {len(found)} {kind}s with the ID {ident}; need exactly one.", file=sys.stderr)
            return 1
        owner = (cn.OWNER_TYPES[kind.lower()], found["guid"].iloc[0])
    jp = cn.jobs_plan(plan, jobs, cols, owners, owner, create=not args.no_new_jobs, bases=args.bases)
    if jp.problems:
        print("Jobs: not safe to apply:\n  " + "\n  ".join(jp.problems), file=sys.stderr)
        return 1
    return jp


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("book", help="GnuCash file (SQLite format); opened read-only")
    ap.add_argument("--out", required=True, help="folder for the plan files")
    ap.add_argument("--bases", nargs="+", default=list(cn.DEFAULT_BASES), help="3-digit base numbers to renumber")
    ap.add_argument("--owner", help="owner for NEW jobs, as customer:ID or vendor:ID (default: copy it from your existing asset jobs)")
    ap.add_argument("--no-new-jobs", action="store_true", help="rename existing jobs but do not create missing ones")
    ap.add_argument("--no-jobs", action="store_true", help="do not plan any job changes")
    ap.add_argument("--force", action="store_true", help="overwrite files already in --out")
    args = ap.parse_args(argv)

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    names = ["code_mapping.csv", "skipped.csv", "apply_codes.sql", "undo_codes.sql", "update_register.sql",
             "apply_jobs.sql", "undo_jobs.sql", "jobs_review.csv"]
    if not args.force and any((out / n).exists() for n in names):
        print(f"{out} already has plan files. Use --force to replace them.", file=sys.stderr)
        return 2

    settings = Settings.from_mapping({"books": {"business_path": args.book}})
    books = Books(GnuCashDB(args.book, ROOT / "ledger" / "sql"), settings)
    accounts = books.accounts()
    if len(books.db.lock_holders()):
        print("Note: GnuCash has this book open. The plan is still valid, but close GnuCash before you run the SQL.", file=sys.stderr)
    firsts = books.first_transaction_dates(accounts.index.tolist())
    plan = cn.plan(accounts, firsts, args.bases)
    issues = cn.problems(plan.table, accounts, settings) if not plan.empty else []
    if issues:
        print("Not safe to apply:\n  " + "\n  ".join(issues), file=sys.stderr)
        return 1

    jp = None
    if not args.no_jobs:
        jp = plan_jobs(books, plan, args)
        if isinstance(jp, int):
            return jp

    plan.table.drop(columns=["guid"]).to_csv(out / "code_mapping.csv", index=False)
    plan.skipped.drop(columns=["guid"]).to_csv(out / "skipped.csv", index=False)
    (out / "apply_codes.sql").write_text(cn.apply_sql(plan.table))
    (out / "undo_codes.sql").write_text(cn.undo_sql(plan.table))
    (out / "update_register.sql").write_text(cn.register_sql(plan.table))
    print(f"{len(plan.table)} accounts get new codes ({plan.kept} already in the new form, {len(plan.skipped)} left alone).")
    if jp is not None:
        (out / "apply_jobs.sql").write_text(cn.jobs_apply_sql(jp))
        (out / "undo_jobs.sql").write_text(cn.jobs_undo_sql(jp))
        jp.review.to_csv(out / "jobs_review.csv", index=False)
        n = jp.actions["action"].value_counts()
        print(f"Jobs: {n.get('rename', 0)} renamed, {n.get('create', 0)} created, {n.get('ok', 0)} already right, "
              f"{len(jp.review)} to look at (see jobs_review.csv).")
    print(f"Files are in {out}. Review code_mapping.csv, then see the instructions at the top of apply_codes.sql.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
