/*
 The payments against each invoice or bill, with the date each one was posted.
 payments.sql has no dates, so it cannot say what was still unpaid on a given day (for example Dec 31).
 Customer-invoice payments come through as negative amounts, as in payments.sql.
 */
select splits.value_num / cast(splits.value_denom AS DOUBLE PRECISION) as payment_amt,
       invoices.id as invoice_id,
       transactions.post_date as post_date
from invoices
join splits on splits.lot_guid = invoices.post_lot
join transactions on transactions.guid = splits.tx_guid
where splits.lot_guid is not null
  and splits.action in ('Payment', 'Lot Link')
