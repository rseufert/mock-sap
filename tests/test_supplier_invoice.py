"""A supplier's invoice: filed, posted, and owed until something pays it.

The half of the document chain that runs the other way. A sales order becomes
money owed to us; a supplier's INVOIC becomes money owed by us, and that
payable is what a payment run selects, pays and clears.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from support import MockServerCase

SRV = "/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV"
CUBE = ("/sap/opu/odata/sap/API_OPLACCTGDOCITEMCUBE_SRV"
        "/A_OperationalAcctgDocItemCube")


def invoic(reference="SUP-2026-0001", supplier="1000009", gross="1190.00",
           net="1000.00", tax="190.00", terms="NT30", date="20260926",
           purchase_order="4500000100", mestyp="INVOIC", bsart="INVO"):
    return (
        '<?xml version="1.0" encoding="utf-8"?><INVOIC02><IDOC BEGIN="1">'
        '<EDI_DC40 SEGMENT="1"><IDOCTYP>INVOIC02</IDOCTYP>'
        "<MESTYP>%s</MESTYP></EDI_DC40>"
        '<E1EDK01 SEGMENT="1"><CURCY>EUR</CURCY><ZTERM>%s</ZTERM>'
        "<BELNR>%s</BELNR><BSART>%s</BSART></E1EDK01>"
        '<E1EDK02 SEGMENT="1"><QUALF>009</QUALF><BELNR>%s</BELNR></E1EDK02>'
        '<E1EDK03 SEGMENT="1"><IDDAT>012</IDDAT><DATUM>%s</DATUM></E1EDK03>'
        '<E1EDKA1 SEGMENT="1"><PARVW>LF</PARVW><PARTN>%s</PARTN>'
        "<LIFNR>%s</LIFNR></E1EDKA1>"
        '<E1EDK04 SEGMENT="1"><MWSKZ>V1</MWSKZ><MWSBT>%s</MWSBT></E1EDK04>'
        '<E1EDP01 SEGMENT="1"><POSEX>000010</POSEX><MENGE>10.000</MENGE>'
        "<MENEE>PC</MENEE>"
        '<E1EDP02 SEGMENT="1"><QUALF>001</QUALF><BELNR>%s</BELNR>'
        "<ZEILE>00010</ZEILE></E1EDP02>"
        '<E1EDP26 SEGMENT="1"><QUALF>003</QUALF><BETRG>%s</BETRG></E1EDP26>'
        "</E1EDP01>"
        '<E1EDS01 SEGMENT="1"><SUMID>011</SUMID><SUMME>%s</SUMME></E1EDS01>'
        "</IDOC></INVOIC02>"
    ) % (mestyp, terms, reference, bsart, reference, date, supplier, supplier,
         tax, purchase_order, net, gross)


class SupplierInvoiceCase(MockServerCase):
    def send(self, body=None, **kw):
        headers = dict(self.csrf_token(), **{"Content-Type": "application/xml",
                                             "Accept": "application/json"})
        status, _, receipt = self.request(
            "POST", "/sap/bc/idoc", body=body if body is not None else invoic(**kw),
            headers=headers)
        self.assertEqual(status, 201)
        return receipt

    def invoices(self):
        _, _, body = self.get(SRV + "/A_SupplierInvoice?$format=json")
        return body["d"]["results"]


class TestAnInvoiceBecomesAPayable(SupplierInvoiceCase):
    def test_posting_an_invoic_creates_one_invoice(self):
        before = len(self.invoices())
        receipt = self.send()

        self.assertEqual(receipt["STATUS"], "53")
        self.assertEqual(len(self.invoices()), before + 1,
                         "counted, not read back from the answer")
        applied = receipt["APPLIED"][0]
        self.assertRegex(applied["SUPPLIERINVOICE"], r"^\d{10}$")
        self.assertEqual(applied["INVOICINGPARTY"], "1000009")

    def test_the_invoice_says_what_the_idoc_said(self):
        applied = self.send(reference="SUP-777", gross="2380.00", net="2000.00",
                            tax="380.00", terms="NT60")["APPLIED"][0]
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "?$format=json" % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]))
        invoice = body["d"]

        self.assertEqual(invoice["SupplierInvoiceIDByInvcgParty"], "SUP-777")
        self.assertEqual(invoice["InvoicingParty"], "1000009")
        self.assertEqual(invoice["InvoiceGrossAmount"], "2380.00")
        self.assertEqual(invoice["DocumentCurrency"], "EUR")
        self.assertEqual(invoice["PaymentTerms"], "NT60")
        self.assertEqual(invoice["NetPaymentDays"], 60)
        self.assertEqual(invoice["SupplierInvoiceStatus"], "5", "RBSTAT: posted")

    def test_it_leaves_an_open_payable_behind(self):
        applied = self.send(gross="1190.00")["APPLIED"][0]

        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json"
            % applied["ACCOUNTINGDOCUMENT"])
        payables = [r for r in body["d"]["results"]
                    if r["AccountingDocumentItemType"] == "K"]

        self.assertEqual(len(payables), 1)
        payable = payables[0]
        self.assertEqual(payable["Supplier"], "1000009")
        self.assertEqual(payable["AmountInTransactionCurrency"], "1190.000")
        self.assertEqual(payable["DebitCreditCode"], "H", "we owe it")
        self.assertEqual(payable["ClearingAccountingDocument"], "",
                         "open until something pays it")
        self.assertTrue(payable["NetDueDate"], "and it has a date it falls due")

    def test_the_entry_balances(self):
        applied = self.send(gross="1190.00", net="1000.00", tax="190.00")["APPLIED"][0]
        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json"
            % applied["ACCOUNTINGDOCUMENT"])
        rows = body["d"]["results"]

        debits = sum(float(r["AmountInTransactionCurrency"])
                     for r in rows if r["DebitCreditCode"] == "S")
        credits = sum(float(r["AmountInTransactionCurrency"])
                      for r in rows if r["DebitCreditCode"] == "H")
        self.assertEqual(debits, credits, "an accounting document balances")
        self.assertEqual(credits, 1190.00)

    def test_the_purchase_order_it_bills_against_is_recorded(self):
        applied = self.send(purchase_order="4500000123")["APPLIED"][0]
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "?$expand=to_SuplrInvcItemPurOrdRef&$format=json"
            % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]))
        items = body["d"]["to_SuplrInvcItemPurOrdRef"]["results"]

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["PurchaseOrder"], "4500000123")
        self.assertEqual(items[0]["PurchaseOrderItem"], "00010")
        self.assertEqual(items[0]["SupplierInvoiceItemAmount"], "1000.00")


class TestWhatDoesNotPost(SupplierInvoiceCase):
    def test_a_failed_posting_creates_nothing(self):
        self.request("POST", "/_mock/idoc-posting",
                     body={"mestyp": "INVOIC", "status": "51",
                           "message": "Posting period 08 2026 is not open"})
        self.addCleanup(self.request, "DELETE", "/_mock/idoc-posting")
        before = len(self.invoices())

        receipt = self.send()

        self.assertEqual(receipt["STATUS"], "51")
        self.assertNotIn("APPLIED", receipt)
        self.assertEqual(len(self.invoices()), before,
                         "an IDoc that did not post owes nobody anything")

    def test_an_invoice_with_no_invoicing_party_is_not_posted(self):
        """51, not 53, and the text says what was missing.

        Status 53 is *Application document posted*. Reporting it for an IDoc
        that posted nothing tells a client the opposite of what happened, and
        leaves it nothing to check: a client that reads the status rather than
        trusting the 201 - the whole lesson of /_mock/idoc-posting - is still
        told the invoice posted. That the IDoc *arrived* is the 201 and the
        document number, both asserted here, and is not what 53 says.
        """
        before = len(self.invoices())
        body = invoic().replace("<PARVW>LF</PARVW>", "<PARVW>XX</PARVW>")
        receipt = self.send(body=body)

        self.assertEqual(receipt["STATUS"], "51")
        self.assertIn("E1EDKA1", receipt["STATUS_TEXT"], receipt["STATUS_TEXT"])
        self.assertTrue(receipt["DOCNUM"], "the IDoc was still received and filed")
        self.assertNotIn("APPLIED", receipt)
        self.assertEqual(len(self.invoices()), before)

    def test_the_filed_idoc_carries_the_status_that_happened(self):
        """Not just the receipt: the IDoc in the database says 51 too.

        The status used to be decided before the application ran, so what was
        filed could disagree with what happened. Anyone reading the IDoc back -
        which is how a person looks at this in SAP - would see "posted".
        """
        body = invoic(reference="SUP-NOPARTY").replace(
            "<PARVW>LF</PARVW>", "<PARVW>XX</PARVW>")
        receipt = self.send(body=body)

        _, _, listing = self.get("/sap/bc/idoc?mestyp=INVOIC")
        filed = [row for row in listing["results"]
                 if row["docnum"] == receipt["DOCNUM"]]
        self.assertEqual(len(filed), 1, listing["results"])
        self.assertEqual(filed[0]["status"], "51")
        self.assertIn("E1EDKA1", filed[0]["status_text"])

    def test_an_invoice_with_no_total_is_not_posted(self):
        before = len(self.invoices())
        body = invoic().replace("<SUMID>011</SUMID><SUMME>1190.00</SUMME>",
                                "<SUMID>011</SUMID><SUMME></SUMME>")
        receipt = self.send(body=body)

        self.assertEqual(receipt["STATUS"], "51")
        self.assertIn("SUMID 011", receipt["STATUS_TEXT"], receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), before)

    def documents_posted(self):
        status, _, count = self.get(
            "/sap/opu/odata/sap/API_JOURNALENTRY_SRV/A_JournalEntry/$count",
            raw=True)
        self.assertEqual(status, 200)
        return int(count)

    def lines_of(self, document):
        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json"
            % document)
        return body["d"]["results"]

    def invoiced_as(self, reference):
        return [row for row in self.invoices()
                if row["SupplierInvoiceIDByInvcgParty"] == reference]

    def test_a_total_that_is_not_the_lines_plus_tax_is_not_posted(self):
        """51, and nothing written: an unbalanced document is not a document.

        Lines of 1000.00 and 190.00 of tax are 1190.00. An INVOIC that says 1200.00
        would credit the supplier ten more than it debits anything, and FI
        refuses that before it refuses anything else (#93).
        """
        invoices, documents = len(self.invoices()), self.documents_posted()
        receipt = self.send(reference="SUP-OFF-BY-TEN", gross="1200.00")

        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertNotIn("APPLIED", receipt)
        for said in ("1200.00", "1000.00", "190.00", "10.00", "SUMID 011"):
            self.assertIn(said, receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), invoices)
        self.assertEqual(self.documents_posted(), documents,
                         "no half of an accounting document was left behind")
        self.assertEqual(self.invoiced_as("SUP-OFF-BY-TEN"), [])

    def test_items_that_do_not_add_up_to_the_net_are_not_posted(self):
        """The header agrees with itself and the items disagree with it."""
        invoices, documents = len(self.invoices()), self.documents_posted()
        body = invoic(reference="SUP-ITEMS-SHORT").replace(
            "<BETRG>1000.00</BETRG>", "<BETRG>900.00</BETRG>")
        receipt = self.send(body=body)

        self.assertEqual(receipt["STATUS"], "51", receipt)
        for said in ("900.00", "1000.00", "100.00", "E1EDP26"):
            self.assertIn(said, receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), invoices)
        self.assertEqual(self.documents_posted(), documents)

    def test_the_unbalanced_idoc_is_filed_as_51(self):
        receipt = self.send(reference="SUP-FILED-51", tax="19.00")

        _, _, listing = self.get("/sap/bc/idoc?mestyp=INVOIC")
        [filed] = [row for row in listing["results"]
                   if row["docnum"] == receipt["DOCNUM"]]
        self.assertEqual(filed["status"], "51")
        self.assertIn("Balance not zero", filed["status_text"])

    def booked(self, receipt):
        document = receipt["APPLIED"][0]["ACCOUNTINGDOCUMENT"]
        return sorted((line["DebitCreditCode"],
                       Decimal(line["AmountInTransactionCurrency"]))
                      for line in self.lines_of(document))

    def test_the_net_is_what_the_tax_leaves_of_the_total(self):
        """No code on SAP's page carries a net, so it is worked out (#210)."""
        receipt = self.send(reference="SUP-NET")

        self.assertEqual(receipt["STATUS"], "53", receipt)
        self.assertEqual(self.booked(receipt), [("H", Decimal("1190.00")),
                                                ("S", Decimal("190.00")),
                                                ("S", Decimal("1000.00"))])

    def test_a_total_alone_posts_as_it_always_did(self):
        """Only a total, and items that say nothing: no claim to check."""
        body = (invoic(reference="SUP-TOTAL-ONLY")
                .replace('<E1EDK04 SEGMENT="1"><MWSKZ>V1</MWSKZ>'
                         "<MWSBT>190.00</MWSBT></E1EDK04>", "")
                .replace('<E1EDP26 SEGMENT="1"><QUALF>003</QUALF>'
                         "<BETRG>1000.00</BETRG></E1EDP26>", ""))
        self.assertNotIn("190.00</MWSBT>", body)
        self.assertNotIn("E1EDP26", body)
        receipt = self.send(body=body)

        self.assertEqual(receipt["STATUS"], "53", receipt)
        self.assertEqual(self.booked(receipt), [("H", Decimal("1190.00")),
                                                ("S", Decimal("1190.00"))])

    def test_a_well_formed_invoice_still_posts(self):
        """The regression that matters: none of the above changed the good path."""
        receipt = self.send(reference="SUP-STILL-GOOD")

        self.assertEqual(receipt["STATUS"], "53")
        self.assertEqual(receipt["STATUS_TEXT"], "Application document posted")
        self.assertEqual(len(receipt["APPLIED"]), 1)
        self.assertTrue(receipt["APPLIED"][0]["SUPPLIERINVOICE"])

    def test_the_same_invoice_twice_creates_two(self):
        """SAP's duplicate check is configuration, not arithmetic.

        Inventing one here would hide the bug an accounts-payable integration
        most needs to find, so the mock files both and says so.
        """
        before = len(self.invoices())
        first = self.send(reference="SUP-DUP")["APPLIED"][0]
        second = self.send(reference="SUP-DUP")["APPLIED"][0]

        self.assertNotEqual(first["SUPPLIERINVOICE"], second["SUPPLIERINVOICE"])
        self.assertEqual(len(self.invoices()), before + 2)
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice?$filter=SupplierInvoiceIDByInvcgParty"
            "%20eq%20'SUP-DUP'&$format=json")
        self.assertEqual(len(body["d"]["results"]), 2,
                         "two invoices, both quoting one supplier number")




class TestTheCodesSapReads(SupplierInvoiceCase):
    """SAP's help page for invoice verification, one row at a time (#210).

    "Inbound Processing of IDocs Received" is the source: the mock used to
    read the codes it wrote itself, so both sides agreed and both were wrong.
    Each test changes one segment and looks at what was posted over OData.
    """

    GROSS = '<E1EDS01 SEGMENT="1"><SUMID>011</SUMID><SUMME>1190.00</SUMME></E1EDS01>'
    DATE = '<E1EDK03 SEGMENT="1"><IDDAT>012</IDDAT><DATUM>20260926</DATUM></E1EDK03>'
    LINE = ('<E1EDP26 SEGMENT="1"><QUALF>003</QUALF>'
            "<BETRG>1000.00</BETRG></E1EDP26>")

    def posted(self, reference, *changes):
        body = invoic(reference=reference)
        for old, new in changes:
            self.assertEqual(body.count(old), 1, old)
            body = body.replace(old, new)
        receipt = self.send(body=body)
        self.assertEqual(receipt["STATUS"], "53", receipt)
        [invoice] = [row for row in self.invoices()
                     if row["SupplierInvoiceIDByInvcgParty"] == reference]
        return invoice

    def test_011_is_the_gross_and_010_beside_it_is_not(self):
        """The case that posted 1000.00 for an invoice of 1190.00."""
        net = self.GROSS.replace("011", "010").replace("1190.00", "1000.00")
        for reference, both in (("SUP-010-FIRST", net + self.GROSS),
                                ("SUP-010-LAST", self.GROSS + net)):
            invoice = self.posted(reference, (self.GROSS, both))
            self.assertEqual(invoice["InvoiceGrossAmount"], "1190.00")

    def test_010_is_the_gross_when_there_is_no_011(self):
        invoice = self.posted("SUP-010-ONLY",
                              ("<SUMID>011</SUMID>", "<SUMID>010</SUMID>"))
        self.assertEqual(invoice["InvoiceGrossAmount"], "1190.00")

    def test_the_document_date_is_012_and_the_baseline_024(self):
        def day(value):
            return value[len("/Date("):-len(")/")]

        plain = self.posted("SUP-012")
        self.assertEqual(day(plain["DocumentDate"]), "1790380800000")
        self.assertEqual(plain["DueCalculationBaseDate"], plain["DocumentDate"])

        later = self.posted("SUP-024", (self.DATE, self.DATE + self.DATE.replace(
            "012", "024").replace("20260926", "20260930")))
        self.assertEqual(later["DocumentDate"], plain["DocumentDate"])
        self.assertEqual(day(later["DueCalculationBaseDate"]), "1790726400000")

    def test_a_billing_date_beside_the_document_date_is_not_read(self):
        both = self.DATE + self.DATE.replace("012", "026").replace(
            "20260926", "20260930")
        invoice = self.posted("SUP-026-TOO", (self.DATE, both))
        self.assertEqual(invoice["DocumentDate"], "/Date(1790380800000)/")

    def test_each_tax_rate_is_added(self):
        two = ('<MWSBT>150.00</MWSBT></E1EDK04>'
               '<E1EDK04 SEGMENT="1"><MWSKZ>V2</MWSKZ><MWSBT>40.00</MWSBT>')
        self.posted("SUP-TWO-RATES", ("<MWSBT>190.00</MWSBT>", two))

    def test_a_line_amount_is_003_then_005(self):
        self.posted("SUP-005", ("<QUALF>003</QUALF>", "<QUALF>005</QUALF>"))
        other = self.LINE.replace("003", "005").replace("1000.00", "7.00")
        self.posted("SUP-003-FIRST", (self.LINE, other + self.LINE))

    def test_the_line_carries_its_purchase_order(self):
        invoice = self.posted("SUP-ORDER")
        _, _, body = self.get(
            SRV + "/A_SuplrInvcItemPurOrdRef?$format=json&$filter="
            "SupplierInvoice%%20eq%%20'%s'" % invoice["SupplierInvoice"])
        [line] = body["d"]["results"]
        self.assertEqual((line["PurchaseOrder"], line["PurchaseOrderItem"],
                          line["SupplierInvoiceItemAmount"]),
                         ("4500000100", "00010", "1000.00"))

    def test_partn_names_the_supplier_before_lifnr(self):
        invoice = self.posted("SUP-PARTN", ("<LIFNR>1000009</LIFNR>",
                                            "<LIFNR>1000008</LIFNR>"))
        self.assertEqual(invoice["InvoicingParty"], "1000009")

    def test_more_tax_than_total_is_not_posted(self):
        body = invoic(reference="SUP-ALL-TAX", tax="1200.00").replace(
            self.LINE, "")
        receipt = self.send(body=body)
        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertIn("1200.00", receipt["STATUS_TEXT"])

    def test_a_stated_value_that_cannot_be_read_is_not_a_missing_one(self):
        """Each is refused by name. Passed over, the first two would post as
        tax free and at one rate of two, the third at its net amount, and the
        dates as the day it was sent: all with a 53.
        """
        net = self.GROSS.replace("011", "010").replace("1190.00", "1000.00")
        tax = '<E1EDK04 SEGMENT="1"><MWSKZ>V1</MWSKZ><MWSBT>190.00</MWSBT></E1EDK04>'
        bad_tax = tax.replace("190.00", "abc")
        baseline = self.DATE.replace("012", "024")
        before = len(self.invoices())
        for said, changes in (
                ("MWSBT", ((tax, bad_tax), (self.LINE, ""))),
                ("MWSBT", ((tax, tax + bad_tax),)),
                ("SUMID 011", ((self.GROSS, self.GROSS.replace("1190.00", "abc") + net),
                               (tax, ""))),
                ("SUMID 010", ((self.GROSS, net.replace("1000.00", "abc")),)),
                ("E1EDP26 of item 1", ((self.LINE, self.LINE.replace("1000.00", "abc")),)),
                ("MENGE of item 1", (("<MENGE>10.000</MENGE>", "<MENGE>abc</MENGE>"),)),
                ("IDDAT 012", ((self.DATE, self.DATE.replace("20260926", "abc")),)),
                ("IDDAT 024", ((self.DATE, self.DATE + baseline.replace("20260926", "abc")),))):
            with self.subTest(said, changes=changes):
                body = invoic(reference="SUP-UNREADABLE")
                for old, new in changes:
                    self.assertEqual(body.count(old), 1, old)
                    body = body.replace(old, new)
                receipt = self.send(body=body)
                self.assertEqual(receipt["STATUS"], "51", receipt)
                self.assertIn(said, receipt["STATUS_TEXT"])
                self.assertIn("abc", receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), before)

    def test_a_tax_below_zero_is_not_posted(self):
        """It balances: 1190.00 owed, 1380.00 expensed, and 190.00 of credit."""
        before = len(self.invoices())
        body = invoic(reference="SUP-TAX-BELOW", tax="-190.00").replace(self.LINE, "")
        receipt = self.send(body=body)
        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertIn("a tax of -190", receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), before)

    def test_a_tax_below_zero_is_not_posted_when_the_lines_agree(self):
        """1250.00 less 103.13 is 1146.87, so only the mock's own rule stops it."""
        before = len(self.invoices())
        receipt = self.send(reference="SUP-TAX-LINES", net="1250.00",
                            tax="-103.13", gross="1146.87")
        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertIn("a tax of -103.13, and this mock does not post a tax "
                      "below zero", receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), before)

    def test_a_total_of_zero_is_not_called_missing(self):
        receipt = self.send(body=invoic(gross="0.00", net="0.00", tax="0.00"))
        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertIn("above zero", receipt["STATUS_TEXT"])

    def test_a_total_below_zero_is_refused_for_being_one(self):
        """Not for a 010 the file does not have, which is what it used to say."""
        net = self.GROSS.replace("011", "010").replace("1190.00", "1000.00")
        below = self.GROSS.replace("1190.00", "-1190.00")
        before = len(self.invoices())
        for sums in (below, below.replace("011", "010"), below + net):
            with self.subTest(sums):
                receipt = self.send(body=invoic(reference="SUP-BELOW").replace(
                    self.GROSS, sums))
                self.assertEqual(receipt["STATUS"], "51", receipt)
                self.assertIn("a total of -1190", receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), before)

    def test_rs_names_the_supplier_as_lf_does(self):
        invoice = self.posted("SUP-RS", ("<PARVW>LF</PARVW>", "<PARVW>RS</PARVW>"))
        self.assertEqual(invoice["InvoicingParty"], "1000009")


class TestTheTermsSapReads(SupplierInvoiceCase):
    """E1EDK18, which an invoice built to SAP's page has and ZTERM is not (#215).

    The due date is read off the open item, because that is what a payment run
    selects by: 30 days posted as none is a supplier paid a month early.
    """

    def terms(self, qualf, days=None, percent=None):
        return '<E1EDK18 SEGMENT="1"><QUALF>%s</QUALF>%s%s</E1EDK18>' % (
            qualf, "" if days is None else "<TAGE>%s</TAGE>" % days,
            "" if percent is None else "<PRZNT>%s</PRZNT>" % percent)

    def sent(self, *segments, **kw):
        kw.setdefault("terms", "")
        return self.send(body=invoic(**kw).replace(
            "<E1EDKA1", "".join(segments) + "<E1EDKA1"))

    def due(self, *segments, **kw):
        """(key, net days, due date) of the one payable this posts."""
        receipt = self.sent(*segments, **kw)
        self.assertEqual(receipt["STATUS"], "53", receipt)
        applied = receipt["APPLIED"][0]
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "?$format=json" % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]))
        _, _, items = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json"
            % applied["ACCOUNTINGDOCUMENT"])
        [payable] = [row for row in items["d"]["results"] if row["Supplier"]]
        self.assertEqual(payable["PaymentTerms"], body["d"]["PaymentTerms"])
        stamp = int(payable["NetDueDate"][len("/Date("):-len(")/")])
        return (body["d"]["PaymentTerms"], body["d"]["NetPaymentDays"],
                datetime.fromtimestamp(stamp / 1000, timezone.utc).strftime("%Y%m%d"))

    DISCOUNTS = ("CashDiscount1Days", "CashDiscount1Percent",
                 "CashDiscount2Days", "CashDiscount2Percent")

    def discounts(self, *segments, **kw):
        """The four discount fields, as the invoice and as its payable say them."""
        receipt = self.sent(*segments, **kw)
        self.assertEqual(receipt["STATUS"], "53", receipt)
        applied = receipt["APPLIED"][0]
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "?$format=json" % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]))
        _, _, items = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json"
            % applied["ACCOUNTINGDOCUMENT"])
        [payable] = [row for row in items["d"]["results"] if row["Supplier"]]
        invoice = tuple(Decimal(body["d"][name]) for name in self.DISCOUNTS)
        item = tuple(Decimal(payable[name]) for name in self.DISCOUNTS)
        self.assertEqual(invoice, item)
        return invoice

    def test_the_discounts_stated_are_kept_on_the_invoice_and_its_payable(self):
        """#215: 001 and 002 were checked and then dropped."""
        self.assertEqual(
            self.discounts(self.terms("001", "10", "3"), self.terms("002", "20", "2"),
                           self.terms("003", "30")),
            (10, 3, 20, 2))
        self.assertEqual(self.discounts(self.terms("001", "14", "2.5")),
                         (14, Decimal("2.5"), 0, 0))

    def test_a_key_with_a_discount_gives_it_when_the_file_states_none(self):
        self.assertEqual(self.discounts(terms="0002"), (10, 2, 0, 0))
        self.assertEqual(self.discounts(terms="NT30"), (0, 0, 0, 0))
        self.assertEqual(self.discounts(), (0, 0, 0, 0))

    def test_stated_discounts_beat_the_key_s(self):
        self.assertEqual(self.discounts(self.terms("001", "5", "1"), terms="0002"),
                         (5, 1, 0, 0))
        self.assertEqual(self.discounts(self.terms("003", "45"), terms="0002"),
                         (0, 0, 0, 0))

    def test_003_is_the_net_days_and_gives_no_key(self):
        self.assertEqual(self.due(self.terms("003", "30")), ("", 30, "20261026"))

    def test_days_no_key_stands_for_are_kept_as_they_are(self):
        self.assertEqual(self.due(self.terms("003", "37")), ("", 37, "20261102"))

    def test_zterm_alone_is_unchanged(self):
        self.assertEqual(self.due(terms="NT30"), ("NT30", 30, "20261026"))

    def test_the_segment_beats_the_key_and_the_key_is_kept(self):
        self.assertEqual(self.due(self.terms("003", "45"), terms="NT30"),
                         ("NT30", 45, "20261110"))
        self.assertEqual(self.due(self.terms("003", "0"), terms="NT30"),
                         ("NT30", 0, "20260926"))

    def test_segments_with_no_values_leave_the_key_to_answer(self):
        self.assertEqual(self.due(self.terms("001"), self.terms("003"),
                                  terms="NT30"), ("NT30", 30, "20261026"))

    def test_the_net_deadline_is_the_last_one_stated(self):
        first, second = self.terms("001", "10", "3"), self.terms("002", "20", "2")
        self.assertEqual(self.due(first, second, self.terms("003", "30"))[1:],
                         (30, "20261026"))
        self.assertEqual(self.due(first, second)[1:], (20, "20261016"))
        self.assertEqual(self.due(first)[1:], (10, "20261006"))

    def test_a_net_deadline_of_0_beside_a_discount_is_no_deadline(self):
        """A number field sent 0 holds what one sent nothing holds."""
        zero = self.terms("003", "0")
        self.assertEqual(self.due(zero)[1:], (0, "20260926"))
        self.assertEqual(self.due(zero, self.terms("001", "10", "2"))[1:],
                         (10, "20261006"))
        self.assertEqual(self.due(zero, self.terms("002", "20"))[1:],
                         (20, "20261016"))

    def test_the_last_discount_is_the_larger_one_and_not_the_second(self):
        self.assertEqual(self.due(self.terms("001", "30", "2"),
                                  self.terms("002", "14", "1"))[1:],
                         (30, "20261026"))

    def test_days_padded_with_zeros_are_the_same_days(self):
        self.assertEqual(self.due(self.terms("003", "0030"))[1:], (30, "20261026"))
        self.assertEqual(self.due(self.terms("003", "00000030"))[1:],
                         (30, "20261026"))

    def test_the_same_terms_twice_are_the_terms(self):
        """Padded or not, and an empty segment in front says nothing."""
        self.assertEqual(self.due(self.terms("003"), self.terms("003", "30"),
                                  self.terms("003", "030"))[1:], (30, "20261026"))

    def test_a_segment_that_is_only_text_is_passed_over(self):
        """SAP's page gives 004 a text, STOCK TRANSPORT ORDER, and no days."""
        text = ('<E1EDK18 SEGMENT="1"><QUALF>004</QUALF>'
                "<ZTERM_TXT>STOCK TRANSPORT ORDER</ZTERM_TXT></E1EDK18>")
        self.assertEqual(self.due(text, self.terms("003", "30"))[1:], (30, "20261026"))

    def test_the_days_count_from_the_baseline_date(self):
        baseline = ('<E1EDK03 SEGMENT="1"><IDDAT>024</IDDAT>'
                    "<DATUM>20261001</DATUM></E1EDK03>")
        self.assertEqual(self.due(baseline, self.terms("003", "30"))[2], "20261031")

    def test_terms_that_cannot_be_read_are_refused_by_name(self):
        before = len(self.invoices())
        for segment, said in ((self.terms("003", "abc"), "QUALF 003 TAGE"),
                              (self.terms("003", "-5"), "QUALF 003 TAGE"),
                              (self.terms("003", "1000"), "QUALF 003 TAGE"),
                              (self.terms("002", "1.5"), "QUALF 002 TAGE"),
                              (self.terms("001", "10", "two"), "QUALF 001 PRZNT"),
                              (self.terms("003", "00001000"), "QUALF 003 TAGE"),
                              (self.terms("001", "10", "-2"), "from 0 to 100"),
                              (self.terms("001", "10", "150"), "from 0 to 100"),
                              (self.terms("003", "30") + self.terms("003", "60"),
                               "QUALF 003 TAGE twice, as 30 and as 60"),
                              (self.terms("001", "10", "2") + self.terms("001", "10", "3"),
                               "QUALF 001 PRZNT twice"),
                              (self.terms("", "30"), "QUALF (none)"),
                              (self.terms("005", None, "2"), "QUALF 005"),
                              (self.terms("003", "30") + self.terms("004", "30"),
                               "QUALF 004")):
            with self.subTest(segment):
                receipt = self.sent(segment, terms="NT30")
                self.assertEqual(receipt["STATUS"], "51", receipt)
                self.assertIn(said, receipt["STATUS_TEXT"])
        self.assertEqual(len(self.invoices()), before)


class TestTheCodesThisMockUsedToRead(SupplierInvoiceCase):
    """Refused by name, because read SAP's way they are another invoice."""

    OLD = (
        '<?xml version="1.0" encoding="utf-8"?><INVOIC02><IDOC BEGIN="1">'
        '<EDI_DC40 SEGMENT="1"><IDOCTYP>INVOIC02</IDOCTYP>'
        "<MESTYP>INVOIC</MESTYP></EDI_DC40>"
        '<E1EDK01 SEGMENT="1"><CURCY>EUR</CURCY></E1EDK01>'
        '<E1EDK02 SEGMENT="1"><QUALF>009</QUALF><BELNR>SUP-OLD</BELNR></E1EDK02>'
        '<E1EDK03 SEGMENT="1"><IDDAT>026</IDDAT><DATUM>20260926</DATUM></E1EDK03>'
        '<E1EDKA1 SEGMENT="1"><PARVW>LF</PARVW><PARTN>1000009</PARTN></E1EDKA1>'
        '<E1EDP01 SEGMENT="1"><POSEX>000010</POSEX><NETWR>1000.00</NETWR>'
        "<VGBEL>4500000100</VGBEL><VGPOS>00010</VGPOS></E1EDP01>"
        '<E1EDS01 SEGMENT="1"><SUMID>010</SUMID><SUMME>1190.00</SUMME></E1EDS01>'
        '<E1EDS01 SEGMENT="1"><SUMID>011</SUMID><SUMME>1000.00</SUMME></E1EDS01>'
        '<E1EDS01 SEGMENT="1"><SUMID>205</SUMID><SUMME>190.00</SUMME></E1EDS01>'
        "</IDOC></INVOIC02>")

    def refusal(self, body):
        before = len(self.invoices())
        receipt = self.send(body=body)
        self.assertEqual(receipt["STATUS"], "51", receipt)
        self.assertNotIn("APPLIED", receipt)
        self.assertEqual(len(self.invoices()), before)
        return receipt["STATUS_TEXT"]

    def test_an_old_invoice_posts_nothing_and_every_code_is_named(self):
        text = self.refusal(self.OLD)
        for old, new in (("205", "E1EDK04"), ("SUMID 010", "goes in 011"),
                         ("026", "goes in 012"), ("NETWR", "E1EDP26"),
                         ("VGBEL", "E1EDP02")):
            self.assertIn(old, text)
            self.assertIn(new, text)

    def test_each_old_code_is_enough_on_its_own(self):
        """In an invoice that is otherwise right, so nothing hides it."""
        good = invoic(reference="SUP-ONE-OLD")
        total = '<E1EDS01 SEGMENT="1"><SUMID>%s</SUMID><SUMME>%s</SUMME></E1EDS01>'
        order = ('<E1EDP02 SEGMENT="1"><QUALF>001</QUALF><BELNR>4500000100'
                 "</BELNR><ZEILE>00010</ZEILE></E1EDP02>")
        amount = ('<E1EDP26 SEGMENT="1"><QUALF>003</QUALF>'
                  "<BETRG>1000.00</BETRG></E1EDP26>")
        for said, old, new in (
                ("205", "</IDOC>", total % ("205", "190.00") + "</IDOC>"),
                ("SUMID 010", "</IDOC>", total % ("010", "1190.01") + "</IDOC>"),
                ("026", "<IDDAT>012</IDDAT>", "<IDDAT>026</IDDAT>"),
                ("NETWR", amount, "<NETWR>1000.00</NETWR>"),
                ("VGBEL", order, "<VGBEL>4500000100</VGBEL>")):
            self.assertEqual(good.count(old), 1, old)
            text = self.refusal(good.replace(old, new))
            self.assertIn(said, text)
            self.assertNotIn(";", text, "only the one code is named")


class TestPostingOneThroughOData(SupplierInvoiceCase):
    """A POST posts the invoice, as an inbound INVOIC does (#97, #154).

    It used to land a row and nothing else: no accounting document, no open
    item, nothing to say it was not posted, and a 201. An invoice that exists
    and can never be paid.
    """

    def post(self, **fields):
        body = dict({"CompanyCode": "1710", "InvoicingParty": "1000009",
                     "SupplierInvoiceIDByInvcgParty": "ODATA-1",
                     "InvoiceGrossAmount": "1190.00",
                     "DocumentCurrency": "EUR", "PaymentTerms": "NT30"},
                    **fields)
        return self.request("POST", SRV + "/A_SupplierInvoice?$format=json",
                            headers=self.csrf_token(), body=body)

    def test_its_cash_discounts_reach_the_payable(self):
        """#215: the four fields are SAP's, and posted as given."""
        status, _, created = self.post(SupplierInvoiceIDByInvcgParty="ODATA-DISC",
                                       CashDiscount1Days="10", CashDiscount1Percent="3",
                                       CashDiscount2Days="20", CashDiscount2Percent="1.5")
        self.assertEqual(status, 201, created)
        _, _, items = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json"
            % created["d"]["AccountingDocument"])
        [payable] = [row for row in items["d"]["results"] if row["Supplier"]]
        self.assertEqual(
            [Decimal(payable[name]) for name in ("CashDiscount1Days", "CashDiscount1Percent",
                                                 "CashDiscount2Days", "CashDiscount2Percent")],
            [10, 3, 20, Decimal("1.5")])

    def test_a_discount_no_terms_could_state_is_refused(self):
        for field, value in (("CashDiscount1Percent", "-5"), ("CashDiscount1Percent", "150"),
                             ("CashDiscount2Days", "-3"), ("CashDiscount1Days", "1000"),
                             ("CashDiscount2Percent", "NaN")):
            with self.subTest(field=field, value=value):
                before = len(self.invoices())
                status, _, answer = self.post(**{field: value})
                self.assertEqual(status, 400, answer)
                self.assertIn(field, answer["error"]["message"]["value"])
                self.assertEqual(len(self.invoices()), before)

    def test_net_payment_days_no_terms_could_state_are_refused(self):
        """#251: -5 posted a payable due five days before its baseline date."""
        for value in (-5, -1, 1000):
            with self.subTest(value=value):
                before = len(self.invoices())
                status, _, answer = self.post(NetPaymentDays=value)
                self.assertEqual(status, 400, answer)
                self.assertIn("NetPaymentDays is %s" % value,
                              answer["error"]["message"]["value"])
                self.assertEqual(len(self.invoices()), before)
        for value in (0, 999):
            with self.subTest(value=value):
                status, _, created = self.post(
                    SupplierInvoiceIDByInvcgParty="ODATA-NPD-%d" % value,
                    NetPaymentDays=value)
                self.assertEqual(status, 201, created)
                self.assertEqual(created["d"]["NetPaymentDays"], value)

    def test_a_whole_number_is_not_made_of_a_fraction_a_boolean_or_too_many_digits(self):
        """#260: 1.5 posted as 1 and true as 1. #230: 99999999999 was a 500."""
        for n, value in enumerate((1.5, True, False, 99999999999, 2 ** 31, -2 ** 31 - 1)):
            with self.subTest(value=value):
                before = len(self.invoices())
                status, _, answer = self.post(
                    SupplierInvoiceIDByInvcgParty="ODATA-INT-%d" % n, NetPaymentDays=value)
                self.assertEqual(status, 400, answer)
                self.assertIn("Invalid value '%s' for property 'NetPaymentDays'" % value,
                              answer["error"]["message"]["value"])
                self.assertEqual(len(self.invoices()), before)
        # In Int32's range but not in #251's: the due-date arithmetic it
        # used to reach was a 500.
        status, _, answer = self.post(SupplierInvoiceIDByInvcgParty="ODATA-INT-MAX",
                                      NetPaymentDays=2 ** 31 - 1)
        self.assertEqual(status, 400, answer)
        self.assertIn("NetPaymentDays is 2147483647", answer["error"]["message"]["value"])
        status, _, created = self.post(SupplierInvoiceIDByInvcgParty="ODATA-INT-W",
                                       NetPaymentDays=30.0)
        self.assertEqual(status, 201, created)
        self.assertEqual(created["d"]["NetPaymentDays"], 30)

    def test_it_posts_an_accounting_document_and_an_open_payable(self):
        status, _, created = self.post()
        self.assertEqual(status, 201)
        invoice = created["d"]
        self.assertEqual(invoice["SupplierInvoiceStatus"], "5", "posted")
        self.assertTrue(invoice["AccountingDocument"],
                        "and it names the document it posted")

        # checked against the cube, not against the invoice's own say-so
        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'&$format=json"
            % invoice["AccountingDocument"])
        payables = [r for r in body["d"]["results"]
                    if r["AccountingDocumentItemType"] == "K"]
        self.assertEqual(len(payables), 1)
        payable = payables[0]
        self.assertEqual(payable["Supplier"], "1000009")
        self.assertEqual(Decimal(payable["AmountInTransactionCurrency"]),
                         Decimal("1190.00"))
        self.assertEqual(payable["DebitCreditCode"], "H", "we owe it")
        self.assertEqual(payable["ClearingAccountingDocument"], "",
                         "open until something pays it")
        self.assertTrue(payable["NetDueDate"], "and it falls due")

    def test_the_number_comes_from_the_range_so_the_next_invoic_still_posts(self):
        """#154: the POST used to take the number the range would give next.

        It numbered from `MAX(existing) + 1`, so the following inbound INVOIC
        drew a number that was already there and could not post.
        """
        first = self.send(reference="SUP-BEFORE")["APPLIED"][0]["SUPPLIERINVOICE"]
        status, _, created = self.post(SupplierInvoiceIDByInvcgParty="ODATA-2")
        self.assertEqual(status, 201)
        through_odata = created["d"]["SupplierInvoice"]
        self.assertNotEqual(through_odata, first)

        receipt = self.send(reference="SUP-AFTER")
        self.assertEqual(receipt["STATUS"], "53",
                         receipt.get("STATUS_TEXT", ""))
        third = receipt["APPLIED"][0]["SUPPLIERINVOICE"]
        self.assertEqual(len({first, through_odata, third}), 3,
                         "three invoices, three numbers")

    def test_the_items_it_bills_against_are_recorded(self):
        status, _, created = self.post(
            SupplierInvoiceIDByInvcgParty="ODATA-3",
            to_SuplrInvcItemPurOrdRef=[{
                "PurchaseOrder": "4500000100", "PurchaseOrderItem": "00010",
                "SupplierInvoiceItemAmount": "1190.00",
                "QuantityInPurchaseOrderUnit": "10",
                "PurchaseOrderQuantityUnit": "PC",
                "SupplierInvoiceItemText": "Widgets"}])
        self.assertEqual(status, 201)
        invoice = created["d"]
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "/to_SuplrInvcItemPurOrdRef?$format=json"
            % (invoice["SupplierInvoice"], invoice["FiscalYear"]))
        items = body["d"]["results"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["PurchaseOrder"], "4500000100")
        self.assertEqual(Decimal(items[0]["SupplierInvoiceItemAmount"]),
                         Decimal("1190.00"))

    def test_items_that_do_not_come_to_the_total_are_not_posted(self):
        """`post_supplier_invoice`'s own rule, inherited rather than repeated."""
        before = len(self.invoices())
        status, _, body = self.post(
            SupplierInvoiceIDByInvcgParty="ODATA-4",
            to_SuplrInvcItemPurOrdRef=[{
                "PurchaseOrder": "4500000100", "PurchaseOrderItem": "00010",
                "SupplierInvoiceItemAmount": "900.00"}])
        self.assertEqual(status, 400)
        self.assertIn("items come to", body["error"]["message"]["value"])
        self.assertEqual(len(self.invoices()), before, "nothing was written")

    def test_what_it_refuses(self):
        before = len(self.invoices())

        # the document number is the range's to give, not the client's
        status, _, body = self.post(SupplierInvoice="5100009999")
        self.assertEqual(status, 400)
        self.assertIn("SupplierInvoice", body["error"]["message"]["value"])

        # and a field this route does not act on is named, not dropped
        status, _, body = self.post(AccountingDocument="0100000001")
        self.assertEqual(status, 400)
        message = body["error"]["message"]["value"]
        self.assertIn("AccountingDocument", message)
        self.assertIn("InvoicingParty", message, "and it says what it does take")

        status, _, body = self.post(InvoicingParty="")
        self.assertEqual(status, 400)

        self.assertEqual(len(self.invoices()), before, "none of them wrote")


class TestBlockingAnInvoice(SupplierInvoiceCase):
    """An invoice and the item that owes the money are one decision.

    Blocking the invoice and leaving its open item payable is the worst of
    both worlds: the invoice reads as blocked and the payment goes out anyway.
    Reported by mock-bank against 0.12.0 (#62).
    """

    def payable_of(self, accounting_document):
        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'%%20and%%20"
            "AccountingDocumentItemType%%20eq%%20'K'&$format=json"
            % accounting_document)
        return body["d"]["results"][0]

    def test_blocking_the_invoice_blocks_its_open_item(self):
        applied = self.send()["APPLIED"][0]
        self.assertEqual(self.payable_of(applied["ACCOUNTINGDOCUMENT"])
                         ["PaymentBlockingReason"], "")

        status, _, _ = self.request(
            "PATCH", SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]),
            body={"PaymentBlockingReason": "A"},
            headers=dict(self.csrf_token(), **{"If-Match": "*"}))
        self.assertEqual(status, 204)

        self.assertEqual(self.payable_of(applied["ACCOUNTINGDOCUMENT"])
                         ["PaymentBlockingReason"], "A",
                         "a payment run reads the item, not the invoice")

    def test_a_blocked_item_drops_out_of_the_payment_run_selection(self):
        applied = self.send(reference="SUP-BLOCK")["APPLIED"][0]
        selection = (CUBE + "?$filter=AccountingDocumentItemType%20eq%20'K'%20and%20"
                     "ClearingAccountingDocument%20eq%20''%20and%20"
                     "PaymentBlockingReason%20eq%20''&$format=json")

        _, _, before = self.get(selection)
        self.assertIn(applied["ACCOUNTINGDOCUMENT"],
                      [r["AccountingDocument"] for r in before["d"]["results"]])

        self.request(
            "PATCH", SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]),
            body={"PaymentBlockingReason": "A"},
            headers=dict(self.csrf_token(), **{"If-Match": "*"}))

        _, _, after = self.get(selection)
        self.assertNotIn(applied["ACCOUNTINGDOCUMENT"],
                         [r["AccountingDocument"] for r in after["d"]["results"]],
                         "blocked means a payment run does not pick it up")

    def test_unblocking_puts_it_back(self):
        applied = self.send(reference="SUP-UNBLOCK")["APPLIED"][0]
        key = (SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
               % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]))
        headers = dict(self.csrf_token(), **{"If-Match": "*"})

        self.request("PATCH", key, body={"PaymentBlockingReason": "A"},
                     headers=headers)
        self.request("PATCH", key, body={"PaymentBlockingReason": ""},
                     headers=headers)

        self.assertEqual(self.payable_of(applied["ACCOUNTINGDOCUMENT"])
                         ["PaymentBlockingReason"], "",
                         "and it is payable again")

    def test_the_payment_method_is_blank_by_default(self):
        """Blank is what SAP leaves when the vendor master decides.

        Confirmed with mock-bank rather than guessed: their example reads a
        blank method and `T` as a transfer, and skips anything else.
        """
        applied = self.send(reference="SUP-METHOD")["APPLIED"][0]
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "?$format=json" % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]))
        self.assertEqual(body["d"]["PaymentMethod"], "")


class TestClaimingAnInvoiceForAPaymentRun(SupplierInvoiceCase):
    """The state between open and cleared, so a second run can see it (#90).

    A run selected open items, paid them, and the fact that it had paid them
    lived only in its own memory until the statement came back days later. A
    second run started in between selected the same invoice and paid it
    again - one 1190.00 invoice paid 2380.00 - and the bank's duplicate check
    could not catch it, being keyed on a `MsgId` the second run made fresh.

    `PaymentRunID` and `PaymentRunDate` are F110's own key for a run, and
    saying which run holds an item is what a payment block cannot do: a block
    is one character and means nobody should pay this at all.
    """

    SELECTION = (CUBE + "?$filter=AccountingDocumentItemType%20eq%20'K'%20and%20"
                 "ClearingAccountingDocument%20eq%20''%20and%20"
                 "PaymentBlockingReason%20eq%20''%20and%20"
                 "PaymentRunID%20eq%20''&$format=json")

    def payable_of(self, accounting_document):
        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'%%20and%%20"
            "AccountingDocumentItemType%%20eq%%20'K'&$format=json"
            % accounting_document)
        return body["d"]["results"][0]

    def claim(self, applied, run="F110A", date="2026-10-05"):
        body = {"PaymentRunID": run}
        if date is not None:
            body["PaymentRunDate"] = date
        return self.request(
            "PATCH", SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]),
            body=body, headers=dict(self.csrf_token(), **{"If-Match": "*"}))

    def selected(self):
        _, _, body = self.get(self.SELECTION)
        return [r["AccountingDocument"] for r in body["d"]["results"]]

    def test_an_invoice_posts_with_no_run_on_it(self):
        """Nothing has selected it yet, and that is a state it can be in."""
        applied = self.send(reference="SUP-RUN0")["APPLIED"][0]
        item = self.payable_of(applied["ACCOUNTINGDOCUMENT"])
        self.assertEqual(item["PaymentRunID"], "")
        self.assertIsNone(item["PaymentRunDate"])

    def test_claiming_the_invoice_claims_its_open_item(self):
        """A run writes it on the invoice; the next run reads the item."""
        applied = self.send(reference="SUP-RUN1")["APPLIED"][0]

        status, _, _ = self.claim(applied, run="F110A")
        self.assertEqual(status, 204)

        item = self.payable_of(applied["ACCOUNTINGDOCUMENT"])
        self.assertEqual(item["PaymentRunID"], "F110A",
                         "a payment run reads the item, not the invoice")
        self.assertTrue(item["PaymentRunDate"],
                        "and the run date travelled with it")

    def test_a_claimed_item_drops_out_of_the_payment_run_selection(self):
        """The fault itself: the second run no longer sees it."""
        applied = self.send(reference="SUP-RUN2")["APPLIED"][0]
        document = applied["ACCOUNTINGDOCUMENT"]
        self.assertIn(document, self.selected(), "the first run selects it")

        self.claim(applied)

        self.assertNotIn(document, self.selected(),
                         "a second run started before the statement comes "
                         "back does not pay it again")

    def test_a_claim_is_not_a_block(self):
        """Two different states, and a run has to be able to tell them apart.

        A blocked item is one nobody should pay. A claimed item is one being
        paid right now. Reporting the second as the first would tell a
        treasury team to go and unblock something that is simply in flight.
        """
        applied = self.send(reference="SUP-RUN3")["APPLIED"][0]
        self.claim(applied)

        item = self.payable_of(applied["ACCOUNTINGDOCUMENT"])
        self.assertEqual(item["PaymentBlockingReason"], "",
                         "nothing blocked it")
        self.assertEqual(item["ClearingAccountingDocument"], "",
                         "and nothing has cleared it either - it is open, and "
                         "in flight")

    def test_releasing_the_claim_puts_it_back(self):
        """A run that was cancelled has to be able to let go."""
        applied = self.send(reference="SUP-RUN4")["APPLIED"][0]
        document = applied["ACCOUNTINGDOCUMENT"]
        self.claim(applied)
        self.assertNotIn(document, self.selected())

        status, _, _ = self.request(
            "PATCH", SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            % (applied["SUPPLIERINVOICE"], applied["FISCALYEAR"]),
            body={"PaymentRunID": "", "PaymentRunDate": None},
            headers=dict(self.csrf_token(), **{"If-Match": "*"}))
        self.assertEqual(status, 204)

        self.assertIn(document, self.selected(), "payable again")

    def test_a_run_identification_too_long_is_refused_not_truncated(self):
        """`LAUFI` is six characters. A seventh is a different run.

        Truncating would make two runs look like one, which is the fault this
        field exists to prevent rather than a formatting detail.
        """
        applied = self.send(reference="SUP-RUN5")["APPLIED"][0]

        status, _, body = self.claim(applied, run="F110-ABC")

        self.assertEqual(status, 400, body)
        self.assertEqual(self.payable_of(applied["ACCOUNTINGDOCUMENT"])
                         ["PaymentRunID"], "", "and nothing was claimed")


class TestADatePostedThroughTheRoute(SupplierInvoiceCase):
    """#200: the POST took a date and answered 500 saying it was not one.

    `_posting_fields` converted every value on to its V2 json form, so an
    `Edm.DateTime` arrived as `/Date(1790380800000)/` whatever the client
    sent, and `post_supplier_invoice`'s `[:10]` made `'/Date(1790'` of it.
    The route's own tests posted no dates and every other way in reads its
    dates off an IDoc, so nothing exercised the pair.
    """

    def post_invoice(self, **fields):
        import json
        headers = dict(self.csrf_token(),
                       **{"Content-Type": "application/json",
                          "Accept": "application/json"})
        payload = {"InvoicingParty": "1000009",
                   "InvoiceGrossAmount": "100.00",
                   "DocumentCurrency": "EUR"}
        payload.update(fields)
        return self.request("POST", SRV + "/A_SupplierInvoice",
                            body=json.dumps(payload), headers=headers)

    def posted_on(self, reference):
        _, _, body = self.get(
            SRV + "/A_SupplierInvoice?$format=json&$filter="
            "SupplierInvoiceIDByInvcgParty eq '%s'" % reference)
        [row] = body["d"]["results"]
        return row["PostingDate"]

    def test_an_iso_date_posts_the_invoice_on_that_date(self):
        status, _, body = self.post_invoice(
            SupplierInvoiceIDByInvcgParty="DATE-ISO",
            PostingDate="2026-09-26T00:00:00")
        self.assertEqual(status, 201, body)
        self.assertEqual(self.posted_on("DATE-ISO"), "/Date(1790380800000)/")

    def test_a_v2_date_posts_the_same_day(self):
        status, _, body = self.post_invoice(
            SupplierInvoiceIDByInvcgParty="DATE-V2",
            PostingDate="/Date(1790380800000)/")
        self.assertEqual(status, 201, body)
        self.assertEqual(self.posted_on("DATE-V2"), "/Date(1790380800000)/")

    def test_an_invoice_with_no_date_still_posts(self):
        status, _, body = self.post_invoice(
            SupplierInvoiceIDByInvcgParty="DATE-NONE")
        self.assertEqual(status, 201, body)
        self.assertTrue(self.posted_on("DATE-NONE").startswith("/Date("))


if __name__ == "__main__":
    unittest.main()
