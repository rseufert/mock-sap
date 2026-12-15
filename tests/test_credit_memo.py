"""#242: a supplier's credit memo, posted the way SAP posts one.

An `INVOIC` with `E1EDK01` `BSART` `CRME` (SAP help, "Inbound Processing of
IDocs Received": INVO an invoice, CRME a credit memo) and a positive total, or
a POST of `A_SupplierInvoice` with `SupplierInvoiceIsCreditMemo` `X`. Its open
item is a debit on the supplier's account, due on its baseline date: a credit
memo that names no invoice is, whatever its terms (KBA 2873609, 3683110).
"""
from __future__ import annotations

import unittest

from support import finsta, line
from test_supplier_invoice import CUBE, SRV, SupplierInvoiceCase, invoic

JOURNAL = "/sap/opu/odata/sap/API_JOURNALENTRY_SRV"


class CreditMemoCase(SupplierInvoiceCase):
    def invoice(self, applied):
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "?$format=json" % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]))
        return body["d"]

    def items(self, document):
        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json" % document)
        return body["d"]["results"]

    def payable(self, document):
        [item] = [row for row in self.items(document)
                  if row["AccountingDocumentItemType"] == "K"]
        return item

    def credit_memo(self, reference="CM-1", **kw):
        receipt = self.send(invoic(reference=reference, bsart="CRME", gross="357.00",
                                   net="300.00", tax="57.00", **kw))
        self.assertEqual(receipt["STATUS"], "53", receipt)
        return receipt["APPLIED"][0]


class AnInboundCreditMemo(CreditMemoCase):
    def test_it_posts_a_debit_on_the_suppliers_account(self):
        applied = self.credit_memo()
        item = self.payable(applied["ACCOUNTINGDOCUMENT"])
        self.assertEqual((item["Supplier"], item["DebitCreditCode"]), ("1000009", "S"))
        self.assertEqual(item["AmountInTransactionCurrency"], "357.000")
        self.assertEqual(item["ClearingAccountingDocument"], "")

    def test_its_expense_and_tax_are_credited_and_it_balances(self):
        applied = self.credit_memo()
        lines = {row["GLAccount"]: row for row in self.items(applied["ACCOUNTINGDOCUMENT"])
                 if row["GLAccount"]}
        self.assertEqual((lines["0000400000"]["DebitCreditCode"],
                          lines["0000400000"]["AmountInTransactionCurrency"]), ("H", "300.000"))
        self.assertEqual((lines["0000154000"]["DebitCreditCode"],
                          lines["0000154000"]["AmountInTransactionCurrency"]), ("H", "57.000"))

    def test_the_document_says_it_is_a_credit_memo(self):
        invoice = self.invoice(self.credit_memo())
        self.assertEqual(invoice["SupplierInvoiceIsCreditMemo"], "X")
        self.assertEqual(invoice["InvoiceGrossAmount"], "357.00")
        plain = self.invoice(self.send(invoic(reference="INV-PLAIN"))["APPLIED"][0])
        self.assertEqual(plain["SupplierInvoiceIsCreditMemo"], "")

    def test_it_is_due_on_its_baseline_date_whatever_its_terms(self):
        item = self.payable(self.credit_memo(terms="NT30", date="20260926")
                            ["ACCOUNTINGDOCUMENT"])
        self.assertEqual(item["NetDueDate"], item["DueCalculationBaseDate"])
        # The terms are not dropped: SAP keeps them and does not go by them.
        self.assertEqual(item["PaymentTerms"], "NT30")

    def test_a_negative_total_is_still_51_and_says_how_to_send_one(self):
        receipt = self.send(invoic(reference="CM-NEG", bsart="CRME", gross="-357.00",
                                   net="-300.00", tax="-57.00"))
        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertIn("BSART CRME with a positive total", str(receipt))

    def test_a_bsart_that_is_neither_is_51_not_an_invoice(self):
        before = len(self.invoices())
        receipt = self.send(invoic(reference="CM-CRMO", bsart="CRMO"))
        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertIn("BSART is CRMO", str(receipt))
        self.assertEqual(len(self.invoices()), before)


class OneThroughOData(CreditMemoCase):
    def post(self, **fields):
        body = dict({"CompanyCode": "1710", "InvoicingParty": "1000009",
                     "SupplierInvoiceIDByInvcgParty": "ODATA-CM",
                     "InvoiceGrossAmount": "300.00", "DocumentCurrency": "EUR",
                     "PaymentTerms": "NT30"}, **fields)
        return self.request("POST", SRV + "/A_SupplierInvoice?$format=json",
                            headers=self.csrf_token(), body=body)

    def test_x_posts_a_credit_memo(self):
        status, _, created = self.post(SupplierInvoiceIsCreditMemo="X")
        self.assertEqual(status, 201, created)
        self.assertEqual(created["d"]["SupplierInvoiceIsCreditMemo"], "X")
        item = self.payable(created["d"]["AccountingDocument"])
        self.assertEqual(item["DebitCreditCode"], "S")

    def test_its_own_terms_are_kept_and_only_the_due_date_is_the_baseline(self):
        """Josh's review of #263: 30 days and 2 percent in 14 came back 0."""
        status, _, created = self.post(
            SupplierInvoiceIsCreditMemo="X", NetPaymentDays=30,
            CashDiscount1Days=14, CashDiscount1Percent="2.000",
            DueCalculationBaseDate="2026-10-01T00:00:00")
        self.assertEqual(status, 201, created)
        memo = created["d"]
        self.assertEqual((memo["NetPaymentDays"], memo["CashDiscount1Days"],
                          memo["CashDiscount1Percent"]), (30, "14", "2.000"))
        item = self.payable(memo["AccountingDocument"])
        self.assertEqual((item["CashDiscount1Days"], item["CashDiscount1Percent"]),
                         ("14", "2.000"))
        self.assertEqual(item["NetDueDate"], item["DueCalculationBaseDate"])
        self.assertIn("1790812800000", item["NetDueDate"])   # 2026-10-01

    def test_anything_else_is_refused_and_nothing_posts(self):
        before = len(self.invoices())
        status, _, answer = self.post(SupplierInvoiceIsCreditMemo="Y")
        self.assertEqual(status, 400, answer)
        self.assertIn("SupplierInvoiceIsCreditMemo is Y", answer["error"]["message"]["value"])
        self.assertEqual(len(self.invoices()), before)


class APaymentDoesNotPayOne(CreditMemoCase):
    def statement(self, *lines):
        receipt = self.send(finsta("".join(lines)))
        return receipt["APPLIED"][0]

    def test_a_line_naming_only_a_credit_memo_is_refused_and_says_why(self):
        memo = self.credit_memo("CM-PAY")
        applied = self.statement(line("000001", "357.00-", reference="CM-PAY"))
        self.assertEqual(applied["CLEARED"], [])
        self.assertIn("a credit memo: money the supplier owes us",
                      applied["UNPROCESSED"][0]["REASON"])
        self.assertEqual(self.payable(memo["ACCOUNTINGDOCUMENT"])
                         ["ClearingAccountingDocument"], "")

    def test_an_invoice_on_the_same_statement_is_still_paid(self):
        self.credit_memo("CM-BESIDE")
        invoice = self.send(invoic(reference="INV-BESIDE"))["APPLIED"][0]
        applied = self.statement(line("000001", "1190.00-", reference="INV-BESIDE"),
                                 line("000002", "357.00-", reference="CM-BESIDE"))
        self.assertEqual(len(applied["CLEARED"]), 1, applied)
        self.assertNotEqual(self.payable(invoice["ACCOUNTINGDOCUMENT"])
                            ["ClearingAccountingDocument"], "")


if __name__ == "__main__":
    unittest.main()
