- **A payment can net a supplier's credit memo against their invoices**
  ([#242]). A bank statement debit that quotes an invoice and a credit memo of
  one supplier, each in its own `E1EDP02` or both in the note to payee, and is
  for the invoices less the credit memos, clears all of them with one payment
  document: the supplier's line for the invoice is a debit, the one for the
  credit memo a credit, and the bank pays the difference. `CLEARED` lists the
  credit memo with a negative amount. Any other amount, or two sets that both
  fit, clears nothing and the reason names each item. The payment coming back
  (`RET`) reopens both. Money arriving (`RCV`) that quotes a credit memo for
  its exact amount is the supplier paying it back, and clears it. A statement
  line now keeps every `E1EDP02` reference it carries, where it kept only the
  first; only netting reads past the first. A `REMADV` for a netted payment
  lists the credit memo as a row without the minus, taken off the total.
