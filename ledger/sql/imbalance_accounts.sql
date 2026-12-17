/* Accounts GnuCash creates to park entries it could not place (Imbalance-USD, Orphan-USD). */
SELECT
	a.name AS account,
	a.account_type,
	COUNT(s.guid) AS splits,
	SUM(CAST(s.value_num AS DOUBLE PRECISION) / CAST(s.value_denom AS DOUBLE PRECISION)) AS balance
FROM
	accounts AS a
	JOIN splits AS s ON s.account_guid = a.guid
WHERE
	a.name LIKE :imbalance OR a.name LIKE :orphan
GROUP BY
	a.guid, a.name, a.account_type
