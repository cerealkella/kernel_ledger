/*
 Employee vouchers: the quarterly invoices lodged against an employee (GnuCash owner type 5).
 One row per voucher line. Only posted vouchers have a date_posted; drafts come back with it empty.
 Wages and each kind of withholding are separate lines, told apart by account and description.
*/
SELECT
    invoices.guid AS inv_guid,
    invoices.id AS inv_id,
    invoices.date_posted,
    invoices.date_opened,
    invoices.notes,
    employees.id AS emp_id,
    employees.addr_name AS emp_name,
    employees.addr_addr1 AS emp_addr1,
    employees.addr_addr2 AS emp_addr2,
    accounts.code AS account_code,
    accounts.name AS account_name,
    entries.description,
    cast(entries.quantity_num AS DOUBLE PRECISION) / entries.quantity_denom
      * cast(entries.b_price_num AS DOUBLE PRECISION) / entries.b_price_denom AS amt
FROM
    entries
    JOIN invoices ON invoices.guid = entries.bill
    JOIN employees ON employees.guid = invoices.owner_guid
    LEFT JOIN accounts ON accounts.guid = entries.b_acct
WHERE
    invoices.owner_type = 5
