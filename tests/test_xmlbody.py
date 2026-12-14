"""A document with a DTD is refused at every door that reads XML."""
from __future__ import annotations

import base64
import re
import unittest
from pathlib import Path
from unittest import mock

from support import MockServerCase

import mocksap
from mocksap import xmlbody

ENTITIES = '<!DOCTYPE d [<!ENTITY a "4500000001">]>'
DELVRY = ('<DELVRY07><IDOC BEGIN="1"><EDI_DC40 SEGMENT="1"><IDOCTYP>DELVRY07</IDOCTYP>'
          "<MESTYP>DESADV</MESTYP></EDI_DC40></IDOC></DELVRY07>")
SOAP = ('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
        '<u:MaterialGetDetail xmlns:u="urn:sap-com:document:sap:soap:functions:mc-style">'
        "<Material>TG11</Material></u:MaterialGetDetail></s:Body></s:Envelope>")
ASSERTION = "<Assertion><NameID>ANNA.MUELLER</NameID></Assertion>"


class TestTellingADtd(unittest.TestCase):
    def test_it_is_seen_in_any_encoding(self):
        for encoding in ("utf-8", "utf-8-sig", "latin-1", "utf-16", "utf-16-le", "utf-16-be"):
            for before in ("", "\n ", "<!-- one --> <?pi?>\n"):
                self.assertTrue(
                    xmlbody.carries_dtd((before + ENTITIES + "<d>&a;</d>").encode(encoding)),
                    (encoding, before))
                self.assertFalse(
                    xmlbody.carries_dtd((before + "<d/>").encode(encoding)),
                    (encoding, before))

    def test_the_word_elsewhere_is_not_one(self):
        for text in (b"<!-- <!DOCTYPE d> --><d/>", b"<d><![CDATA[<!DOCTYPE d>]]></d>",
                     b"<d a='&lt;!DOCTYPE'/>", b"", b"EDI_DC40  100"):
            self.assertFalse(xmlbody.carries_dtd(text), text)

    def test_nothing_is_parsed_when_there_is_one(self):
        with mock.patch.object(xmlbody.ET, "fromstring") as parser:
            with self.assertRaises(xmlbody.CarriesDTD):
                xmlbody.parse((ENTITIES + "<d>&a;</d>").encode())
            parser.assert_not_called()

    def test_no_other_module_parses_for_itself(self):
        """So a new door cannot forget to ask."""
        package = Path(mocksap.__file__).parent
        parses = re.compile(r"fromstring|iterparse|XMLParser|XMLPullParser|ET\.parse\b|ET\.XML"
                            r"|ElementTree\.parse|minidom|pulldom|expat|sax\.(?!saxutils)|lxml")
        self.assertEqual([path.name for path in sorted(package.glob("**/*.py"))
                          if parses.search(path.read_text(encoding="utf-8"))],
                         ["xmlbody.py"])


class TestEveryDoor(MockServerCase):
    def idoc(self, body):
        headers = dict(self.csrf_token(), **{"Content-Type": "application/xml",
                                             "Accept": "application/json"})
        return self.request("POST", "/sap/bc/idoc", body=body, headers=headers)

    def assertRefused(self, status, body):
        self.assertEqual(status, 400, body)
        self.assertIn("DTD", str(body))

    def test_an_idoc(self):
        status, _, body = self.idoc(DELVRY)
        self.assertEqual(status, 201, body)
        for encoding in ("utf-8", "utf-16"):
            status, _, body = self.idoc((ENTITIES + DELVRY).encode(encoding))
            self.assertRefused(status, body)

    def test_a_bank_statement(self):
        status, _, body = self.idoc(ENTITIES + "<FINSTA01><IDOC/></FINSTA01>")
        self.assertRefused(status, body)

    def test_a_soap_request(self):
        headers = dict(self.csrf_token(), **{"Content-Type": "text/xml"})
        path = "/sap/bc/srt/rfc/sap/materialgetdetail/100/materialgetdetail/binding"
        status, _, raw = self.request("POST", path, body=SOAP, headers=headers, raw=True)
        self.assertEqual(status, 200, raw)
        status, _, raw = self.request("POST", path, body=ENTITIES + SOAP,
                                      headers=headers, raw=True)
        self.assertIn("Fault", raw.decode())
        self.assertIn("DTD", raw.decode())

    def test_a_saml_assertion(self):
        from mocksap import oauth
        for text in (ASSERTION, base64.b64encode(ASSERTION.encode()).decode()):
            self.assertEqual(oauth._name_id(text), "ANNA.MUELLER")
        for text in (ENTITIES + ASSERTION,
                     base64.b64encode((ENTITIES + ASSERTION).encode()).decode()):
            with self.assertRaises(oauth.OAuthError) as refused:
                oauth._name_id(text)
            self.assertIn("DTD", str(vars(refused.exception)))


if __name__ == "__main__":
    unittest.main()
