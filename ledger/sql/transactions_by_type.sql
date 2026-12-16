/*
 Replacement for transactions_master.sql.

 The original was a template filled in with str.format() once per account GUID.
 This version does the same job in ONE query with no string-built values:
 the account-type filter is injected at the marker below as bound parameters
 (:t0, :t1, ...) by Books.fetch_transactions().

 Each result row is one split ("a") paired with another account ("src") that
 appears in the same transaction.
   inverse mode : src is restricted to the requested account types,
                  rows are the OTHER side of those transactions
   direct mode  : a (the row's own account) is restricted to the types,
                  src is every other account in the transaction
*/
SELECT
	a.account_type,
	a.description AS account_desc,
	a.parent_guid,
	a.commodity_guid,
	a.name AS account_name,
	a.code AS account_code,
	a.guid AS account_guid,
	src.src_guid,
	src.src_code,
	src.src_type,
	src.src_name,
	t.guid AS tx_guid,
	t.currency_guid,
	t.num AS tx_num,
	t.enter_date,
	t.description,
	t.post_date,
	s."action" AS split_action,
	s.guid AS split_guid,
	CAST(s.value_num AS DOUBLE PRECISION) / CAST(s.value_denom AS DOUBLE PRECISION) AS amt,
	CAST(s.quantity_num AS DOUBLE PRECISION) / CAST(s.quantity_denom AS DOUBLE PRECISION) AS qty,
	s.reconcile_date,
	s.reconcile_state,
	s.memo AS memo
FROM
	accounts AS a
	JOIN splits AS s ON s.account_guid = a.guid
	JOIN transactions AS t ON t.guid = s.tx_guid
	JOIN (
		SELECT
			DISTINCT tx_guid AS tx,
			accounts.guid AS src_guid,
			accounts.code AS src_code,
			accounts.account_type AS src_type,
			accounts.name AS src_name
		FROM
			splits
			JOIN accounts ON accounts.guid = splits.account_guid
	) AS src ON src.tx = t.guid
WHERE
	src.src_guid <> a.guid
	AND /*TYPE_FILTER*/ 1 = 1
