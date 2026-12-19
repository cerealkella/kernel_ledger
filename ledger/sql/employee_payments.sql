/*
 Payments made against employee vouchers: the payment splits in each voucher's lot.
 amt is positive money paid out.
*/
SELECT
    invoices.guid AS inv_guid,
    invoices.id AS inv_id,
    transactions.post_date,
    transactions.description,
    splits.memo,
    abs(cast(splits.value_num AS DOUBLE PRECISION) / splits.value_denom) AS amt
FROM
    invoices
    JOIN splits ON splits.lot_guid = invoices.post_lot
    JOIN transactions ON transactions.guid = splits.tx_guid
WHERE
    invoices.owner_type = 5
    AND splits.action = 'Payment'
