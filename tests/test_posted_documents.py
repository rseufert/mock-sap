"""#227: a posted document is not changed or deleted through OData.

A supplier invoice, a billing document and a journal entry each posted an
accounting document and an open item. Ordinary writes took them apart: a
DELETE of the invoice left its payable open, a PATCH of its amount or terms
left the open item as it was, and a PATCH of a journal entry item's amount
changed the payable through a service that should only show it. What a client
may still change on an invoice - its payment block and payment run - stays
writable, and still reaches the open item.

`$metadata` says each of these, and the service enforces what it says: the V4
product service declared `Product` not deletable and a DELETE answered 204.
"""
from __future__ import annotations

import unittest
from xml.etree import ElementTree as ET

from support import MockServerCase
from test_goods_receipt import GoodsReceiptCase
from test_supplier_invoice import CUBE, SRV, SupplierInvoiceCase

JOURNAL = "/sap/opu/odata/sap/API_JOURNALENTRY_SRV"
BILLING = "/sap/opu/odata/sap/API_BILLING_DOCUMENT_SRV"
MATERIAL = "/sap/opu/odata/sap/API_MATERIAL_DOCUMENT_SRV"
PURCHASING = "/sap/opu/odata/sap/API_PURCHASEORDER_PROCESS_SRV"
PRODUCT_V4 = "/sap/opu/odata4/sap/api_product/srvd_a2x/sap/api_product/0001"
PRODUCT_V2 = "/sap/opu/odata/sap/API_PRODUCT_SRV"
SALES = "/sap/opu/odata/sap/API_SALES_ORDER_SRV"
SAP_NS = "{http://www.sap.com/Protocols/SAPData}"
EDM_V2 = "{http://schemas.microsoft.com/ado/2008/09/edm}"
EDM_V4 = "{http://docs.oasis-open.org/odata/ns/edm}"


class APostedSupplierInvoice(SupplierInvoiceCase):
    posted = 0

    def setUp(self):
        APostedSupplierInvoice.posted += 1
        receipt = self.send(reference="POSTED-%d" % self.posted)
        self.assertIn("APPLIED", receipt, receipt)
        self.applied = receipt["APPLIED"][0]
        self.invoice = (SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
                        % (self.applied["SUPPLIERINVOICE"], self.applied["FISCALYEAR"]))

    def write(self, method, path, body=None):
        headers = dict(self.csrf_token(), **{"If-Match": "*"})
        return self.request(method, path, body=body, headers=headers)

    def payable(self):
        _, _, body = self.get(
            CUBE + "?$filter=AccountingDocument%%20eq%%20'%s'%%20and%%20"
            "AccountingDocumentItemType%%20eq%%20'K'&$format=json"
            % self.applied["ACCOUNTINGDOCUMENT"])
        return body["d"]["results"]

    def journal_items(self):
        _, _, body = self.get(
            JOURNAL + "/A_JournalEntryItem?$filter=AccountingDocument%%20eq%%20'%s'"
            "&$format=json" % self.applied["ACCOUNTINGDOCUMENT"])
        return body["d"]["results"]

    def test_it_is_not_deleted_and_its_payable_stays_with_it(self):
        status, _, body = self.write("DELETE", self.invoice)
        self.assertEqual(status, 405, body)
        self.assertEqual(self.get(self.invoice + "?$format=json")[0], 200)
        self.assertEqual(len(self.payable()), 1)

    def test_what_it_posted_is_not_changed(self):
        before = self.payable()[0]
        for body in ({"InvoiceGrossAmount": "5.00"},
                     {"NetPaymentDays": 90, "PaymentTerms": "NT90"},
                     {"PaymentTerms": "NT90"},
                     {"InvoicingParty": "1000001"},
                     {"AccountingDocument": "0000000001"},
                     {"DueCalculationBaseDate": "/Date(1798761600000)/"},
                     {"DocumentCurrency": "USD"},
                     {"PostingDate": "/Date(1798761600000)/"},
                     {"CashDiscount1Percent": "3"},
                     {"CashDiscount2Days": "20"}):
            with self.subTest(body=body):
                status, _, answer = self.write("PATCH", self.invoice, body)
                self.assertEqual(status, 400, answer)
                self.assertIn("read-only", answer["error"]["message"]["value"])
        self.assertEqual(self.payable()[0], before)

    def test_its_payment_block_and_run_are_still_written_and_reach_the_payable(self):
        for body, field, value in (({"PaymentBlockingReason": "A"}, "PaymentBlockingReason", "A"),
                                   ({"PaymentBlockingReason": ""}, "PaymentBlockingReason", ""),
                                   ({"PaymentRunID": "F110A", "PaymentRunDate": "2026-10-05"},
                                    "PaymentRunID", "F110A")):
            with self.subTest(body=body):
                status, _, answer = self.write("PATCH", self.invoice, body)
                self.assertEqual(status, 204, answer)
                self.assertEqual(self.payable()[0][field], value)
        status, _, answer = self.write("PATCH", self.invoice,
                                       {"PaymentMethod": "T", "BPBankAccountInternalID": "0001"})
        self.assertEqual(status, 204, answer)

    def test_read_whole_and_sent_back_with_a_new_block_it_is_taken(self):
        """#250: every read-only property echoed at its own value was a 400, so
        a client replacing the entity with what it read could never block it."""
        _, _, read = self.get(self.invoice + "?$format=json")
        for method in ("PUT", "PATCH", "MERGE"):
            with self.subTest(method=method):
                block = {"PUT": "A", "PATCH": "B", "MERGE": ""}[method]
                body = dict(read["d"], PaymentBlockingReason=block)
                status, _, answer = self.write(method, self.invoice, body)
                self.assertEqual(status, 204, answer)
                self.assertEqual(self.payable()[0]["PaymentBlockingReason"], block)
                _, _, after = self.get(self.invoice + "?$format=json")
                self.assertEqual({name: value for name, value in after["d"].items()
                                  if value != read["d"][name]},
                                 {"PaymentBlockingReason": block} if block else {})

    def test_a_read_only_property_sent_at_its_own_value_in_another_spelling(self):
        _, _, read = self.get(self.invoice + "?$format=json")
        gross = read["d"]["InvoiceGrossAmount"]
        for body in ({"InvoiceGrossAmount": gross + "0", "PaymentBlockingReason": "A"},
                     {"PostingDate": read["d"]["PostingDate"], "PaymentBlockingReason": "B"},
                     {"PostingDate": self.iso(read["d"]["PostingDate"]),
                      "PaymentBlockingReason": "C"}):
            with self.subTest(body=body):
                status, _, answer = self.write("PATCH", self.invoice, body)
                self.assertEqual(status, 204, answer)

    @staticmethod
    def iso(stamp):
        from datetime import datetime, timezone
        millis = int(stamp[len("/Date("):-len(")/")])
        return datetime.fromtimestamp(millis / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    def test_sent_back_changed_it_is_still_refused_and_nothing_is_written(self):
        _, _, read = self.get(self.invoice + "?$format=json")
        before = self.payable()[0]
        for method in ("PUT", "PATCH"):
            for name, value in (("InvoiceGrossAmount", "5.00"),
                                ("InvoicingParty", "1000001"),
                                ("CreatedByUser", "SOMEONE")):
                with self.subTest(method=method, name=name):
                    body = dict(read["d"], PaymentBlockingReason="A", **{name: value})
                    status, _, answer = self.write(method, self.invoice, body)
                    self.assertEqual(status, 400, answer)
                    self.assertIn(name, answer["error"]["message"]["value"])
        self.assertEqual(self.payable()[0], before)
        _, _, after = self.get(self.invoice + "?$format=json")
        self.assertEqual(after["d"], read["d"])

    def test_a_stamp_that_is_not_one_is_400_not_412(self):
        """#258: "yesterday" and 5 were told the entity changed since the read,
        and a null was told so in Python's words."""
        _, _, read = self.get(SALES + "/A_SalesOrder?$top=1&$format=json")
        order = read["d"]["results"][0]
        path = SALES + "/A_SalesOrder('%s')" % order["SalesOrder"]
        for value, says in (("yesterday", "Invalid value 'yesterday'"),
                            (5, "Invalid value '5'"),
                            (None, "LastChangeDate")):
            with self.subTest(value=value):
                status, _, answer = self.write("PATCH", path, {
                    "LastChangeDate": value, "PurchaseOrderByCustomer": "NOT-WRITTEN"})
                self.assertEqual(status, 400, answer)
                message = answer["error"]["message"]["value"]
                self.assertIn(says, message)
                self.assertNotIn("changed after it was read", message)
                self.assertNotIn("None", message)
        _, _, now = self.get(path + "?$format=json")
        self.assertEqual(now["d"]["PurchaseOrderByCustomer"], order["PurchaseOrderByCustomer"])

    def test_sent_back_after_it_changed_it_is_412_and_says_why(self):
        """A stale LastChangeDate was refused as read-only, which told the
        client it had tried a forbidden write; its copy was only out of date."""
        _, _, read = self.get(SALES + "/A_SalesOrder?$top=1&$format=json")
        order = read["d"]["results"][0]
        path = SALES + "/A_SalesOrder('%s')" % order["SalesOrder"]
        body = {name: value for name, value in order.items()
                if not isinstance(value, dict) or "__deferred" in value}
        status, _, answer = self.write("PUT", path, dict(body, PurchaseOrderByCustomer="ONE"))
        self.assertEqual(status, 204, answer)
        status, _, answer = self.write("PUT", path, dict(body, PurchaseOrderByCustomer="TWO"))
        self.assertEqual(status, 412, answer)
        message = answer["error"]["message"]["value"]
        self.assertIn("LastChangeDate", message)
        self.assertIn("changed after it was read", message)
        self.assertNotIn("read-only", message)
        _, _, now = self.get(path + "?$format=json")
        self.assertEqual(now["d"]["PurchaseOrderByCustomer"], "ONE")
        # Both sides as a V2 read gives them, so they compare by eye (#255).
        self.assertIn("LastChangeDate is %s here and %s in the request"
                      % (now["d"]["LastChangeDate"], order["LastChangeDate"]), message)

    def test_its_items_are_neither_changed_nor_deleted(self):
        _, _, body = self.get(self.invoice + "/to_SuplrInvcItemPurOrdRef?$format=json")
        item = body["d"]["results"][0]
        path = (SRV + "/A_SuplrInvcItemPurOrdRef(SupplierInvoice='%s',FiscalYear='%s',"
                "SupplierInvoiceItem='%s')" % (item["SupplierInvoice"], item["FiscalYear"],
                                               item["SupplierInvoiceItem"]))
        self.assertEqual(self.write("PATCH", path, {"SupplierInvoiceItemAmount": "1.00"})[0], 405)
        self.assertEqual(self.write("DELETE", path)[0], 405)
        self.assertEqual(self.get(path + "?$format=json")[0], 200)

    def test_its_journal_entry_is_neither_changed_nor_deleted(self):
        before = self.payable()[0]
        items = self.journal_items()
        self.assertTrue(items)
        for item in items:
            path = (JOURNAL + "/A_JournalEntryItem(AccountingDocument='%s',CompanyCode='%s',"
                    "FiscalYear='%s',AccountingDocumentItem='%s')"
                    % (item["AccountingDocument"], item["CompanyCode"], item["FiscalYear"],
                       item["AccountingDocumentItem"]))
            with self.subTest(item=item["AccountingDocumentItem"]):
                for method, body in (("PATCH", {"AmountInTransactionCurrency": "5.00"}),
                                     ("MERGE", {"DocumentItemText": "changed"}),
                                     ("PUT", {"AmountInTransactionCurrency": "5.00"}),
                                     ("DELETE", None)):
                    status, _, answer = self.write(method, path, body)
                    self.assertEqual(status, 405, (method, answer))
        header = (JOURNAL + "/A_JournalEntry(AccountingDocument='%s',CompanyCode='%s',"
                  "FiscalYear='%s')" % (items[0]["AccountingDocument"], items[0]["CompanyCode"],
                                        items[0]["FiscalYear"]))
        self.assertEqual(self.write("PATCH", header, {"DocumentReferenceID": "X"})[0], 405)
        self.assertEqual(self.write("DELETE", header)[0], 405)
        self.assertEqual(self.journal_items(), items)
        self.assertEqual(self.payable()[0], before)

    def test_a_batch_is_refused_the_same(self):
        boundary, changeset = "batch_1", "changeset_1"
        relative = self.invoice[len(SRV) + 1:]
        body = ("--%s\r\nContent-Type: multipart/mixed; boundary=%s\r\n\r\n"
                "--%s\r\nContent-Type: application/http\r\nContent-Transfer-Encoding: binary\r\n\r\n"
                "DELETE %s HTTP/1.1\r\nIf-Match: *\r\n\r\n\r\n--%s--\r\n--%s--\r\n"
                % (boundary, changeset, changeset, relative, changeset, boundary))
        headers = dict(self.csrf_token(),
                       **{"Content-Type": "multipart/mixed; boundary=%s" % boundary})
        status, _, answer = self.request("POST", SRV + "/$batch", body=body, headers=headers, raw=True)
        self.assertIn(b"405", answer)
        self.assertEqual(self.get(self.invoice + "?$format=json")[0], 200)
        self.assertEqual(len(self.payable()), 1)


class APostedBillingDocument(MockServerCase):
    def test_it_is_neither_changed_nor_deleted(self):
        _, _, body = self.get(BILLING + "/A_BillingDocument?$top=1&$format=json")
        document = body["d"]["results"][0]
        path = BILLING + "/A_BillingDocument('%s')" % document["BillingDocument"]
        headers = dict(self.csrf_token(), **{"If-Match": "*"})
        self.assertEqual(self.request("PATCH", path, body={"TotalNetAmount": "1.00"},
                                      headers=headers)[0], 405)
        self.assertEqual(self.request("DELETE", path, headers=headers)[0], 405)
        _, _, after = self.get(path + "?$format=json")
        self.assertEqual(after["d"]["TotalNetAmount"], document["TotalNetAmount"])


class ALineIsNotAddedToAPostedDocument(APostedSupplierInvoice):
    """#248: a create reached what #227 closed to an update.

    A journal entry item added to the invoice's accounting document left it
    9999.00 out of balance with the payable unchanged; an invoice item added to
    the invoice left its items no longer adding up to its net. Each line now
    comes only with the document that posts it.
    """

    def entry(self):
        return (JOURNAL + "/A_JournalEntry(AccountingDocument='%s',CompanyCode='%s',"
                "FiscalYear='%s')" % (self.applied["ACCOUNTINGDOCUMENT"],
                                      self.journal_items()[0]["CompanyCode"],
                                      self.applied["FISCALYEAR"]))

    def balance(self):
        return sum(float(line["AmountInTransactionCurrency"])
                   * (1 if line["DebitCreditCode"] == "S" else -1)
                   for line in self.journal_items())

    def items(self):
        _, _, body = self.get(self.invoice + "/to_SuplrInvcItemPurOrdRef?$format=json")
        return body["d"]["results"]

    def test_a_journal_entry_item_is_not_added_directly_or_through_its_entry(self):
        before = self.journal_items()
        line = {"AccountingDocument": self.applied["ACCOUNTINGDOCUMENT"],
                "CompanyCode": before[0]["CompanyCode"],
                "FiscalYear": self.applied["FISCALYEAR"], "GLAccount": "0000400000",
                "AmountInTransactionCurrency": "9999.00", "DebitCreditCode": "S"}
        for path in (JOURNAL + "/A_JournalEntryItem", self.entry() + "/to_JournalEntryItem"):
            with self.subTest(path=path):
                status, _, answer = self.write("POST", path, line)
                self.assertEqual(status, 405, answer)
                self.assertIn("not creatable", answer["error"]["message"]["value"])
        self.assertEqual(len(self.journal_items()), len(before))
        self.assertAlmostEqual(self.balance(), 0.0, places=2)
        self.assertEqual(len(self.payable()), 1)

    def test_a_journal_entry_is_not_posted_through_odata(self):
        # API_JOURNALENTRY_SRV shows what was posted elsewhere: an entry
        # stored here would have no lines that balance and no open items.
        status, _, answer = self.write("POST", JOURNAL + "/A_JournalEntry", {
            "CompanyCode": "1710", "FiscalYear": self.applied["FISCALYEAR"]})
        self.assertEqual(status, 405, answer)

    def test_an_invoice_item_is_not_added_directly_or_through_its_invoice(self):
        before = self.items()
        item = {"SupplierInvoice": self.applied["SUPPLIERINVOICE"],
                "FiscalYear": self.applied["FISCALYEAR"],
                "SupplierInvoiceItemAmount": "5.00"}
        for path in (SRV + "/A_SuplrInvcItemPurOrdRef",
                     self.invoice + "/to_SuplrInvcItemPurOrdRef"):
            with self.subTest(path=path):
                self.assertEqual(self.write("POST", path, item)[0], 405)
        self.assertEqual(self.items(), before)

    def test_nor_in_a_batch(self):
        before = len(self.journal_items())
        boundary, changeset = "batch_248", "changeset_248"
        relative = "A_JournalEntryItem"
        line = ('{"AccountingDocument":"%s","CompanyCode":"%s","FiscalYear":"%s",'
                '"AmountInTransactionCurrency":"1.00","DebitCreditCode":"S"}'
                % (self.applied["ACCOUNTINGDOCUMENT"], self.journal_items()[0]["CompanyCode"],
                   self.applied["FISCALYEAR"]))
        body = ("--%s\r\nContent-Type: multipart/mixed; boundary=%s\r\n\r\n"
                "--%s\r\nContent-Type: application/http\r\n"
                "Content-Transfer-Encoding: binary\r\n\r\n"
                "POST %s HTTP/1.1\r\nContent-Type: application/json\r\n\r\n%s\r\n"
                "--%s--\r\n--%s--\r\n"
                % (boundary, changeset, changeset, relative, line, changeset, boundary))
        headers = dict(self.csrf_token(),
                       **{"Content-Type": "multipart/mixed; boundary=%s" % boundary})
        _, _, answer = self.request("POST", JOURNAL + "/$batch", body=body,
                                    headers=headers, raw=True)
        self.assertIn(b"405", answer)
        self.assertEqual(len(self.journal_items()), before)

    def test_the_invoice_still_posts_with_its_items(self):
        # The deep insert that posts a document is how its lines are made.
        status, _, answer = self.write("POST", SRV + "/A_SupplierInvoice", {
            "CompanyCode": "1710", "InvoicingParty": "1000001",
            "SupplierInvoiceIDByInvcgParty": "DEEP-248", "DocumentCurrency": "EUR",
            "InvoiceGrossAmount": "100.00", "PostingDate": "/Date(1791763200000)/",
            "DocumentDate": "/Date(1791763200000)/",
            "to_SuplrInvcItemPurOrdRef": [{
                "PurchaseOrder": "4500000100", "PurchaseOrderItem": "00010",
                "SupplierInvoiceItemAmount": "100.00"}]})
        self.assertEqual(status, 201, answer)
        _, _, items = self.get(
            SRV + "/A_SupplierInvoice(SupplierInvoice='%s',FiscalYear='%s')"
            "/to_SuplrInvcItemPurOrdRef?$format=json"
            % (answer["d"]["SupplierInvoice"], answer["d"]["FiscalYear"]))
        self.assertEqual(len(items["d"]["results"]), 1)


class ALineIsNotAddedToAPostedBillingDocument(MockServerCase):
    def test_nor_is_a_billing_document_created_beside_its_order(self):
        _, _, body = self.get(BILLING + "/A_BillingDocument?$top=1&$format=json")
        document = body["d"]["results"][0]["BillingDocument"]
        _, _, items = self.get(BILLING + "/A_BillingDocument('%s')/to_Item?$format=json"
                               % document)
        headers = dict(self.csrf_token(), **{"If-Match": "*"})
        for path, payload in (
                (BILLING + "/A_BillingDocument", {"SoldToParty": "17100001"}),
                (BILLING + "/A_BillingDocumentItem",
                 {"BillingDocument": document, "NetAmount": "1.00"}),
                (BILLING + "/A_BillingDocument('%s')/to_Item" % document,
                 {"NetAmount": "1.00"})):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", path, body=payload,
                                              headers=headers)[0], 405)
        _, _, after = self.get(BILLING + "/A_BillingDocument('%s')/to_Item?$format=json"
                               % document)
        self.assertEqual(after, items)


class ALineIsNotAddedToAPostedGoodsReceipt(GoodsReceiptCase):
    def test_a_material_document_item_comes_only_with_its_receipt(self):
        document, year = self.receive(delivery_note="DN-248")
        header = (MATERIAL + "/A_MaterialDocumentHeader(MaterialDocument='%s',"
                  "MaterialDocumentYear='%s')" % (document, year))
        line = {"PurchaseOrder": "4500000100", "PurchaseOrderItem": "00010",
                "Material": "M-1", "Plant": "1710", "QuantityInEntryUnit": "90.000",
                "EntryUnit": "PC"}
        for path, payload in (
                (header + "/to_MaterialDocumentItem", line),
                (MATERIAL + "/A_MaterialDocumentItem",
                 dict(line, MaterialDocument=document, MaterialDocumentYear=year))):
            with self.subTest(path=path):
                self.assertEqual(self.post_json(path, payload)[0], 405)
        _, _, items = self.get(header + "/to_MaterialDocumentItem?$format=json")
        self.assertEqual([i["QuantityInEntryUnit"] for i in items["d"]["results"]],
                         ["10.000"])


class APurchaseOrderIsNotDeleted(GoodsReceiptCase):
    """#249: SAP never deletes a purchase order; its items are flagged.

    SAP KBA 3773492: "Physical deletion of a Purchase Order is not
    supported", and the deletion indicator is refused while a goods receipt
    exists. A DELETE here removed the order a receipt and an invoice match
    against.
    """

    def test_neither_it_nor_its_item_is_deleted(self):
        _, _, body = self.get(PURCHASING + "/A_PurchaseOrderItem?$top=1&$format=json")
        line = body["d"]["results"][0]
        number, position = line["PurchaseOrder"], line["PurchaseOrderItem"]
        self.receive(delivery_note="DN-249", purchase_order=number, position=position)
        order = PURCHASING + "/A_PurchaseOrder('%s')" % number
        item = (PURCHASING + "/A_PurchaseOrderItem(PurchaseOrder='%s',"
                "PurchaseOrderItem='%s')" % (number, position))
        headers = dict(self.csrf_token(), **{"If-Match": "*"})
        for path in (item, order):
            with self.subTest(path=path):
                status, _, answer = self.request("DELETE", path, headers=headers)
                self.assertEqual(status, 405, answer)
                self.assertEqual(self.get(path + "?$format=json")[0], 200)
        v4 = "/sap/opu/odata4/sap/api_purchaseorder/srvd_a2x/sap/api_purchaseorder/0001"
        self.assertEqual(self.request("DELETE", v4 + "/PurchaseOrder('%s')" % number,
                                      headers=headers)[0], 405)


class MetadataSaysWhatIsEnforced(MockServerCase):
    def v2_set(self, service, name):
        _, _, raw = self.get(service + "/$metadata", raw=True)
        for entity_set in ET.fromstring(raw).iter(EDM_V2 + "EntitySet"):
            if entity_set.get("Name") == name:
                return entity_set
        self.fail("no entity set %s" % name)

    def test_v2_sets_declare_what_they_take(self):
        for service, name, creatable, updatable, deletable in (
                (SRV, "A_SupplierInvoice", "true", "true", "false"),
                (SRV, "A_SuplrInvcItemPurOrdRef", "false", "false", "false"),
                (JOURNAL, "A_JournalEntry", "false", "false", "false"),
                (JOURNAL, "A_JournalEntryItem", "false", "false", "false"),
                (BILLING, "A_BillingDocument", "false", "false", "false"),
                (BILLING, "A_BillingDocumentItem", "false", "false", "false"),
                (MATERIAL, "A_MaterialDocumentHeader", "true", "true", "true"),
                (MATERIAL, "A_MaterialDocumentItem", "false", "true", "true"),
                (PURCHASING, "A_PurchaseOrder", "true", "true", "false"),
                (PURCHASING, "A_PurchaseOrderItem", "true", "true", "false"),
                (PRODUCT_V2, "A_Product", "true", "true", "true")):
            with self.subTest(set=name):
                entity_set = self.v2_set(service, name)
                self.assertEqual(entity_set.get(SAP_NS + "creatable"), creatable)
                self.assertEqual(entity_set.get(SAP_NS + "updatable"), updatable)
                self.assertEqual(entity_set.get(SAP_NS + "deletable"), deletable)

    def test_the_v4_product_is_not_deleted_as_its_metadata_says(self):
        _, _, raw = self.get(PRODUCT_V4 + "/$metadata", raw=True)
        deletable = [
            value.get("Bool") for annotations in ET.fromstring(raw).iter(EDM_V4 + "Annotations")
            if annotations.get("Target", "").endswith("/Product")
            for value in annotations.iter(EDM_V4 + "PropertyValue")
            if value.get("Property") == "Deletable"]
        self.assertEqual(deletable, ["false"])
        _, _, body = self.get(PRODUCT_V4 + "/Product?$top=1")
        product = body["value"][0]["Product"]
        status, _, _ = self.request("DELETE", PRODUCT_V4 + "/Product('%s')" % product,
                                    headers=dict(self.csrf_token(), **{"If-Match": "*"}))
        self.assertEqual(status, 405)
        self.assertEqual(self.get(PRODUCT_V4 + "/Product('%s')" % product)[0], 200)


if __name__ == "__main__":
    unittest.main()
