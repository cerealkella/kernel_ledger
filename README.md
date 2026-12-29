# Kernel Ledger

A farm dashboard for GnuCash books. Streamlit site with a public blog and about page, plus a sign-in-only reporting dashboard that reads your GnuCash books and exports PDFs.


## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python make_password_hash.py                       # prints a hash for your password
cp .streamlit/secrets.toml.example .streamlit/secrets.toml
# edit secrets.toml: paste the hash, set books.business_path, valuation, discounts
streamlit run app.py
```

Your GnuCash file must be in **SQLite** format (File > Save As > "sqlite3"). The dashboard opens it read-only, so it can never change your books.

## Check the port on your own machine

```bash
python tests/run_tests.py /path/to/ALL_ACCOUNTS_W_PARENTS.csv   # synthetic transactions; never touches your real books
```

The tests compare the new single-query transaction fetch against your original per-account loop, and check the account-tree logic against your `ALL_ACCOUNTS_W_PARENTS.csv`.

## If a sample-data report still shows up

Early versions shipped `reports/examples.py` with made-up data (including an "Expense breakdown" on sample figures). It is no longer part of the project, but extracting a new zip over an old folder does not delete old files. If you still see sample reports, delete `reports/examples.py` (and its `__pycache__` entry). The real **Expense breakdown** and **Income breakdown** live in `reports/gnucash.py`, and a test fails if any report comes from anywhere else.

## Expense and income breakdown

Pick a date range and (optionally) which categories to include. You get totals by category with each one's share, the same categories split by crop (General means not tied to Corn or Soybeans, taken from where the account sits in your chart of accounts), a bar chart of the largest categories, and a month-by-month line graph. Expenses are shown as amounts spent (positive). Both reports use the same code, so they always mirror each other.

## Balance sheet details

*Account balances* lists the accounts you hold (equipment, bank accounts, loans, grain bins) with their year-end balance, grouped like the summary, with a total for each category that matches the summary. Liabilities are negative. Zero-balance accounts are left out. Scheduled-transaction templates (GnuCash keeps them under a hidden "Template Root") are ignored everywhere because they are not real money.

## Data checks

Two reports under **Data checks** help you trust the numbers.

**Excluded transactions** lists everything the cash-basis reports leave out, grouped by the reason: transfers between cash accounts, payments that settle invoices and bills, harvest income posted to grain inventory, journal entries that touch no cash account (depreciation, opening balances), grain inventory deductions, scheduled-transaction templates, and entries with an unreadable date. A summary table explains each reason, and the report shows that the rows kept plus the first three reasons equal every cash-basis row in the year, so nothing disappears without a stated reason.

**Data validation** (owner-only, because it names vendors and landowners) runs these checks and sorts the worst first. *Fail* means a report is almost certainly wrong, *Review* means something looks off, *Info* is worth knowing:

- Cash reconciles to the books, and the reports agree with each other
- Each entry is counted once (see below)
- Every transaction balances; nothing is parked in Imbalance or Orphan accounts
- Every posting date is readable (an unreadable date drops a transaction out of every year) and plausible
- Every invoice and bill is posted (unposted ones appear in no report)
- Income and expense accounts have codes; no likely duplicate entries
- Year-end balances have the expected sign; grain on hand is not negative
- Lease setup is complete: terms, rent bills, harvest and prices all line up
- 1099 vendors have an address
- Entries outside the cash-basis reports, and scheduled-transaction templates (information)

Each check runs on its own, so one that cannot run is reported and never hides the others. Every check is exercised by a test that deliberately breaks a copy of the books.

### "Each entry is counted once"

The original `gnucash_business_reports` cash-basis code listed each income or expense line once for every cash-type account in its transaction. A sale deposited partly to checking and partly to a card, or part cash and part on account, counted that line twice in income and expense totals. Kernel Ledger counts every line exactly once. The repeats are not hidden: they are listed under *Repeated lines (counted once)* in **Excluded transactions**, and the **Each entry is counted once** check lists the affected transactions so you can see which entries this touched. If your books have no such transactions, nothing changes.

How it is verified: a test adds up the non-cash splits of every cash transaction straight from the database, with no report logic, and requires the cash-basis net flow to match to the cent for several years. The cash reconciliation then ties out exactly, apart from cash activity posted straight to harvest-income accounts (301c and 303b). Those are left out of cash-basis income on purpose, and the reconciliation check now names the amount and sends you to the Excluded transactions list.

## Graphs

Most reports now draw graphs on screen and in the PDF. Trend reports use line graphs (one line per category, years or months along the bottom); summaries use bar charts. To add one to your own report:

```python
from reports import ChartSpec, LineChart, ReportResult

ReportResult(
    tables={"Feed": df},
    charts=[ChartSpec("Feed", x="Month", y=["Amount"], kind="bar", title="Feed by month",
                      top_n=12, absolute=True)],          # 12 largest bars, as magnitudes
    line_charts=[LineChart("Prices", long_df, x="month", y="value", series="series", x_kind="category")],
)
```

`ChartSpec` draws from one of the report's own tables (rows labelled "Total" are skipped; `where=("Type", "EXPENSE")` filters). `LineChart` takes a long-form table with one row per point.

## Trend bars and click-through (Summary by account, Summary by finpack category)

Both reports have a **Trend** column: one small bar per year (oldest first, the chosen year last), like the
great_tables bars in the old reports. Positive years (income) are green and rise above a line; negative years
(expenses) are red and hang below it; years with nothing are grey. Choose how many years with *Years in trend* (default 4). Bars are scaled to
each row's own largest year, so they show the shape of the trend, not the size; exact figures are in the
**Amounts by year** tab. In PDFs the bars are drawn in the table and the chosen year is the dark bar.

On screen, **click a row** to open a panel under the table with a bar chart of that row's amount by year and
every transaction behind it for the chosen year (with a CSV download). The detail adds up to the row's amount.
CSV downloads of the summary leave out the Trend column.

## Grain invoices

*Grain > Grain invoices* lists the contracts invoiced to the elevator on your grain accounts (the 133/134 prefixes
in your settings): contract date, delivery start and end, contract ID, crop, elevator, bushels, price, amount,
deductions (the non-grain lines on the same invoice), amount received (payments and lot links applied to the
invoice) and balance due. A contract is Fulfilled when those net to within $0.02. Contracts with no delivery end
date are kept. Totals per crop, open contracts and balance due are at the top.

## Depreciation

GnuCash has no good place for a depreciation schedule, so Kernel Ledger keeps assets in **its own small SQLite
file** (`[depreciation] db_path` in your secrets; created on first use with owner-only permissions, never inside your
books, kept out of git). The dashboard still never writes to GnuCash. Only the owner sees the **Depreciation** page.

* **Add or edit** assets with a live preview of the schedule before you save. Each asset has cost, date placed in
  service, business-use %, method, class or life, convention, Section 179, bonus %, salvage, an optional link to
  a GnuCash account (156x/157x by default), a category, and sale details.
* **Methods:** MACRS 200% and 150% (3/5/7/10/15/20-year; half-year or mid-quarter), straight line (book, with
  salvage), buildings (27.5 or 39 years, mid-month), fully expensed (Section 179), and already fully depreciated. The MACRS rates are
  computed the way the IRS tables are built and are tested against them (the 7-year table can differ by a cent
  in a year because the IRS rounds each year). Bonus is a percentage you enter per asset, because the rate depends on
  the property and the law at the time.
* **Import from GnuCash** lists accounts with codes starting 156 through 162 (change `account_prefixes` in the
  secrets) that are not on the schedule yet. Click one and add it. Each starts as **already fully depreciated**
  (no deductions, nothing remaining), so adding it changes no report numbers until you switch its method.
  The editor pre-fills the cost from the account's book balance, the placed-in-service date from the account's
  first transaction, and the category from its parent account (for example "Titled Vehicles"). All three can be
  changed before you add it. Past-year deductions are not reconstructed for fully depreciated assets.
* **Depreciation schedule** report (owner): each asset's deduction, accumulated depreciation and remaining basis for
  the year, totals by category, a forecast with a graph, gains and losses on sales, and **Register vs books**, which
  compares each linked account's balance in GnuCash with the register's cost. It also applies the 40% fourth-quarter test and
  flags assets that should (or need not) use mid-quarter.
* **Executive summary** runs from income and expenses to **taxable income**: operating income, plus **income from assets sold**
  (sale proceeds less the asset's adjusted basis, i.e. cost less depreciation taken, so fully depreciated assets count at their
  full sale price), less depreciation split into **carried over** (this year's depreciation on assets placed in service in
  earlier years) and **new** (Section 179, bonus and regular on assets placed in service this year). Two information tables
  follow and are not part of taxable income. **Capital purchases and sales** shows new assets purchased, sale proceeds, adjusted
  basis, the gain or loss, and compares the register with the cash that moved through your equipment accounts, flagging a
  difference (usually a purchase or sale missing from the register). **Assets and liabilities (information only)** shows net
  assets acquired and net liabilities taken on (borrowed less repaid) for the year. Assets placed in service this year but still
  marked already fully depreciated are flagged, since they take no depreciation.
* Every add, change and delete is written to a change log in the register and to the audit log.
* Back the file up with your other data. Disposals follow the convention for the year of sale. This is a working
  schedule, not tax advice: check it against your return and with your preparer.

## Tidying account codes (tools/normalize_codes.py)

Keeps each 3-digit base and gives every equipment account a numbered suffix, so `156f`, `156gg` and two different `156p`
accounts become `156-01`, `156-02`, `156-03`, `156-04`. Oldest first transaction gets the lowest number.

    python tools/normalize_codes.py /path/to/business.gnucash --out ~/code-plan      # default bases 156 through 162

It opens the book read-only and writes `code_mapping.csv` (review this), `skipped.csv`, `apply_codes.sql`, `undo_codes.sql` and
`update_register.sql`. To apply: close GnuCash, copy the `.gnucash` file, run `sqlite3 copy.gnucash < apply_codes.sql`, open the
copy in GnuCash, check it, then switch to it. Each UPDATE only runs if the account still has its old code, and `undo_codes.sql`
puts everything back. `update_register.sql` refreshes the code shown beside linked assets in the depreciation register
(the link itself is by GUID, so nothing breaks if you skip it).

### Asset jobs (cost of ownership)

If each asset also has a job (Job ID = account code) so repairs can be invoiced to it, the same run plans the jobs:

* `apply_jobs.sql` renames each asset's job to the new code, and creates a job (ID = code, name = account name, active) for any
  equipment account that has none. Accounts that share an old code (two `156p`s) are told apart by the job's name; a job whose
  ID matches no code is matched by name and flagged. A job is never matched to two accounts.
* New jobs get the owner your existing asset jobs have. If those disagree, or none exist, the tool stops and asks for
  `--owner customer:ID` or `--owner vendor:ID`. Other options: `--no-new-jobs`, `--no-jobs`.
* `jobs_review.csv` lists every loose match, every decision it would not make for you, and jobs that look like equipment codes but belong to no account.
* Run `apply_jobs.sql` on the same copy as `apply_codes.sql`, in either order. Each statement checks first, so repeating it does nothing.
  `undo_jobs.sql` renames back and removes the jobs it created, unless something has been invoiced to them.
* Invoices stay attached to their jobs (they link by GUID), but reports and screens will show the new Job ID.

Left alone on purpose: bare-base parents (156, 158 ...), every income and expense account (the crop letters in 301c, 303b,
424b/c, and the harvest and lease logic depend on them), grain (133/134), prepaid, stock (167) and the 9xx non-farm accounts. The tool refuses to
run if a change would touch a code in your report settings. Run it again later and it numbers only the new accounts, continuing
after the highest. Reports total the same before and after; this is tested.

## Cash transactions with subtotals

**Cash-basis reports > Farm cash transactions with subtotals** lists the same transactions as *Farm cash transactions* (which is unchanged), grouped Category > Account, with a subtotal under every account and a total under every category: assets, liabilities, income, expenses, and non-farm expenses (plus equity or other if any appear). A short table of the category totals and a bar chart come first. Money in is positive, money out is negative.

## Number formatting

Dollar amounts always show two decimals with a $ sign and thousands separators, on screen, in PDFs, and (two decimals) in CSV downloads. A column counts as dollars if it is a decimal column whose name doesn't look like a quantity or percentage; a report can also list its dollar columns explicitly with `ReportResult(money_columns=(...))`. Logic lives in `core/formatting.py`.

## Flexible leases

Terms are read from the TOML block in each landowner's vendor notes in GnuCash:

```toml
[Vendor_Details]
Receive_1099 = true
Min = 150        # lowest total rent per acre (optional)
Max = 250        # highest total rent per acre (optional)
Corn = 33        # percent of crop revenue, one line per crop
Soybeans = 33
```

Base rent comes from bill entries of type `Project` on the rent accounts; yields come from harvest invoices; prices are the average of that year's bids.

The report shows two views side by side:

- **Per the lease:** `Bonus` and `Adjusted Rent`, with the revenue-share bonus held between Min and Max. A Min below base rent allows a negative bonus.
- **Theoretical:** `Raw Bonus` and `Theoretical Rent`, ignoring Min and Max, so you can see how negative or how high the formula would go.

A missing Min or Max means no limit on that side. Rows missing a price or harvest show a blank bonus and a note, never an estimate.

## Landowner statements

**Land and leases > Landowner lease statement** produces the copy you send to a landowner: their fields, the lease terms, bonus and total rent, and a line graph of the elevator bid prices for their crops through the year. It never includes theoretical figures, other landowners, or internal warnings.

- Pick one landowner for a single PDF, or "All landowners" to get a ZIP with one PDF per landowner (the main PDF button then holds everyone, as an internal copy).
- A field with no harvest or no price yet shows a blank bonus and a note on that landowner's statement.
- The wording at the top of each statement is `_statement_section()` in `reports/gnucash.py`.

## Roles

Users in `secrets.toml` have `role = "owner"` or anything else (treated as staff). Owner-only reports (1099, W-2, corporation value, personal books) are hidden from staff entirely.

## What changed from gnucash_business_reports

- `pd_db_wrangler` and SQLAlchemy are gone: `core/gnucash_db.py` uses plain `sqlite3`, read-only, with bound parameters only.
- No files are written to disk (the old code left CSV/Excel copies of your data in the data and export folders).
- The reporting year is an argument, not mutable state, so many browser sessions can share one `Books` object safely.
- Account-code rules (301c, 133/134, 146/147, 9xx) live in `[farm]` settings instead of the code.
- Deliberate fixes: cash-basis lines in a transaction with more than one cash account are counted once (they were counted once per cash account); 1099 and W-2 grouping no longer silently drops rows whose address line 2 or 3 is empty; grain prices use the latest bid through the end of the chosen year (identical whenever the old code found a bid that year).
- Not ported yet: depreciation, grain invoices, Joplin note links, elevator-load import and everything that writes to the book. Writes should stay in a separate command-line tool, never in the web app.

## Hosting: choosing how exposed to be

1. **Your own computer only** (`streamlit run app.py`, open `localhost`). Nothing is exposed. Simplest and safest.
2. **Your computer or a home server, reached privately.** Run it where the books already are and reach it from your phone or laptop through a private network such as Tailscale or WireGuard. The site is never on the public internet, and the login is a second layer. This is the setup I'd recommend first.
3. **A public server with a data snapshot.** Keep the live books at home. On a schedule, copy a read-only snapshot of the business book (not the personal one) to the server. If you do this: HTTPS only (a reverse proxy such as Caddy), encrypted disk, no personal books, strongly consider leaving 1099/W-2 reports unavailable or owner-only behind two-factor sign-in (for example `st.login()` with Google or Microsoft in place of the password form), and keep the server patched.
4. **Streamlit Community Cloud or similar shared hosting.** Not recommended for financial data. Your books would have to be uploaded to a third party.

With options 3 and 4, the login in this project protects the pages, but it has no two-factor sign-in and keeps you signed in only until the tab closes. Treat it as one layer, not the only one.

## Adding your own reports

Every `.py` file in `reports/` is loaded automatically. Register a function and it appears in the dashboard:

```python
from reports import register, Param, ReportResult, ChartSpec

@register("Feed costs", category="Expenses",
          description="Feed spend by month.",
          params=[Param("period", "Period", "date_range")])
def feed_costs(period):
    start, end = period                      # date_range arrives as (start, end)
    df = my_feed_dataframe                   # your existing DataFrame
    df = df[(df.date >= str(start)) & (df.date <= str(end))]
    return df                                # that's all that's required
```

Returning a plain DataFrame (or a `{"Name": df, ...}` dict) is enough. For more, return a `ReportResult` with `metrics` (the headline numbers), a `chart` (`ChartSpec`), and `notes`. Param kinds: `date_range`, `select`, `multiselect`, `number`, `text`, `checkbox`.

Tips:
- A row whose first cell is "Total" is bolded in PDFs and left out of charts.
- Chart x-labels sort alphabetically, so use `2026-01` rather than `Jan`.
- Tables over 2,000 rows are cut off in the PDF (the CSV download has everything).

## Exporting

Each run gets a **Download PDF** button and a **Download CSV** per table. The **Export a report pack** tab merges every report you've run this session into one PDF with a contents page.

## Security notes

- Passwords are stored only as PBKDF2 hashes. Never commit `secrets.toml` (it's in `.gitignore`).
- Failed logins are throttled per browser session. Sign-in lasts until the tab is refreshed or closed.
- Serve the site over HTTPS (Streamlit Community Cloud and most hosts do this by default).
- Report data is held in memory per signed-in session. If your source data is sensitive, keep it out of the public repo and load it from a private location.
- If you later want Google/Microsoft sign-in or stay-logged-in cookies, Streamlit's built-in `st.login()` (OIDC) can replace `core/auth.py`.


### How equipment sales are booked

In your books a sale is a negative entry in the asset's account (against cash), with the leftover balance written off through a non-cash
"market depreciation" expense (account 590 by default; change `market_depreciation_codes` under `[depreciation]`). That entry is a
write-off, not a real expense, so Kernel Ledger leaves it out of expenses and operating income (it is listed under *Excluded transactions*
as "Market depreciation on sold equipment"). Income from assets sold comes from the register's sale price, and the executive summary adds a
*Sales: books against register* table that compares each sale found in the books with the register, flagging a sale that has not been marked
sold, a price that differs, or a register sale with no proceeds in the books.

A sale is found in the books as money received into an equipment account (156 through 162): cash in, the asset credited. Each one counts as
income from assets sold even when the register has not been marked sold. If the asset is linked in the register, its adjusted basis is
used (the register is not changed); if no register asset is linked, the whole amount counts, because there is no basis to subtract.


### W-2 wages and withholding (employee vouchers)

The *W-2 wages and withholding* report (owner only) reads the quarterly invoices lodged against each employee (GnuCash employee vouchers).
It shows, for the year:

* **W-2 totals by employee**: wages, each kind of withholding, total withheld and net pay, with the employee's address.
* **Withholding by quarter**, **Employee payments** (every payment made on a voucher), and **Vouchers** (wages, withheld, net pay,
  amount payable, paid, balance and status for each).
* **Labor deposits**: everything booked to the federal and state deposit accounts (510 and 511 by default), with subtotals, and a comparison
  with what was withheld.
* **How voucher lines were read**: the category given to every kind of line, so a wrong rule is easy to see.

Each line is classed by its account code, account name and description (Social Security, Medicare, FICA, federal, state, other deductions,
wages). A line that matches nothing is shown as *Unclassified*, never dropped. Change the rules under `[payroll] rules` in `secrets.toml`.
Withholding is shown as a positive amount however it was entered. **Count wages by** chooses the voucher's posting date or the date
it was paid (a W-2 reports wages in the year they are paid). Draft vouchers are not counted. The older transaction-based version is kept as
*W-2 wages (journal entries)* for years before you used vouchers.

**Deposits invoiced to the IRS.** Since 2025 federal deposits are vendor bills to the IRS, with lines against each employee's payroll accounts
(542, 542s, 542m, 545s ...). The report counts every posted bill from a vendor matching `deposit_vendors` (the IRS by default), whether
the bill belongs to the vendor or to one of its jobs, when the line is booked to an account starting with one of the payroll `account_prefixes`
(54). It groups them by employee, taken from the `Payroll - Name` account, and splits them into Social Security, Medicare and federal income
tax, in the *Labor deposits* and *IRS deposits by employee* tables. Deposits booked to the old catch-all accounts (510, 511) are still listed,
each counted once. Lines on an IRS bill that go to any other account (a penalty, say) are listed in a note and not counted. Draft bills,
bills from other vendors and bills from other years are left out.

### Per-acre tab on the expense and income breakdowns

Both breakdown reports have a **Per acre by crop** tab beside *By crop*, plus an **Acres used** table. Each crop's column is its cost divided by that
crop's acres, counted exactly as the flexible cash rent counts them (the base-rent entries on the landowner bills, summed over every year the
period touches). General (costs not tied to one crop) and Total are divided by all acres. A crop with no acres shows a blank. Acres are a full year's,
so a year-to-date period understates the full-season cost per acre.

### Bonus-rent bills for the flexible leases (a script you run)

The *Flexible lease calculator* report (owner only) lists **Bonus bills to create in GnuCash** and offers a ZIP with a script that creates them.
The same plan is available from the command line:

    python tools/lease_invoices.py business.gnucash --year 2026 --out lease-bills --date 2026-12-31

* One **draft** (unposted) bill per landowner and field, with one line per crop, numbered `YYYY-BONUS-<field id>-<owner>`.
* Each bill and line is **copied from that landowner's own base-rent bill** for the field, so the owner, field job, currency, terms, rent
  account and tax settings are the ones you already use. Only the number, date, description, type and amount change. The bonus line is type
  `Hours` (set `bonus_entry_type` under `[lease]`), never `Project`, so the reports still count it as bonus and not as base rent.
* Not billed, and listed with the reason: a bonus that could not be calculated, a zero bonus, a **negative bonus** (a credit; add `--credits` to
  include it), a field with no base-rent bill to copy, and a field and crop that already has non-base rent on a posted bill this year
  (`--include-billed` to bill anyway).
* **Nothing is posted and this app never changes your book.** Close GnuCash, run `apply_lease_invoices.sql` on a COPY of the book
  (`sqlite3 copy.gnucash < apply_lease_invoices.sql`), open the copy, check the drafts (Business > Vendor > Find Bill), and post them in GnuCash,
  which then makes the transaction and due date itself. Running the script twice adds nothing. `undo_lease_invoices.sql` removes the drafts, and
  leaves any bill you have already posted.

### Settings that take effect, and settings that do nothing

Edits to `secrets.toml` now take effect on the next page load, with no server restart. Every optional setting must sit under its own `[table]`
heading (for example `bonus_entry_type` under `[lease]`). A setting in the wrong table, at the top of the file, or misspelt is ignored by TOML
without an error, so the flexible-lease and W-2 reports now say "Settings with no effect" and name it. The bonus bill line type
(`bonus_entry_type`) defaults to `Hours`.

### Leaving tables out of the PDF

A report with more than one table shows a **Tables in the PDF** box above the download button. Take a table out (for example *Rented acres* on
Acres and production) and it, plus any chart drawn from it, is left out of the PDF. Everything stays on the page and in the CSV downloads.
The report pack uses the same choice. Headline numbers stay in the PDF. Reports with their own PDF layout (landowner statements, grain invoices) ignore the box.

### Acres and production: split fields

*Production by field* now merges by crop and field name, so a field with two landowners (or two job records with the same name) is one row:
acres and bushels are added first and bushels per acre is worked out from the totals. The flexible lease calculator still pairs production to
acres by job id, so a field set up as two jobs with harvest posted on only one will show a wrong bu/acre there.

## Grain carryover (Land and leases)

Tells you how many bushels you carry into the next year without taking the profit, and (with the **Show values** box ticked) what that is worth and
what waiting has gained or lost. Bushels first; values only appear when you tick the box.

**Bushels carried over** (per crop, per year-end): *In Harvested* (the account balance, your yield-monitor estimate), *Contracted* (the Contracted
account balance), *Delivered, payment deferred* (the Delivered account balance), and *Priced, unpaid* (bushels on invoice lines to the Priced account,
posted by Dec 31 and still unpaid that day; payments are dated, so a part-paid invoice counts only its unpaid share). The total adds the four. Grain
sitting in two buckets (delivered and also on a priced invoice) is counted in both, and the Delivered balance is the whole account balance at Dec 31, so if
the account is never reset it carries earlier years too.

**Harvested estimate check**: bushels delivered after year-end (moved from Harvested into Delivered) up to the day the leftover was zeroed against harvest income,
difference (delivered minus estimated), estimate as a percent of actual (over 100 means the estimate was high), the zeroing entry, and "Invoiced after (check)",
invoice bushels in the same window on the harvest income accounts and the Harvested, Contracted, Delivered and Priced accounts. Status says Zeroed, Still in
storage, Nothing left in Harvested, or Next harvest started before it was zeroed.

**With values on**: *Value at the Dec 31 bid* (each bucket at the bid nearest Dec 31 from the GnuCash price list); *Gain or loss from waiting* (bushels invoiced before
the next harvest at their average price, plus anything not yet sold at the latest bid, minus the same bushels at the Dec 31 bid, in total and per bushel);
and the booked value, average invoiced price and zeroing-entry dollars for the Harvested estimate.

Account names are settings under `[farm]` in secrets.toml: `harvested_account_names`, `contracted_account_names`, `delivered_account_names`,
`priced_account_names`, `invoice_grain_account_names`.
