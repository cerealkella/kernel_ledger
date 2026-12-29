"""Business logic from gnucash_business_reports, rebuilt on a read-only data layer.

Differences from the original GnuCash_Data_Analysis class:
  * no pd_db_wrangler, no SQLAlchemy: queries run through core.gnucash_db
    (read-only, bound parameters only)
  * no files written to disk (the old code dropped CSVs in the data dir)
  * no mutable self.year: the reporting year is an argument, so one Books
    object can safely serve many browser sessions at once
  * account-code rules (301c, 133, 146, ...) come from Settings, not literals
  * results are cached until the book file changes
"""
from __future__ import annotations

import threading
import tomllib
from typing import Callable

import numpy as np
import pandas as pd

from core.formatting import money
from core.gnucash_db import GnuCashDB, in_clause
from ledger.settings import Settings

# GnuCash timestamps are not uniform: some rows are "2025-03-01 10:59:00", others carry
# fractional seconds ("...:00.000000"). ISO8601 parsing accepts both; unparseable values
# become NaT instead of stopping the report.
_ISO = {"format": "ISO8601", "errors": "coerce"}
_POST_DATE = _ISO
CASH_TYPES = ("RECEIVABLE", "PAYABLE", "BANK", "CREDIT", "CASH")


def filter_by_year(df: pd.DataFrame, column: str, year: int, upto: bool = False) -> pd.DataFrame:
    """year == 0 means "all years". upto=True keeps everything through that year."""
    if not year or year <= 0:
        return df
    years = df[column].dt.year
    return (df[years <= year] if upto else df[years == year]).copy()


def add_descriptor_column(df, column_to_match, strings, new_column="crop", initial_value=None):
    if initial_value is not None:
        df[new_column] = initial_value
    elif new_column not in df.columns:
        df[new_column] = pd.Series([None] * len(df), index=df.index, dtype="object")
    for match in strings:
        df.loc[df[column_to_match].astype("string").str.contains(match, regex=False, na=False), new_column] = match
    return df


class Books:
    def __init__(self, db: GnuCashDB, settings: Settings):
        self.db = db
        self.s = settings
        self._cache: dict = {}
        self._version = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ cache
    def _memo(self, key, build: Callable[[], pd.DataFrame]) -> pd.DataFrame:
        with self._lock:
            version = self.db.version()
            if version != self._version:
                self._cache.clear()
                self._version = version
            if key not in self._cache:
                self._cache[key] = build()
            return self._cache[key].copy()

    def locked_by(self) -> list[str]:
        lock = self.db.lock_holders()
        return lock["Hostname"].tolist() if "Hostname" in lock else []

    def years(self) -> list[int]:
        df = self.db.df("SELECT DISTINCT CAST(substr(post_date, 1, 4) AS INTEGER) AS y FROM transactions ORDER BY y DESC")
        return [int(y) for y in df["y"].dropna() if y > 1900]

    # ------------------------------------------------------- data-check helpers
    def template_guids(self) -> list[str]:
        acc = self.accounts()
        return acc.index[acc["is_template"]].tolist()

    def _sql_with(self, name: str, **markers: tuple[str, dict]) -> tuple[str, dict]:
        """Load a .sql file and fill its /*MARKER*/ spots with generated IN (...) placeholders.

        Only generated placeholder names (:t0, :t1, ...) are ever written into the SQL text; the
        values travel separately as bound parameters.
        """
        sql, params = self.db.sql(name), {}
        for marker, (fragment, bound) in markers.items():
            sql = sql.replace(f"/*{marker}*/", fragment)
            params.update(bound)
        return sql, params

    def template_splits(self) -> pd.DataFrame:
        sql, params = self._sql_with("template_splits.sql", TEMPLATES=in_clause(self.template_guids(), "tg"))
        return self.db.df(sql, params, parse_dates={"post_date": _ISO})

    def unbalanced_transactions(self) -> pd.DataFrame:
        df = self.db.df_from_file("unbalanced_transactions.sql", parse_dates={"post_date": _ISO})
        return df[~df["tx_guid"].isin(set(self.template_splits()["tx_guid"]))]

    def imbalance_accounts(self) -> pd.DataFrame:
        return self.db.df_from_file("imbalance_accounts.sql", {"imbalance": "Imbalance%", "orphan": "Orphan%"})

    def transaction_dates(self) -> pd.DataFrame:
        """Every transaction with its posting date parsed; unreadable dates come back as NaT in `date`."""
        df = self.db.df_from_file("transaction_dates.sql")
        df["date"] = pd.to_datetime(df["post_date"], format="ISO8601", errors="coerce")
        return df

    def transactions_without_cash(self, year: int = 0) -> pd.DataFrame:
        """Transactions that no cash-basis report can see (they touch no bank, cash, card, A/R or A/P account)."""
        sql, params = self._sql_with("transactions_without_cash.sql",
                                     CASH_TYPES=in_clause(CASH_TYPES, "ct"),
                                     TEMPLATES=in_clause(self.template_guids(), "tg"))
        params["start"] = f"{year}-01-01" if year else "0000-01-01"
        params["end"] = f"{year + 1}-01-01" if year else "9999-12-31"
        return self.db.df(sql, params, parse_dates={"post_date": _ISO})

    def vendors_missing_1099_address(self) -> pd.DataFrame:
        return self.db.df_from_file("vendors_missing_address.sql", {"pattern": "%1099%"})

    # ----------------------------------------------------- excluded transactions
    EXCLUSION_REASONS = {
        "Transfers between cash accounts": "Money moving between your own bank, cash, card, A/R or A/P accounts is not income or expense.",
        "Payments (A/R and A/P settlements)": "Payments that settle an invoice or bill. The invoice or bill itself is what counts.",
        "Repeated lines (counted once)": "A transaction that touches two or more cash accounts lists each income or expense line once per cash account. Only the first is counted, so the line is not counted twice.",
        "Harvest income posted to grain inventory": "Harvest is recorded in grain inventory, not as cash income, so it is left out of cash-basis income.",
        "Market depreciation on sold equipment": "The non-cash write-off that zeroes a sold asset's balance in the books. It is not a cash expense, and tax depreciation comes from the depreciation register.",
        "Transactions with no cash account": "Journal entries that touch no bank, cash, card, A/R or A/P account (for example depreciation or opening balances).",
        "Grain inventory deductions": "Basis, hedging, checkoff and similar entries are not counted when grain on hand is valued. Inventory is cumulative, so this lists every such entry through the end of the year.",
        "Scheduled-transaction templates": "GnuCash keeps scheduled transactions in hidden template accounts. They are not real money.",
        "Unreadable posting date": "These cannot be placed in any year, so no year-based report can include them.",
    }

    CASH_BASIS_REASONS = ("Transfers between cash accounts", "Payments (A/R and A/P settlements)",
                          "Repeated lines (counted once)", "Harvest income posted to grain inventory",
                          "Market depreciation on sold equipment")

    def excluded_transactions(self, year: int) -> dict[str, pd.DataFrame]:
        """Everything the cash-basis reports leave out for `year`, grouped by the reason.

        Cash-basis rows are one side of a transaction, so a transfer shows once per side.
        The first four reasons plus the rows the reports keep add up to every cash-basis row in the year.
        """
        def tidy(df: pd.DataFrame) -> pd.DataFrame:
            out = pd.DataFrame({"Date": df["post_date"].dt.date, "Description": df["description"],
                                "Account": df["account_name"], "Other account": df["src_name"],
                                "Amount": df["amt"], "Memo": df["memo"]})
            return out.sort_values("Date", kind="stable").reset_index(drop=True)

        base = self.all_cash_transactions(year)
        base = base[base["post_date"].dt.year == year] if year else base
        transfer = base["account_guid"].isin(set(self.guids_of_types(CASH_TYPES)))
        payment = ~transfer & (base["split_action"] == "Payment")
        repeated = ~transfer & ~payment & base.duplicated("split_guid")        # same split, listed again for another cash account
        harvest = ~transfer & ~payment & ~repeated & base["account_code"].astype("string").isin(list(self.s.harvest_income_codes))

        market = (~transfer & ~payment & ~repeated & ~harvest
                  & base["account_code"].astype("string").isin(list(self.s.market_depreciation_codes)))

        stock = self.stock(year)
        stock = stock[stock["src_name"].isin(self.s.grain_deduction_names)]
        stock_rows = pd.DataFrame({"Date": stock["post_date"].dt.date, "Description": stock["description"],
                                   "Account": stock["account_name"], "Other account": stock["src_name"],
                                   "Amount": stock["amt"], "Memo": stock["memo"]}).reset_index(drop=True)

        no_cash = self.transactions_without_cash(year)
        no_cash = pd.DataFrame({"Date": no_cash["post_date"].dt.date, "Description": no_cash["description"],
                                "Account": no_cash["accounts"], "Other account": "", "Amount": no_cash["amount"],
                                "Memo": ""})
        templates = self.template_splits()
        if year:
            templates = templates[templates["post_date"].dt.year == year]
        templates = pd.DataFrame({"Date": templates["post_date"].dt.date, "Description": templates["description"],
                                  "Account": templates["account"], "Other account": "", "Amount": templates["amount"],
                                  "Memo": templates["memo"]})
        dates = self.transaction_dates()
        bad = dates[dates["date"].isna()]
        bad = pd.DataFrame({"Date": bad["post_date"].astype("string"), "Description": bad["description"],
                            "Account": "", "Other account": "", "Amount": np.nan, "Memo": ""})

        found = {"Transfers between cash accounts": tidy(base[transfer]),
                 "Payments (A/R and A/P settlements)": tidy(base[payment]),
                 "Repeated lines (counted once)": tidy(base[repeated]),
                 "Harvest income posted to grain inventory": tidy(base[harvest]),
                 "Market depreciation on sold equipment": tidy(base[market]),
                 "Transactions with no cash account": no_cash.reset_index(drop=True),
                 "Grain inventory deductions": stock_rows,
                 "Scheduled-transaction templates": templates.reset_index(drop=True),
                 "Unreadable posting date": bad.reset_index(drop=True)}
        return {reason: found[reason] for reason in self.EXCLUSION_REASONS}

    def cash_basis_rows(self, year: int) -> tuple[int, int]:
        """(rows in the year's cash-basis data, rows the reports keep) for checking the exclusions add up."""
        base = self.all_cash_transactions(year)
        total = int((base["post_date"].dt.year == year).sum()) if year else len(base)
        return total, len(self.farm_cash_transactions(year))

    # --------------------------------------------------- production over time
    def field_production(self, year: int) -> pd.DataFrame:
        """One row per crop and field: acres rented, bushels harvested, and bushels per acre.
        Fields with rent but no harvest yet are included (bushels 0)."""
        acres = self.rented_acres(year).groupby(["crop", "operation"], as_index=False)["acres"].sum()
        prod = self.production(year).groupby(["crop", "operation"], as_index=False)["total_bushels"].sum()
        df = acres.merge(prod, on=["crop", "operation"], how="outer")
        df[["acres", "total_bushels"]] = df[["acres", "total_bushels"]].fillna(0.0)
        df["bu_per_acre"] = (df["total_bushels"] / df["acres"].replace(0, np.nan)).round(2)
        df.loc[df["total_bushels"] == 0, "bu_per_acre"] = np.nan        # not harvested yet: no yield, not a yield of zero
        return df

    def production_trend(self, year: int, years_back: int) -> pd.DataFrame:
        """field_production for each of the last N years, stacked, with a `year` column."""
        frames = []
        for y in range(year - years_back + 1, year + 1):
            frame = self.field_production(y)
            if len(frame):
                frames.append(frame.assign(year=y))
        cols = ["year", "crop", "operation", "acres", "total_bushels", "bu_per_acre"]
        return pd.concat(frames, ignore_index=True)[cols] if frames else pd.DataFrame(columns=cols)

    # --------------------------------------------------------------- accounts
    def accounts(self) -> pd.DataFrame:
        """Account table indexed by guid, with parent chain, finpack category, crop."""
        def build():
            df = self.db.df_from_file("all_accounts.sql")
            names = dict(zip(df["guid"], df["name"]))
            parents = dict(zip(df["guid"], df["parent_guid"]))

            def chain(guid: str) -> str:
                out, seen = [], set()
                cur = parents.get(guid)
                while isinstance(cur, str) and cur and cur not in seen:
                    seen.add(cur)
                    if cur in names:
                        out.append(str(names[cur]))
                    cur = parents.get(cur)
                return ">".join(out)

            def level(path: str, n: int) -> str:
                parts = path.split(">")
                return parts[len(parts) - n] if len(parts) > n - 1 else ""

            df["parent_accounts"] = df["guid"].map(chain)
            # GnuCash keeps scheduled-transaction templates under a hidden "Template Root"; they are not real money
            df["is_template"] = df["parent_accounts"].str.contains("Template Root", regex=False)
            df["finpack_account"] = df["parent_accounts"].map(lambda p: level(p, 4))
            blank = df["finpack_account"] == ""
            df.loc[blank, "finpack_account"] = df.loc[blank, "name"]
            df = add_descriptor_column(df, "parent_accounts", self.s.crops, initial_value="General")
            df = add_descriptor_column(df, "name", self.s.crops)
            return df.set_index("guid", drop=True)

        return self._memo("accounts", build)

    # ----------------------------------------------------------------- prices
    def prices(self) -> pd.DataFrame:
        def build():
            df = self.db.df_from_file("prices.sql", parse_dates={"date": _ISO})
            return df.loc[:, ~df.columns.duplicated()]   # prices.guid / commodities.guid collide
        return self._memo("prices", build)

    def commodity_bids(self, year: int = 0, how: str | None = "last") -> pd.DataFrame:
        """Bid prices per commodity.

        how="last": the latest bid dated through the end of `year` (for inventory value).
        any other aggregation, e.g. "mean": only bids dated within `year` (for lease averages).
        """
        prices = filter_by_year(self.prices(), "date", year, upto=(how == "last"))
        prices = prices.dropna(subset=["date", "value_num", "value_denom", "fullname"])
        prices["cash"] = prices["value_num"] / prices["value_denom"]
        bids = prices[prices["type"] == "bid"].sort_values("date")
        keys = ["commodity_guid", "fullname", "currency_guid"]
        if how is None:
            return bids[keys + ["date", "cash"]].rename(columns={"fullname": "crop"}).reset_index(drop=True)
        return (bids.groupby(keys)["cash"].agg(how).reset_index().rename(columns={"fullname": "crop"}))

    # ----------------------------------------------------------- transactions
    def invoices(self, year: int = 0) -> pd.DataFrame:
        def build():
            dates = {c: _ISO for c in ("date_posted", "date_opened", "entry_date", "due_date")}
            return self.db.df_from_file("invoices_master.sql", parse_dates=dates)
        df = self._memo("invoices", build).rename(columns={"post_txn": "tx_guid"})
        return filter_by_year(df, "date_posted", year)

    def fetch_transactions(self, types, inverse: bool = True, year: int = 0) -> pd.DataFrame:
        """Splits touching accounts of the given types, indexed by (tx_guid, account_guid).

        inverse=True  -> the OTHER side of every transaction in those accounts
                         (amounts flipped: cash-basis view of money in / out).
        inverse=False -> the accounts' own splits (used for grain inventory).
        """
        types = tuple(types)

        def build():
            frag, params = in_clause(types, "t")
            column = "src.src_type" if inverse else "a.account_type"
            query = self.db.sql("transactions_by_type.sql").replace(
                "/*TYPE_FILTER*/", f"{column} IN {frag} AND"
            )
            tx = self.db.df(query, params, parse_dates={
                "post_date": _POST_DATE, "enter_date": _ISO, "reconcile_date": _ISO})
            for col in ("amt", "qty"):
                tx[col] = pd.to_numeric(tx[col], errors="coerce")
                if inverse:
                    tx[col] = tx[col] * -1
            return tx

        tx = self._memo(("tx", types, inverse), build)
        templates = self.accounts().index[self.accounts()["is_template"]]
        tx = tx[~tx["account_guid"].isin(templates) & ~tx["src_guid"].isin(templates)]
        tx = tx.join(self.accounts()[["finpack_account", "parent_accounts", "crop"]], on="account_guid")

        inv = (self.invoices(year).groupby(["tx_guid", "account_guid"]).sum(numeric_only=True))
        tx = tx.set_index(["tx_guid", "account_guid"]).join(inv[["quantity"]])
        numeric = tx.select_dtypes("number").columns
        tx[numeric] = tx[numeric].fillna(0)
        text = [c for c in tx.columns if c not in numeric and not pd.api.types.is_datetime64_any_dtype(tx[c])]
        tx[text] = tx[text].fillna("")
        return tx

    def guids_of_types(self, types) -> list[str]:
        acc = self.accounts()
        return acc[acc["account_type"].isin(types) & ~acc["is_template"]].index.tolist()

    # ---------------------------------------------------------- balance sheet
    def assets(self, year=0):
        return filter_by_year(self.fetch_transactions(["ASSET"], True, year), "post_date", year, True)

    def cash(self, year=0):
        return filter_by_year(self.fetch_transactions(["BANK", "CASH", "RECEIVABLE"], True, year), "post_date", year, True)

    def liabilities(self, year=0):
        return filter_by_year(self.fetch_transactions(["LIABILITY", "CREDIT", "PAYABLE"], True, year), "post_date", year, True)

    def stock(self, year=0):
        return filter_by_year(self.fetch_transactions(["STOCK"], False, year), "post_date", year, True)

    def grain_values(self, year=0, groupby=("commodity_guid",)) -> pd.DataFrame:
        stock = self.stock(year)
        stock = stock[~stock["src_name"].isin(self.s.grain_deduction_names)]
        stock = add_descriptor_column(stock, "parent_accounts", self.s.crops)
        grouped = stock.groupby(list(groupby)).sum(numeric_only=True)
        bids = self.commodity_bids(year, how="last").set_index("commodity_guid")
        df = grouped.join(bids)
        df["balance_sheet_category"] = "Grain"
        df["amt"] = df["qty"] * df["cash"]
        return df.drop(columns=["quantity", "cash"], errors="ignore")

    def balance_sheet_details(self, year=0) -> pd.DataFrame:
        parts = []
        for label, frame in (("Assets", self.assets(year)), ("Cash", self.cash(year)),
                             ("Liabilities", self.liabilities(year))):
            frame["balance_sheet_category"] = label
            parts.append(frame)
        return pd.concat(parts)

    def grain_account_values(self, year=0) -> pd.DataFrame:
        """Grain on hand per stock account: bushels and value at the latest bid through year-end."""
        stock = self.stock(year)
        stock = stock[~stock["src_name"].isin(self.s.grain_deduction_names)]
        held = stock.groupby(["account_guid", "commodity_guid"], as_index=False)["qty"].sum()
        bids = self.commodity_bids(year, how="last").set_index("commodity_guid")["cash"]
        held["amt"] = held["qty"] * held["commodity_guid"].map(bids)
        return held

    BALANCE_ORDER = ("Assets", "Cash", "Liabilities", "Grain")

    def balance_sheet_accounts(self, year=0) -> pd.DataFrame:
        """Year-end balance of each balance-sheet account, grouped Category > Group, with a total per category.

        Each row is an account you hold (equipment, a bank account, a loan, a grain bin), not the other side
        of its transactions. The rows add up to the category totals in balance_sheet(). Liabilities are
        negative, as in the balance sheet. Accounts with a zero balance are left out.
        """
        accounts = self.accounts()
        parts = []
        for label, frame in (("Assets", self.assets(year)), ("Cash", self.cash(year)),
                             ("Liabilities", self.liabilities(year))):
            balances = frame.groupby("src_guid")["amt"].sum().rename("balance").reset_index().rename(columns={"src_guid": "guid"})
            balances["Category"], balances["bushels"] = label, np.nan
            parts.append(balances)
        grain = self.grain_account_values(year).rename(columns={"account_guid": "guid", "amt": "balance", "qty": "bushels"})
        grain["Category"] = "Grain"
        parts.append(grain[["guid", "balance", "Category", "bushels"]])

        df = pd.concat(parts, ignore_index=True)
        df = df[df["balance"].abs() >= 0.005]
        info = accounts.loc[df["guid"], ["name", "code", "finpack_account"]].reset_index(drop=True)
        info["code"] = info["code"].fillna("")
        df = pd.concat([df.reset_index(drop=True), info], axis=1)
        df["Group"] = np.where(df["Category"] == "Grain", "Grain inventory", df["finpack_account"])
        df = df.rename(columns={"name": "Account", "code": "Code", "balance": "Balance", "bushels": "Bushels"})

        rows = []
        for category in self.BALANCE_ORDER:
            part = df[df["Category"] == category].sort_values(["Group", "Code", "Account"])
            for r in part.itertuples():
                rows.append({"Category": category, "Group": r.Group, "Account": f"{r.Code} {r.Account}".strip(),
                             "Balance": r.Balance, "Bushels": r.Bushels})
            if len(part):
                rows.append({"Category": f"Total {category}", "Group": "", "Account": "", "Balance": part["Balance"].sum(),
                             "Bushels": part["Bushels"].sum() if category == "Grain" else np.nan})
        out = pd.DataFrame(rows, columns=["Category", "Group", "Account", "Balance", "Bushels"])
        out.loc[len(out)] = ["Total all categories", "", "", df["Balance"].sum(), np.nan]
        return out

    def balance_sheet(self, year=0) -> pd.DataFrame:
        main = (self.balance_sheet_details(year).groupby("balance_sheet_category")[["amt", "qty"]].sum())
        grain = self.grain_values(year).groupby("balance_sheet_category")[["amt", "qty"]].sum()
        return pd.concat([main, grain])

    def corporation_value(self, year=0) -> pd.DataFrame:
        sheet = self.balance_sheet(year)
        for key, pct in self.s.discounts.items():
            if key in sheet.index and self.s.shares:
                sheet.loc[key, "share_val"] = (pct / 100) * sheet.loc[key, "amt"] / self.s.shares
        sheet.loc["Total"] = sheet.sum(numeric_only=True).to_list()
        return sheet.drop(columns=["qty"])

    # ------------------------------------------------------ cash-basis reports
    def all_cash_transactions(self, year=0) -> pd.DataFrame:
        return self.fetch_transactions(CASH_TYPES, True, year).reset_index().sort_values("post_date")

    def _cleaned_with_repeats(self, year=0) -> pd.DataFrame:
        """Cash transactions without account-to-account transfers or A/R, A/P payments.

        A split is listed once for every cash-type account in its transaction, so a line in a transaction that
        touches two cash accounts (checking plus a card, say) appears twice here.
        """
        tx = self.all_cash_transactions(year).drop(columns="qty")
        keep = ~tx["account_guid"].isin(self.guids_of_types(CASH_TYPES))
        keep &= tx["split_action"] != "Payment"
        return filter_by_year(tx[keep], "post_date", year)

    def cleaned_cash_transactions(self, year=0) -> pd.DataFrame:
        """The same, with every split counted exactly once (the repeat per extra cash account is dropped)."""
        return self._cleaned_with_repeats(year).drop_duplicates("split_guid")

    def farm_cash_transactions(self, year=0) -> pd.DataFrame:
        tx = self.cleaned_cash_transactions(year)
        code = tx["account_code"].astype("string")
        # harvest income is posted to inventory; market depreciation on a sold asset is a non-cash write-off, and the
        # real depreciation comes from the register
        tx = tx[~code.isin(list(self.s.harvest_income_codes) + list(self.s.market_depreciation_codes))].copy()
        code = tx["account_code"].astype("string")

        masks = {r["prefix"]: code.str.startswith(r["prefix"], na=False) for r in self.s.inventory_reclass}
        prepaid = pd.Series(False, index=tx.index)
        for prefix in self.s.prepaid_prefixes:
            prepaid |= code.str.startswith(prefix, na=False)
        nonfarm = code.str.startswith(self.s.nonfarm_prefix, na=False)

        any_inventory = pd.Series(False, index=tx.index)
        for rule in self.s.inventory_reclass:
            m = masks[rule["prefix"]]
            tx.loc[m, "account_name"] = rule["name"]
            tx.loc[m, "account_code"] = rule["income_code"]
            any_inventory |= m
        tx.loc[any_inventory, "account_type"] = "INCOME"
        tx.loc[prepaid, "account_type"] = "EXPENSE"
        tx.loc[nonfarm, "account_type"] = "NF EXPENSE"
        return tx.sort_values(by=["account_code", "post_date"])

    def equipment_sales(self, year: int) -> pd.DataFrame:
        """Money received into equipment accounts in `year`: how a sale shows in the books (a negative entry in the asset's
        account against cash). One row per account with the proceeds and the dates."""
        tx = self.farm_cash_transactions(year)
        prefixes = tuple(self.s.depreciation_prefixes)
        sel = tx[(tx["account_type"] == "ASSET") & tx["account_code"].astype(str).str.startswith(prefixes) & (tx["amt"] > 0)]
        cols = ["account_guid", "Account", "Proceeds", "Last date"]
        if sel.empty:
            return pd.DataFrame(columns=cols)
        g = sel.groupby("account_guid").agg(code=("account_code", "first"), name=("account_name", "first"),
                                            Proceeds=("amt", "sum"), **{"Last date": ("post_date", "max")}).reset_index()
        g["Account"] = (g["code"].astype(str) + " " + g["name"].astype(str)).str.strip()
        g["Proceeds"] = g["Proceeds"].round(2)
        return g[cols]

    # Account types as they appear after farm_cash_transactions' reclassification -> report category
    CATEGORIES = (("ASSET", "Assets"), ("LIABILITY", "Liabilities"), ("INCOME", "Income"),
                  ("EXPENSE", "Expenses"), ("NF EXPENSE", "Non-farm expenses"), ("EQUITY", "Equity"))

    def cash_transactions_with_subtotals(self, year=0) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Farm cash transactions grouped Category > Account, with a subtotal under every account and
        a total under every category. Returns (detail, category_totals).

        Amounts keep the cash-basis signs used everywhere else (money in positive, money out negative).
        """
        tx = self.farm_cash_transactions(year).copy()
        tx["category"] = tx["account_type"].map(dict(self.CATEGORIES)).fillna("Other")
        tx["post_date"] = tx["post_date"].dt.normalize()
        rows, totals = [], []
        for category in [c for _, c in self.CATEGORIES] + ["Other"]:
            part = tx[tx["category"] == category]
            if part.empty:
                continue
            part = part.sort_values(["account_code", "account_name", "post_date"])
            for (code, name), group in part.groupby(["account_code", "account_name"], sort=False):
                label = f"{code} {name}".strip()
                for r in group.itertuples():
                    rows.append({"Account": label, "Date": r.post_date, "Description": r.description,
                                 "Memo": r.memo, "Amount": r.amt})
                rows.append({"Account": f"Subtotal: {label}", "Date": pd.NaT, "Description": "", "Memo": "",
                             "Amount": group["amt"].sum()})
            rows.append({"Account": f"Total {category}", "Date": pd.NaT, "Description": "", "Memo": "",
                         "Amount": part["amt"].sum()})
            totals.append({"Category": category, "Amount": part["amt"].sum()})
        detail = pd.DataFrame(rows, columns=["Account", "Date", "Description", "Memo", "Amount"])
        detail["Date"] = pd.to_datetime(detail["Date"])
        return detail, pd.DataFrame(totals, columns=["Category", "Amount"])

    def monthly_income_expense(self, year: int) -> pd.DataFrame:
        """Income, expenses (as a positive number) and net operating income for each month of `year`."""
        tx = self.farm_cash_transactions(year)
        tx = tx[tx["account_type"].isin(["INCOME", "EXPENSE"])]
        by_month = (tx.assign(month=tx["post_date"].dt.strftime("%Y-%m"))
                    .pivot_table(index="month", columns="account_type", values="amt", aggfunc="sum", fill_value=0.0))
        months = [f"{year}-{m:02d}" for m in range(1, 13)] if year else list(by_month.index)
        by_month = by_month.reindex(index=months, columns=["INCOME", "EXPENSE"], fill_value=0.0).fillna(0.0)
        return pd.DataFrame({"month": months, "Income": by_month["INCOME"].values,
                             "Expenses": by_month["EXPENSE"].abs().values,
                             "Net operating income": (by_month["INCOME"] + by_month["EXPENSE"]).values})

    def breakdown_categories(self, account_type: str) -> list[str]:
        """Finpack categories that have cash-basis activity of this type ("EXPENSE" or "INCOME") in any year."""
        tx = self.farm_cash_transactions(0)
        return sorted(tx.loc[tx["account_type"] == account_type, "finpack_account"].dropna().unique())

    def breakdown(self, account_type: str, period, categories=None) -> dict[str, pd.DataFrame]:
        """Cash-basis spending (EXPENSE) or receipts (INCOME) between two dates.

        Returns "by_category" (amount and share), "by_crop" (category x crop, with totals) and "monthly".
        Expenses come back as positive amounts: this is what was spent.
        """
        start, end = period
        acres = self.crop_acres(start.year, end.year)
        tx = self.farm_cash_transactions(0)
        day = tx["post_date"].dt.date
        tx = tx[(tx["account_type"] == account_type) & (day >= start) & (day <= end)]
        if categories:
            tx = tx[tx["finpack_account"].isin(list(categories))]
        tx = tx.assign(amount=tx["amt"] * (-1 if account_type == "EXPENSE" else 1))
        if tx.empty:
            months = [str(m) for m in pd.period_range(start, end, freq="M")]
            return {"by_category": pd.DataFrame([["Total", 0.0, 0.0]], columns=["Category", "Amount", "% of total"]),
                    "by_crop": pd.DataFrame([["Total", 0.0]], columns=["Category", "Total"]),
                    "per_acre": pd.DataFrame([["Total", np.nan]], columns=["Category", "Total"]), "acres": acres,
                    "monthly": pd.DataFrame({"month": months, "amount": 0.0})}

        by_cat = (tx.groupby("finpack_account", as_index=False)["amount"].sum()
                  .rename(columns={"finpack_account": "Category", "amount": "Amount"})
                  .sort_values("Amount", ascending=False, ignore_index=True))
        total = by_cat["Amount"].sum()
        by_cat["% of total"] = (by_cat["Amount"] / total * 100).round(1) if total else 0.0
        by_cat.loc[len(by_cat)] = ["Total", total, 100.0 if total else 0.0]

        crops = tx.pivot_table(index="finpack_account", columns="crop", values="amount", aggfunc="sum", fill_value=0.0)
        crops = crops[[c for c in ["General", *self.s.crops] if c in crops.columns] +
                      [c for c in crops.columns if c not in ["General", *self.s.crops]]]
        crops["Total"] = crops.sum(axis=1)
        crops = crops.sort_values("Total", ascending=False)
        crops.loc["Total"] = crops.sum()
        crops = crops.rename_axis("Category").reset_index()
        crops.columns = [str(c) for c in crops.columns]

        months = pd.period_range(start, end, freq="M")
        monthly = (tx.assign(month=tx["post_date"].dt.strftime("%Y-%m")).groupby("month")["amount"].sum()
                   .reindex([str(m) for m in months], fill_value=0.0).rename_axis("month").reset_index())
        monthly.columns = ["month", "amount"]
        return {"by_category": by_cat, "by_crop": crops, "per_acre": self.per_acre(crops, acres), "acres": acres, "monthly": monthly}

    def crop_acres(self, first_year: int, last_year: int) -> pd.DataFrame:
        """Acres per crop, counted the way the flexible-lease logic counts them (base cash rent entries, per field), added up over
        the years first_year..last_year. A crop's rented acres are the acres its costs are spread over."""
        frames = [self.rented_acres(y)[["crop", "acres"]] for y in range(first_year, last_year + 1)]
        frames = [f for f in frames if not f.empty]
        if not frames:
            return pd.DataFrame(columns=["Crop", "Acres"])
        out = pd.concat(frames).groupby("crop", as_index=False)["acres"].sum().round(2)
        out = out[out["acres"] > 0].rename(columns={"crop": "Crop", "acres": "Acres"})
        return out.sort_values("Crop").reset_index(drop=True)

    @staticmethod
    def per_acre(by_crop: pd.DataFrame, acres: pd.DataFrame) -> pd.DataFrame:
        """The by-crop table with each crop's column divided by that crop's acres. Costs not tied to one crop (General) and the
        Total column are divided by all acres. A crop with no acres gets a blank, not a zero."""
        per = dict(zip(acres["Crop"], acres["Acres"]))
        every = float(acres["Acres"].sum())
        out = by_crop.copy()
        for col in out.columns:
            if col == "Category":
                continue
            divisor = per.get(col, np.nan) if col not in ("General", "Total") else (every if every else np.nan)
            out[col] = out[col] / divisor if divisor and not pd.isna(divisor) else np.nan
        return out

    def summary(self, groupby: list[str], year=0) -> pd.DataFrame:
        return (self.farm_cash_transactions(year).sort_values("account_code")
                .groupby(groupby).sum(numeric_only=True).reset_index())

    def summary_by_account(self, year=0) -> pd.DataFrame:
        df = self.summary(["account_code", "account_name"], year)
        return df.rename(columns={"account_code": "Code", "account_name": "Account",
                                  "amt": "Amount", "quantity": "Quantity"})[["Code", "Account", "Quantity", "Amount"]]

    def summary_by_finpack_account(self, year=0) -> pd.DataFrame:
        df = self.summary(["account_type", "finpack_account"], year)
        return df.rename(columns={"account_type": "Type", "finpack_account": "Account",
                                  "amt": "Amount", "quantity": "Quantity"})[["Type", "Account", "Quantity", "Amount"]]

    def account_balances(self, guids, year: int) -> pd.Series:
        """Book balance (sum of splits through the end of `year`) for each account GUID, read-only."""
        guids = [g for g in dict.fromkeys(guids) if g]
        if not guids:
            return pd.Series(dtype=float)
        frag, params = in_clause(guids, "g")
        df = self.db.df(
            "SELECT s.account_guid AS guid, SUM(CAST(s.value_num AS DOUBLE PRECISION) / s.value_denom) AS balance "
            "FROM splits s JOIN transactions t ON t.guid = s.tx_guid "
            f"WHERE s.account_guid IN {frag} AND substr(t.post_date, 1, 4) <= :year GROUP BY s.account_guid",
            {**params, "year": f"{int(year):04d}"})
        return df.set_index("guid")["balance"].reindex(guids).fillna(0.0)

    def first_transaction_dates(self, guids) -> pd.Series:
        """Date of the earliest transaction in each account (read-only), indexed by GUID."""
        guids = [g for g in dict.fromkeys(guids) if g]
        if not guids:
            return pd.Series(dtype=object)
        frag, params = in_clause(guids, "g")
        df = self.db.df(
            "SELECT s.account_guid AS guid, MIN(substr(t.post_date, 1, 10)) AS first_date "
            f"FROM splits s JOIN transactions t ON t.guid = s.tx_guid WHERE s.account_guid IN {frag} GROUP BY s.account_guid",
            params)
        dates = pd.to_datetime(df.set_index("guid")["first_date"], errors="coerce").dt.date
        return dates.reindex(guids)

    def depreciable_accounts(self) -> pd.DataFrame:
        """Accounts the editor offers for linking an asset: codes starting with the configured prefixes.

        category is the name of the account's parent (e.g. "Titled Vehicles"); first_date is the date of the
        account's first transaction, a good guess for when the asset was placed in service.
        """
        acc = self.accounts()
        acc = acc[~acc["is_template"]]
        if "placeholder" in acc:
            acc = acc[pd.to_numeric(acc["placeholder"], errors="coerce").fillna(0) != 1]     # 1, 1.0 or "1" all mean placeholder
        mask = acc["code"].fillna("").astype(str).str.startswith(tuple(self.s.depreciation_prefixes))
        acc = acc[mask]
        names = self.accounts()["name"]
        out = pd.DataFrame({"guid": acc.index, "code": acc["code"].to_numpy(), "name": acc["name"].to_numpy(),
                            "category": acc["parent_guid"].map(names).fillna("").to_numpy()})
        out["first_date"] = self.first_transaction_dates(out["guid"].tolist()).to_numpy()
        return out.sort_values(["code", "name"]).reset_index(drop=True)

    # ---- year-over-year trend per row, and the transactions behind a row
    SUMMARY_KEYS = {"account": ["Code", "Account"], "finpack": ["Type", "Account"]}

    def summary_trend(self, kind: str, year: int, years_back: int) -> pd.DataFrame:
        """Summary rows with one Amount column per year (oldest first), covering the last `years_back` years."""
        func = self.summary_by_account if kind == "account" else self.summary_by_finpack_account
        keys = self.SUMMARY_KEYS[kind]
        years_back = max(1, int(years_back))
        wide = self.trend(func, year, years_back, keys, "Amount")
        wide.columns = [int(c) for c in wide.columns]
        for y in range(year - years_back + 1, year + 1):
            if y not in wide.columns:
                wide[y] = 0.0
        return wide[sorted(wide.columns)].reset_index()

    def _detail(self, pick, year: int, years_back: int) -> tuple[pd.DataFrame, pd.DataFrame]:
        """(amount per year, transactions) for the rows of farm_cash_transactions that `pick` selects."""
        yearly, parts = [], []
        for y in range(year - max(1, int(years_back)) + 1, year + 1):
            tx = self.farm_cash_transactions(y)
            tx = tx[pick(tx)]
            yearly.append({"year": y, "amount": float(tx["amt"].sum())})
            if y == year:
                parts.append(tx)
        tx = parts[0] if parts else pd.DataFrame()
        detail = pd.DataFrame({
            "Date": tx["post_date"].dt.normalize() if len(tx) else pd.Series(dtype="datetime64[ns]"),
            "Account": tx.get("account_name", pd.Series(dtype=str)),
            "Description": tx.get("description", pd.Series(dtype=str)),
            "Memo": tx.get("memo", pd.Series(dtype=str)),
            "Quantity": tx.get("quantity", pd.Series(dtype=float)),
            "Amount": tx.get("amt", pd.Series(dtype=float)),
        }).sort_values("Date").reset_index(drop=True)
        return pd.DataFrame(yearly), detail

    def account_detail(self, code: str, name: str, year: int, years_back: int):
        return self._detail(lambda tx: (tx["account_code"].astype(str) == str(code)) & (tx["account_name"] == name),
                            year, years_back)

    def finpack_detail(self, type_: str, category: str, year: int, years_back: int):
        return self._detail(lambda tx: (tx["account_type"] == type_) & (tx["finpack_account"] == category),
                            year, years_back)

    # ---- grain contracts (invoices to the elevator on the grain-inventory accounts)
    def grain_contracts(self, year: int) -> pd.DataFrame:
        cols = ["Contract Date", "Delivery Start", "Delivery End", "Contract ID", "Crop", "Post Acct", "Elevator",
                "Bushels", "Price", "Amount", "Deductions", "Received", "Balance Due", "Fulfilled"]
        inv = self.invoices(year)
        inv = inv[inv["inv_type"] == "INVOICE"]
        prefixes = tuple(r["prefix"] for r in self.s.inventory_reclass)
        grain_mask = inv["account_code"].astype(str).str.startswith(prefixes)
        if inv.empty or not grain_mask.any():
            return pd.DataFrame(columns=cols)
        grain = inv[grain_mask].join(self.accounts()[["crop"]], on="account_guid")
        other = inv[~grain_mask & inv["inv_guid"].isin(grain["inv_guid"])]
        g = grain.groupby("inv_guid").agg(
            contract=("date_opened", "min"), start=("entry_date", "min"), end=("due_date", "max"),
            cid=("inv_id", "first"), crop=("crop", "first"), post=("account_name", "first"),
            elevator=("org_name", "first"), bushels=("quantity", "sum"), amount=("amt", "sum"),
            lot=("post_lot", "first"))
        g["deductions"] = other.groupby("inv_guid")["amt"].sum().reindex(g.index).fillna(0.0)
        paid = self.db.df_from_file("payments.sql")
        received = (-paid.groupby("invoice_id")["payment_amt"].sum()) if len(paid) else pd.Series(dtype=float)
        g["received"] = g["cid"].map(received).fillna(0.0)
        g["balance"] = (g["amount"] + g["deductions"] - g["received"]).round(2)
        out = pd.DataFrame({
            "Contract Date": g["contract"].dt.normalize(), "Delivery Start": g["start"].dt.normalize(),
            "Delivery End": g["end"].dt.normalize(), "Contract ID": g["cid"], "Crop": g["crop"].fillna(""),
            "Post Acct": g["post"], "Elevator": g["elevator"], "Bushels": g["bushels"].round(2),
            "Price": (g["amount"] / g["bushels"].replace(0, np.nan)).round(4), "Amount": g["amount"].round(2),
            "Deductions": g["deductions"].round(2), "Received": g["received"].round(2),
            "Balance Due": g["balance"], "Fulfilled": np.where(g["balance"].abs() <= 0.02, "Yes", "No")})
        return out.sort_values(["Contract Date", "Contract ID"]).reset_index(drop=True)

    def executive_summary(self, year=0) -> pd.DataFrame:
        df = (self.farm_cash_transactions(year).groupby("account_type")[["amt"]].sum())
        for needed in ("INCOME", "EXPENSE"):
            if needed not in df.index:
                df.loc[needed] = 0.0
        df["order"] = 100
        df.loc["INCOME", "order"] = 10
        df.loc["EXPENSE", "order"] = 20
        df.loc["OIBDA", "order"] = 30
        df.loc["OIBDA", "amt"] = df.loc["INCOME", "amt"] + df.loc["EXPENSE", "amt"]
        out = df.sort_values("order").iloc[:5].reset_index().drop(columns="order")
        return out.rename(columns={"account_type": "Account", "amt": "Amount"})

    def trend(self, func: Callable[[int], pd.DataFrame], year: int, years_back: int,
              index_cols: list[str], trend_col: str) -> pd.DataFrame:
        """Run func(year) for each of the last N years; columns are years."""
        frames = []
        for y in range(year - years_back + 1, year + 1):
            df = func(y).copy()
            df["year"] = y
            frames.append(df.set_index(["year"] + index_cols))
        return pd.pivot_table(pd.concat(frames), values=trend_col, index=index_cols, columns="year").fillna(0)

    # ------------------------------------------------ tax / people (sensitive)
    def vendors_1099(self, year: int) -> pd.DataFrame:
        df = self.db.df_from_file("1099_vendors.sql", parse_dates={"post_date": _POST_DATE})
        df = df[df["post_date"].dt.year == year].copy()
        df["post_date"] = df["post_date"].dt.date
        df = df.join(self.accounts()[["finpack_account", "parent_accounts"]], on="acct_guid")
        keys = ["finpack_account", "vendor_name", "vendor_id", "addr_addr1", "addr_addr2", "addr_addr3"]
        df[keys] = df[keys].fillna("")      # groupby would otherwise silently drop vendors with no address line 2/3
        return df.groupby(keys)[["amt"]].sum().round(2).reset_index()

    def wages(self, year: int) -> dict[str, pd.DataFrame]:
        df = self.db.df_from_file("w-2_employees.sql", parse_dates={"post_date": _POST_DATE})
        df = df[df["post_date"].dt.year == year].copy()
        df["month"] = df["post_date"].dt.month
        df["post_date"] = df["post_date"].dt.date
        monthly = df.groupby(["month", "memo"])[["amt"]].sum().reset_index()
        keys = ["code", "emp_id", "emp_name", "emp_addr1", "emp_addr2", "memo"]
        df[keys] = df[keys].fillna("")
        totals = df.groupby(keys)[["amt"]].sum().reset_index()
        deposits = self.db.df_from_file("federal_labor_deposits.sql", parse_dates={"post_date": _POST_DATE})
        deposits = deposits[deposits["post_date"].dt.year == year].copy()
        deposits["post_date"] = deposits["post_date"].dt.date
        return {"W-2 wage totals": totals, "Monthly withholding": monthly,
                "Labor deposits": deposits, "Transactions": df}

    # ------------------------------------------------ payroll from employee vouchers
    def employee_voucher_lines(self) -> pd.DataFrame:
        """Every line of every employee voucher, classified (wages, each kind of withholding, or unclassified)."""
        from ledger import payroll
        df = self.db.df_from_file("employee_vouchers.sql", parse_dates={"date_posted": _ISO, "date_opened": _ISO})
        df["amt"] = pd.to_numeric(df["amt"], errors="coerce").fillna(0.0)
        return payroll.classify(df, self.s.payroll_rules or payroll.DEFAULT_RULES)

    def employee_payments_raw(self) -> pd.DataFrame:
        df = self.db.df_from_file("employee_payments.sql", parse_dates={"post_date": _POST_DATE})
        df["amt"] = pd.to_numeric(df["amt"], errors="coerce").fillna(0.0)
        return df

    def labor_deposits(self, year: int) -> pd.DataFrame:
        frag, params = in_clause(self.s.labor_deposit_codes, "c")
        query = self.db.sql("labor_deposits.sql").replace("/*CODE_FILTER*/", f"accounts.code IN {frag} AND")
        df = self.db.df(query, params, parse_dates={"post_date": _POST_DATE})
        df["amt"] = pd.to_numeric(df["amt"], errors="coerce").fillna(0.0)
        return df[df["post_date"].dt.year == year].sort_values(["account_code", "post_date"]).reset_index(drop=True)

    def irs_deposits(self, year: int) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Federal deposits invoiced to the IRS and booked to each employee's payroll accounts, and the other lines on those bills."""
        from ledger import payroll
        bills = self.db.df_from_file("vendor_bill_lines.sql", parse_dates={"date_posted": _ISO})
        bills["amt"] = pd.to_numeric(bills["amt"], errors="coerce").fillna(0.0)
        return payroll.irs_deposits(bills, self.accounts(), year, self.s.deposit_vendors, self.s.payroll_account_prefixes,
                                    excluded_codes=self.s.labor_deposit_codes)

    def payroll(self, year: int, basis: str = "posted") -> dict:
        """Employee payroll for `year` from vouchers. basis is "posted" (voucher date) or "paid" (payment date)."""
        from ledger import payroll
        lines = self.employee_voucher_lines()
        pays = self.employee_payments_raw()
        ev = payroll.events(lines, pays, basis)
        addr = (lines.groupby("emp_id").agg(a1=("emp_addr1", "first"), a2=("emp_addr2", "first")).reset_index()
                if not lines.empty else pd.DataFrame(columns=["emp_id", "a1", "a2"]))
        addr["address"] = addr[["a1", "a2"]].fillna("").astype(str).agg(", ".join, axis=1).str.strip(", ")
        totals = payroll.employee_totals(ev, addr[["emp_id", "address"]], year)
        v = payroll.vouchers(lines, pays)
        if basis == "paid":
            ids = set(pays[pays["post_date"].dt.year == year]["inv_guid"]) if not pays.empty else set()
        else:
            ids = set(lines[lines["date_posted"].dt.year == year]["inv_guid"]) if not lines.empty else set()
        shown = v[v["_guid"].isin(ids)].drop(columns="_guid").reset_index(drop=True)
        pay_year = pays[pays["post_date"].dt.year == year].merge(
            lines.groupby("inv_guid").agg(Employee=("emp_name", "first")).reset_index(), on="inv_guid", how="left") if not pays.empty else pays
        payments = (pd.DataFrame({"Date paid": pay_year["post_date"].dt.date, "Employee": pay_year["Employee"].fillna(""),
                                  "Voucher": pay_year["inv_id"], "Description": pay_year["description"], "Amount": pay_year["amt"].round(2)})
                    .sort_values(["Date paid", "Employee"]).reset_index(drop=True) if not pays.empty and not pay_year.empty else
                    pd.DataFrame(columns=["Date paid", "Employee", "Voucher", "Description", "Amount"]))
        in_year = lines[lines["inv_guid"].isin(ids)] if not lines.empty else lines
        return {"totals": totals, "quarters": payroll.by_quarter(ev, year), "vouchers": shown, "payments": payments,
                "classification": payroll.classification_table(in_year), "drafts": int(v["Status"].eq("Draft (not posted)").sum()) if not v.empty else 0,
                "deposits": self.labor_deposits(year), "has_vouchers": not lines.empty,
                "irs": self.irs_deposits(year)}

    def personal_business_expenses(self, year: int) -> pd.DataFrame:
        df = self.db.df_from_file("personal_business_expenses.sql", parse_dates={"post_date": _POST_DATE})
        df = df.dropna()
        df = df[df["post_date"].dt.year == year].copy()
        df["post_date"] = df["post_date"].dt.date
        df["Deduct_Total"] = (df["Amt"] * df["Deduct_Percentage"] * 0.01).round(2)
        return df

    def personal_vendors_1099(self, year: int) -> pd.DataFrame:
        df = self.db.df_from_file("1099_vendors_personal.sql", parse_dates={"post_date": _POST_DATE})
        df = df[df["post_date"].dt.year == year]
        return df.groupby("description")[["amt"]].sum().round(2).reset_index()

    # ------------------------------------------------- acres, yields, leases
    def _invoices_with_crop(self, year: int) -> pd.DataFrame:
        return self.invoices(year).join(self.accounts()[["crop"]], on="account_guid")

    def rented_acres(self, year: int) -> pd.DataFrame:
        """Base cash rent per landowner and field (bill entries of the base-rent type)."""
        inv = self._invoices_with_crop(year)
        mask = inv["account_code"].isin(self.s.lease_rent_codes) & (inv["quantity_type"] == self.s.lease_base_action)
        df = (inv[mask].groupby(["crop", "operation", "operation_id", "org_name"])[["quantity", "amt"]]
              .sum().round(2).rename(columns={"quantity": "acres"}).reset_index())
        df["base_rent"] = (df["amt"] / df["acres"].replace(0, np.nan)).round()   # whole dollars per acre, as before
        return df

    def planted_acres(self, year: int, include_operation_id: bool = False) -> pd.DataFrame:
        keys = ["crop", "operation"] + (["operation_id"] if include_operation_id else [])
        return self.rented_acres(year).groupby(keys)[["acres"]].sum().round(2).reset_index()

    def production(self, year: int) -> pd.DataFrame:
        """Bushels harvested per field, with acres and bushels per acre."""
        inv = self._invoices_with_crop(year)
        keys = ["crop", "operation", "operation_id"]
        harvest = inv[inv["account_code"].isin(self.s.harvest_income_codes)]
        prod = (harvest.groupby(keys)[["quantity"]].sum().round(2)
                .rename(columns={"quantity": "total_bushels"}).reset_index())
        prod = prod.merge(self.planted_acres(year, include_operation_id=True), on=keys, how="left")
        prod["bu_per_acre"] = (prod["total_bushels"] / prod["acres"].replace(0, np.nan)).round(2)
        return prod

    # ------------------------------------------------------------ grain carryover
    def _priced_unpaid_bushels(self, inv_all: pd.DataFrame, crop, year_end: pd.Timestamp) -> float:
        """Bushels on Priced-account invoice lines posted by `year_end` whose invoice was still (partly) unpaid on that day."""
        if not crop:
            return 0.0
        lines = inv_all[(inv_all["crop"] == crop) & inv_all["account_name"].isin(self.s.priced_account_names)
                        & (inv_all["date_posted"] <= year_end) & (inv_all["inv_type"] == "INVOICE")]
        if lines.empty:
            return 0.0
        totals = inv_all[inv_all["inv_guid"].isin(lines["inv_guid"])].groupby("inv_guid")["amt"].sum()      # whole invoice, deductions included
        by_inv = lines.groupby("inv_guid").agg(inv_id=("inv_id", "first"), bushels=("quantity", "sum"))
        pays = self.db.df_from_file("payments_dated.sql", parse_dates={"post_date": _POST_DATE})
        paid = (-pays[pays["post_date"] <= year_end].groupby("invoice_id")["payment_amt"].sum()) if len(pays) else pd.Series(dtype=float)
        by_inv["total"] = totals.reindex(by_inv.index).fillna(0.0)
        by_inv["paid"] = by_inv["inv_id"].map(paid).fillna(0.0)
        share_paid = (by_inv["paid"] / by_inv["total"].replace(0, np.nan)).fillna(0.0).clip(0, 1)
        return float((by_inv["bushels"] * (1 - share_paid)).sum())

    def grain_carryover(self, year: int, years_back: int = 5, tolerance: float = 0.5) -> pd.DataFrame:
        """Grain carried into each new year, split by where it stands at Dec 31, and how the Harvested estimate came out.

        harvested    balance of the Harvested stock account at Dec 31: the yield-monitor estimate, not yet contracted or delivered
        contracted   balance of the Contracted stock account at Dec 31
        delivered    balance of the Delivered stock account at Dec 31 (delivered, with payment deferred)
        priced       bushels on Priced-account invoice lines posted by Dec 31 and still unpaid on that day (payments are dated)
        zeroing      the entries after year-end, against the harvest income account, that clear what deliveries left in Harvested
        actual       bushels moved from Harvested into the Delivered account after year-end, up to the day Harvested was zeroed
                     (or, if it was not zeroed, up to the day the next harvest started or today)
        invoiced     bushels on invoice lines in the same window, on the harvest income accounts or the grain accounts (Harvested,
                     Contracted, Delivered, Priced); an invoice with both kinds of line counts once, as the larger of the two
        value        every bucket at the bid nearest to Dec 31 (the GnuCash price database)
        gain_loss    what waiting did: bushels invoiced before the next harvest at their average price, plus anything unsold at the
                     latest bid, minus the same bushels at the Dec 31 bid
        """
        stock_all = self.stock(0)
        stock_all = stock_all[~stock_all["src_name"].isin(self.s.grain_deduction_names)]
        stock_all = stock_all.drop_duplicates("split_guid").sort_values("post_date", kind="stable")
        stock = stock_all[stock_all["account_name"].isin(self.s.harvested_account_names)]      # the estimate and its zeroing
        bids = self.commodity_bids(0, how=None)
        inv_all = self._invoices_with_crop(0)
        inv_all = inv_all[inv_all["date_posted"].notna()]
        inv = inv_all
        acc = self.accounts()
        on_stock = (inv["account_guid"].map(acc["account_type"]).eq("STOCK")                  # lines on Harvested / Contracted / Delivered
                    | inv["account_name"].isin(self.s.invoice_grain_account_names))           # and Priced, which is an asset account
        on_income = inv["account_code"].isin(self.s.harvest_income_codes)
        inv = inv[on_stock | on_income].assign(_stock=on_stock)
        harvest_codes = set(self.s.harvest_income_codes)
        delivered_names = set(self.s.delivered_account_names)
        today_end = pd.Timestamp.today().normalize()

        def sold(crop, start, end):
            """Bushels and dollars invoiced in (start, end]; an invoice's bushels may sit on the income line, the grain-account
            lines or both, so per invoice the side with more bushels is counted."""
            win = inv[(inv["crop"] == crop) & (inv["date_posted"] > start) & (inv["date_posted"] < end + pd.Timedelta(days=1))] if crop else inv.iloc[0:0]
            per_side = win.groupby(["inv_guid", "_stock"])[["quantity", "amt"]].sum().reset_index()
            per_inv = per_side.sort_values("quantity", ascending=False).drop_duplicates("inv_guid")
            return per_inv["quantity"].sum(), per_inv["amt"].sum()

        def balance_of(names, crop, upto):
            part = stock_all[stock_all["account_name"].isin(names) & (stock_all["crop"] == crop) & (stock_all["post_date"] <= upto)]
            return part["qty"].sum()

        rows = []
        for (account_guid, crop, commodity), acct in stock.groupby(["account_guid", "crop", "commodity_guid"], dropna=False):
            gbids = bids[bids["commodity_guid"] == commodity].sort_values("date")
            latest_bid = gbids["cash"].iloc[-1] if len(gbids) else np.nan
            for y in range(year - years_back + 1, year + 1):
                year_end = pd.Timestamp(y, 12, 31, 23, 59, 59)
                balance = acct.loc[acct["post_date"] <= year_end, "qty"].sum()
                contracted = balance_of(self.s.contracted_account_names, crop, year_end)
                delivered_bal = balance_of(self.s.delivered_account_names, crop, year_end)
                priced = self._priced_unpaid_bushels(inv_all, crop, year_end)
                total = balance + contracted + delivered_bal + priced
                if max(abs(balance), abs(contracted), abs(delivered_bal), abs(priced)) < tolerance:
                    continue
                booked = acct.loc[acct["post_date"] <= year_end, "amt"].sum()
                running, status, adj, end, delivered = balance, "Still in storage", [], today_end, 0.0
                next_harvest = today_end
                settled = abs(balance) < tolerance                      # nothing in Harvested to zero (all of it is contracted, delivered or priced)
                if settled:
                    status = "Nothing left in Harvested"
                for _, r in acct[acct["post_date"] > year_end].iterrows():
                    from_harvest = r["src_code"] in harvest_codes
                    if r["qty"] > 0 and from_harvest and (settled or running > tolerance):       # a new harvest is being binned
                        next_harvest = r["post_date"]
                        if not settled:
                            status, end = "Next harvest started before it was zeroed", r["post_date"]
                        break
                    if settled:
                        continue
                    running += r["qty"]
                    if from_harvest:
                        adj.append(r)
                    elif r["src_name"] in delivered_names:
                        delivered -= r["qty"]                      # bushels moved out of Harvested into Delivered
                    if abs(running) < tolerance:
                        status, end, settled = "Zeroed", r["post_date"], True
                if status == "Nothing left in Harvested":
                    end = next_harvest
                adjustment = pd.DataFrame(adj)
                invoiced, invoiced_amt = sold(crop, year_end, end)
                avg_price = invoiced_amt / invoiced if invoiced else np.nan
                sale_bu, sale_amt = sold(crop, year_end, next_harvest)           # everything sold before the next harvest began
                bid = np.nan
                if len(gbids):
                    nearest = (gbids["date"] - pd.Timestamp(y, 12, 31)).abs().idxmin()
                    bid = gbids.loc[nearest, "cash"]
                sold_bu = min(max(total, 0.0), sale_bu)
                sale_price = sale_amt / sale_bu if sale_bu else np.nan
                unsold = max(total - sold_bu, 0.0)
                gain = np.nan
                if bid == bid and (sold_bu == 0 or sale_price == sale_price) and (unsold == 0 or latest_bid == latest_bid):
                    gain = round((sold_bu * (sale_price - bid) if sold_bu else 0.0) + (unsold * (latest_bid - bid) if unsold else 0.0), 2)
                rows.append({
                    "crop": crop or "Unassigned", "account": acct["account_name"].iloc[0], "year": y,
                    "estimate_bu": round(balance, 2), "contracted_bu": round(contracted, 2), "delivered_bal_bu": round(delivered_bal, 2),
                    "priced_bu": round(priced, 2), "total_bu": round(total, 2),
                    "booked_value": round(booked, 2), "bid": bid,
                    "estimate_value": round(balance * bid, 2) if bid == bid else np.nan,
                    "contracted_value": round(contracted * bid, 2) if bid == bid else np.nan,
                    "delivered_bal_value": round(delivered_bal * bid, 2) if bid == bid else np.nan,
                    "priced_value": round(priced * bid, 2) if bid == bid else np.nan,
                    "total_value": round(total * bid, 2) if bid == bid else np.nan,
                    "avg_price": round(avg_price, 4) if avg_price == avg_price else np.nan,
                    "value_at_avg": round(balance * avg_price, 2) if avg_price == avg_price else np.nan,
                    "actual_bu": round(delivered, 2), "invoiced_bu": round(invoiced, 2) if invoiced == invoiced else np.nan,
                    "adjusted_on": end.date() if status == "Zeroed" else None,
                    "adjustment_bu": round(adjustment["qty"].sum(), 2) if len(adjustment) else 0.0,
                    "adjustment_amt": round(adjustment["amt"].sum(), 2) if len(adjustment) else 0.0,
                    "status": status,
                    "sold_bu": round(sold_bu, 2), "sale_price": round(sale_price, 4) if sale_price == sale_price else np.nan,
                    "unsold_bu": round(unsold, 2), "latest_bid": latest_bid, "gain_loss": gain,
                })
        cols = ["crop", "account", "year", "estimate_bu", "contracted_bu", "delivered_bal_bu", "priced_bu", "total_bu", "booked_value", "bid",
                "estimate_value", "contracted_value", "delivered_bal_value", "priced_value", "total_value", "avg_price", "value_at_avg",
                "actual_bu", "invoiced_bu", "adjusted_on", "adjustment_bu", "adjustment_amt", "status",
                "sold_bu", "sale_price", "unsold_bu", "latest_bid", "gain_loss"]
        out = pd.DataFrame(rows, columns=cols)
        out["difference_bu"] = (out["actual_bu"] - out["estimate_bu"]).round(2)          # delivered minus estimated
        out["estimate_pct_of_actual"] = (out["estimate_bu"] / out["actual_bu"].replace(0, np.nan) * 100).round(1)
        return out.sort_values(["crop", "year"]).reset_index(drop=True)

    def production_by_field(self, year: int) -> pd.DataFrame:
        """Bushels, acres and yield for each field and crop, merged by the field's NAME.

        A field split between two landowners can be set up as two field jobs with the same name (or one job billed by two owners).
        Either way it is one field: acres and bushels are added up across the jobs and the yield is worked out from the totals,
        so it never appears twice or has its bushels spread over only some of its acres. Fields with no harvest yet are left out.
        """
        fp = self.field_production(year)
        fp = fp[fp["total_bushels"] > 0]
        return fp[["crop", "operation", "total_bushels", "acres", "bu_per_acre"]].sort_values(["crop", "operation"]).reset_index(drop=True)

    def lease_terms(self, year: int) -> tuple[pd.DataFrame, list[str]]:
        """Flexible-lease terms parsed from the TOML in each landowner's vendor notes.

            [Vendor_Details]
            Receive_1099 = true
            Min = 150        # lowest total rent per acre (optional)
            Max = 250        # highest total rent per acre (optional)
            Corn = 33        # percent of crop revenue, one line per crop
            Soybeans = 33
        """
        section = self.s.lease_terms_section
        rows, warnings = [], []
        pairs = self.invoices(year)[["operation_id", "org_notes"]].dropna().drop_duplicates()
        for op_id, notes in pairs.itertuples(index=False):
            if section not in str(notes):
                continue
            try:
                block = tomllib.loads(str(notes)).get(section)
            except tomllib.TOMLDecodeError:
                warnings.append(f"Lease terms for field {op_id} could not be read (the vendor notes are not valid TOML).")
                continue
            if not isinstance(block, dict):
                continue
            for crop, pct in block.items():
                if crop not in self.s.lease_reserved_keys and isinstance(pct, (int, float)) and not isinstance(pct, bool):
                    rows.append({"operation_id": op_id, "crop": crop, "percentage": float(pct),
                                 "rent_min": block.get("Min"), "rent_max": block.get("Max")})
        terms = pd.DataFrame(rows, columns=["operation_id", "crop", "percentage", "rent_min", "rent_max"])
        for col in ("rent_min", "rent_max"):
            terms[col] = pd.to_numeric(terms[col], errors="coerce")
        return terms, warnings

    def landowners(self) -> list[str]:
        """Vendors whose notes contain lease terms."""
        df = self.db.df("SELECT name FROM vendors WHERE notes LIKE :pat ORDER BY name",
                        {"pat": f"%{self.s.lease_terms_section}%"})
        return df["name"].tolist()

    def _lease_frame(self, year: int) -> tuple[pd.DataFrame, list[tuple[str | None, str]]]:
        """Every lease row with all intermediate numbers, plus warnings tagged with the landowner
        they concern (None = not specific to one landowner)."""
        terms, term_warnings = self.lease_terms(year)
        warnings: list[tuple[str | None, str]] = [(None, w) for w in term_warnings]
        keys = ["crop", "operation", "operation_id"]
        df = self.rented_acres(year).merge(
            self.production(year)[keys + ["total_bushels", "bu_per_acre"]], on=keys, how="left")

        bids = self.commodity_bids(year, how="mean")
        def price_for(crop: str) -> float:
            hit = bids[bids["crop"].str.contains(crop, case=False, regex=False)]
            return float(hit["cash"].mean()) if len(hit) else np.nan
        df["price"] = df["crop"].map({c: price_for(c) for c in df["crop"].unique()})

        df = df.merge(terms, on=["operation_id", "crop"], how="inner")
        base_total = df["base_rent"] * df["acres"]
        df["rev_pct"] = df["percentage"] / 100
        df["revenue"] = (df["bu_per_acre"] * df["price"]).round(2)
        df["capped_total"] = (df["rent_max"] * df["acres"]).round(2)
        df["capped_bonus"] = (df["capped_total"] - base_total).round(2)                 # most the bonus can be
        df["floored_bonus"] = (df["rent_min"] * df["acres"] - base_total).round(2)      # least (negative if Min < base)
        df["raw_bonus"] = (df["revenue"] * df["acres"] * df["rev_pct"] - base_total).round(2)
        lower = df["floored_bonus"].fillna(-np.inf)
        upper = df["capped_bonus"].fillna(np.inf)
        df["bonus"] = np.minimum(np.maximum(df["raw_bonus"], lower), upper)             # NaN raw stays NaN
        df["adj_rent"] = ((df["bonus"] + df["amt"]) / df["acres"]).round(2)
        df["theoretical_rent"] = ((df["raw_bonus"] + df["amt"]) / df["acres"]).round(2)
        df["price"] = df["price"].round(2)

        for _, r in df[df["bonus"].isna()].iterrows():
            why = "no bid price recorded for the year" if pd.isna(r["price"]) else "no harvest recorded yet"
            warnings.append((r["org_name"], f"{r['operation']} ({r['crop']}): bonus not calculated, {why}."))
        for _, r in df[df["rent_min"] > df["rent_max"]].iterrows():
            warnings.append((r["org_name"], f"{r['operation']} ({r['crop']}): Min ({r['rent_min']:,.2f}) is above "
                                            f"Max ({r['rent_max']:,.2f}) in the lease terms; Max wins."))
        return df, warnings

    def flexible_lease(self, year: int) -> tuple[pd.DataFrame, list[str]]:
        """Bonus rent per field under the lease terms, plus the theoretical numbers.

        Raw Bonus / Theoretical Rent ignore Min and Max entirely (can be negative or huge).
        Bonus / Adjusted Rent are what the lease actually pays: the raw bonus held between
        the Min and Max total rent per acre (either may be absent, meaning no limit).
        Rows with no bid price or no harvest yet get blanks, never an estimate.
        """
        df, warnings = self._lease_frame(year)
        out = df.rename(columns={
            "operation": "Field", "org_name": "Owner", "crop": "Crop", "acres": "Acres", "base_rent": "Base Rent",
            "total_bushels": "Total Bushels", "bu_per_acre": "Bu/Acre", "price": "Price",
            "rent_min": "Rent Min", "rent_max": "Rent Max", "rev_pct": "Revenue %", "revenue": "Revenue",
            "capped_total": "Capped Total", "capped_bonus": "Capped Bonus", "floored_bonus": "Floored Bonus",
            "raw_bonus": "Raw Bonus", "bonus": "Bonus", "adj_rent": "Adjusted Rent",
            "theoretical_rent": "Theoretical Rent",
        })
        cols = ["Field", "Owner", "Crop", "Acres", "Base Rent", "Total Bushels", "Bu/Acre", "Price",
                "Rent Min", "Rent Max", "Revenue %", "Revenue", "Capped Total", "Floored Bonus", "Capped Bonus",
                "Raw Bonus", "Bonus", "Adjusted Rent", "Theoretical Rent"]
        return out[cols].copy(), [text for _, text in warnings]

    def lease_invoice_plan(self, year: int, bill_date=None, owner: str | None = None, include_credits: bool = False,
                           include_billed: bool = False):
        """Plan draft bonus bills for the year's flexible leases (see ledger.lease_invoices). Reads only; returns the plan."""
        from datetime import date as _date
        from ledger import lease_invoices as li
        df, _warnings = self._lease_frame(year)
        rows = df[["org_name", "operation", "operation_id", "crop", "acres", "base_rent", "bonus"]]
        inv = self._invoices_with_crop(year)
        rent = inv["account_code"].isin(self.s.lease_rent_codes) & (inv["inv_type"] == "BILL")
        base = rent & (inv["quantity_type"] == self.s.lease_base_action)
        tmpl = inv[base][["org_name", "operation_id", "crop", "inv_guid", "entry_guid", "date_posted"]].rename(columns={"date_posted": "when"})
        if not tmpl.empty:
            frag, params = in_clause(tmpl["inv_guid"].unique().tolist(), "g")
            meta = self.db.df(f"SELECT guid AS inv_guid, owner_guid, billto_guid FROM invoices WHERE guid IN {frag}", params)
            tmpl = tmpl.merge(meta, on="inv_guid", how="left")
        else:
            tmpl["owner_guid"] = tmpl["billto_guid"] = None
        existing = inv[rent & ~base][["org_name", "operation_id", "crop", "amt"]]
        ids = set(self.db.df("SELECT id FROM invoices")["id"].dropna().astype(str))
        icols = self.db.df("PRAGMA table_info(invoices)")["name"].tolist()
        ecols = self.db.df("PRAGMA table_info(entries)")["name"].tolist()
        return li.plan(rows, tmpl, existing, ids, icols, ecols, year, bill_date or _date.today(), owner=owner,
                       include_credits=include_credits, include_billed=include_billed, entry_action=self.s.lease_bonus_action,
                       base_action=self.s.lease_base_action)

    STATEMENT_COLUMNS = ["Owner", "Field", "Crop", "Acres", "Base Rent / Acre", "Base Rent Paid", "Bu/Acre",
                         "Avg Price", "Revenue / Acre", "Revenue Share %", "Rent Min", "Rent Max", "Bonus",
                         "Adjusted Rent / Acre", "Total Rent"]

    def lease_statements(self, year: int, owner: str | None = None) -> tuple[pd.DataFrame, list[tuple[str | None, str]]]:
        """What a landowner is shown: terms and results per the lease, no theoretical figures.

        owner=None returns every landowner (Owner column included). Warnings come back tagged with
        the landowner they concern so a statement can carry only its own notes.
        """
        df, warnings = self._lease_frame(year)
        if owner is not None:
            df = df[df["org_name"] == owner]
            warnings = [(o, t) for o, t in warnings if o == owner]
        out = pd.DataFrame({
            "Owner": df["org_name"], "Field": df["operation"], "Crop": df["crop"], "Acres": df["acres"],
            "Base Rent / Acre": df["base_rent"], "Base Rent Paid": df["amt"], "Bu/Acre": df["bu_per_acre"],
            "Avg Price": df["price"], "Revenue / Acre": df["revenue"], "Revenue Share %": df["percentage"],
            "Rent Min": df["rent_min"], "Rent Max": df["rent_max"], "Bonus": df["bonus"],
            "Adjusted Rent / Acre": df["adj_rent"], "Total Rent": df["amt"] + df["bonus"],
        })
        return out.sort_values(["Owner", "Field", "Crop"]).reset_index(drop=True)[self.STATEMENT_COLUMNS], warnings

    def crop_values(self, year: int, crops) -> pd.DataFrame:
        """Elevator bid prices recorded during `year` for the given crops (long form for charting).

        Series names carry the year's average so a chart legend says it too.
        """
        bids = self.commodity_bids(year, how=None)
        frames = []
        for crop in dict.fromkeys(crops):
            hit = bids[bids["crop"].str.contains(crop, case=False, regex=False)]
            if hit.empty:
                continue
            average = float(np.round(hit["cash"].mean(), 2))     # same rounding as the "Avg Price" column
            frames.append(pd.DataFrame({"date": hit["date"].dt.normalize(), "price": hit["cash"].values,
                                        "series": f"{crop} (average {money(average)})"}))
        if not frames:
            return pd.DataFrame(columns=["date", "price", "series"])
        return pd.concat(frames).sort_values(["series", "date"]).reset_index(drop=True)

    # ----------------------------------------------------------- health check
    def sanity_check(self, year: int) -> tuple[bool, pd.DataFrame]:
        """Does cash-basis activity reconcile to the cash balances in the book?"""
        all_tx = self.all_cash_transactions(year)
        farm = self.farm_cash_transactions(year)
        net_cash_flow = round(farm["amt"].sum(), 2)
        years = all_tx["post_date"].dt.year
        upto, prior = years <= year, years < year
        src = all_tx["src_type"].astype("string")
        cash_m = src.str.match("(BANK)|(CREDIT)|(CASH)", na=False)
        ar_m, ap_m = src.str.match("RECEIVABLE", na=False), src.str.match("PAYABLE", na=False)

        ending_cash = round(all_tx.loc[cash_m & upto, "amt"].sum(), 2)
        ending_ap = round(all_tx.loc[ap_m & upto, "amt"].sum(), 2)
        ending_ar = round(all_tx.loc[ar_m & upto, "amt"].sum(), 2)
        prior_cash = round(all_tx.loc[cash_m & prior, "amt"].sum(), 2)
        prior_ar_ap = round(all_tx.loc[(ar_m | ap_m) & prior, "amt"].sum(), 2)
        net_ar_ap = round(ending_ap + ending_ar, 2)
        expected = round(net_cash_flow + prior_ar_ap + prior_cash - net_ar_ap, 2)
        difference = round(expected - ending_cash, 2)
        rows = [
            (f"{year - 1} ending cash balance", prior_cash),
            (f"{year - 1} ending A/R + A/P balance", prior_ar_ap),
            (f"{year} net cash inflows/outflows", net_cash_flow),
            (f"{year} ending A/R + A/P balance", net_ar_ap),
            (f"{year} expected ending cash", expected),
            (f"{year} ending cash per books", ending_cash),
            ("Difference", difference),
        ]
        return abs(difference) < 0.005, pd.DataFrame(rows, columns=["Check", "Amount"])
