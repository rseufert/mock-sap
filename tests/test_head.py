"""#229: HEAD is GET without the body, wherever GET is answered.

Every HEAD was 405, while OPTIONS listed it as allowed. SAP's Cloud SDK for
JavaScript fetches its CSRF token with HEAD unless told otherwise, so a client
built on it got no token from the mock.
"""
from __future__ import annotations

import unittest

from support import MockServerCase, SRV


class HeadIsGetWithoutTheBody(MockServerCase):
    def test_a_csrf_token_is_fetched_with_head_and_taken_for_a_write(self):
        status, headers, body = self.request("HEAD", SRV + "/",
                                             headers={"X-CSRF-Token": "Fetch"}, raw=True)
        self.assertEqual((status, body), (200, b""))
        token = headers.get("x-csrf-token") or headers.get("X-CSRF-Token")
        self.assertTrue(token)
        status, _, created = self.request(
            "POST", SRV + "/A_SalesOrder",
            headers={"X-CSRF-Token": token, "Content-Type": "application/json"},
            body={"SalesOrderType": "OR", "SalesOrganization": "1710",
                  "SoldToParty": "1000001", "DistributionChannel": "10",
                  "OrganizationDivision": "00", "TransactionCurrency": "EUR",
                  "to_Item": [{"Material": "TG11", "RequestedQuantity": "1",
                               "RequestedQuantityUnit": "PC"}]})
        self.assertEqual(status, 201, created)

    def test_each_answers_as_get_does_with_no_body(self):
        for path in (SRV + "/", SRV + "/$metadata", SRV + "/A_SalesOrder?$top=2",
                     SRV + "/A_SalesOrder('0000004711')", SRV + "/A_SalesOrder('nope')",
                     SRV + "/A_SalesOrder/$count", "/sap/opu/odata/sap/NO_SUCH_SRV/",
                     "/_mock/health"):
            with self.subTest(path=path):
                got_status, got_headers, got_body = self.request("GET", path, raw=True)
                status, headers, body = self.request("HEAD", path, raw=True)
                self.assertEqual(body, b"")
                self.assertEqual(status, got_status)
                self.assertEqual(headers.get("Content-Length"), str(len(got_body)))
                self.assertEqual(headers.get("Content-Type"), got_headers.get("Content-Type"))

    def add_rule(self, **rule):
        status, _, _ = self.request("POST", "/_mock/faults", body=dict(rule, match="A_SalesOrder"))
        self.assertEqual(status, 201)
        self.addCleanup(self.request, "DELETE", "/_mock/faults")

    def test_a_fault_rule_for_head_fires_on_head_and_not_on_get(self):
        """Matched on the method sent: with HEAD routed as GET, a HEAD rule was
        taken and never fired."""
        self.add_rule(method="HEAD", status=503, count=1)
        self.assertEqual(self.request("GET", SRV + "/A_SalesOrder?$top=1", raw=True)[0], 200)
        self.assertEqual(self.request("HEAD", SRV + "/A_SalesOrder?$top=1", raw=True)[0], 503)
        self.assertEqual(self.request("HEAD", SRV + "/A_SalesOrder?$top=1", raw=True)[0], 200)

    def test_a_fault_rule_for_get_covers_head(self):
        self.add_rule(method="GET", status=503, count=1)
        self.assertEqual(self.request("HEAD", SRV + "/A_SalesOrder?$top=1", raw=True)[0], 503)
        self.assertEqual(self.request("GET", SRV + "/A_SalesOrder?$top=1", raw=True)[0], 200)

    def test_a_fault_rule_for_post_does_not_cover_head(self):
        self.add_rule(method="POST", status=503, count=1)
        self.assertEqual(self.request("HEAD", SRV + "/A_SalesOrder?$top=1", raw=True)[0], 200)

    def test_options_still_lists_it(self):
        status, headers, _ = self.request("OPTIONS", SRV + "/", raw=True)
        self.assertIn("HEAD", headers.get("Allow", ""))


if __name__ == "__main__":
    unittest.main()
