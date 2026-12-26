"""#242: a supplier's credit memo, posted the way SAP posts one.

An `INVOIC` with `E1EDK01` `BSART` `CRME` (SAP help, "Inbound Processing of
IDocs Received": INVO an invoice, CRME a credit memo) and a positive total, or
a POST of `A_SupplierInvoice` with `SupplierInvoiceIsCreditMemo` `X`. Its open
item is a debit on the supplier's account, due on its baseline date: a credit
memo that names no invoice is, whatever its terms (KBA 2873609, 3683110).
"""
from __future__ import annotations

import json
import unittest

import xml.etree.ElementTree as ET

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


class StatementCase(CreditMemoCase):
    def statement(self, *lines):
        receipt = self.send(finsta("".join(lines)))
        return receipt["APPLIED"][0]


class APaymentDoesNotPayOne(StatementCase):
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


class NettedAgainstAnInvoice(StatementCase):
    """#242's second half: one payment of the difference settles both."""

    posted = 0

    # The server and its ledger last the class, so each test posts its own
    # pair under numbers no other test uses.
    def setUp(self):
        super().setUp()
        NettedAgainstAnInvoice.posted += 1
        tag = "N%03d" % NettedAgainstAnInvoice.posted
        self.inv_ref, self.memo_ref = "INV-" + tag, "CM-" + tag
        self.memo = self.credit_memo(self.memo_ref)["ACCOUNTINGDOCUMENT"]
        self.inv = self.send(invoic(reference=self.inv_ref))["APPLIED"][0]["ACCOUNTINGDOCUMENT"]
        self.both = [self.inv_ref, self.memo_ref]

    def test_one_payment_of_the_difference_clears_both(self):
        applied = self.statement(line("000001", "833.00-",
                                      reference=self.both))
        self.assertEqual(applied["UNPROCESSED"], [], applied)
        cleared = {row["ACCOUNTINGDOCUMENT"]: row for row in applied["CLEARED"]}
        self.assertEqual((cleared[self.inv]["AMOUNT"], cleared[self.memo]["AMOUNT"]),
                         ("1190.00", "-357.00"))
        [payment] = {row["CLEARINGDOCUMENT"] for row in applied["CLEARED"]}
        for document in (self.inv, self.memo):
            self.assertEqual(self.payable(document)["ClearingAccountingDocument"], payment)
        rows = self.items(payment)
        bank = [row for row in rows if row["GLAccount"] == "0000113100"]
        self.assertEqual([(row["DebitCreditCode"], row["AmountInTransactionCurrency"])
                          for row in bank], [("H", "833.000")])
        supplier = sorted((row["DebitCreditCode"], row["AmountInTransactionCurrency"])
                          for row in rows if row["AccountingDocumentItemType"] == "K")
        self.assertEqual(supplier, [("H", "357.000"), ("S", "1190.000")])
        self.assertTrue(all(row["ClearingAccountingDocument"] for row in rows
                            if row["AccountingDocumentItemType"] == "K"),
                        "the payment's own supplier lines are not left open")

    def test_the_advice_of_a_netted_payment_takes_the_memo_off(self):
        """Review of #267: the memo's 357 was added, and the advice was 409."""
        applied = self.statement(line("000001", "833.00-", reference=self.both))
        [payment] = {row["CLEARINGDOCUMENT"] for row in applied["CLEARED"]}
        status, _, out = self.request(
            "POST", "/sap/bc/idoc/generate",
            body={"mestyp": "REMADV", "ClearingAccountingDocument": payment},
            headers=self.csrf_token())
        self.assertEqual(status, 201, out)
        self.assertEqual(out["total"], "833.00")
        root = ET.fromstring(out["xml"])
        rows = {r.find("E1EDP02/BELNR").text: r.find("E1IDPU5/MOABETR").text
                for r in root.findall(".//E1IDPU1")}
        self.assertEqual(rows, {self.inv_ref: "1190.00-", self.memo_ref: "357.00"})
        self.assertEqual(root.find("./IDOC/E1IDKU1/E1IDPU5/MOABETR").text, "833.00-")

    def test_a_note_naming_both_does_the_same(self):
        applied = self.statement(line("000001", "833.00-",
                                      note="Invoice %s less credit memo %s" % tuple(self.both)))
        self.assertEqual(len(applied["CLEARED"]), 2, applied)

    def test_any_other_amount_clears_nothing_and_names_both(self):
        applied = self.statement(line("000001", "800.00-",
                                      reference=self.both))
        self.assertEqual(applied["CLEARED"], [])
        reason = applied["UNPROCESSED"][0]["REASON"]
        self.assertIn("credit memo item %s" % self.memo, reason)
        self.assertIn("357.00 EUR", reason)
        self.assertIn("800.00 EUR", reason)
        self.assertEqual(self.payable(self.memo)["ClearingAccountingDocument"], "")

    def test_two_readings_that_fit_are_no_answer(self):
        other = self.send(invoic(reference="INV-833", gross="833.00", net="700.00",
                                 tax="133.00"))["APPLIED"][0]["ACCOUNTINGDOCUMENT"]
        applied = self.statement(line("000001", "833.00-",
                                      reference=self.both + ["INV-833"]))
        self.assertEqual(applied["CLEARED"], [])
        reason = applied["UNPROCESSED"][0]["REASON"]
        self.assertIn(" or ", reason)
        self.assertIn(other, reason)

    def test_another_suppliers_credit_memo_is_not_netted(self):
        self.send(invoic(reference="CM-THEIRS", supplier="1000010", bsart="CRME",
                         gross="357.00", net="300.00", tax="57.00"))
        applied = self.statement(line("000001", "833.00-",
                                      reference=[self.inv_ref, "CM-THEIRS"]))
        self.assertEqual(applied["CLEARED"], [])

    def test_the_payment_coming_back_reopens_both(self):
        self.statement(line("000001", "833.00-", reference=self.both))
        applied = self.statement(line("000001", "833.00", action="RET",
                                      reference=self.both))
        self.assertEqual(applied["UNPROCESSED"], [], applied)
        self.assertEqual(sorted(row["AMOUNT"] for row in applied["REOPENED"]),
                         ["-357.00", "1190.00"])
        memo = self.payable(self.memo)
        self.assertEqual((memo["ClearingAccountingDocument"], memo["DebitCreditCode"]),
                         ("", "S"))
        self.assertEqual(self.payable(self.inv)["ClearingAccountingDocument"], "")
        # The bank gets back what it paid: 1190 in, 357 out.
        moved = [(row["DebitCreditCode"], row["AmountInTransactionCurrency"])
                 for row_ in applied["REOPENED"]
                 for row in self.items(row_["REVERSALDOCUMENT"])
                 if row["GLAccount"] == "0000113100"]
        self.assertEqual(sorted(moved), [("H", "357.000"), ("S", "1190.000")])

    def test_and_netted_again_it_clears_both_again(self):
        self.statement(line("000001", "833.00-", reference=self.both))
        self.statement(line("000001", "833.00", action="RET",
                            reference=self.both))
        applied = self.statement(line("000001", "833.00-",
                                      reference=self.both))
        self.assertEqual(len(applied["CLEARED"]), 2, applied)


class TwoReferencesAndNoMemo(StatementCase):
    """Review of #267: outside netting a line is read by its first reference,
    as it was before #242, so naming a second invoice clears the first."""

    def test_the_first_reference_is_the_one_paid(self):
        first = self.send(invoic(reference="TWO-1"))["APPLIED"][0]["ACCOUNTINGDOCUMENT"]
        second = self.send(invoic(reference="TWO-2"))["APPLIED"][0]["ACCOUNTINGDOCUMENT"]
        applied = self.statement(line("000001", "1190.00-", reference=["TWO-1", "TWO-2"]))
        self.assertEqual(applied["UNPROCESSED"], [], applied)
        self.assertEqual([row["ACCOUNTINGDOCUMENT"] for row in applied["CLEARED"]], [first])
        self.assertEqual(self.payable(second)["ClearingAccountingDocument"], "")


class RefundedBySupplier(StatementCase):
    def test_money_arriving_for_a_credit_memo_clears_it(self):
        memo = self.credit_memo("CM-REF")["ACCOUNTINGDOCUMENT"]
        applied = self.statement(line("000001", "357.00", action="RCV",
                                      reference="CM-REF"))
        self.assertEqual(applied["UNPROCESSED"], [], applied)
        [row] = applied["CLEARED"]
        self.assertEqual((row["ACCOUNTINGDOCUMENT"], row["AMOUNT"]), (memo, "-357.00"))
        rows = self.items(row["CLEARINGDOCUMENT"])
        self.assertEqual([(r["DebitCreditCode"], r["AmountInTransactionCurrency"])
                          for r in rows if r["GLAccount"] == "0000113100"],
                         [("S", "357.000")])
        self.assertNotEqual(self.payable(memo)["ClearingAccountingDocument"], "")

    def test_a_refund_is_not_advised_and_says_why(self):
        """#272: it was 409, "credits the bank 357.00 but settles 357.00"."""
        self.credit_memo("CM-REF3")
        applied = self.statement(line("000001", "357.00", action="RCV",
                                      reference="CM-REF3"))
        [row] = applied["CLEARED"]
        status, _, out = self.request(
            "POST", "/sap/bc/idoc/generate",
            body={"mestyp": "REMADV",
                  "ClearingAccountingDocument": row["CLEARINGDOCUMENT"]},
            headers=self.csrf_token())
        self.assertEqual(status, 400, out)
        self.assertIn("a refund the supplier paid us, not a payment to advise",
                      json.dumps(out))

    def test_a_refund_beside_a_payment_is_posted_apart_from_it(self):
        """#274: one document, with the net of both as its bank row."""
        for memo_amount, net, tag in (("357.00", "300.00", "MIX1"),
                                      ("2380.00", "2000.00", "MIX2")):
            with self.subTest(memo=memo_amount):
                tax = "%.2f" % (float(memo_amount) - float(net))
                self.send(invoic(reference="CM-" + tag, bsart="CRME", gross=memo_amount,
                                 net=net, tax=tax))
                self.send(invoic(reference="INV-" + tag))
                applied = self.statement(
                    line("000001", "1190.00-", reference="INV-" + tag),
                    line("000002", memo_amount, action="RCV", reference="CM-" + tag))
                self.assertEqual(applied["UNPROCESSED"], [], applied)
                documents = {row["REFERENCE"]: row["CLEARINGDOCUMENT"]
                             for row in applied["CLEARED"]}
                self.assertNotEqual(documents["INV-" + tag], documents["CM-" + tag])
                status, _, out = self.request(
                    "POST", "/sap/bc/idoc/generate",
                    body={"mestyp": "REMADV",
                          "ClearingAccountingDocument": documents["INV-" + tag]},
                    headers=self.csrf_token())
                self.assertEqual((status, out.get("total"), out.get("invoices")),
                                 (201, "1190.00", ["INV-" + tag]), out)

    def test_for_another_amount_it_clears_nothing(self):
        memo = self.credit_memo("CM-REF2")["ACCOUNTINGDOCUMENT"]
        applied = self.statement(line("000001", "300.00", action="RCV",
                                      reference="CM-REF2"))
        self.assertEqual(applied["CLEARED"], [])
        self.assertIn("357.00 EUR", applied["UNPROCESSED"][0]["REASON"])
        self.assertEqual(self.payable(memo)["ClearingAccountingDocument"], "")


if __name__ == "__main__":
    unittest.main()
