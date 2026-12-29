"""Dashboard reports backed by your GnuCash books (see ledger/books.py)."""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import replace
from datetime import date, datetime

import numpy as np
import pandas as pd

from core import pdf_export
from core.formatting import money
from core.site import site
from ledger import depreciation as dep
from ledger import lease_invoices as li
from ledger import payroll
from ledger import runtime
from ledger.books import Books
from ledger.checks import run_checks
from reports import Attachment, ChartSpec, DrillView, Drilldown, LineChart, Param, ReportResult, register

if runtime.configured():          # otherwise this module registers nothing
    OWNER = ("owner",)

    def _years():
        return tuple(runtime.business().years())

    def _latest_year():
        """The current calendar year, so transactions scheduled ahead do not move the default. When the books have no
        entries for this year yet, the nearest earlier year."""
        years = runtime.business().years()          # newest first
        if not years:
            return None
        this_year = date.today().year
        return next((y for y in years if y <= this_year), years[-1])

    YEAR = Param("year", "Year", "select", options=_years, default=_latest_year)

    def rename_columns(df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        df.columns = [str(c) for c in df.columns]
        return df

    # ------------------------------------------------------ financial statements
    @register("Executive summary", category="Financial statements",
              description="Cash-basis income and expenses through to taxable income (with a depreciation register), plus assets and liabilities for information.",
              params=[YEAR])
    def executive_summary(year):
        books = runtime.business()
        df = books.executive_summary(year)
        df = df[df["Account"].isin(["INCOME", "EXPENSE", "OIBDA"])].reset_index(drop=True)    # taxable-income lines only
        amt = df.set_index("Account")["Amount"]
        monthly = books.monthly_income_expense(year).melt(
            id_vars="month", value_vars=["Income", "Expenses", "Net operating income"],
            var_name="series", value_name="value")
        metrics = {"Income": money(amt.get("INCOME", 0)), "Expenses": money(amt.get("EXPENSE", 0)),
                   "Operating income (OIBDA)": money(amt.get("OIBDA", 0))}
        notes = "Depreciation and income from assets sold are not included: no depreciation register is configured ([depreciation] db_path)."

        # Assets and liabilities are information only: they are not part of taxable income
        tx = books.farm_cash_transactions(year)
        by_type = tx.groupby("account_type")["amt"].sum()
        assets_acquired = -float(by_type.get("ASSET", 0.0))        # cash out to asset accounts, net of sales, shown as an increase
        liabilities_taken = float(by_type.get("LIABILITY", 0.0))   # borrowed less repaid, shown as an increase
        tables = {"Assets and liabilities (information only)": pd.DataFrame({
            "Item": ["Net assets acquired (purchases less sales)", "Net liabilities taken on (borrowed less repaid)",
                     "Assets acquired less liabilities taken on"],
            "Amount": [assets_acquired, liabilities_taken, assets_acquired - liabilities_taken]})}
        info_note = ("Assets and liabilities are cash-basis movements for the year and are not part of taxable income: net assets acquired is "
                     "what went into asset accounts less what came out, and net liabilities taken on is new borrowing less repayments.")
        notes = f"{notes} {info_note}"

        store = runtime.depreciation()
        if store is not None:
            assets = store.assets()
            # Sales are found in the books too: money into an equipment account (cash in, asset credited). Each one counts as
            # income from assets sold even if the register has not been marked, so a sale cannot go missing.
            booked = books.equipment_sales(year)
            by_guid = {a.account_guid: a for a in assets if a.account_guid}
            reg_sold = {g: a for g, a in by_guid.items() if a.disposed_date and a.disposed_date.year == year}
            adjusted, unlinked, sales_rows = list(assets), 0.0, []
            for r in booked.itertuples():
                a = reg_sold.pop(r.account_guid, None)
                linked = by_guid.get(r.account_guid)
                if a is not None:
                    status = "Matches the register" if abs(a.sale_price - r.Proceeds) <= 1 else "Price differs (register price used)"
                    shown = a.sale_price
                elif linked is not None and linked.disposed_date is None:
                    when = max(r._4.date(), linked.date_in_service)
                    adjusted[adjusted.index(linked)] = replace(linked, disposed_date=when, sale_price=r.Proceeds)
                    status, shown = "Counted from the books (register asset not marked sold)", r.Proceeds
                elif linked is not None:
                    status, shown = "Register shows it sold in another year, not counted", linked.sale_price
                else:
                    unlinked += r.Proceeds
                    status, shown = "Counted from the books (no register asset, so no basis)", r.Proceeds
                sales_rows.append({"Account": r.Account, "Proceeds in books": r.Proceeds, "Counted": shown, "Check": status})
            for a in reg_sold.values():
                sales_rows.append({"Account": f"{a.account_code} {a.name}".strip(), "Proceeds in books": 0.0,
                                   "Counted": a.sale_price, "Check": "Sold in register, no proceeds found in the books"})
            cap = dep.capital_summary(adjusted, year)
            if unlinked:
                n = sum(1 for x in sales_rows if x["Check"].startswith("Counted from the books (no register"))
                cap["sold"] = round(cap["sold"] + unlinked, 2)
                cap["gain_loss"] = round(cap["gain_loss"] + unlinked, 2)
                cap["sold_count"] += n
            taxable = float(amt.get("OIBDA", 0)) + cap["gain_loss"] - cap["total"]
            after_dep = float(amt.get("OIBDA", 0)) - cap["total"]
            df = pd.concat([df, pd.DataFrame({
                "Account": ["DEPRECIATION CARRIED OVER", "NEW DEPRECIATION (incl. Section 179)", "TOTAL DEPRECIATION",
                            "OIBDA LESS DEPRECIATION", "INCOME FROM ASSETS SOLD", "TAXABLE INCOME"],
                "Amount": [-cap["carried_over"], -cap["new"], -cap["total"], after_dep, cap["gain_loss"], taxable]})], ignore_index=True)
            capital = pd.DataFrame({
                "Item": ["New assets purchased", "Assets sold: sale proceeds", "Less adjusted basis of assets sold",
                         "Income from assets sold (gain or loss)", "Net capital spending (purchases less proceeds)"],
                "Count": [str(cap["purchased_count"]), str(cap["sold_count"]), "", "", ""],
                "Amount": [-cap["purchased"], cap["sold"], -cap["adjusted_basis"], cap["gain_loss"], cap["sold"] - cap["purchased"]]})
            equip = tx[(tx["account_type"] == "ASSET") & tx["account_code"].astype(str).str.startswith(tuple(books.s.depreciation_prefixes))]
            spent = float(equip["amt"].sum())
            gap = round(spent - (cap["sold"] - cap["purchased"]), 2)
            capital = pd.concat([capital, pd.DataFrame({"Item": ["Cash through equipment accounts in the books", "Difference to review"],
                                                        "Count": ["", ""], "Amount": [spent, gap]})], ignore_index=True)
            tables = {"Capital purchases and sales": capital, **tables}
            if sales_rows:
                tables["Sales: books against register"] = pd.DataFrame(sales_rows)
            metrics.update({"Income from assets sold": money(cap["gain_loss"]), "Total depreciation": money(-cap["total"]),
                            "Carried over": money(-cap["carried_over"]), "New depreciation": money(-cap["new"]),
                            "Taxable income": money(taxable), "New assets purchased": money(cap["purchased"]),
                            "Assets sold": money(cap["sold"])})
            notes = ["Taxable income is operating income less total depreciation (shown as a subtotal), plus income from assets sold. Income from assets sold is the "
                     "sale proceeds less the asset's adjusted basis (its cost less the depreciation taken), so assets that were fully "
                     "depreciated count at their full sale price. Depreciation comes from your depreciation register: carried over is this year's "
                     "depreciation on assets placed in service in earlier years; new is Section 179, bonus and regular depreciation on assets "
                     "placed in service this year. New assets purchased is capital, so it is not an expense. " + info_note]
            if abs(gap) > 1:
                notes.append(f"The books moved {money(spent)} through equipment accounts but the register implies {money(cap['sold'] - cap['purchased'])}. "
                             "A purchase or sale may be missing from the register, or the in-service date may be in another year.")
            notes.append("A sale in your books is a negative entry in the asset's account, with the leftover balance written off through the "
                         "non-cash market-depreciation account, so it is not income there. It is brought in here as income from assets sold, "
                         "taken from the sales found in your equipment accounts (cash in, asset credited), using the register's price and basis where the asset is "
                         "there, and the market-depreciation account is left out of expenses so it is not deducted twice.")
            if cap["unscheduled"]:
                notes.append(f"{len(cap['unscheduled'])} asset(s) placed in service this year are still marked already fully depreciated "
                             f"({', '.join(cap['unscheduled'][:4])}{'...' if len(cap['unscheduled']) > 4 else ''}), so they take no depreciation yet.")
            notes = " ".join(notes)
        return ReportResult(
            tables={"Executive summary": df, **tables},
            metrics=metrics,
            chart=ChartSpec("Executive summary", x="Account", y=["Amount"], kind="bar",
                            title="Income, expenses and operating income"),
            line_charts=[LineChart(f"Month by month, {year} (expenses shown as a positive amount)", monthly,
                                   x="month", y="value", series="series", x_kind="category")],
            notes=notes,
        )

    @register("Balance sheet", category="Financial statements",
              description="Assets, cash, liabilities and grain inventory valued at the latest bid.",
              params=[YEAR])
    def balance_sheet(year):
        books = runtime.business()
        summary = books.balance_sheet(year).reset_index().rename(columns={"balance_sheet_category": "Category", "amt": "Amount", "qty": "Quantity"})
        detail = books.balance_sheet_accounts(year)
        return ReportResult(tables={"Balance sheet": summary, "Account balances": detail},
                            chart=ChartSpec("Balance sheet", x="Category", y=["Amount"],
                                            title="Assets, cash, liabilities and grain"),
                            notes="Account balances are year-end balances of the accounts you hold, grouped like the "
                                  "summary, and each category total matches the summary above. Liabilities are negative.")

    @register("Corporation value", category="Financial statements",
              description="Discounted balance sheet and per-share value, using the discounts in your settings.",
              params=[YEAR], roles=OWNER)
    def corporation_value(year):
        df = runtime.business().corporation_value(year).reset_index().rename(
            columns={"balance_sheet_category": "Category", "amt": "Amount", "share_val": "Per share"})
        total = df.set_index("Category")
        return ReportResult(tables={"Corporation value": df},
                            metrics={"Value per share": f"${total.loc['Total', 'Per share']:,.2f}"},
                            chart=ChartSpec("Corporation value", x="Category", y=["Amount"],
                                            title="Discounted value by category"))

    # ----------------------------------------------------------- cash-basis detail
    YEARS_BACK = Param("years_back", "Years in trend", "number", default=4,
                       help="How many years (ending with the chosen year) the trend bars and detail cover.")

    def _summary_with_trend(kind: str, name: str, year, years_back):
        """The summary table with a bar-per-year Trend column, an 'Amounts by year' table and click-through detail."""
        books = runtime.business()
        years_back = max(1, min(int(years_back), 10))
        base = books.summary_by_account(year) if kind == "account" else books.summary_by_finpack_account(year)
        wide = books.summary_trend(kind, year, years_back)
        keys = books.SUMMARY_KEYS[kind]
        year_cols = [c for c in wide.columns if c not in keys]
        merged = base.merge(wide, on=keys, how="left")
        for c in year_cols:
            merged[c] = merged[c].fillna(0.0)
        table = base.copy()
        table["Trend"] = [list(map(float, r)) for r in merged[year_cols].to_numpy()]
        by_year = merged[keys + year_cols].copy()
        by_year.columns = [str(c) for c in by_year.columns]

        def view(row: dict):
            if kind == "account":
                yearly, detail = books.account_detail(row["Code"], row["Account"], year, years_back)
                title = f"{row['Code']} {row['Account']}"
            else:
                yearly, detail = books.finpack_detail(row["Type"], row["Account"], year, years_back)
                title = f"{row['Account']} ({row['Type'].title()})"
            return DrillView(title=title, trend=yearly, trend_title=f"{title}, by year",
                             tables={f"Transactions in {year}": detail})

        return table, by_year, ReportResult(
            tables={}, drilldown=Drilldown(name, view),
            notes=f"Each Trend bar is one year ({year - years_back + 1} to {year}); the last bar is {year}. Bars are scaled to "
                  "that row's own largest year, so compare the shape, not the size. Exact figures are in Amounts by year.")

    @register("Summary by account", category="Cash-basis reports",
              description="Cash-basis totals for every account code, with year-over-year bars. Click a row for its trend and transactions.",
              params=[YEAR, YEARS_BACK])
    def summary_by_account(year, years_back=4):
        name = "Summary by account"
        table, by_year, result = _summary_with_trend("account", name, year, years_back)
        result.tables = {name: table, "Amounts by year": by_year}
        result.money_columns = ("Amount",) + tuple(c for c in by_year.columns if c not in ("Code", "Account"))
        result.chart = ChartSpec(name, x="Account", y=["Amount"], absolute=True, top_n=12,
                                 title="Twelve largest accounts (income and expenses, sizes only)")
        return result

    @register("Summary by finpack category", category="Cash-basis reports",
              description="Cash-basis totals grouped by account type and finpack category, with year-over-year bars. Click a row for its trend and transactions.",
              params=[YEAR, YEARS_BACK])
    def summary_by_finpack(year, years_back=4):
        name = "Summary by finpack category"
        table, by_year, result = _summary_with_trend("finpack", name, year, years_back)
        result.tables = {name: table, "Amounts by year": by_year}
        result.money_columns = ("Amount",) + tuple(c for c in by_year.columns if c not in ("Type", "Account"))
        result.charts = [ChartSpec(name, x="Account", y=["Amount"], where=("Type", "INCOME"), top_n=10,
                                   title="Income by category"),
                         ChartSpec(name, x="Account", y=["Amount"], where=("Type", "EXPENSE"), top_n=10, absolute=True,
                                   title="Largest expense categories (spend)")]
        return result

    def _trend_chart(trend: pd.DataFrame, rows, title: str, labels=None, absolute=False) -> LineChart | None:
        """Wide trend table (rows x years) -> long-form line chart with one line per row."""
        rows = [r for r in rows if r in trend.index]
        if not rows:
            return None
        data = trend.loc[rows]
        data = data.abs() if absolute else data
        long = data.rename_axis("series").reset_index().melt(id_vars="series", var_name="year", value_name="value")
        long["year"] = long["year"].astype(str)
        if labels:
            long["series"] = long["series"].map(labels).fillna(long["series"])
        return LineChart(title, long, x="year", y="value", series="series", x_kind="category")

    @register("Expense trend by category", category="Cash-basis reports",
              description="Expense totals for each finpack category across several years.",
              params=[YEAR, Param("years_back", "Years to show", "number", default=5)])
    def expense_trend(year, years_back):
        books = runtime.business()
        trend = books.trend(lambda y: books.summary_by_finpack_account(y).query("Type == 'EXPENSE'"),
                            year, int(years_back), ["Account"], "Amount")
        biggest = trend.abs().sum(axis=1).sort_values(ascending=False).head(6).index.tolist()
        chart = _trend_chart(trend, biggest, f"Spending on the {len(biggest)} biggest expense categories", absolute=True)
        return ReportResult(tables={"Expense trend": rename_columns(trend.reset_index())},
                            line_charts=[chart] if chart else [],
                            notes="The table lists every category; the graph shows the largest few.")

    @register("Income and expense trend", category="Cash-basis reports",
              description="Income, expenses and operating income for each of several years, side by side.",
              params=[YEAR, Param("years_back", "Years to show", "number", default=5)])
    def income_expense_trend(year, years_back):
        books = runtime.business()
        trend = books.trend(books.executive_summary, year, int(years_back), ["Account"], "Amount")
        chart = _trend_chart(trend, ["INCOME", "EXPENSE", "OIBDA"], "Income, expenses and operating income by year "
                             "(expenses shown as a positive amount)",
                             labels={"INCOME": "Income", "EXPENSE": "Expenses", "OIBDA": "Operating income"})
        if chart is not None:
            chart.data.loc[chart.data["series"] == "Expenses", "value"] = chart.data["value"].abs()
        return ReportResult(tables={"Income and expense trend": rename_columns(trend.reset_index())},
                            line_charts=[chart] if chart else [])

    @register("Farm cash transactions", category="Cash-basis reports",
              description="Every cash-basis transaction behind the summaries, for tracing a number back.",
              params=[YEAR])
    def farm_cash_transactions(year):
        tx = runtime.business().farm_cash_transactions(year)
        cols = ["post_date", "account_code", "account_name", "account_type", "description", "memo", "amt"]
        out = tx[cols].copy()
        out["post_date"] = out["post_date"].dt.date
        return out.rename(columns={"post_date": "Date", "account_code": "Code", "account_name": "Account",
                                   "account_type": "Type", "description": "Description", "memo": "Memo", "amt": "Amount"})


    @register("Farm cash transactions with subtotals", category="Cash-basis reports", params=[YEAR],
              description="The same transactions, grouped by category and account, with a subtotal under every "
                          "account and a total for each category (assets, liabilities, income, expenses).")
    def farm_cash_with_subtotals(year):
        detail, totals = runtime.business().cash_transactions_with_subtotals(year)
        amounts = totals.set_index("Category")["Amount"]
        return ReportResult(
            tables={"Category totals": totals, "Detail with subtotals": detail},
            metrics={category: money(value) for category, value in amounts.items()},
            chart=ChartSpec("Category totals", x="Category", y=["Amount"], title="Totals by category"),
            notes="Money in is positive and money out is negative, as in the other cash-basis reports.")


    def _year_to_date():
        today = date.today()
        return date(today.year, 1, 1), today

    def _register_breakdown(account_type: str, report_id: str, title: str, verb: str, description: str):
        """One report body for both directions, so Expense and Income breakdowns always match."""
        @register(title, category="Cash-basis reports", id=report_id, description=description,
                  params=[Param("period", "Period", "date_range", default=_year_to_date),
                          Param("categories", "Categories", "multiselect",
                                options=lambda: tuple(runtime.business().breakdown_categories(account_type)))])
        def report(period, categories):
            parts = runtime.business().breakdown(account_type, period, categories)
            by_cat, by_crop, monthly = parts["by_category"], parts["by_crop"], parts["monthly"]
            total = by_cat.iloc[-1]["Amount"]
            ranked = by_cat.iloc[:-1]
            metrics = {f"Total {verb.lower()}": money(total), "Categories": f"{len(ranked)}"}
            if len(ranked):
                metrics["Largest category"] = f"{ranked.iloc[0]['Category']} ({money(ranked.iloc[0]['Amount'])})"
            line = monthly.assign(series=verb)
            acres = parts["acres"]
            tables = {"By category": by_cat, "By crop": by_crop}
            if not acres.empty:
                metrics["Acres (all crops)"] = f"{acres['Acres'].sum():,.2f}"
                tables["Per acre by crop"] = parts["per_acre"]
                tables["Acres used"] = pd.concat([acres, pd.DataFrame([{"Crop": "Total", "Acres": round(float(acres["Acres"].sum()), 2)}])],
                                                 ignore_index=True)
            return ReportResult(
                tables=tables, metrics=metrics,
                chart=ChartSpec("By category", x="Category", y=["Amount"], title=f"{title.split()[0]} by category (largest 12)"),
                line_charts=[LineChart(f"{title.split()[0]} by month", line, x="month", y="amount",
                                       series="series", x_kind="category")],
                notes="Cash-basis, from the same transactions as the other cash-basis reports. Crop comes from where "
                      "each account sits in your chart of accounts; General is anything not tied to a single crop. Per acre by crop divides each "
                      "crop's column by that crop's acres, counted the same way as the flexible cash rent (the base-rent entries on the "
                      "landowner bills, for each year the period touches); General and Total are divided by all acres. Acres are the full "
                      "year's, so a part-year period shows less than a full year's cost per acre.")
        return report

    _register_breakdown("EXPENSE", "expense_breakdown", "Expense breakdown", "Spent",
                        "Spending by category between two dates, split by crop, with a month-by-month graph.")
    _register_breakdown("INCOME", "income_breakdown", "Income breakdown", "Received",
                        "Money received by category between two dates, split by crop, with a month-by-month graph.")

    # ----------------------------------------------------- land, yields, leases
    def _crop_totals(acres: pd.Series, bushels: pd.Series, crops) -> dict[str, str]:
        """Acres and bushels for each crop, never added together across crops."""
        out = {}
        for crop in crops:
            out[f"{crop} acres"] = f"{acres.get(crop, 0):,.2f}"
            out[f"{crop} bushels"] = f"{bushels.get(crop, 0):,.2f}"
        return out

    @register("Acres and production", category="Land and leases", params=[YEAR],
              description="Total acres and bushels for each crop, then rented acres, bushels harvested and yield per field.")
    def acres_and_production(year):
        books = runtime.business()
        rented = books.rented_acres(year).rename(columns={
            "crop": "Crop", "operation": "Field", "org_name": "Owner", "acres": "Acres",
            "amt": "Base rent paid", "base_rent": "Base rent per acre"}).drop(columns="operation_id")
        production = books.production_by_field(year).rename(columns={
            "crop": "Crop", "operation": "Field", "total_bushels": "Total bushels",
            "acres": "Acres", "bu_per_acre": "Bu/acre"})
        crops = sorted(set(rented["Crop"]) | set(production["Crop"]))
        return ReportResult(
            tables={"Production by field": production, "Rented acres": rented},
            metrics=_crop_totals(rented.groupby("Crop")["Acres"].sum(), production.groupby("Crop")["Total bushels"].sum(), crops),
            charts=[ChartSpec("Production by field", x="Field", y=["Bu/acre"], where=("Crop", crop),
                              title=f"{crop}: yield by field (bushels per acre)")
                    for crop in sorted(production["Crop"].unique())])

    @register("Acres and production trend", category="Land and leases",
              description="Acres, bushels and yield for each field and crop across several years, with a yield graph per crop.",
              params=[YEAR, Param("years_back", "Years to show", "number", default=5)])
    def acres_and_production_trend(year, years_back):
        trend = runtime.business().production_trend(year, int(years_back))
        if trend.empty:
            return ReportResult(tables={"Yield (bu/acre)": pd.DataFrame(columns=["Crop", "Field"])},
                                money_columns=(), notes="No rented acres or harvest recorded in these years.")

        def wide(column: str) -> pd.DataFrame:
            table = trend.pivot(index=["crop", "operation"], columns="year", values=column)
            table.columns = [str(c) for c in table.columns]
            return table.reset_index().rename(columns={"crop": "Crop", "operation": "Field"})

        latest = trend[trend["year"] == year]
        crops = sorted(trend["crop"].unique())
        charts = []
        for crop in crops:
            part = trend[(trend["crop"] == crop)].dropna(subset=["bu_per_acre"])
            if len(part):
                long = pd.DataFrame({"year": part["year"].astype(str), "value": part["bu_per_acre"], "series": part["operation"]})
                charts.append(LineChart(f"{crop}: yield by field (bushels per acre)", long, x="year", y="value",
                                        series="series", x_kind="category", y_is_money=False))
        return ReportResult(
            tables={"Yield (bu/acre)": wide("bu_per_acre"), "Total bushels": wide("total_bushels"), "Acres": wide("acres")},
            metrics=_crop_totals(latest.groupby("crop")["acres"].sum(), latest.groupby("crop")["total_bushels"].sum(), crops),
            line_charts=charts, money_columns=(),
            notes=f"The totals at the top are for {year}. Years with no rent or harvest for a field are blank.")

    @register("Grain carryover", category="Land and leases",
              description="Bushels carried into the next year, split into Harvested, Contracted, Delivered (payment deferred) and Priced but unpaid, "
                          "how close the Harvested estimate was, and (optionally) their value and what waiting to sell has gained or lost.",
              params=[YEAR, Param("years_back", "Years in trend", "number", default=5),
                      Param("show_values", "Show values (bid prices, gain or loss)", "checkbox", default=False)])
    def grain_carryover(year, years_back, show_values=False):
        years_back = max(1, min(int(years_back), 15))
        raw = runtime.business().grain_carryover(year, years_back)
        carried_cols = {"crop": "Crop", "year": "Year-end", "estimate_bu": "In Harvested", "contracted_bu": "Contracted",
                        "delivered_bal_bu": "Delivered (payment deferred)", "priced_bu": "Priced, unpaid", "total_bu": "Total carried over"}
        check_cols = {"crop": "Crop", "year": "Year-end", "estimate_bu": "Estimated bushels", "actual_bu": "Bushels delivered after",
                      "difference_bu": "Difference (bu)", "estimate_pct_of_actual": "Estimate % of actual", "invoiced_bu": "Invoiced after (check)",
                      "adjusted_on": "Zeroed on", "adjustment_bu": "Adjustment (bu)", "status": "Status"}
        money_cols = ("Bid near year-end", "Harvested value", "Contracted value", "Delivered value", "Priced value", "Total value",
                      "Dec 31 value", "Avg price sold", "Latest bid", "Gain or loss", "Gain or loss per bushel", "Adjustment $", "Avg invoiced price")
        if raw.empty:
            return ReportResult(tables={"Bushels carried over": pd.DataFrame(columns=list(carried_cols.values()))}, money_columns=money_cols,
                                notes="No grain was in Harvested, Contracted, Delivered or Priced (unpaid) at year-end in these years.")
        tables = {"Bushels carried over": raw.rename(columns=carried_cols)[list(carried_cols.values())],
                  "Harvested estimate check": raw.rename(columns=check_cols)[list(check_cols.values())]}
        if show_values:
            v = raw.rename(columns={"crop": "Crop", "year": "Year-end", "bid": "Bid near year-end", "estimate_value": "Harvested value",
                                    "contracted_value": "Contracted value", "delivered_bal_value": "Delivered value", "priced_value": "Priced value",
                                    "total_value": "Total value"})
            tables["Value at the Dec 31 bid"] = v[["Crop", "Year-end", "Bid near year-end", "Harvested value", "Contracted value", "Delivered value",
                                                  "Priced value", "Total value"]]
            gl = raw.assign(per_bu=lambda d: (d["gain_loss"] / d["total_bu"].replace(0, np.nan)).round(4)).rename(columns={
                "crop": "Crop", "year": "Year-end", "total_bu": "Bushels carried over", "total_value": "Dec 31 value", "sold_bu": "Bushels sold before next harvest",
                "sale_price": "Avg price sold", "unsold_bu": "Bushels not yet sold", "latest_bid": "Latest bid", "gain_loss": "Gain or loss",
                "per_bu": "Gain or loss per bushel"})
            tables["Gain or loss from waiting"] = gl[["Crop", "Year-end", "Bushels carried over", "Dec 31 value", "Bushels sold before next harvest", "Avg price sold",
                                                    "Bushels not yet sold", "Latest bid", "Gain or loss", "Gain or loss per bushel"]]
            est = raw.rename(columns={"crop": "Crop", "year": "Year-end", "booked_value": "Booked value", "avg_price": "Avg invoiced price",
                                      "adjustment_amt": "Adjustment $"})
            tables["Harvested estimate: dollars"] = est[["Crop", "Year-end", "Booked value", "Avg invoiced price", "Adjustment $"]]
        charts = []
        for crop, part in raw.groupby("crop"):
            x = part["year"].astype(str)
            kinds = {"In Harvested": "estimate_bu", "Contracted": "contracted_bu", "Delivered": "delivered_bal_bu", "Priced, unpaid": "priced_bu", "Total": "total_bu"}
            long = pd.concat([pd.DataFrame({"year": x, "value": part[col], "series": name}) for name, col in kinds.items()]).dropna(subset=["value"])
            charts.append(LineChart(f"{crop}: bushels carried into the next year", long, x="year", y="value", series="series", x_kind="category", y_is_money=False))
            est = part.dropna(subset=["actual_bu"])
            est = est[est["estimate_bu"].abs() >= 0.5]
            if len(est):
                charts.append(LineChart(f"{crop}: Harvested estimate against bushels delivered afterwards",
                                        pd.concat([pd.DataFrame({"year": est["year"].astype(str), "value": est["estimate_bu"], "series": "Estimated in Harvested"}),
                                                   pd.DataFrame({"year": est["year"].astype(str), "value": est["actual_bu"], "series": "Delivered afterwards"})]),
                                        x="year", y="value", series="series", x_kind="category", y_is_money=False))
            pct = part.dropna(subset=["estimate_pct_of_actual"])
            if len(pct):
                charts.append(LineChart(f"{crop}: estimate as a percent of actual (100 is exact)",
                                        pd.DataFrame({"year": pct["year"].astype(str), "value": pct["estimate_pct_of_actual"], "series": crop}),
                                        x="year", y="value", series="series", x_kind="category", y_is_money=False))
            if show_values and part["gain_loss"].notna().any():
                g = part.dropna(subset=["gain_loss"])
                charts.append(LineChart(f"{crop}: gain or loss from waiting to sell",
                                        pd.DataFrame({"year": g["year"].astype(str), "value": g["gain_loss"], "series": crop}),
                                        x="year", y="value", series="series", x_kind="category", y_is_money=True))
        metrics = {}
        for _, r in raw[raw["year"] == year].iterrows():
            metrics[f"{r['crop']} carried into {year + 1}"] = f"{r['total_bu']:,.2f} bu"
            if show_values:
                if r["total_value"] == r["total_value"]:
                    metrics[f"{r['crop']} value at bid"] = money(r["total_value"])
                if r["gain_loss"] == r["gain_loss"]:
                    metrics[f"{r['crop']} gain or loss from waiting"] = money(r["gain_loss"])
        done = raw.dropna(subset=["estimate_pct_of_actual"])
        done = done[done["status"] == "Zeroed"]
        if len(done):
            metrics["Average estimate vs actual"] = f"{done['estimate_pct_of_actual'].mean():,.1f}%"
        return ReportResult(
            tables=tables, metrics=metrics, line_charts=charts, money_columns=money_cols,
            notes="Carried over bushels are what stood at Dec 31: the Harvested, Contracted and Delivered stock-account balances, plus bushels on "
                  "Priced-account invoices posted by Dec 31 and still unpaid that day (payments are dated, a part-paid invoice counts its unpaid share). "
                  "The four are added as separate buckets, so grain that sits in two of them (delivered and also on a priced invoice) is counted twice. "
                  "The Delivered balance is the account's whole balance at Dec 31, so if it is never reset it carries earlier years too. "
                  "Harvested estimate check: Bushels delivered after are the bushels moved from Harvested into Delivered after year-end, up to the day the "
                  "leftover was zeroed (or the next harvest, or today). Estimate % of actual above 100 means the estimate was high. Difference is delivered "
                  "minus estimated. Adjustment is the entry against the harvest income account that cleared what deliveries left in Harvested. "
                  "Invoiced after counts invoice bushels in the same window on the harvest income and Harvested, Contracted, Delivered and Priced accounts. "
                  "Values use the bid nearest Dec 31 from the GnuCash price list. Gain or loss from waiting = bushels invoiced before the next harvest at their "
                  "average price, plus anything not yet sold at the latest bid, minus the same bushels at the Dec 31 bid.")

    @register("Flexible lease calculator", category="Land and leases", roles=OWNER, params=[YEAR],
              description="Bonus rent owed to each landowner: a share of crop revenue above base rent, held "
                          "between the lease's Min and Max rent per acre. Also shows the theoretical amounts "
                          "with no minimum or maximum. Terms come from the landowner's vendor notes in GnuCash.")
    def flexible_lease(year):
        table, warnings = runtime.business().flexible_lease(year)
        acres = table["Acres"].sum()
        metrics = {"Acres": f"{acres:,.2f}",
                   "Bonus (per lease terms)": money(table["Bonus"].sum()),
                   "Theoretical bonus (no Min/Max)": money(table["Raw Bonus"].sum())}
        if acres:
            metrics["Average adjusted rent / acre"] = money((table["Adjusted Rent"] * table["Acres"]).sum() / acres)
        notes = "\n\n".join(warnings)
        tables = {"Flexible lease": table}
        attachments = []
        stray = runtime.get_settings().config_warnings
        if stray:
            notes = (notes + "\n\nSettings with no effect: " + " ".join(stray)).strip()
        try:
            lp = runtime.business().lease_invoice_plan(year)
        except Exception as exc:                                                        # never let this extra break the calculator
            lp, notes = None, (notes + f"\n\nBonus bills could not be planned: {exc}").strip()
        if lp is not None and lp.problems:
            notes = (notes + "\n\nBonus bills could not be planned: " + " ".join(lp.problems)).strip()
        elif lp is not None and not lp.empty:
            tables["Bonus bills to create in GnuCash"] = lp.lines[["Bill number", "Owner", "Field", "Crop", "Acres", "Bonus", "Description"]].assign(
                **{"Line type": lp.entry_action})
            metrics["Bonus bills to create"] = f"{len(lp.bills)} ({money(lp.bills['Total'].sum())})"
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
                bundle.writestr("apply_lease_invoices.sql", li.apply_sql(lp))
                bundle.writestr("undo_lease_invoices.sql", li.undo_sql(lp))
                bundle.writestr("lease_invoices.csv", lp.lines.drop(columns=["bill_guid", "entry_guid", "tmpl_entry"]).to_csv(index=False))
                bundle.writestr("lease_invoices_skipped.csv", lp.skipped.to_csv(index=False))
            attachments.append(Attachment("Download the SQL script that creates these bonus bills as drafts in GnuCash (ZIP)",
                                          f"lease-bonus-bills-{year}.zip", buffer.getvalue(), "application/zip"))
            notes = (notes + "\n\nThe ZIP has a script that creates draft bonus bills in GnuCash, one per landowner and field, copied from "
                     "the base-rent bill. Nothing is posted and this app never changes your book: close GnuCash, run the script on a COPY of the "
                     "book, check the drafts there and post them in GnuCash. The bonus lines have the line type "
                     f"'{lp.entry_action}' (change it with bonus_entry_type under [lease] in secrets.toml). The same plan is available as tools/lease_invoices.py.").strip()
        if lp is not None and not lp.skipped.empty:
            tables["Not billed"] = lp.skipped
        return ReportResult(tables=tables, metrics=metrics, notes=notes, attachments=attachments,
                            chart=ChartSpec("Flexible lease", x="Field", y=["Base Rent", "Adjusted Rent", "Theoretical Rent"],
                                            title="Rent per acre by field: base, per the lease, theoretical"),
                            money_columns=("Base Rent", "Price", "Rent Min", "Rent Max", "Revenue", "Capped Total",
                                           "Floored Bonus", "Capped Bonus", "Raw Bonus", "Bonus",
                                           "Adjusted Rent", "Theoretical Rent"))

    # ------------------------------------------------- landowner statements (owner)
    ALL_OWNERS = "All landowners (one PDF each)"
    STATEMENT_MONEY = ("Base Rent / Acre", "Base Rent Paid", "Avg Price", "Revenue / Acre", "Rent Min", "Rent Max",
                       "Bonus", "Adjusted Rent / Acre", "Total Rent")

    def _owner_options():
        return (ALL_OWNERS,) + tuple(runtime.business().landowners())

    def _file_slug(text: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "landowner"

    def _statement_section(books, year: int, owner: str, rows: pd.DataFrame, notes: list[str]) -> pdf_export.Section:
        """One landowner's statement. Only per-lease figures: no theoretical amounts, no other landowners."""
        values = books.crop_values(year, rows["Crop"].unique())
        charts = [LineChart(f"Crop values during {year} (elevator bid price per bushel)", values,
                            x="date", y="price", series="series")] if not values.empty else []
        paid, bonus = rows["Base Rent Paid"].sum(), rows["Bonus"].sum()
        pending = rows["Bonus"].isna().any()
        text = (f"Bonus rent is a share of crop revenue above the base rent, held between the minimum and maximum "
                f"total rent per acre in your lease. Prices are the average of the elevator bid prices recorded "
                f"during {year}; the chart below shows how those prices moved through the year.")
        if pending:
            text += (" Fields with a blank bonus are not final yet:\n" + "\n".join(notes))
        return pdf_export.Section(
            title=f"Lease statement: {owner}", description=text, params={"Year": year},
            generated_at=datetime.now(),
            metrics={"Acres": f"{rows['Acres'].sum():,.2f}", "Base rent paid": money(paid),
                     "Bonus" + (" (calculated fields)" if pending else ""): money(bonus),
                     "Total rent": money(paid + bonus)},
            tables={"Fields": rows}, money_columns=STATEMENT_MONEY, line_charts=charts)

    @register("Landowner lease statement", category="Land and leases", roles=OWNER,
              description="A statement to send to each landowner: their fields, lease terms and bonus rent, "
                          "with a graph of crop prices through the year. Choose one landowner, or all to get a "
                          "separate PDF for each (ZIP). Theoretical figures are never included.",
              params=[YEAR, Param("owner", "Landowner", "select", options=_owner_options, default=lambda: ALL_OWNERS)])
    def lease_statement(year, owner):
        books = runtime.business()
        table, tagged = books.lease_statements(year)
        owners = list(dict.fromkeys(table["Owner"]))
        selected = owners if owner == ALL_OWNERS else [o for o in owners if o == owner]
        view = table[table["Owner"].isin(selected)]

        sections, pdfs = [], {}
        for o in selected:
            notes = [t for who, t in tagged if who == o]
            section = _statement_section(books, year, o, table[table["Owner"] == o].drop(columns="Owner"), notes)
            sections.append(section)
            pdfs[f"lease-statement-{year}-{_file_slug(o)}.pdf"] = pdf_export.build_pdf(
                [section], business=site()["name"], title=f"Lease statement {year}")

        attachments = []
        if owner == ALL_OWNERS and pdfs:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
                for name, data in pdfs.items():
                    bundle.writestr(name, data)
            attachments.append(Attachment("Download one PDF per landowner (ZIP)", f"lease-statements-{year}.zip",
                                          buffer.getvalue(), "application/zip"))

        notes = [t for _, t in tagged if _ is None or _ in selected]
        if owner == ALL_OWNERS:
            notes.insert(0, "The PDF above contains every landowner's statement. To send each landowner only "
                            "their own, use the ZIP, or choose a single landowner.")
        if not selected:
            notes.append("No lease rows found for that landowner and year.")
        chart_values = books.crop_values(year, view["Crop"].unique()) if len(view) else pd.DataFrame()
        shown = view if owner == ALL_OWNERS else view.drop(columns="Owner")
        paid, bonus = view["Base Rent Paid"].sum(), view["Bonus"].sum()
        return ReportResult(
            tables={"Lease statement": shown.reset_index(drop=True)},
            metrics={"Landowners": f"{len(selected)}", "Acres": f"{view['Acres'].sum():,.2f}",
                     "Bonus (calculated)": money(bonus), "Total rent": money(paid + bonus)},
            money_columns=STATEMENT_MONEY, notes="\n\n".join(notes), attachments=attachments,
            line_charts=[LineChart(f"Crop values during {year} (elevator bid price per bushel)", chart_values,
                                   x="date", y="price", series="series")] if not chart_values.empty else [],
            pdf_sections=sections or None, pdf_title=f"Lease statement {year}")

    # --------------------------------------------------------------- tax (owner)
    @register("1099 vendors", category="Tax", roles=OWNER, params=[YEAR],
              description="Payments to vendors flagged for 1099 in GnuCash, with addresses.")
    def vendors_1099(year):
        return runtime.business().vendors_1099(year)

    PAY_BASIS = Param("basis", "Count wages by", "select", options=lambda: ("Date posted", "Date paid"), default=lambda: "Date posted")

    @register("W-2 wages and withholding", category="Tax", roles=OWNER, params=[YEAR, PAY_BASIS],
              description="Employee payments, wages and withholding per employee, and labor deposits, from the quarterly employee vouchers.")
    def wages(year, basis="Date posted"):
        books = runtime.business()
        paid_basis = basis == "Date paid"
        d = books.payroll(year, "paid" if paid_basis else "posted")
        if not d["has_vouchers"]:
            return ReportResult(tables={}, notes="No employee vouchers were found in the books. This report reads invoices lodged against an "
                                "employee (GnuCash's employee vouchers). Wages entered as plain transactions are in the older report, "
                                "W-2 wages (journal entries).")
        totals, dep_ = d["totals"], d["deposits"]
        tables = {}
        metrics = {}
        if not totals.empty:
            t = totals.iloc[-1]
            metrics = {"Wages": money(t["Wages"]), "Withheld from employees": money(t["Withheld"]), "Net pay": money(t["Net pay"])}
            tables["W-2 totals by employee"] = totals
        if not d["quarters"].empty:
            tables["Withholding by quarter"] = d["quarters"]
        pay = d["payments"]
        if not pay.empty:
            metrics["Paid to employees"] = money(pay["Amount"].sum())
            tables["Employee payments"] = pd.concat([pay, pd.DataFrame([{"Date paid": "", "Employee": "Total", "Voucher": "", "Description": "",
                                                                          "Amount": round(float(pay["Amount"].sum()), 2)}])], ignore_index=True)
        v = d["vouchers"]
        if not v.empty:
            unpaid = float(v.loc[v["Status"] != "Draft (not posted)", "Balance"].sum())
            metrics["Unpaid on these vouchers"] = money(unpaid)
            tables["Vouchers"] = v
        irs, irs_other = d["irs"]
        if not dep_.empty or not irs.empty:
            rows = []
            for (code, name), part in dep_.groupby(["account_code", "account_name"], sort=True):
                label = f"{code} {name}".strip()
                for r in part.itertuples():
                    rows.append({"Account": label, "Date": r.post_date.date(), "Description": r.description or "", "Memo": r.memo or "", "Amount": round(r.amt, 2)})
                rows.append({"Account": f"Subtotal: {label}", "Date": None, "Description": "", "Memo": "", "Amount": round(float(part["amt"].sum()), 2)})
            for emp, part in irs.groupby("employee", sort=True):
                label = f"IRS deposits: {emp}"
                for r in part.itertuples():
                    rows.append({"Account": label, "Date": r.date, "Description": f"{r.inv_id} {r.vendor}".strip(),
                                 "Memo": f"{r.account}" + (f": {r.description}" if r.description else ""), "Amount": round(r.amt, 2)})
                rows.append({"Account": f"Subtotal: {label}", "Date": None, "Description": "", "Memo": "", "Amount": round(float(part["amt"].sum()), 2)})
            deposited = round(float(dep_["amt"].sum() + irs["amt"].sum()), 2)
            rows.append({"Account": "Total labor deposits", "Date": None, "Description": "", "Memo": "", "Amount": deposited})
            tables["Labor deposits"] = pd.DataFrame(rows)
            metrics["Labor deposits"] = money(deposited)
            if not irs.empty:
                by_emp = payroll.deposits_by_employee(irs)
                tables["IRS deposits by employee"] = by_emp
            if not totals.empty:
                withheld = float(totals.iloc[-1]["Withheld"])
                tables["Deposits compared with withholding"] = pd.DataFrame({
                    "Item": ["Withheld from employees (all kinds)", "Labor deposits made", "Deposits less withholding"],
                    "Amount": [round(withheld, 2), deposited, round(deposited - withheld, 2)]})
        if not d["classification"].empty:
            tables["How voucher lines were read"] = d["classification"]
        notes = [("Wages are counted by the date each payment was made, so a quarter's voucher paid in January counts in January and an unpaid "
                  "voucher is left out until it is paid." if paid_basis else
                  "Wages are counted by the date each voucher was posted. Switch 'Count wages by' to Date paid to count them in the year the "
                  "money was paid, which is how a W-2 is normally reported."),
                 "Withholding is shown as a positive amount. Net pay is wages less everything withheld. Deposits less withholding is the employer's "
                 "share of FICA plus any deposit timing; it is not an error by itself."]
        if not irs_other.empty:
            notes.append(f"{len(irs_other)} line(s) on IRS bills ({money(irs_other['amt'].sum())}) are booked to accounts other than an employee "
                         "payroll account, so they are not counted as labor deposits. Examples: "
                         + "; ".join(f"{r.account} {r.description}".strip() for r in irs_other.head(3).itertuples()) + ".")
        stray = runtime.get_settings().config_warnings
        if stray:
            notes.append("Settings with no effect: " + " ".join(stray))
        if d["drafts"]:
            notes.append(f"{d['drafts']} voucher(s) are drafts that were never posted and are not counted.")
        if not d["classification"].empty and (d["classification"]["Category"] == "Unclassified").any():
            notes.append("Some voucher lines did not match any rule (see 'How voucher lines were read', category Unclassified). They are shown "
                         "separately and left out of net pay. Add rules under [payroll] in secrets.toml, or rename the account or line.")
        bad = v[(v["Status"] != "Draft (not posted)") & ((v["Payable"] - v["Net pay"]).abs() > 1)] if not v.empty else v
        if not bad.empty:
            notes.append(f"{len(bad)} voucher(s) have a posted total that differs from wages less withholding. That usually means a "
                         "withholding line was entered as a positive amount; check the Payable column against Net pay.")
        return ReportResult(tables=tables, metrics=metrics, notes=" ".join(notes))

    @register("W-2 wages (journal entries)", category="Tax", roles=OWNER, params=[YEAR],
              description="The older report: wages entered as plain transactions to the payroll accounts, before employee vouchers were used.")
    def wages_journal(year):
        return ReportResult(tables=runtime.business().wages(year))

    if runtime.get_settings().personal_path:
        @register("Personal expenses deductible for the business", category="Tax", roles=OWNER, params=[YEAR],
                  description="Tax-related expense accounts in the personal books, with deductible amounts.")
        def personal_business_expenses(year):
            df = runtime.personal().personal_business_expenses(year)
            return ReportResult(tables={"Detail": df,
                                        "By account": df.groupby("Acct")[["Amt", "Deduct_Total"]].sum().reset_index()})

        @register("Personal interest paid (1099)", category="Tax", roles=OWNER, params=[YEAR],
                  description="Interest expense in the personal books, grouped by payee.")
        def personal_vendors_1099(year):
            return runtime.personal().personal_vendors_1099(year)

    # ---------------------------------------------------------------- data health
    @register("Grain invoices", category="Grain",
              description="Grain contracts invoiced to the elevator: bushels, price, deductions, what has been received and what is still due.",
              params=[YEAR])
    def grain_invoices(year):
        df = runtime.business().grain_contracts(year)
        metrics = {}
        for crop, part in df.groupby("Crop"):
            bu = part["Bushels"].sum()
            if crop and bu:
                metrics[f"{crop} bushels"] = f"{bu:,.2f} bu at {money(part['Amount'].sum() / bu)}"
        metrics["Open contracts"] = str(int((df["Fulfilled"] == "No").sum()))
        metrics["Balance due"] = money(df["Balance Due"].sum())
        lines = []
        priced = df.dropna(subset=["Delivery Start"])
        if len(priced):
            lines = [LineChart("Contract price by delivery start", priced.rename(
                columns={"Delivery Start": "date", "Price": "value"}).assign(series=priced["Crop"].replace("", "Grain"))
                [["date", "value", "series"]], y_is_money=True)]
        return ReportResult(
            tables={"Grain invoices": df}, metrics=metrics, line_charts=lines,
            money_columns=("Price", "Amount", "Deductions", "Received", "Balance Due"),
            notes="Deductions are the non-grain lines on the same invoice (basis, hedging, checkoff and similar). A contract is "
                  "Fulfilled when the invoice, its deductions and the payments applied to it net to within $0.02. "
                  "Contracts with no delivery end date are kept.")

    # ------------------------------------------------------------- depreciation
    @register("Depreciation schedule", category="Depreciation", roles=OWNER,
              description="Each asset's deduction for the year, accumulated depreciation and remaining basis, with a forecast, "
                          "sales and a check of the register against your books.",
              params=[YEAR, Param("years_ahead", "Years to forecast", "number", default=5)])
    def depreciation_schedule(year, years_ahead=5):
        store = runtime.depreciation()
        if store is None:
            return ReportResult(tables={"Depreciation": pd.DataFrame({"Message": ["No depreciation register is configured."]})},
                                notes="Add [depreciation] db_path to your secrets, then add assets on the Depreciation page.")
        assets = store.assets()
        table = dep.register_for_year(assets, year)
        if not table.empty:
            total = {c: table[c].sum() for c in ("Business cost", "Prior depreciation", "Section 179", "Bonus", "Regular",
                                                 "This year", "Accumulated", "Remaining basis")}
            table = pd.concat([table, pd.DataFrame([{"Asset": "Total", **total}])], ignore_index=True)
        by_class = dep.register_for_year(assets, year)
        by_class = (by_class.groupby("Category", as_index=False)[["Business cost", "Section 179", "Bonus", "Regular", "This year", "Remaining basis"]]
                    .sum() if not by_class.empty else by_class)
        ahead = dep.forecast(assets, year, max(1, min(int(years_ahead), 15)))
        wide = (ahead.pivot_table(index="Category", columns="Year", values="Amount", aggfunc="sum", fill_value=0.0)
                .reset_index() if not ahead.empty else pd.DataFrame())
        tables = {"Schedule": table, "By category": by_class}
        if not wide.empty:
            tables["Forecast"] = wide
        sold = dep.dispositions(assets, year)
        if not sold.empty:
            tables["Sold or retired"] = sold

        # register against the books: cost of the assets linked to each account vs that account's balance
        linked = [a for a in assets if a.account_guid and a.date_in_service.year <= year and not (a.disposed_date and a.disposed_date.year <= year)]
        notes = ["Section 179 and bonus are taken in the year placed in service. Depreciation in the year of a sale follows the "
                 "convention (half-year, mid-quarter or mid-month). This is a working schedule, not tax advice."]
        if linked:
            books = runtime.business()
            cost = pd.Series({a.account_guid: 0.0 for a in linked})
            for a in linked:
                cost[a.account_guid] += a.cost
            bal = books.account_balances(list(cost.index), year)
            names = books.accounts()["name"]
            check = pd.DataFrame({"Account": [f"{books.accounts().loc[g, 'code']} {names.get(g, '')}" for g in cost.index],
                                  "Register cost": cost.values, "Books balance": bal.values})
            check["Difference"] = (check["Register cost"] - check["Books balance"]).round(2)
            bad = check[check["Difference"].abs() > 0.01]
            tables["Register vs books"] = check
            if len(bad):
                notes.append(f"{len(bad)} linked account(s) have a balance in GnuCash that differs from the register's cost. "
                             "See Register vs books.")
        problems = dep.convention_problems(assets)
        problems = problems[problems["Year"] == year]
        if not problems.empty:
            tables["Convention check"] = problems
            notes.append("Convention check: the 40% fourth-quarter rule needs a look.")
        n = len(dep.register_for_year(assets, year))
        charts = [ChartSpec("By category", x="Category", y=["This year"], title=f"Depreciation by category, {year}")] if not by_class.empty else []
        lines = []
        if not ahead.empty:
            tot = ahead.groupby("Year", as_index=False)["Amount"].sum().rename(columns={"Amount": "value"})
            tot["series"] = "Total deduction"
            lines = [LineChart(f"Depreciation, {year} onward", tot, x="Year", y="value", series="series", x_kind="category")]
        return ReportResult(
            tables=tables, charts=charts, line_charts=lines,
            metrics={"Depreciation this year": money(dep.total_for_year(assets, year)), "Assets": str(n),
                     "Remaining basis": money(float(dep.register_for_year(assets, year)["Remaining basis"].sum()))},
            notes=" ".join(notes),
            money_columns=("Business cost", "Prior depreciation", "Section 179", "Bonus", "Regular", "This year", "Accumulated",
                           "Remaining basis", "Sale price", "Gain or loss", "Depreciation taken", "Adjusted basis", "Amount",
                           "Register cost", "Books balance", "Difference") + tuple(wide.columns[1:] if not wide.empty else ()))

    @register("Books sanity check", category="Data checks", params=[YEAR],
              description="Confirms that cash-basis activity reconciles to the cash balances in the book.")
    def sanity_check(year):
        ok, table = runtime.business().sanity_check(year)
        return ReportResult(tables={"Reconciliation": table},
                            metrics={"Result": "Balanced" if ok else "Out of balance",
                                     "Difference": f"${table.iloc[-1, 1]:,.2f}"})

    @register("Excluded transactions", category="Data checks", params=[YEAR],
              description="Everything the cash-basis reports leave out, grouped by the reason, so you can spot "
                          "anything that was excluded by mistake.")
    def excluded_transactions(year):
        books = runtime.business()
        parts = books.excluded_transactions(year)
        summary = pd.DataFrame([{"Reason": reason, "Rows": len(df), "Net amount": df["Amount"].sum(),
                                 "Why it is excluded": Books.EXCLUSION_REASONS[reason]} for reason, df in parts.items()])
        total, kept = books.cash_basis_rows(year)
        removed = sum(len(parts[r]) for r in Books.CASH_BASIS_REASONS)
        return ReportResult(
            tables={"Summary": summary, **{reason: df for reason, df in parts.items() if len(df)}},
            metrics={"Cash-basis rows": f"{total:,}", "Kept in the reports": f"{kept:,}", "Left out (first four reasons)": f"{removed:,}"},
            notes="Cash-basis rows are one side of a transaction, so a transfer appears once for each side. Kept plus the first "
                  "four reasons equals every cash-basis row in the year. The other reasons never reach the cash-basis data.")

    @register("Data validation", category="Data checks", roles=OWNER, params=[YEAR],
              description="Checks for problems that quietly make a report wrong: unbalanced entries, bad dates, unposted "
                          "invoices, missing codes, duplicates, odd balances, reports that disagree, and gaps in lease setup.")
    def data_validation(year):
        checks = run_checks(runtime.business(), year)
        summary = pd.DataFrame([{"Check": c.name, "Status": c.status, "Items": c.items, "What it means": c.meaning} for c in checks])
        counts = summary["Status"].value_counts()
        return ReportResult(
            tables={"Checks": summary, **{c.name: c.detail for c in checks if c.detail is not None and len(c.detail)}},
            metrics={"Fail": f"{counts.get('Fail', 0)}", "Review": f"{counts.get('Review', 0)}",
                     "Info": f"{counts.get('Info', 0)}", "Passed": f"{counts.get('Pass', 0)}"},
            money_columns=("Amount", "Balance", "Out of balance by", "Extra counted", "Amount (net)", "Total"),
            notes="Fail means a report is almost certainly wrong. Review means something looks off. Info is worth knowing and "
                  "often normal. Details for anything that did not pass follow the table.")
