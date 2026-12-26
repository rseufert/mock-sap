"""All of it or none of it: a write that fails partway leaves nothing behind.

Two places a partial write used to stay committed (#92). A deep insert wrote
its header and then its children, each committing as it went, so a refused
third item left a header and two items for an order the client was told did
not exist. And a changeset rolled back when a member *answered* with an
error, but not when one raised something nobody had turned into an answer.

Everything here is counted before and after rather than read off a response:
the response to a failed write is an error either way, and what matters is
what the database holds once it has been sent.
"""
from __future__ import annotations

import sqlite3
import unittest

from support import MockServerCase, SRV

from mocksap import batch  # noqa: E402 - support puts the checkout on the path

V4 = "/sap/opu/odata4/sap/api_salesorder/srvd_a2x/sap/api_salesorder/0001"
ORDER = {"SalesOrderType": "OR", "SalesOrganization": "1710",
         "DistributionChannel": "10", "OrganizationDivision": "00",
         "SoldToParty": "1000001", "TransactionCurrency": "EUR"}
ITEM = {"Material": "TG11", "RequestedQuantity": "2", "NetAmount": "1000.00",
        "RequestedQuantityUnit": "PC"}


class AtomicCase(MockServerCase):
    def count(self, entity_set):
        status, _, raw = self.get(SRV + "/%s/$count" % entity_set, raw=True)
        self.assertEqual(status, 200)
        return int(raw)

    def held(self):
        return self.count("A_SalesOrder"), self.count("A_SalesOrderItem")


class TestADeepInsertThatFailsPartway(AtomicCase):
    def post(self, items):
        return self.request("POST", SRV + "/A_SalesOrder",
                            body=dict(ORDER, to_Item=items),
                            headers=self.csrf_token())

    def test_a_refused_child_takes_the_header_with_it(self):
        before = self.held()
        status, _, body = self.post([ITEM, ITEM, dict(ITEM, NoSuchProperty="x")])

        self.assertEqual(status, 400, body)
        self.assertEqual(self.held(), before,
                         "no header, and neither of the two items before it")

    def test_a_child_that_is_not_an_object_is_refused_by_name(self):
        """400 and the property, not a 500 and a Python error (#151).

        Each of these used to reach `insert` as an entity and fail on the
        first thing it was asked, which a client saw as the server breaking.
        """
        for entry in (5, "x", None, [ITEM], True):
            with self.subTest(entry=entry):
                before = self.held()
                status, _, body = self.post([ITEM, entry])

                self.assertEqual(status, 400, body)
                message = body["error"]["message"]["value"]
                self.assertIn("to_Item", message)
                self.assertIn("entry 2", message)
                self.assertNotIn("object has no attribute", message)
                self.assertEqual(self.held(), before)

    def test_so_is_one_inside_a_results_wrapper(self):
        status, _, body = self.request(
            "POST", SRV + "/A_SalesOrder",
            body=dict(ORDER, to_Item={"results": [5]}),
            headers=self.csrf_token())

        self.assertEqual(status, 400, body)
        self.assertIn("to_Item", body["error"]["message"]["value"])

    def test_and_one_a_level_further_down(self):
        """The item is an object; what it carries is not."""
        before = self.held()
        status, _, body = self.post([dict(ITEM, to_PricingElement=[7])])

        self.assertEqual(status, 400, body)
        self.assertIn("to_PricingElement", body["error"]["message"]["value"])
        self.assertEqual(self.held(), before)

    def test_an_empty_list_is_still_no_children(self):
        before = self.held()
        status, _, body = self.post([])

        self.assertEqual(status, 201, body)
        self.assertEqual(self.held(), (before[0] + 1, before[1]))

    def test_the_order_after_a_failure_is_whole(self):
        """The failure left nothing open: the next deep insert commits."""
        self.post([ITEM, dict(ITEM, NoSuchProperty="x")])
        before = self.held()
        status, _, body = self.post([ITEM, ITEM])

        self.assertEqual(status, 201, body)
        self.assertEqual(self.held(), (before[0] + 1, before[1] + 2))
        self.assertEqual(body["d"]["TotalNetAmount"], "2000.000")


class TestAChangesetMemberThatRaises(AtomicCase):
    """The fault is put in from here, because it is one nobody foresaw.

    A member that answers 400 is the case `test_batch.py` already has. This
    is the other one: `dispatch` raising, the way it does when SQLite or a
    handler fails underneath it. There is no request that reliably does that
    - one that did would be a bug to fix - so the second member's dispatch is
    replaced by one that writes half of something and raises.
    """

    def break_the_second_member(self, exc):
        real, calls = batch.dispatch, []

        def dispatch(ctx, *args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                # Half a write, left uncommitted, as a handler that died
                # between its statements would leave it.
                ctx.conn.execute(
                    'UPDATE "A_SalesOrder" SET "PurchaseOrderByCustomer" = ?',
                    ("HALF-WRITTEN",))
                raise exc
            return real(ctx, *args, **kwargs)

        batch.dispatch = dispatch
        self.addCleanup(setattr, batch, "dispatch", real)
        return calls

    def half_written(self):
        _, _, raw = self.get(
            SRV + "/A_SalesOrder/$count?$filter=PurchaseOrderByCustomer%20eq%20"
            "'HALF-WRITTEN'", raw=True)
        return int(raw)

    def changeset(self):
        member = ("--changeset_1\r\n"
                  "Content-Type: application/http\r\n"
                  "Content-Transfer-Encoding: binary\r\n\r\n"
                  "POST A_SalesOrder HTTP/1.1\r\n"
                  "Content-Type: application/json\r\n\r\n"
                  '{"SalesOrderType":"OR","SalesOrganization":"1710",'
                  '"DistributionChannel":"10","OrganizationDivision":"00",'
                  '"SoldToParty":"1000001"}\r\n')
        body = ("--batch_test\r\n"
                "Content-Type: multipart/mixed; boundary=changeset_1\r\n\r\n"
                + member + member + "--changeset_1--\r\n--batch_test--\r\n")
        headers = self.csrf_token()
        headers["Content-Type"] = "multipart/mixed; boundary=batch_test"
        return self.request("POST", SRV + "/$batch", body=body, headers=headers,
                            raw=True)

    def test_the_members_before_it_are_rolled_back(self):
        before = self.held()
        calls = self.break_the_second_member(
            sqlite3.OperationalError("disk I/O error"))

        status, _, raw = self.changeset()

        self.assertEqual(len(calls), 2, "the first member ran, and was real")
        self.assertEqual(status, 500, raw)
        self.assertEqual(self.held(), before,
                         "the first member's order went with the second's fault")
        self.assertEqual(self.half_written(), 0)

    def test_whatever_it_raises(self):
        before = self.held()
        self.break_the_second_member(KeyError("SoldToParty"))

        status, _, _ = self.changeset()

        self.assertEqual(status, 500)
        self.assertEqual(self.held(), before)
        self.assertEqual(self.half_written(), 0)

    def test_an_atomicity_group_is_rolled_back_the_same_way(self):
        before = self.held()
        self.break_the_second_member(ValueError("not a date"))
        member = {"method": "POST", "url": "SalesOrder", "atomicityGroup": "g1",
                  "headers": {"content-type": "application/json"},
                  "body": {"SalesOrderType": "OR", "SalesOrganization": "1710",
                           "DistributionChannel": "10", "OrganizationDivision": "00",
                           "SoldToParty": "1000001"}}

        status, _, _ = self.request(
            "POST", V4 + "/$batch",
            body={"requests": [dict(member, id="1"), dict(member, id="2")]},
            headers=dict(self.csrf_token(),
                         **{"Content-Type": "application/json"}))

        self.assertEqual(status, 500)
        self.assertEqual(self.held(), before)
        self.assertEqual(self.half_written(), 0)

    def test_the_mock_still_works_afterwards(self):
        self.break_the_second_member(sqlite3.OperationalError("disk I/O error"))
        self.changeset()
        self.doCleanups()                    # the real dispatch, back early
        before = self.held()

        status, _, raw = self.changeset()

        self.assertEqual(status, 202, raw)
        self.assertEqual(self.held()[0], before[0] + 2)


class PostingCase(AtomicCase):
    """Documents the BAPIs and the IDocs write, which take several rows each."""

    def rfc(self, name, params):
        status, _, body = self.request("POST", "/sap/bc/rfc/" + name, body=params,
                                       headers=self.csrf_token())
        self.assertEqual(status, 200, body)
        return body

    def an_order(self, quantity="5"):
        status, _, body = self.request(
            "POST", SRV + "/A_SalesOrder", headers=self.csrf_token(),
            body=dict(ORDER, to_Item=[dict(ITEM, RequestedQuantity=quantity)]))
        self.assertEqual(status, 201, body)
        return body["d"]["SalesOrder"]

    def order(self, number):
        return self.get(SRV + "/A_SalesOrder('%s')?$format=json" % number)[2]["d"]

    def delivered(self, number):
        """The delivery items against one order, as (item, quantity)."""
        _, _, body = self.get(
            "/sap/opu/odata/sap/API_OUTBOUND_DELIVERY_SRV/A_OutbDeliveryItem"
            "?$filter=ReferenceSDDocument eq '%s'&$format=json" % number)
        return [(r["ReferenceSDDocumentItem"], r["ActualDeliveredQtyInOrderQtyUnit"])
                for r in body["d"]["results"]]

    def delvry(self, *lines):
        """Send a DELVRY07 of (order, position, quantity) lines; the receipt."""
        body = ('<?xml version="1.0"?><DELVRY07><IDOC BEGIN="1"><EDI_DC40 SEGMENT="1">'
                "<IDOCTYP>DELVRY07</IDOCTYP><MESTYP>DELVRY</MESTYP></EDI_DC40>"
                '<E1EDL20 SEGMENT="1">%s</E1EDL20></IDOC></DELVRY07>' % "".join(
                    '<E1EDL24 SEGMENT="1"><LFIMG>%s</LFIMG><VGBEL>%s</VGBEL>'
                    "<VGPOS>%s</VGPOS></E1EDL24>" % (quantity, order, position)
                    for order, position, quantity in lines))
        status, _, receipt = self.request(
            "POST", "/sap/bc/idoc", body=body,
            headers=dict(self.csrf_token(), **{"Content-Type": "application/xml",
                                               "Accept": "application/json"}))
        self.assertEqual(status, 201, receipt)
        return receipt


class TestADelvryForTwoOrders(PostingCase):
    """One order it cannot deliver takes the other back with it (#224)."""

    def test_the_first_is_not_delivered_when_the_second_is_refused(self):
        first, second = self.an_order(), self.an_order()
        receipt = self.delvry((first, "000010", "1.000"), (second, "000010", "99999"))
        self.assertEqual(receipt["STATUS"], "51")
        self.assertIn(second, receipt["STATUS_TEXT"])
        self.assertEqual(self.delivered(first), [])
        self.assertEqual(self.order(first)["OverallDeliveryStatus"], "A")

    def test_sent_again_corrected_it_delivers_each_once(self):
        first, second = self.an_order(), self.an_order()
        self.delvry((first, "000010", "1.000"), (second, "000010", "99999"))
        receipt = self.delvry((first, "000010", "1.000"), (second, "000010", "5"))
        self.assertEqual(receipt["STATUS"], "53")
        self.assertEqual(self.delivered(first), [("000010", "1.000")])
        self.assertEqual(self.delivered(second), [("000010", "5.000")])


class TestABapiThatIsRefusedPartway(PostingCase):
    """An `E` row in RETURN, and nothing written (#225)."""

    def entries(self):
        _, _, body = self.get("/_mock/state")
        return {name: count for name, count in body.items()
                if name.startswith(("A_JournalEntry", "A_OutbDelivery", "A_SalesOrder"))}

    def refused(self, name, params):
        before = self.entries()
        self.rfc("BAPI_TRANSACTION_COMMIT", {})
        answer = self.rfc(name, params)
        self.assertEqual({m["TYPE"] for m in answer["RETURN"]}, {"E"}, answer)
        self.assertEqual(self.entries(), before)
        # nor does a rollback after it have anything to own up to
        self.assertEqual(
            self.rfc("BAPI_TRANSACTION_ROLLBACK", {})["RETURN"]["TYPE"], "S")
        return answer["RETURN"]

    def test_a_journal_entry_with_a_bad_second_line(self):
        rows = self.refused("BAPI_ACC_DOCUMENT_POST", {
            "DOCUMENTHEADER": {"COMP_CODE": "1710"},
            "ACCOUNTGL": [{"ITEMNO_ACC": "1", "GL_ACCOUNT": "400000"},
                          {"ITEMNO_ACC": "2", "GL_ACCOUNT": "12345678901"}],
            "CURRENCYAMOUNT": [
                {"ITEMNO_ACC": "1", "CURRENCY": "EUR", "AMT_DOCCUR": "100.00"},
                {"ITEMNO_ACC": "2", "CURRENCY": "EUR", "AMT_DOCCUR": "-100.00"}]})
        self.assertIn("GLAccount", rows[0]["MESSAGE"] + rows[0]["FIELD"])

    def test_an_order_change_with_one_item_that_is_not_there(self):
        order = self.an_order()
        self.refused("BAPI_SALESORDER_CHANGE", {
            "SALESDOCUMENT": order,
            "ORDER_HEADER_IN": {"PURCH_NO_C": "CHANGED"},
            "ORDER_HEADER_INX": {"UPDATEFLAG": "U", "PURCH_NO_C": "X"},
            "ORDER_ITEM_IN": [{"ITM_NUMBER": "000990", "REQ_QTY": "1"}],
            "ORDER_ITEM_INX": [{"ITM_NUMBER": "000990", "UPDATEFLAG": "U",
                                "REQ_QTY": "X"}]})
        self.assertNotEqual(self.order(order)["PurchaseOrderByCustomer"], "CHANGED")

    def deliver(self, *lines):
        return "BAPI_OUTB_DELIVERY_CREATE_SLS", {"SALES_ORDER_ITEMS": [
            dict(zip(("REF_DOC", "REF_ITEM", "DLV_QTY"), line)) for line in lines]}

    def test_one_item_written_two_ways_is_one_item(self):
        order = self.an_order()
        answer = self.rfc(*self.deliver((order, "10", "2"),
                                        (order.lstrip("0"), "000010", "1")))
        self.assertTrue(answer["DELIVERY"], answer)
        self.assertEqual(self.delivered(order), [("000010", "3.000")])
        self.assertEqual(self.order(order)["OverallDeliveryStatus"], "B")

    def test_two_lines_together_may_not_take_more_than_is_open(self):
        order = self.an_order()
        rows = self.refused(*self.deliver((order, "10", "3"), (order, "000010", "3")))
        self.assertEqual(rows[0]["ROW"], 2)

    def test_a_requested_date_is_read_the_way_sap_writes_one(self):
        order = self.an_order()
        for given in ("20270115", "2027-01-15"):
            answer = self.rfc("BAPI_SALESORDER_CHANGE", self.requested(order, given))
            self.assertEqual(answer["RETURN"][0]["TYPE"], "S", answer)
            self.assertIn("1799971200000", self.order(order)["RequestedDeliveryDate"])
        rows = self.refused("BAPI_SALESORDER_CHANGE", self.requested(order, "20271315"))
        self.assertEqual(rows[0]["FIELD"], "REQ_DATE_H")

    def test_a_change_may_not_leave_the_order_without_its_type_or_sales_area(self):
        """#265: blanking DOC_TYPE or SALES_ORG was saved, as OData's PATCH was."""
        order = self.an_order()
        before = self.order(order)
        for sap_name in ("DOC_TYPE", "SALES_ORG", "DISTR_CHAN", "DIVISION"):
            for value in ("", "  "):
                with self.subTest(field=sap_name, value=value):
                    rows = self.refused("BAPI_SALESORDER_CHANGE", {
                        "SALESDOCUMENT": order,
                        "ORDER_HEADER_IN": {sap_name: value, "PURCH_NO_C": "CHANGED"},
                        "ORDER_HEADER_INX": {"UPDATEFLAG": "U", sap_name: "X",
                                             "PURCH_NO_C": "X"}})
                    self.assertEqual(rows[0]["FIELD"], sap_name)
                    self.assertEqual(self.order(order), before)

    def test_a_header_of_spaces_takes_the_default_as_an_empty_one_does(self):
        """#265: spaces were stored as the order's type and sales area."""
        answer = self.rfc("BAPI_SALESORDER_CREATEFROMDAT2", {
            "ORDER_HEADER_IN": {"DOC_TYPE": "  ", "SALES_ORG": " ",
                                "DISTR_CHAN": "  ", "DIVISION": "  "},
            "ORDER_PARTNERS": [{"PARTN_ROLE": "AG", "PARTN_NUMB": "1000001"}],
            "ORDER_ITEMS_IN": [{"MATERIAL": "TG11", "REQ_QTY": "1"}]})
        self.assertTrue(answer["SALESDOCUMENT"], answer)
        order = self.order(answer["SALESDOCUMENT"])
        self.assertEqual(
            [order[name] for name in ("SalesOrderType", "SalesOrganization",
                                      "DistributionChannel", "OrganizationDivision")],
            ["OR", "1710", "10", "00"])

    def requested(self, order, date):
        return {"SALESDOCUMENT": order, "ORDER_HEADER_IN": {"REQ_DATE_H": date},
                "ORDER_HEADER_INX": {"UPDATEFLAG": "U", "REQ_DATE_H": "X"}}


class TestANumberThatCannotBeRead(PostingCase):
    """Refused by name, where it used to be posted as zero (#226)."""

    def refused(self, name, params):
        answer = self.rfc(name, params)
        self.assertEqual([m["TYPE"] for m in answer["RETURN"]], ["E"], answer)
        row = answer["RETURN"][0]
        return row["PARAMETER"], row["ROW"], row["FIELD"]

    def test_the_amount_of_a_journal_entry(self):
        before = self.count("A_SalesOrder")
        for first, second, row in (("1,000.00", "-1,000.00", 1), ("100.00", "NaN", 2)):
            self.assertEqual(self.refused("BAPI_ACC_DOCUMENT_POST", {
                "DOCUMENTHEADER": {"COMP_CODE": "1710"},
                "ACCOUNTGL": [{"ITEMNO_ACC": "1", "GL_ACCOUNT": "400000"},
                              {"ITEMNO_ACC": "2", "GL_ACCOUNT": "113100"}],
                "CURRENCYAMOUNT": [{"ITEMNO_ACC": "1", "AMT_DOCCUR": first},
                                   {"ITEMNO_ACC": "2", "AMT_DOCCUR": second}]}),
                ("CURRENCYAMOUNT", row, "AMT_DOCCUR"))
        self.assertEqual(self.count("A_SalesOrder"), before)

    def test_the_quantities_of_an_order_a_purchase_order_and_a_delivery(self):
        order = self.an_order()
        for given in ("1,5", "-4"):
            self.assertEqual(self.refused("BAPI_SALESORDER_CREATEFROMDAT2", {
                "ORDER_HEADER_IN": {"DOC_TYPE": "OR"},
                "ORDER_PARTNERS": [{"PARTN_ROLE": "AG", "PARTN_NUMB": "1000001"}],
                "ORDER_ITEMS_IN": [{"MATERIAL": "TG11", "REQ_QTY": given}]}),
                ("ORDER_ITEMS_IN", 1, "REQ_QTY"))
            self.assertEqual(self.refused("BAPI_PO_CREATE1", {
                "POHEADER": {"VENDOR": "1000009"},
                "POITEM": [{"MATERIAL": "TG11", "QUANTITY": given}]}),
                ("POITEM", 1, "QUANTITY"))
            self.assertEqual(self.refused("BAPI_OUTB_DELIVERY_CREATE_SLS", {
                "SALES_ORDER_ITEMS": [{"REF_DOC": order, "REF_ITEM": "10",
                                       "DLV_QTY": given}]}),
                ("SALES_ORDER_ITEMS", 1, "DLV_QTY"))
        self.assertEqual(self.delivered(order), [])

    def test_the_quantity_of_a_delvry(self):
        order = self.an_order()
        for given in ("1,5", "-4", "NaN"):
            receipt = self.delvry((order, "000010", given))
            self.assertEqual(receipt["STATUS"], "51")
            self.assertIn("LFIMG of position 000010 is %s" % given, receipt["STATUS_TEXT"])
        self.assertEqual(self.delivered(order), [])


class TestEveryLineOfADelvryCounts(PostingCase):
    """Dropped lines, each answered as a success (#226)."""

    def test_a_position_named_twice_is_delivered_both(self):
        order = self.an_order()
        self.delvry((order, "000010", "2"), (order.lstrip("0"), "10", "3"))
        self.assertEqual(self.delivered(order), [("000010", "5.000")])

    def test_a_position_the_order_does_not_have_is_named_beside_the_rest(self):
        order = self.an_order()
        receipt = self.delvry((order, "10", "2"), (order, "000990", "1"),
                              (order, "000980", "1"))
        self.assertEqual(receipt["STATUS"], "53")
        self.assertEqual(self.delivered(order), [("000010", "2.000")])
        self.assertEqual([(a["STATUS"], a.get("ITEM")) for a in receipt["APPLIED"]],
                         [("B", None), ("", "000990"), ("", "000980")])
        self.assertIn("Item 000990 does not exist", receipt["APPLIED"][1]["MESSAGE"])
        # and the same when it is read back
        _, _, kept = self.get("/sap/bc/idoc/" + receipt["DOCNUM"],
                              headers={"Accept": "application/json"})
        self.assertEqual(kept["APPLIED"], receipt["APPLIED"])


if __name__ == "__main__":
    unittest.main()
