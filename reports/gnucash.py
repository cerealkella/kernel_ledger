"""Dashboard reports backed by your GnuCash books (see ledger/books.py)."""
from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime

import pandas as pd

from core import pdf_export
from core.formatting import money
from core.site import site
from ledger import runtime
from reports import Attachment, ChartSpec, LineChart, Param, ReportResult, register

if runtime.configured():          # otherwise this module registers nothing
    OWNER = ("owner",)

    def _years():
        return tuple(runtime.business().years())

    def _latest_year():
        years = runtime.business().years()
        return years[0] if years else None

    YEAR = Param("year", "Year", "select", options=_years, default=_latest_year)

    def rename_columns(df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        df.columns = [str(c) for c in df.columns]
        return df

    # ------------------------------------------------------ financial statements
    @register("Executive summary", category="Financial statements",
              description="Cash-basis income, expenses and operating income before depreciation.",
              params=[YEAR])
    def executive_summary(year):
        books = runtime.business()
        df = books.executive_summary(year)
        amt = df.set_index("Account")["Amount"]
        monthly = books.monthly_income_expense(year).melt(
            id_vars="month", value_vars=["Income", "Expenses", "Net operating income"],
            var_name="series", value_name="value")
        return ReportResult(
            tables={"Executive summary": df},
            metrics={"Income": money(amt.get("INCOME", 0)), "Expenses": money(amt.get("EXPENSE", 0)),
                     "Operating income (OIBDA)": money(amt.get("OIBDA", 0))},
            chart=ChartSpec("Executive summary", x="Account", y=["Amount"], kind="bar",
                            title="Income, expenses and operating income"),
            line_charts=[LineChart(f"Month by month, {year} (expenses shown as a positive amount)", monthly,
                                   x="month", y="value", series="series", x_kind="category")],
            notes="Depreciation is not included in this version of the dashboard.",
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
    @register("Summary by account", category="Cash-basis reports",
              description="Cash-basis totals for every account code, with quantities from invoices.", params=[YEAR])
    def summary_by_account(year):
        df = runtime.business().summary_by_account(year)
        return ReportResult(tables={"Summary by account": df},
                            chart=ChartSpec("Summary by account", x="Account", y=["Amount"], absolute=True, top_n=12,
                                            title="Twelve largest accounts (income and expenses, sizes only)"))

    @register("Summary by finpack category", category="Cash-basis reports",
              description="Cash-basis totals grouped by account type and finpack category.", params=[YEAR])
    def summary_by_finpack(year):
        df = runtime.business().summary_by_finpack_account(year)
        name = "Summary by finpack category"
        return ReportResult(
            tables={name: df},
            charts=[ChartSpec(name, x="Account", y=["Amount"], where=("Type", "INCOME"), top_n=10,
                              title="Income by category"),
                    ChartSpec(name, x="Account", y=["Amount"], where=("Type", "EXPENSE"), top_n=10, absolute=True,
                              title="Largest expense categories (spend)")])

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
            return ReportResult(
                tables={"By category": by_cat, "By crop": by_crop}, metrics=metrics,
                chart=ChartSpec("By category", x="Category", y=["Amount"], title=f"{title.split()[0]} by category (largest 12)"),
                line_charts=[LineChart(f"{title.split()[0]} by month", line, x="month", y="amount",
                                       series="series", x_kind="category")],
                notes="Cash-basis, from the same transactions as the other cash-basis reports. Crop comes from where "
                      "each account sits in your chart of accounts; General is anything not tied to a single crop.")
        return report

    _register_breakdown("EXPENSE", "expense_breakdown", "Expense breakdown", "Spent",
                        "Spending by category between two dates, split by crop, with a month-by-month graph.")
    _register_breakdown("INCOME", "income_breakdown", "Income breakdown", "Received",
                        "Money received by category between two dates, split by crop, with a month-by-month graph.")

    # ----------------------------------------------------- land, yields, leases
    @register("Acres and production", category="Land and leases", params=[YEAR],
              description="Rented acres per field, bushels harvested and yield per acre.")
    def acres_and_production(year):
        books = runtime.business()
        rented = books.rented_acres(year).rename(columns={
            "crop": "Crop", "operation": "Field", "org_name": "Owner", "acres": "Acres",
            "amt": "Base rent paid", "base_rent": "Base rent per acre"}).drop(columns="operation_id")
        production = books.production(year).rename(columns={
            "crop": "Crop", "operation": "Field", "total_bushels": "Total bushels",
            "acres": "Acres", "bu_per_acre": "Bu/acre"}).drop(columns="operation_id")
        return ReportResult(tables={"Production by field": production, "Rented acres": rented},
                            metrics={"Acres": f"{rented['Acres'].sum():,.2f}",
                                     "Bushels": f"{production['Total bushels'].sum():,.2f}"},
                            charts=[spec for crop in sorted(production["Crop"].unique()) for spec in (
                                ChartSpec("Production by field", x="Field", y=["Bu/acre"], where=("Crop", crop),
                                          title=f"{crop}: yield by field (bushels per acre)"),
                                ChartSpec("Production by field", x="Field", y=["Total bushels"], where=("Crop", crop),
                                          title=f"{crop}: total bushels by field"))])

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
        return ReportResult(tables={"Flexible lease": table}, metrics=metrics, notes=notes,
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

    @register("W-2 wages and withholding", category="Tax", roles=OWNER, params=[YEAR],
              description="Wage totals per employee, monthly withholding, and federal labor deposits.")
    def wages(year):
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
    @register("Books sanity check", category="Data checks", params=[YEAR],
              description="Confirms that cash-basis activity reconciles to the cash balances in the book.")
    def sanity_check(year):
        ok, table = runtime.business().sanity_check(year)
        return ReportResult(tables={"Reconciliation": table},
                            metrics={"Result": "Balanced" if ok else "Out of balance",
                                     "Difference": f"${table.iloc[-1, 1]:,.2f}"})
