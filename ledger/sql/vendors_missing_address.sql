/* Vendors flagged for 1099 with no street address on file. */
SELECT name, id FROM vendors
WHERE notes LIKE :pattern AND (addr_addr1 IS NULL OR TRIM(addr_addr1) = '')
ORDER BY name
