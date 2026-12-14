"""Reading the XML a client sends: every inbound document comes through here.

IDocs, SOAP requests, bank statements and SAML assertions are all XML written
by somebody else, and none of them has a document type declaration (a DTD).
One that does can declare entities that expand to a great deal of text, so it
is refused before the parser sees it, whichever door it came to.
"""
from __future__ import annotations

import re
from xml.etree import ElementTree as ET

from .odata import SapError

# All that XML allows before a document type declaration: white space, comments
# and processing instructions, the XML declaration among them.
_BEFORE_A_DTD = re.compile(r"\s+|<!--.*?-->|<\?.*?\?>", re.DOTALL)


class CarriesDTD(SapError):
    """The document has a DTD. A 400, like a document that is not XML."""

    def __init__(self):
        super().__init__("The XML carries a document type declaration (DTD), "
                         "which this mock does not expand", 400)


def carries_dtd(data: bytes) -> bool:
    """Whether an XML document has a document type declaration.

    Asked before the document is parsed, so that nothing it declares is
    expanded. UTF-16 does not spell ``<!DOCTYPE`` with the bytes every other
    encoding the parser knows does, so it is told apart first, as the parser
    does: by its mark, or by the zero beside the first character. mock-bank
    reads a payment file by the same rule (mock-bank#238).
    """
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", "replace")
    elif data[:1] == b"\0":
        text = data.decode("utf-16-be", "replace")
    elif data[1:2] == b"\0":
        text = data.decode("utf-16-le", "replace")
    else:
        text = data[3 if data[:3] == b"\xef\xbb\xbf" else 0:].decode("latin-1")
    at = 0
    while True:
        skipped = _BEFORE_A_DTD.match(text, at)
        if skipped is None:
            return text.startswith("<!DOCTYPE", at)
        at = skipped.end()


def parse(body: bytes) -> ET.Element:
    """The root element. ``CarriesDTD`` for a DTD; ``ET.ParseError``, which
    each caller words for its own document, for what is not well-formed."""
    if carries_dtd(body):
        raise CarriesDTD()
    return ET.fromstring(body)
