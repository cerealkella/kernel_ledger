/*
 Deposits booked to the labor-deposit accounts (federal, state), one row per split.
 The account codes come from settings and are bound as parameters.
*/
SELECT
    transactions.post_date,
    transactions.description,
    accounts.code AS account_code,
    accounts.name AS account_name,
    splits.memo,
    cast(splits.value_num AS DOUBLE PRECISION) / splits.value_denom AS amt
FROM
    transactions
    JOIN splits ON transactions.guid = splits.tx_guid
    JOIN accounts ON splits.account_guid = accounts.guid
WHERE
    /*CODE_FILTER*/
    1 = 1
