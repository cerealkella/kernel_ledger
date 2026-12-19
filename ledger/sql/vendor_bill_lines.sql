/*
 Every line of every posted vendor bill, with the vendor's name. A bill can be owned by the vendor directly
 (owner type 4) or by one of the vendor's jobs (owner type 3). Used for payroll deposits invoiced to the IRS.
*/
SELECT
    invoices.guid AS inv_guid,
    invoices.id AS inv_id,
    invoices.date_posted,
    invoices.notes,
    coalesce(v_direct.name, v_job.name) AS vendor_name,
    accounts.guid AS account_guid,
    accounts.code AS account_code,
    accounts.name AS account_name,
    entries.description,
    cast(entries.quantity_num AS DOUBLE PRECISION) / entries.quantity_denom
      * cast(entries.b_price_num AS DOUBLE PRECISION) / entries.b_price_denom AS amt
FROM
    entries
    JOIN invoices ON invoices.guid = entries.bill
    LEFT JOIN vendors v_direct ON v_direct.guid = invoices.owner_guid AND invoices.owner_type = 4
    LEFT JOIN jobs j ON j.guid = invoices.owner_guid AND invoices.owner_type = 3
    LEFT JOIN vendors v_job ON v_job.guid = j.owner_guid AND j.owner_type = 4
    LEFT JOIN accounts ON accounts.guid = entries.b_acct
WHERE
    invoices.owner_type IN (3, 4)
    AND invoices.date_posted IS NOT NULL
