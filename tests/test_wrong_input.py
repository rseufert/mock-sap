"""#230 and #240: input the mock could not read answered 500 or was taken.

Each of these was a 500 "Unexpected mock failure", or was accepted and then
meant something no client asked for. Each is now a 400 that names what it
could not read - or, for a BAPI, an `E` row in `RETURN` - or is read the way
the rest of the mock reads the same thing.
"""
from __future__ import annotations

import json
import unittest

from support import SRV
from test_atomic import V4, PostingCase

BIG = "99999999999999999999"
SI = "/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV"
MD = "/sap/opu/odata/sap/API_MATERIAL_DOCUMENT_SRV"
GW = "/sap/opu/odata/IWBEP/GWSAMPLE_BASIC"
OUTBOUND = "/sap/opu/odata/sap/API_OUTBOUND_DELIVERY_SRV"


class WrongInputCase(PostingCase):
    def send(self, method, path, body=None, content_type="application/json"):
        headers = dict(self.csrf_token(), **{"Content-Type": content_type,
                                             "Accept": "application/json"})
        if isinstance(body, str):
            body = body.encode("utf-8")
        return self.request(method, path, body=body, headers=headers)

    def refused(self, method, path, body=None, says="", **kw):
        status, _, answer = self.send(method, path, body, **kw)
        self.assertEqual(status, 400, answer)
        message = answer["error"]["message"]
        message = message["value"] if isinstance(message, dict) else message
        self.assertIn(says, message)
        return message

    def bapi_refused(self, name, params, field):
        answer = self.rfc(name, params)
        self.assertEqual([m["TYPE"] for m in answer["RETURN"]], ["E"], answer)
        self.assertEqual(answer["RETURN"][0]["FIELD"], field, answer)
        return answer["RETURN"][0]["MESSAGE"]


class BodiesOfTheWrongShape(WrongInputCase):
    def test_an_idoc_route_reads_a_json_object(self):
        for body, says in (("{bad", "not valid JSON"), ("[1]", "not an array")):
            with self.subTest(body=body):
                self.refused("POST", "/sap/bc/idoc/generate", body, says)
        self.refused("PUT", "/sap/bc/idoc/0000000000000001/status", "x", "not valid JSON")

    def test_a_json_batch_holds_requests_that_are_objects(self):
        self.refused("POST", V4 + "/$batch", "[1]", '"requests" array')
        self.refused("POST", V4 + "/$batch", '{"requests":[1]}', "Request 1 of the $batch")

    def test_a_deep_insert_into_a_posting_route_holds_its_items_to_objects(self):
        invoice = {"CompanyCode": "1710", "InvoicingParty": "1000009",
                   "SupplierInvoiceIDByInvcgParty": "W230", "InvoiceGrossAmount": "10.00",
                   "DocumentCurrency": "EUR"}
        for items in ([5], {"results": 7}):
            with self.subTest(items=items):
                self.refused("POST", SI + "/A_SupplierInvoice",
                             json.dumps(dict(invoice, to_SuplrInvcItemPurOrdRef=items)),
                             "to_SuplrInvcItemPurOrdRef")
        self.refused("POST", MD + "/A_MaterialDocumentHeader",
                     json.dumps({"ReferenceDocument": "W230",
                                 "to_MaterialDocumentItem": "abc"}),
                     "to_MaterialDocumentItem")
        self.assertEqual(self.get(SI + "/A_SupplierInvoice?$format=json&$filter="
                                  "SupplierInvoiceIDByInvcgParty%20eq%20'W230'")[2]
                         ["d"]["results"], [])

    def test_null_items_are_no_items_as_before(self):
        status, _, answer = self.send("POST", SI + "/A_SupplierInvoice", json.dumps({
            "CompanyCode": "1710", "InvoicingParty": "1000009",
            "SupplierInvoiceIDByInvcgParty": "W230-NULL", "InvoiceGrossAmount": "10.00",
            "DocumentCurrency": "EUR", "to_SuplrInvcItemPurOrdRef": None}))
        self.assertEqual(status, 201, answer)

    def test_a_multipart_boundary_is_ascii(self):
        self.refused("POST", SRV + "/$batch", "--bé\r\n--bé--\r\n",
                     "not ASCII", content_type="multipart/mixed; boundary=bé")


class NumbersTooLargeOrNotNumbers(WrongInputCase):
    def test_a_count_or_offset_past_what_sqlite_holds(self):
        for path in (SRV + "/A_SalesOrder?$format=json&$top=" + BIG,
                     SRV + "/A_SalesOrder?$format=json&$skip=" + BIG,
                     V4 + "/SalesOrder?$apply=groupby((SoldToParty))/top(%s)" % BIG,
                     "/sap/bc/idoc?limit=" + BIG,
                     "/_mock/requests?limit=" + BIG):
            with self.subTest(path=path):
                self.refused("GET", path, says="is at most 9223372036854775807")

    def test_a_seed_of_infinity(self):
        self.refused("POST", "/_mock/reset", '{"seed": 1e999}', "seed is a whole number")

    def test_a_filter_number_past_an_integer_is_compared_not_refused(self):
        # A valid literal: no order is worth that much, and none is listed.
        status, _, body = self.send(
            "GET", SRV + "/A_SalesOrder?$format=json&$filter=TotalNetAmount%20gt%20" + BIG)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["d"]["results"], [])
        status, _, body = self.send(
            "GET", SRV + "/A_SalesOrder?$format=json&$filter=TotalNetAmount%20gt%20-" + BIG)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["d"]["results"])

    def test_an_amount_too_large_for_any_abap_field_is_an_e_row(self):
        params = {
            "DOCUMENTHEADER": {"COMP_CODE": "1710", "PSTNG_DATE": "20261101",
                               "DOC_DATE": "20261101", "USERNAME": "X"},
            "ACCOUNTGL": [{"ITEMNO_ACC": "0000000001", "GL_ACCOUNT": "0000400000"},
                          {"ITEMNO_ACC": "0000000002", "GL_ACCOUNT": "0000400000"}],
            "CURRENCYAMOUNT": [
                {"ITEMNO_ACC": "0000000001", "CURRENCY": "EUR", "AMT_DOCCUR": "1e40"},
                {"ITEMNO_ACC": "0000000002", "CURRENCY": "EUR", "AMT_DOCCUR": "-1.00"}]}
        message = self.bapi_refused("BAPI_ACC_DOCUMENT_POST", params, "AMT_DOCCUR")
        self.assertIn("too large", message)

    def test_a_count_of_rows_is_whole_and_not_negative(self):
        for name in ("ROWCOUNT", "ROWSKIPS"):
            for value in (-1, 1.5):
                with self.subTest(name=name, value=value):
                    self.refused("POST", "/sap/bc/rfc/RFC_READ_TABLE",
                                 json.dumps({"QUERY_TABLE": "A_SalesOrder", name: value}),
                                 name)
        self.bapi_refused("BAPI_CUSTOMER_GETLIST", {"MAXROWS": -1}, "MAXROWS")

    def test_a_price_is_for_some_units(self):
        message = self.bapi_refused("BAPI_PO_CREATE1", {
            "POHEADER": {"VENDOR": "1000009"},
            "POITEM": [{"MATERIAL": "TG11", "QUANTITY": "1", "NET_PRICE": "10",
                        "PRICE_UNIT": 0}]}, "PRICE_UNIT")
        self.assertIn("no units", message)


class Queries(WrongInputCase):
    def test_a_structured_property_and_one_of_its_fields(self):
        base = GW + "/BusinessPartnerSet('0100000001')"
        status, _, whole = self.send("GET", base + "?$format=json")
        self.assertEqual(status, 200, whole)
        status, _, body = self.send("GET", base + "/Address?$format=json")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["d"]["Address"]["City"], whole["d"]["Address"]["City"])
        status, _, body = self.send("GET", base + "/Address/City?$format=json")
        self.assertEqual((status, body["d"]), (200, {"City": whole["d"]["Address"]["City"]}))
        status, _, _ = self.send("GET", base + "/Address/Nowhere")
        self.assertEqual(status, 404)

    def test_options_that_are_not_a_condition(self):
        self.refused("POST", "/sap/bc/rfc/RFC_READ_TABLE",
                     json.dumps({"QUERY_TABLE": "A_SalesOrder",
                                 "OPTIONS": [{"TEXT": "SalesOrder = "}]}),
                     "is not a condition")

    def test_a_filter_nested_past_the_stack(self):
        self.refused("GET", SRV + "/A_SalesOrder?$format=json&$filter="
                     + "(" * 1200 + "SalesOrder%20eq%20'1'" + ")" * 1200,
                     says="nested too deeply")


class ADelvryLineWithNoQuantity(WrongInputCase):
    """#240: read as the delivery BAPI reads the same line - what is open."""

    def delvry(self, order, quantity):
        body = ('<?xml version="1.0"?><DELVRY07><IDOC BEGIN="1"><EDI_DC40 SEGMENT="1">'
                "<IDOCTYP>DELVRY07</IDOCTYP><MESTYP>DELVRY</MESTYP></EDI_DC40>"
                '<E1EDL20 SEGMENT="1"><E1EDL24 SEGMENT="1"><LFIMG>%s</LFIMG>'
                "<VGBEL>%s</VGBEL><VGPOS>000010</VGPOS></E1EDL24></E1EDL20></IDOC>"
                "</DELVRY07>" % (quantity, order))
        status, _, receipt = self.send("POST", "/sap/bc/idoc", body,
                                       content_type="application/xml")
        self.assertEqual(status, 201, receipt)
        return receipt

    def test_it_delivers_what_is_open(self):
        for quantity in ("", "0"):
            with self.subTest(quantity=quantity):
                order = self.an_order(quantity="5")
                self.assertEqual(self.delvry(order, quantity)["STATUS"], "53")
                self.assertEqual(self.delivered(order), [("000010", "5.000")])

    def test_and_with_nothing_open_it_posts_nothing(self):
        order = self.an_order(quantity="5")
        self.delvry(order, "5")
        receipt = self.delvry(order, "")
        self.assertEqual(receipt["STATUS"], "51")
        self.assertIn("names no quantity, and nothing is open", receipt["STATUS_TEXT"])
        self.assertEqual(self.delivered(order), [("000010", "5.000")])


if __name__ == "__main__":
    unittest.main()
