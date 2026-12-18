"""Depreciation register editor (owner only). Writes only the small depreciation database, never the books."""
from __future__ import annotations

import logging
from datetime import date

import pandas as pd
import streamlit as st

from core import auth
from core.formatting import money
from ledger import depreciation as dep
from ledger import runtime

auth.require_login()
user = auth.current_user()
audit = logging.getLogger("audit")

st.title("Depreciation")
if user.get("role") != "owner":
    st.error("Only the owner can open the depreciation register.")
    st.stop()

store = runtime.depreciation()
if store is None:
    st.info("No depreciation register is set up yet. Add this to your secrets, then reload:")
    st.code('[depreciation]\ndb_path = "/path/to/depreciation.sqlite"      # created on first use, keep it out of git', language="toml")
    st.stop()

books = runtime.business() if runtime.configured() else None
ss = st.session_state
assets = store.assets()
by_id = {a.id: a for a in assets}

st.caption("Assets live in their own small database. Your GnuCash books are never changed. "
           "Every add, change and delete is recorded in the register's change log.")
register_tab, edit_tab, import_tab, log_tab = st.tabs(["Register", "Add or edit", "Import from GnuCash", "Change log"])


# ---------------------------------------------------------------- register
with register_tab:
    year = st.selectbox("Year", sorted({date.today().year, *[a.date_in_service.year for a in assets]}, reverse=True))
    table = dep.register_for_year(assets, year)
    if table.empty:
        st.info("No assets in service for this year yet. Use *Add or edit*, or import from GnuCash.")
    else:
        st.metric(f"Depreciation, {year}", money(dep.total_for_year(assets, year)))
        cfg = {c: st.column_config.NumberColumn(format="dollar") for c in table.columns
               if c in ("Business cost", "Prior depreciation", "Section 179", "Bonus", "Regular", "This year", "Accumulated", "Remaining basis")}
        st.dataframe(table, hide_index=True, width="stretch", column_config=cfg)
        st.download_button("Download CSV", table.to_csv(index=False, float_format="%.2f").encode(),
                           file_name=f"depreciation-{year}.csv", mime="text/csv", icon=":material/download:")
        problems = dep.convention_problems(assets)
        if not problems.empty:
            st.warning("Convention check: see the table below.")
            st.dataframe(problems, hide_index=True, width="stretch")
    st.caption("Run **Depreciation schedule** on the Reports page for the PDF, forecast, sales and the check against your books.")


# ------------------------------------------------------------ add or edit
def blank() -> dep.Asset:
    return dep.Asset(name="", cost=0.0, date_in_service=date.today())      # method defaults to fully depreciated


with edit_tab:
    labels = {None: "New asset"} | {a.id: f"{a.name}  ({a.date_in_service:%Y-%m-%d})" for a in assets}
    if "edit_request" in ss:                      # set before the widget exists (after a save or delete)
        ss["dep_choice"] = ss.pop("edit_request")["id"]
    if ss.get("dep_choice") not in labels:
        ss["dep_choice"] = None
    choice = st.selectbox("Asset", list(labels), format_func=labels.get, key="dep_choice")
    a = by_id.get(choice) or blank()
    k = f"dep:{choice}:"        # a fresh set of widgets for each asset

    c1, c2 = st.columns(2)
    name = c1.text_input("Name", a.name, key=k + "name")
    cost = c2.number_input("Cost", min_value=0.0, value=float(a.cost), step=100.0, format="%.2f", key=k + "cost")
    in_service = c1.date_input("Placed in service", a.date_in_service, key=k + "date")
    business = c2.number_input("Business use %", 0.0, 100.0, float(a.business_use_pct), step=5.0, key=k + "biz")

    method = st.selectbox("Method", list(dep.METHODS), format_func=dep.METHODS.get, index=list(dep.METHODS).index(a.method), key=k + "method")
    m1, m2, m3 = st.columns(3)
    if method in ("macrs_200", "macrs_150"):
        classes = list(dep.MACRS_CLASSES)
        recovery = m1.selectbox("Recovery class (years)", classes, index=classes.index(int(a.recovery_years)) if a.recovery_years in classes else 2, key=k + "rc")
        convention = m2.selectbox("Convention", ["half_year", "mid_quarter"], format_func=dep.CONVENTIONS.get,
                                  index=0 if a.convention != "mid_quarter" else 1, key=k + "conv")
    elif method == "building":
        recovery = m1.selectbox("Life (years)", list(dep.BUILDING_LIVES), index=0 if a.recovery_years != 39.0 else 1, key=k + "life")
        convention = "mid_month"
        m2.caption("Mid-month convention")
    elif method == "straight_line":
        recovery = m1.number_input("Useful life (years)", 0.5, 60.0, float(a.recovery_years if a.recovery_years else 7), step=0.5, key=k + "sl")
        convention = "half_year"
    else:
        recovery, convention = 1.0, "half_year"
    s179 = m2.number_input("Section 179", 0.0, value=float(a.section_179), step=100.0, format="%.2f", key=k + "179",
                           disabled=method in ("expensed", "fully_depreciated"), help="Taken in the year placed in service.")
    bonus = m3.number_input("Bonus %", 0.0, 100.0, float(a.bonus_pct), step=5.0, key=k + "bonus", disabled=method in ("expensed", "fully_depreciated"),
                            help="Percent of the cost left after Section 179. Enter the rate that applies to this property.")
    salvage = st.number_input("Salvage value", 0.0, value=float(a.salvage), step=100.0, format="%.2f", key=k + "salv",
                              disabled=method != "straight_line")

    account_guid, account_code = a.account_guid, a.account_code
    if books is not None:
        accts = books.depreciable_accounts()
        opts = [""] + accts["guid"].tolist()
        names = {"": "Not linked"} | {r.guid: f"{r.code} {r.name}" for r in accts.itertuples()}
        account_guid = st.selectbox("Linked GnuCash account", opts, format_func=names.get,
                                    index=opts.index(a.account_guid) if a.account_guid in opts else 0, key=k + "acct",
                                    help="Lets the schedule check this asset's cost against your books.")
        account_code = names[account_guid].split(" ")[0] if account_guid else ""
    category = st.text_input("Category", a.category, key=k + "cat", help="For grouping on reports, e.g. Machinery, Buildings, Vehicles.")
    sold = st.checkbox("Sold or retired", value=a.disposed_date is not None, key=k + "sold")
    disposed, price = None, 0.0
    if sold:
        d1, d2 = st.columns(2)
        disposed = d1.date_input("Date sold or retired", a.disposed_date or date.today(), key=k + "dd")
        price = d2.number_input("Sale price", 0.0, value=float(a.sale_price), step=100.0, format="%.2f", key=k + "price")
    notes = st.text_area("Notes", a.notes, key=k + "notes")

    draft = dep.Asset(id=a.id, name=name, cost=cost, date_in_service=in_service, method=method, recovery_years=float(recovery),
                      convention=convention, business_use_pct=business, section_179=0.0 if method in ("expensed", "fully_depreciated") else s179,
                      bonus_pct=0.0 if method in ("expensed", "fully_depreciated") else bonus, salvage=salvage if method == "straight_line" else 0.0,
                      account_guid=account_guid, account_code=account_code, category=category.strip(),
                      disposed_date=disposed, sale_price=price, notes=notes)
    problems = dep.validate(draft)
    for p in problems:
        st.warning(p)
    if not problems:
        horizon = max(draft.date_in_service.year + int(max(draft.recovery_years, 1)) + 1, date.today().year)
        preview = dep.schedule(draft, min(horizon, draft.date_in_service.year + 41))
        preview = preview[preview["Total"] != 0]
        with st.expander("Preview of the schedule", expanded=True):
            if preview.empty:
                st.caption("No deductions: this asset is already fully depreciated. Change the method if it is still being depreciated.")
            st.dataframe(preview, hide_index=True, width="stretch",
                         column_config={c: st.column_config.NumberColumn(format="dollar") for c in preview.columns if c != "Year"})

    left, right, _ = st.columns([1, 1, 3])
    if left.button("Save", type="primary", disabled=bool(problems), icon=":material/save:", key=k + "save"):
        try:
            if a.id is None:
                new_id = store.add(draft, user["username"])
                ss["edit_request"] = {"id": new_id}
            else:
                store.update(draft, user["username"])
            st.success("Saved.")
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))
    if a.id is not None:
        confirm = right.checkbox("Confirm delete", key=k + "confirm")
        if right.button("Delete", disabled=not confirm, icon=":material/delete:", key=k + "del"):
            store.delete(a.id, user["username"])
            ss["edit_request"] = {"id": None}
            st.rerun()


# ------------------------------------------------------------------ import
with import_tab:
    if books is None:
        st.info("The books are not configured.")
    else:
        accts = books.depreciable_accounts()
        linked = {x.account_guid for x in assets if x.account_guid}
        todo = accts[~accts["guid"].isin(linked)].copy()
        balances = books.account_balances(todo["guid"].tolist(), date.today().year)
        todo["balance"] = balances.reindex(todo["guid"]).to_numpy()
        show_zero = st.checkbox("Include accounts with a zero balance (sold or written off)", value=False)
        if not show_zero:
            todo = todo[todo["balance"].abs() > 0.005]
        st.write(f"Accounts with codes starting {', '.join(books.s.depreciation_prefixes)} that are not on the schedule yet. "
                 "Click one to add it. New assets start as **already fully depreciated**, so they add no deductions until you change the method.")
        if todo.empty:
            st.success("Every such account is already on the schedule.")
        else:
            todo = todo.reset_index(drop=True)
            shown = todo.rename(columns={"code": "Code", "name": "Account", "category": "Category", "first_date": "First transaction",
                                         "balance": "Balance"})[["Code", "Account", "Category", "First transaction", "Balance"]]
            event = st.dataframe(shown, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row", key="dep_import_pick",
                                 column_config={"Balance": st.column_config.NumberColumn(format="dollar")})
            rows = event.selection.rows if event is not None else []
            if rows and rows[0] < len(todo):
                r = todo.iloc[rows[0]]
                key = f"imp:{r['guid']}:"
                with st.container(border=True):
                    st.subheader(f"{r['code']} {r['name']}")
                    i1, i2 = st.columns(2)
                    i_cost = i1.number_input("Cost", 0.0, value=round(max(float(r["balance"]), 0.0), 2), step=100.0, format="%.2f", key=key + "cost",
                                             help="Starts as the account's book balance.")
                    first = r["first_date"] if isinstance(r["first_date"], date) else date.today()
                    i_date = i2.date_input("Placed in service", first, key=key + "date",
                                           help="Starts as the date of the account's first transaction.")
                    i_cat = st.text_input("Category", str(r["category"]), key=key + "cat", help="Starts as the account's parent account.")
                    if not isinstance(r["first_date"], date):
                        st.caption("This account has no transactions yet, so today's date is a placeholder.")
                    new = dep.Asset(name=str(r["name"]), cost=i_cost, date_in_service=i_date, method="fully_depreciated", convention="half_year",
                                    account_guid=str(r["guid"]), account_code=str(r["code"]), category=i_cat.strip(),
                                    notes="Added from GnuCash as already fully depreciated.")
                    problems = dep.validate(new)
                    for p in problems:
                        st.warning(p)
                    if st.button("Add to schedule", type="primary", disabled=bool(problems), icon=":material/add:", key=key + "add"):
                        ss["edit_request"] = {"id": store.add(new, user["username"])}
                        st.rerun()


# --------------------------------------------------------------------- log
with log_tab:
    history = store.history()
    st.dataframe(history, hide_index=True, width="stretch")
