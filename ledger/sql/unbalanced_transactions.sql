/* Transactions whose splits do not add up to zero. GnuCash normally prevents this. */
SELECT
	t.guid AS tx_guid,
	t.post_date,
	t.description,
	SUM(CAST(s.value_num AS DOUBLE PRECISION) / CAST(s.value_denom AS DOUBLE PRECISION)) AS imbalance
FROM
	transactions AS t
	JOIN splits AS s ON s.tx_guid = t.guid
GROUP BY
	t.guid, t.post_date, t.description
HAVING
	ABS(SUM(CAST(s.value_num AS DOUBLE PRECISION) / CAST(s.value_denom AS DOUBLE PRECISION))) > 0.005
ORDER BY
	t.post_date
