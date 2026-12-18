"""Plan a tidy-up of account codes: keep the 3-digit base, give each equipment account a numbered suffix.

    156f, 156gg, 156p, 156p  ->  156-01, 156-02, 156-03, 156-04

This module only PLANS. It reads the books (read-only) and returns a table of old and new codes. tools/normalize_codes.py
writes that table out together with a SQL script you run yourself, on a copy of the file, with GnuCash closed. The dashboard
never changes your books.

Rules
  * Only leaf (non-placeholder) ASSET accounts whose code is a base from `bases` plus letters are renumbered.
  * Placeholder parents with a bare base (156, 158 ...) keep their code. So do all income/expense accounts, grain (133/134),
    stock (167) and anything else: the crop letters (301c, 424b ...) and the codes the reports look for are never touched.
  * Within a base, the account with the oldest first transaction gets the lowest number; ties go to the name.
  * Accounts already in the new form (156-01) keep their number and new ones continue after the highest, so running the tool again
    later only numbers what is new.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import pandas as pd

DEFAULT_BASES = ("156", "157", "158", "159", "160", "161", "162")
OLD_FORM = re.compile(r"^(\d{3})([A-Za-z]+)$")
NEW_FORM = re.compile(r"^(\d{3})-(\d+)$")
SCOPE_TYPES = ("ASSET",)


def account_path(accounts: pd.DataFrame, guid: str) -> str:
    """Full path like Assets:Equipment:Row Crop Equipment:JD 8R Tractor, from the chain of parent names."""
    chain = [p for p in str(accounts.loc[guid, "parent_accounts"]).split(">") if p and p != "Root Account"]
    return ":".join(list(reversed(chain)) + [str(accounts.loc[guid, "name"])])


@dataclass
class Plan:
    table: pd.DataFrame            # one row per account that gets a new code
    kept: int                      # in-scope accounts already in the new form
    skipped: pd.DataFrame          # in-scope bases but not renumbered, with the reason
    current: pd.DataFrame = None   # the accounts already in the new form (guid, name, code)

    @property
    def empty(self) -> bool:
        return self.table.empty


def plan(accounts: pd.DataFrame, first_dates: pd.Series, bases=DEFAULT_BASES) -> Plan:
    """accounts: Books.accounts() (indexed by guid). first_dates: first transaction date per guid."""
    bases = tuple(str(b) for b in bases)
    acc = accounts[~accounts["is_template"]].copy()
    acc["code"] = acc["code"].fillna("").astype(str)
    acc["base"] = acc["code"].str[:3]
    in_bases = acc["base"].isin(bases) & acc["code"].str.match(r"^\d{3}")
    rows, kept, skipped, current = [], 0, [], []
    for base in bases:
        group = acc[in_bases & (acc["base"] == base)]
        used = [int(m.group(2)) for c in group["code"] if (m := NEW_FORM.match(c))]
        kept += len(used)
        current += [{"guid": g, "name": r["name"], "code": r["code"]} for g, r in group.iterrows() if NEW_FORM.match(r["code"])]
        todo = []
        for guid, r in group.iterrows():
            if NEW_FORM.match(r["code"]):
                continue
            if r["code"] == base:
                skipped.append({"guid": guid, "code": r["code"], "name": r["name"], "reason": "bare base number (parent account)"})
            elif pd.to_numeric(r.get("placeholder", 0), errors="coerce") == 1:
                skipped.append({"guid": guid, "code": r["code"], "name": r["name"], "reason": "placeholder account"})
            elif r["account_type"] not in SCOPE_TYPES:
                skipped.append({"guid": guid, "code": r["code"], "name": r["name"], "reason": f"{r['account_type']} account"})
            elif not OLD_FORM.match(r["code"]):
                skipped.append({"guid": guid, "code": r["code"], "name": r["name"], "reason": "unrecognized code form"})
            else:
                todo.append(guid)
        far = pd.Timestamp.max.date()
        todo.sort(key=lambda g: (first_dates.get(g) if isinstance(first_dates.get(g), type(far)) else far,
                                 str(acc.loc[g, "name"]).lower(), acc.loc[g, "code"], g))
        n = max(used, default=0)
        for g in todo:
            n += 1
            rows.append({"guid": g, "base": base, "old_code": acc.loc[g, "code"], "name": acc.loc[g, "name"], "path": account_path(accounts, g),
                         "first_transaction": first_dates.get(g), "number": n})
    table = pd.DataFrame(rows, columns=["guid", "base", "old_code", "name", "path", "first_transaction", "number"])
    if not table.empty:
        width = max(2, int(table.groupby("base")["number"].max().astype(str).str.len().max()),
                    *[len(m.group(2)) for c in acc["code"] if (m := NEW_FORM.match(c))] or [2])
        table["new_code"] = table["base"] + "-" + table["number"].astype(str).str.zfill(width)
        table = table.drop(columns="number")[["guid", "base", "old_code", "new_code", "name", "path", "first_transaction"]]
    else:
        table["new_code"] = pd.Series(dtype=str)
    return Plan(table.reset_index(drop=True), kept, pd.DataFrame(skipped, columns=["guid", "code", "name", "reason"]),
                pd.DataFrame(current, columns=["guid", "name", "code"]))


def problems(table: pd.DataFrame, accounts: pd.DataFrame, settings=None) -> list[str]:
    """Things that must be true before the change is safe. Empty means fine."""
    out = []
    if table["new_code"].duplicated().any():
        out.append("Two accounts would get the same new code.")
    others = accounts[~accounts.index.isin(table["guid"])]
    clash = set(table["new_code"]) & set(others["code"].fillna("").astype(str))
    if clash:
        out.append(f"New codes already used by other accounts: {', '.join(sorted(clash))}.")
    if settings is not None:
        watched = {*settings.harvest_income_codes, *settings.lease_rent_codes}
        hit = sorted(watched & set(table["old_code"]))
        if hit:
            out.append(f"These codes are used by report settings and would change: {', '.join(hit)}.")
        prefixes = {*(r["prefix"] for r in settings.inventory_reclass), *settings.prepaid_prefixes, settings.nonfarm_prefix}
        wrong = table[~table["new_code"].str[:3].eq(table["old_code"].str[:3])]
        if not wrong.empty:
            out.append("A base number would change.")
        if any(str(o).startswith(tuple(prefixes)) for o in table["old_code"]):
            out.append("Some renumbered accounts fall under a prefix the reports use (inventory, prepaid or non-farm).")
    return out


def _comment(text: str) -> str:
    """A name made safe for a `-- comment`: one line, no control characters, so it can never end the comment."""
    return re.sub(r"[\x00-\x1f\x7f\u2028\u2029]+", " ", str(text)).strip()


def _q(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def apply_sql(table: pd.DataFrame) -> str:
    """UPDATEs guarded by the old code, so a stale or repeated run changes nothing."""
    lines = ["-- Kernel Ledger: renumber equipment account codes (keeps the 3-digit base).",
             "-- 1. Close GnuCash.  2. Work on a COPY of the .gnucash file (sqlite3 copy.gnucash < apply_codes.sql).",
             "-- 3. Open the copy in GnuCash, look around, then replace your book with it.",
             "-- Each UPDATE only runs if the account still has its old code.",
             "BEGIN;"]
    for r in table.itertuples():
        lines.append(f"UPDATE accounts SET code = {_q(r.new_code)} WHERE guid = {_q(r.guid)} AND code = {_q(r.old_code)};  -- {_comment(r.name)}")
    lines += ["COMMIT;", "", "-- Check: expect %d" % len(table),
              "SELECT COUNT(*) AS renumbered FROM accounts WHERE code IN (%s);" % ", ".join(_q(c) for c in table["new_code"])]
    return "\n".join(lines) + "\n"


def undo_sql(table: pd.DataFrame) -> str:
    lines = ["-- Kernel Ledger: put the old account codes back.", "BEGIN;"]
    for r in table.itertuples():
        lines.append(f"UPDATE accounts SET code = {_q(r.old_code)} WHERE guid = {_q(r.guid)} AND code = {_q(r.new_code)};  -- {_comment(r.name)}")
    return "\n".join(lines + ["COMMIT;"]) + "\n"


def register_sql(table: pd.DataFrame) -> str:
    """For the depreciation register: refresh the code stored beside each linked asset (the link itself is by GUID)."""
    lines = ["-- Depreciation register: refresh the displayed account code of linked assets.", "BEGIN;"]
    for r in table.itertuples():
        lines.append(f"UPDATE assets SET account_code = {_q(r.new_code)} WHERE account_guid = {_q(r.guid)};")
    return "\n".join(lines + ["COMMIT;"]) + "\n"


# ------------------------------------------------------------------------ jobs
# Cost of ownership: each asset also has a job in GnuCash (Customers and Vendors > Jobs) so repairs can be invoiced to it.
# The Job ID is the account code. When the account code changes, the job's ID has to follow, and an asset with no job gets one.
import uuid
from collections import Counter

OWNER_TYPES = {"customer": 2, "vendor": 4}      # GnuCash's own numbers for the owner of a job


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().casefold()


@dataclass
class JobPlan:
    actions: pd.DataFrame        # action: rename | create | ok ; the rows the scripts are made from
    review: pd.DataFrame         # everything a person should look at
    owner: tuple | None          # (owner_type, owner_guid) given to new jobs
    columns: list                # job columns the INSERT writes, from the book's own table
    problems: list


def jobs_plan(plan: Plan, jobs: pd.DataFrame, job_columns: pd.DataFrame, owners: dict[int, set], owner: tuple | None = None,
              create: bool = True, bases=DEFAULT_BASES) -> JobPlan:
    """Match jobs to accounts by Job ID = the account's old code (name settles accounts that share a code), rename them to
    the new code, and create the jobs that are missing.

    jobs: guid, id, name, owner_type, owner_guid. job_columns: PRAGMA table_info rows (name, notnull, dflt_value).
    owners: {2: {customer guids}, 4: {vendor guids}}, to check an owner still exists. owner: force (type, guid).
    """
    targets = [{"guid": r.guid, "name": r.name, "old": r.old_code, "new": r.new_code} for r in plan.table.itertuples()]
    if plan.current is not None:
        targets += [{"guid": r.guid, "name": r.name, "old": r.code, "new": r.code} for r in plan.current.itertuples()]
    jobs = jobs.copy()
    jobs["id"] = jobs["id"].astype(str)
    all_codes = {t["old"] for t in targets} | {t["new"] for t in targets}
    by_old = Counter(t["old"] for t in targets)
    claimed: dict[str, str] = {}                 # job guid -> account guid
    rows, review, problems = [], [], []

    def note(kind, t, job, why):
        review.append({"kind": kind, "account": t["name"] if t else "", "old_code": t["old"] if t else "",
                       "new_code": t["new"] if t else "", "job_id": job["id"] if job is not None else "",
                       "job_name": job["name"] if job is not None else "", "note": why})

    for t in sorted(targets, key=lambda x: (x["new"], x["name"])):
        cands = jobs[(jobs["id"] == t["old"]) & ~jobs["guid"].isin(claimed)]
        job, how = None, ""
        if len(cands) == 1 and by_old[t["old"]] == 1:
            job, how = cands.iloc[0], "Job ID"
        elif len(cands):
            named = cands[cands["name"].map(_norm) == _norm(t["name"])]
            if len(named) == 1:
                job, how = named.iloc[0], "Job ID and name"
            elif by_old[t["old"]] > 1 and not len(named):
                note("needs a decision", t, cands.iloc[0], f"{by_old[t['old']]} accounts share the code {t['old']} and the job's name matches none of them. Nothing was changed for it.")
                claimed.update({g: "?" for g in cands["guid"]})
                continue
            else:
                note("needs a decision", t, cands.iloc[0], f"{len(cands)} jobs have the ID {t['old']} and their names do not settle which is this account.")
                continue
        else:
            byname = jobs[(jobs["name"].map(_norm) == _norm(t["name"])) & ~jobs["id"].isin(all_codes) & ~jobs["guid"].isin(claimed)]
            if len(byname) == 1:
                job, how = byname.iloc[0], "name (the Job ID did not match any code)"
        if job is not None:
            claimed[job["guid"]] = t["guid"]
            if job["id"] == t["new"]:
                rows.append({"action": "ok", "account": t["name"], "guid": t["guid"], "job_guid": job["guid"], "old_id": job["id"], "new_id": t["new"], "name": job["name"]})
            else:
                rows.append({"action": "rename", "account": t["name"], "guid": t["guid"], "job_guid": job["guid"], "old_id": job["id"], "new_id": t["new"], "name": job["name"]})
                if how != "Job ID":
                    note("check", t, job, f"matched by {how}")
                elif _norm(job["name"]) != _norm(t["name"]):
                    note("check", t, job, f"the job is named '{job['name']}', the account '{t['name']}'")
        elif create:
            rows.append({"action": "create", "account": t["name"], "guid": t["guid"], "job_guid": uuid.uuid5(uuid.NAMESPACE_URL, "kernel-ledger-job:" + t["guid"]).hex, "old_id": "", "new_id": t["new"], "name": t["name"]})
        else:
            note("no job", t, None, "no job found and creating jobs is switched off")

    actions = pd.DataFrame(rows, columns=["action", "account", "guid", "job_guid", "old_id", "new_id", "name"])

    # jobs that look like an equipment code but belong to no account in the plan
    for j in jobs.itertuples():
        if j.guid not in claimed and OLD_FORM.match(j.id) and j.id[:3] in bases and j.id not in all_codes:
            note("no account", None, pd.Series({"id": j.id, "name": j.name}), "looks like an equipment code, but no account in the plan has it. Left alone.")
    # something else already uses a new ID
    taken = jobs[jobs["id"].isin(actions.loc[actions["action"] != "ok", "new_id"]) & ~jobs["guid"].isin(actions["job_guid"])]
    for j in taken.itertuples():
        problems.append(f"A job with the ID {j.id} ('{j.name}') already exists and is not the one matched. Resolve it before running.")
    if actions["new_id"].duplicated().any():
        problems.append("Two jobs would get the same ID.")

    # the owner every new job gets
    chosen = owner
    if (actions["action"] == "create").any():
        if chosen is None:
            seen = Counter(tuple(x) for x in jobs[jobs["guid"].isin(actions.loc[actions["action"] != "create", "job_guid"])][["owner_type", "owner_guid"]].itertuples(index=False, name=None))
            if not seen:
                problems.append("No existing asset job to copy an owner from. Pass --owner customer:ID or vendor:ID.")
            elif len(seen) > 1:
                problems.append("Your asset jobs have more than one owner (" + ", ".join(f"{n} jobs: type {k[0]}" for k, n in seen.most_common()) +
                                "). Pass --owner customer:ID or vendor:ID to choose.")
            else:
                chosen = next(iter(seen))
        if chosen is not None and str(chosen[1]) not in owners.get(int(chosen[0]), set()):
            problems.append("The owner of the new jobs does not exist in the book.")
    cols = ["guid", "id", "name"] + [c for c in ("reference", "active") if c in set(job_columns["name"])] + ["owner_type", "owner_guid"]
    required = job_columns[(job_columns["notnull"] == 1) & job_columns["dflt_value"].isna() & ~job_columns["name"].isin(cols)]
    if len(required) and (actions["action"] == "create").any():
        problems.append("The jobs table has required columns this tool does not fill: " + ", ".join(required["name"]) + ".")
    return JobPlan(actions, pd.DataFrame(review, columns=["kind", "account", "old_code", "new_code", "job_id", "job_name", "note"]),
                   chosen, cols, problems)


def jobs_apply_sql(jp: JobPlan) -> str:
    a = jp.actions
    lines = ["-- Kernel Ledger: keep asset Job IDs in step with the account codes, and create the missing jobs.",
             "-- Run it on the same COPY of the book (GnuCash closed). Every statement checks before it acts, so a repeat run changes nothing.",
             "BEGIN;"]
    for r in a[a["action"] == "rename"].itertuples():
        lines.append(f"UPDATE jobs SET id = {_q(r.new_id)} WHERE guid = {_q(r.job_guid)} AND id = {_q(r.old_id)} "
                     f"AND NOT EXISTS (SELECT 1 FROM jobs WHERE id = {_q(r.new_id)});  -- {_comment(r.name)}")
    if jp.owner is not None:
        otype, oguid = int(jp.owner[0]), str(jp.owner[1])
        table = "customers" if otype == OWNER_TYPES["customer"] else "vendors"
        for r in a[a["action"] == "create"].itertuples():
            vals = {"guid": _q(r.job_guid), "id": _q(r.new_id), "name": _q(r.name), "reference": "''", "active": "1",
                    "owner_type": str(otype), "owner_guid": _q(oguid)}
            lines.append(f"INSERT INTO jobs ({', '.join(jp.columns)}) SELECT {', '.join(vals[c] for c in jp.columns)} "
                         f"WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE id = {_q(r.new_id)}) AND EXISTS (SELECT 1 FROM {table} WHERE guid = {_q(oguid)});"
                         f"  -- {_comment(r.name)}")
    lines += ["COMMIT;", "", "SELECT COUNT(*) AS asset_jobs FROM jobs WHERE id IN (%s);" % ", ".join(_q(c) for c in a["new_id"])]
    return "\n".join(lines) + "\n"


def jobs_undo_sql(jp: JobPlan) -> str:
    a = jp.actions
    lines = ["-- Kernel Ledger: undo the job changes. Jobs it created are removed only if nothing has been invoiced to them.", "BEGIN;"]
    for r in a[a["action"] == "rename"].itertuples():
        lines.append(f"UPDATE jobs SET id = {_q(r.old_id)} WHERE guid = {_q(r.job_guid)} AND id = {_q(r.new_id)};  -- {_comment(r.name)}")
    for r in a[a["action"] == "create"].itertuples():
        lines.append(f"DELETE FROM jobs WHERE guid = {_q(r.job_guid)} AND NOT EXISTS "
                     f"(SELECT 1 FROM invoices WHERE owner_guid = {_q(r.job_guid)} OR billto_guid = {_q(r.job_guid)});  -- {_comment(r.name)}")
    return "\n".join(lines + ["COMMIT;"]) + "\n"
