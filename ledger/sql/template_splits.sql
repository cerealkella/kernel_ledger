/* Splits that sit in GnuCash scheduled-transaction template accounts (not real money). */
SELECT
	t.guid AS tx_guid,
	t.post_date,
	t.description,
	a.name AS account,
	CAST(s.value_num AS DOUBLE PRECISION) / CAST(s.value_denom AS DOUBLE PRECISION) AS amount,
	s.memo
FROM
	splits AS s
	JOIN accounts AS a ON a.guid = s.account_guid
	JOIN transactions AS t ON t.guid = s.tx_guid
WHERE
	a.guid IN /*TEMPLATES*/
ORDER BY
	t.post_date
