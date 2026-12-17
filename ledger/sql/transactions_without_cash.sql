/*
 Transactions with no cash-type account (bank, cash, credit card, receivable, payable) and no template account.
 Cash-basis reports never see these (typical examples: depreciation, opening balances, inventory adjustments).
*/
SELECT
	t.guid AS tx_guid,
	t.post_date,
	t.description,
	GROUP_CONCAT(DISTINCT a.name) AS accounts,
	SUM(CASE WHEN s.value_num > 0 THEN CAST(s.value_num AS DOUBLE PRECISION) / s.value_denom ELSE 0 END) AS amount
FROM
	transactions AS t
	JOIN splits AS s ON s.tx_guid = t.guid
	JOIN accounts AS a ON a.guid = s.account_guid
WHERE
	t.post_date >= :start AND t.post_date < :end
GROUP BY
	t.guid, t.post_date, t.description
HAVING
	SUM(CASE WHEN a.account_type IN /*CASH_TYPES*/ THEN 1 ELSE 0 END) = 0
	AND SUM(CASE WHEN a.guid IN /*TEMPLATES*/ THEN 1 ELSE 0 END) = 0
ORDER BY
	t.post_date
