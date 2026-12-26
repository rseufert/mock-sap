"""IDoc inbox/outbox.

Accepts inbound IDocs as XML (``ORDERS05``-style) or as EDI_DC40 flat files,
assigns an IDoc number from a number range, stores them with a status record,
and can generate outbound ORDERS05 XML from a stored sales order.
"""
from __future__ import annotations

import datetime as _dt
import re
import threading
from decimal import Decimal
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from . import clock, db, documents, money, outcome, reconcile, store, xmlbody
from .odata import SapError, whole_number
from .schema import ENTITY_TYPES

STATUS_TEXT = {
    "01": "IDoc generated",
    "03": "Data passed to port OK",
    "12": "Dispatch OK",
    "30": "IDoc ready for dispatch (ALE service)",
    "51": "Application document not posted",
    "53": "Application document posted",
    "56": "IDoc with errors added",
    "62": "IDoc passed to application",
    "64": "IDoc ready to be transferred to application",
    "68": "Error - no further processing",
}

# What posting an inbound IDoc can end in. The rest of STATUS_TEXT describes an
# outbound IDoc on its way to a port, which is not an outcome of posting one.
INBOUND_STATUSES = ("53", "51", "56", "68")

# `E1EDP02` `QUALF` for the supplier's delivery note on an invoice item. SAP's
# own documentation of the field reads "use this delivery note number to find
# the goods receipt", and what it keeps is the material document that receipt
# posted - `RSEG-LFBNR`, `LFGJA`, `LFPOS` - not the note (#193). `001` on the
# same segment is the purchase order: `BELNR` its number, `ZEILE` its item.
DELIVERY_NOTE = "016"
PURCHASE_ORDER = "001"


class NotPosted(Exception):
    """The IDoc arrived and the application declined to post it.

    Raised by the ``_apply_*`` functions when they cannot do what posting the
    IDoc means: an ``INVOIC`` that names no supplier owes nobody money, and a
    ``DELVRY`` that names no order line delivers nothing.  ``receive`` turns
    this into status 51 with the reason as its text, because reporting 53 --
    *Application document posted* -- for an IDoc that posted nothing tells a
    client the opposite of what happened, and leaves it no way to find out.

    This is the mock being honest about its own limits, not a fault injected on
    request.  A client that wants a refusal on demand uses ``/_mock/idoc-posting``.

    ``applied`` is what the application *tried*, for a refusal that got far
    enough to have tried something: a ``DELVRY`` naming one sales order that
    does not exist posted nothing, so it is 51, and #116's argument still
    holds for it - nothing else records which order that was.  A refusal with
    nothing attempted, a ``DELVRY`` with no item segment at all, carries none.
    """

    def __init__(self, reason, applied=None):
        super().__init__(reason)
        self.applied = applied


class PostingRules:
    """What the application does with an inbound IDoc, driven through
    ``/_mock/idoc-posting``.

    Receiving an IDoc and posting it are two different events, and SAP reports
    them separately: the port answers, and then the application either posts
    the document or does not. Without this, every IDoc this mock receives
    posts, so the failure that costs the most -- accepted, never posted, nobody
    told -- is the one failure a client could not be tested against.
    """

    def __init__(self):
        self.rules: List[dict] = []
        self._lock = threading.Lock()
        self._next_id = 1

    def add(self, rule: dict) -> dict:
        status = str(rule.get("status") or "51")
        if status not in INBOUND_STATUSES:
            raise SapError(
                "Posting an inbound IDoc cannot end in status %s; this mock "
                "offers %s" % (status, ", ".join(
                    "%s (%s)" % (s, STATUS_TEXT[s]) for s in INBOUND_STATUSES)), 400)
        with self._lock:
            stored = {
                "id": self._next_id,
                "mestyp": str(rule.get("mestyp") or "").upper(),
                "idoctyp": str(rule.get("idoctyp") or "").upper(),
                "status": status,
                "message": str(rule.get("message") or rule.get("text") or ""),
                "count": whole_number(rule.get("count") or 0, "count"),   # 0 = until cleared
                "hits": 0,
            }
            self._next_id += 1
            self.rules.append(stored)
            return stored

    def clear(self) -> int:
        with self._lock:
            count = len(self.rules)
            self.rules = []
            return count

    def match(self, mestyp: str, idoctyp: str) -> Optional[dict]:
        """The first rule that applies, spent if it was only good for so many."""
        with self._lock:
            for rule in list(self.rules):
                if rule["mestyp"] and rule["mestyp"] != (mestyp or "").upper():
                    continue
                if rule["idoctyp"] and rule["idoctyp"] != (idoctyp or "").upper():
                    continue
                rule["hits"] += 1
                if rule["count"] and rule["hits"] >= rule["count"]:
                    self.rules.remove(rule)
                return rule
        return None

# EDI_DC40 flat-file layout (offset, length) for the fields we surface.
_FLAT_FIELDS = {
    "TABNAM": (0, 10), "MANDT": (10, 3), "DOCNUM": (13, 16), "DOCREL": (29, 4),
    "STATUS": (33, 2), "DIRECT": (35, 1), "OUTMOD": (36, 1), "EXPRSS": (37, 1),
    "TEST": (38, 1), "IDOCTYP": (39, 30), "CIMTYP": (69, 30), "MESTYP": (99, 30),
}


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def parse_xml(body: bytes) -> Dict[str, str]:
    try:
        root = xmlbody.parse(body)
    except ET.ParseError as exc:
        raise SapError("The IDoc is not well-formed XML: %s" % exc, 400)
    info = {"idoctyp": _local(root.tag), "mestyp": "", "segments": 0, "direction": "2"}
    for elem in root.iter():
        name = _local(elem.tag)
        if name in ("IDOCTYP", "MESTYP", "SNDPRN", "RCVPRN", "DIRECT", "MANDT"):
            info[name.lower()] = (elem.text or "").strip()
        elif name.startswith("E1") or name.startswith("E2"):
            info["segments"] += 1
    if not info.get("mestyp"):
        info["mestyp"] = info["idoctyp"].rstrip("0123456789") or info["idoctyp"]
    return info


def parse_flat(body: bytes) -> Dict[str, str]:
    text = body.decode("utf-8", "replace")
    first = text.splitlines()[0] if text.splitlines() else ""
    info = {"direction": "2", "segments": max(len(text.splitlines()) - 1, 0)}
    for name, (offset, length) in _FLAT_FIELDS.items():
        info[name.lower()] = first[offset:offset + length].strip()
    if not info.get("idoctyp"):
        raise SapError(
            "The flat IDoc does not start with a valid EDI_DC40 control record", 400)
    return info


def _deliver(ctx, delivered: Dict[str, Dict[str, Any]], announced: str) -> List[dict]:
    """Deliver each order its positions, and say what came of each."""
    applied = []
    for order, positions in delivered.items():
        row = documents.sales_order(ctx, order)
        if row is None:
            applied.append({"SALESORDER": order, "STATUS": "",
                            "MESSAGE": outcome.delivery_message(order, "", "")})
            continue

        items = {item["SalesOrderItem"].zfill(6): item
                 for item in documents.order_items(ctx, row)}
        # A position the order does not have delivers nothing either, and
        # saying so beats dropping the line and reporting on the ones that
        # were left - which, when none were, was a delivery of nothing
        # reported as a delivery. Each is named, beside what did move (#226).
        missing = [{"SALESORDER": row["SalesOrder"], "STATUS": "", "ITEM": position,
                    "MESSAGE": outcome.delivery_message(
                        row["SalesOrder"], "", "", position)}
                   for position in positions if position not in items]
        if len(missing) == len(positions):
            applied += missing
            continue
        known = announced and store.get(
            ctx.conn, ENTITY_TYPES["A_OutbDeliveryHeader"],
            {"DeliveryDocument": announced.zfill(10)}) is not None

        created = ""
        if not known:
            already = documents.delivered_so_far(ctx, row)
            lines = []
            for position, quantity in positions.items():
                if position not in items:
                    continue
                item = items[position]
                # A line with no quantity, or 0, takes what is open, as
                # BAPI_OUTB_DELIVERY_CREATE_SLS reads the same line; it was a
                # delivery item of 0.000 posted as 53 (#240). Inferred from
                # the BAPI: no source was found for what SAP's inbound DELVRY
                # function module does with such a line.
                quantity = quantity or documents.open_quantity(item, already)
                if not quantity:
                    raise NotPosted(
                        "Position %s of order %s names no quantity, and nothing is "
                        "open for it, so this DELVRY posts nothing"
                        % (position, row["SalesOrder"]))
                lines.append((item, quantity))
            # Refused before anything is written, and as a whole: a DELVRY
            # that would take an item past its tolerance posts nothing and
            # is reported as 51, rather than delivering the lines that fit
            # and leaving the sender to work out which did.
            for item, quantity in lines:
                refusal = documents.over_delivery(item, already, quantity)
                if refusal:
                    raise NotPosted(
                        "This DELVRY delivers more than order %s is open for. %s"
                        % (row["SalesOrder"], refusal))
            if lines:
                created = documents.create_delivery(ctx, row, lines)

        status = documents.apply_delivery_status(ctx, row)
        entry = {
            "SALESORDER": row["SalesOrder"], "STATUS": status,
            "MESSAGE": outcome.delivery_message(row["SalesOrder"], status, created),
        }
        if created:
            entry["DELIVERY"] = created
        applied.append(entry)
        applied += missing
    return applied


def _apply_delivery(ctx, body: bytes, docnum: str = "") -> List[dict]:
    """Post an inbound DELVRY07 against the sales orders it references.

    Each item segment carries the document it was created from (VGBEL/VGPOS)
    and the quantity delivered, which is enough to move the order's delivery
    status the way posting a delivery would.
    """
    try:
        root = xmlbody.parse(body)
    except ET.ParseError as exc:
        raise NotPosted("The DELVRY is not well-formed XML: %s" % exc)

    delivered: Dict[str, Dict[str, Any]] = {}
    for element in root.iter():
        if _local(element.tag) != "E1EDL24":
            continue
        values = {_local(child.tag): (child.text or "").strip() for child in element}
        order = values.get("VGBEL", "").strip()
        position = values.get("VGPOS", "").strip()
        if not order or not position:
            continue
        # 4722 and 0000004722 are one order, and 10 and 000010 one position of
        # it. One named twice is delivered what the two add up to.
        order = next((seen for seen in delivered
                      if seen.zfill(10) == order.zfill(10)), order)
        position = position.zfill(6)
        name = "LFIMG" if values.get("LFIMG") else "LGMNG"
        quantity = _stated_number(values.get(name), "E1EDL24 %s of position %s"
                                  % (name, position), "DELVRY") or Decimal(0)
        if quantity < 0:
            raise NotPosted("E1EDL24 %s of position %s is %s, and a quantity "
                            "cannot be less than nothing, so this DELVRY posts "
                            "nothing" % (name, position, values[name]))
        positions = delivered.setdefault(order, {})
        positions[position] = positions.get(position, Decimal(0)) + quantity

    # the delivery the IDoc describes, if it names one
    announced = ""
    for element in root.iter():
        if _local(element.tag) == "E1EDL20":
            for child in element:
                if _local(child.tag) == "VBELN":
                    announced = (child.text or "").strip()
            break

    if not delivered:
        raise NotPosted("No E1EDL24 item segment names a document and position "
                        "(VGBEL/VGPOS), so this DELVRY delivers nothing")

    # All of it or none: an order this cannot deliver takes back the ones
    # before it, or a corrected DELVRY would deliver those twice (#224).
    with ctx.conn.whole():
        applied = _deliver(ctx, delivered, announced)
    if docnum:
        outcome.file_delivery(ctx.conn, docnum, applied)

    # An IDoc that moved no order posted nothing, and 53 - *Application
    # document posted* - would say the opposite (#96). Filed first, so the
    # refusal is still remembered: 51 is the status, not an excuse to forget
    # which order it was about. One order moving is enough for 53; the ones
    # that did not have their own answer in APPLIED.
    if not any(entry["STATUS"] for entry in applied):
        raise NotPosted(
            "This DELVRY moved no sales order, so it posted nothing: %s"
            % "; ".join(entry["MESSAGE"] for entry in applied),
            applied=applied)
    return applied


def _idoc_date(value: str) -> str:
    """YYYYMMDD off the wire, ISO in the database."""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())[:8]
    if len(digits) != 8:
        return ""
    return "%s-%s-%s" % (digits[:4], digits[4:6], digits[6:])


def _refuse_old_codes(sums, dates, items) -> None:
    """Decline an INVOIC written with the codes this mock read before #210.

    It took the gross from E1EDS01 ``010``, the net from ``011`` and the tax
    from ``205``, the date from E1EDK03 ``026``, and a line's amount and
    purchase order from E1EDP01 itself. SAP documents none of those. Read by
    SAP's codes the same file is an invoice for its net amount, which would
    post, so it is refused by name instead - with every old code it uses in
    one text, so a client has one round of changes to make and not five.
    """
    def total(sumid):
        return _money_or_none((sums.get(sumid) or {}).get("SUMME", ""))

    found = []
    if "205" in sums:
        found.append("the tax in E1EDS01 SUMID 205 (it goes in E1EDK04 MWSBT)")
    if total("010") and total("011") and total("010") > total("011") > 0:
        found.append("a larger total in E1EDS01 SUMID 010 than in 011 (the "
                     "gross goes in 011)")
    if "026" in dates and "012" not in dates:
        found.append("the date in E1EDK03 IDDAT 026 (it goes in 012)")
    if any(item.get("NETWR") and not item["_amount"] for item in items):
        found.append("a line amount only in E1EDP01 NETWR (it goes in E1EDP26 "
                     "QUALF 003)")
    if any(item.get("VGBEL") and not item["_order"] for item in items):
        found.append("a purchase order only in E1EDP01 VGBEL (it goes in "
                     "E1EDP02 QUALF 001)")
    if found:
        raise NotPosted("This INVOIC is not written the way SAP reads one, so "
                        "it posts nothing. It has " + "; ".join(found))


def _money_or_none(raw):
    """An amount, or None for one that is not stated or is not a number.

    None is not zero: an invoice that gives only its total has not claimed to
    be tax free.
    """
    try:
        return money.of(raw) if raw else None
    except ValueError:
        return None


def _stated_number(raw, where, mestyp="INVOIC"):
    """What the IDoc states there, None if it states nothing, or no posting.

    A value that is there and is not a number is not a missing one. Passed
    over, a bad tax posts an invoice as tax free and a bad total in 011 posts
    whatever 010 holds, each with a 53.
    """
    if not raw:
        return None
    value = _money_or_none(raw)
    if value is None or not value.is_finite():
        raise NotPosted("%s is %s, which is not a number, so this %s "
                        "posts nothing" % (where, raw, mestyp))
    return value


def _stated_terms(terms):
    """The terms E1EDK18 states, or None when it states none.

    A dict of the net payment days and the two cash discounts, each as days
    and a percentage, with 0 for what the file did not give. The days of
    ``001`` and ``002`` are RBKP-ZBD1T and ZBD2T, and their PRZNT are ZBD1P
    and ZBD2P. Those are kept on the invoice and its open item as
    ``CashDiscount1Days`` and so on (#215).

    SAP copies the terms from E1EDK18 when any of its segments holds days or a
    percentage (#215): QUALF ``003`` TAGE is the net deadline, and ``001`` and
    ``002`` are the cash discounts. An invoice that gives only those is due
    when the last of them ends. That last rule is how FI works out a due date,
    from general knowledge; SAP's page on the IDoc does not say it, and it has
    not been checked against a real system.

    A ``003`` of 0 beside discount days counts as no ``003``, on purpose. The
    page copies TAGE to RBKP-ZBD3T, a number, and a number field that was sent
    0 holds what one that was sent nothing holds. So the discount days answer,
    by the rule above. With no discount days either, 0 is due at once.

    Beside a ZTERM key the stated 0 does stand, and the invoice is due at once
    and keeps its key: a segment with a value in it is one the page reads.


    ``terms`` is a list, because a file can give one QUALF twice. The page does
    not say which would win, so two that differ are refused.
    """
    days, stated = {}, {}
    for values in terms:
        qualf = values.get("QUALF", "")
        raw, percent = values.get("TAGE"), values.get("PRZNT")
        if not (raw or percent):
            continue
        if qualf not in ("001", "002", "003"):
            # Passed over, it would be the fault of #215 again: terms that
            # were stated, and an invoice due at once.
            raise NotPosted("E1EDK18 gives days or a percentage under QUALF %s, "
                            "and terms are read under 001, 002 and 003, so "
                            "this INVOIC posts nothing" % (qualf or "(none)"))
        percent = _stated_number(percent,
                                 "The discount in E1EDK18 QUALF %s PRZNT" % qualf)
        if percent is not None and not 0 <= percent <= 100:
            raise NotPosted("The discount in E1EDK18 QUALF %s PRZNT is %s, which "
                            "is not a percentage from 0 to 100, so this INVOIC "
                            "posts nothing" % (qualf, values["PRZNT"]))
        if raw and not re.match(r"0*[0-9]{1,3}$", raw):
            # Three digits is what RBKP-ZBD3T holds. A sender may pad the
            # field, so zeros in front are not counted.
            raise NotPosted("The days in E1EDK18 QUALF %s TAGE are %s, which "
                            "is not a whole number of days from 0 to 999, so "
                            "this INVOIC posts nothing" % (qualf, raw))
        for field, value in (("TAGE", int(raw) if raw else None),
                             ("PRZNT", percent)):
            if value is None:
                continue
            if stated.setdefault((qualf, field), value) != value:
                raise NotPosted("E1EDK18 gives QUALF %s %s twice, as %s and as "
                                "%s, so this INVOIC posts nothing"
                                % (qualf, field, stated[qualf, field], value))
        if raw:
            days[qualf] = int(raw)
    if not stated:
        return None
    return {
        "net_payment_days": days.get("003") or max(days.get("001", 0), days.get("002", 0)),
        "discount1_days": days.get("001", 0),
        "discount1_percent": stated.get(("001", "PRZNT"), Decimal(0)),
        "discount2_days": days.get("002", 0),
        "discount2_percent": stated.get(("002", "PRZNT"), Decimal(0)),
    }


def _apply_invoice(ctx, body: bytes, docnum: str = "") -> List[dict]:
    """Post an inbound INVOIC as a supplier invoice with an open payable.

    The codes are the ones SAP documents for invoice verification, in
    "Inbound Processing of IDocs Received" (#210): the gross is E1EDS01
    ``011``, or ``010`` when there is no ``011``; the tax is E1EDK04 MWSBT,
    one segment a rate; the document date is E1EDK03 ``012`` and the baseline
    date ``024``; a line's amount is E1EDP26 ``003``, or ``005``; and its
    purchase order is E1EDP02 ``001``. The net payment days are E1EDK18 ``003``;
    E1EDK01 ZTERM, which is not on that page, still gives the terms of an
    invoice with no E1EDK18 values (#215). An E1EDKA1 with PARVW ``LF`` says who
    billed us and E1EDK02 ``009`` is the supplier's own invoice number.

    That page says nothing of the net, so the net is what the tax leaves of
    the gross, and the lines are held to it.
    """
    try:
        root = xmlbody.parse(body)
    except ET.ParseError as exc:
        raise NotPosted("The INVOIC is not well-formed XML: %s" % exc)

    header, sums, partners, items = {}, {}, {}, []
    references, dates, taxes, terms = {}, {}, [], []
    for element in root.iter():
        tag = _local(element.tag)
        values = {_local(child.tag): (child.text or "").strip()
                  for child in element}
        if tag == "E1EDK01":
            header = values
        elif tag == "E1EDKA1":
            partners.setdefault(values.get("PARVW", ""), values)
        elif tag == "E1EDK02":
            references.setdefault(values.get("QUALF", ""), values)
        elif tag == "E1EDK03":
            dates.setdefault(values.get("IDDAT", ""), values)
        elif tag == "E1EDK04":
            taxes.append(values.get("MWSBT", ""))
        elif tag == "E1EDK18":
            terms.append(values)
        elif tag == "E1EDS01":
            sums[values.get("SUMID", "")] = values
        elif tag == "E1EDP01":
            item = dict(values)
            amounts, own = {}, {}
            for child in element:
                fields = {_local(g.tag): (g.text or "").strip()
                          for g in child}
                if _local(child.tag) == "E1EDP19":
                    item.setdefault("IDTNR", "")
                elif _local(child.tag) == "E1EDP26":
                    amounts.setdefault(fields.get("QUALF", ""),
                                       fields.get("BETRG", ""))
                # The item's own references. QUALF 016 is the supplier's
                # delivery note, and SAP's word for the field is "use this
                # delivery note number to find the goods receipt" (#193).
                elif _local(child.tag) == "E1EDP02":
                    own.setdefault(fields.get("QUALF", ""), fields)
            item["_amount"] = amounts.get("003") or amounts.get("005") or ""
            item["_order"] = own.get(PURCHASE_ORDER, {}).get("BELNR", "")
            item["_order_item"] = own.get(PURCHASE_ORDER, {}).get("ZEILE", "")
            item["_delivery_note"] = own.get(DELIVERY_NOTE, {}).get("BELNR", "")
            items.append(item)

    # E1EDK01 BSART: INVO an invoice, CRME a credit memo (#242). Any other
    # value would have posted as an invoice, money owed the wrong way round
    # if the sender meant a credit memo, so it posts nothing.
    kind = (header.get("BSART") or "INVO").strip().upper()
    if kind not in ("INVO", "CRME"):
        raise NotPosted("E1EDK01 BSART is %s, and an INVOIC is an invoice "
                        "(INVO) or a credit memo (CRME), so this INVOIC posts "
                        "nothing" % header.get("BSART"))
    credit = kind == "CRME"
    noun = "credit memo" if credit else "invoice"

    vendor = partners.get("LF") or partners.get("RS") or {}
    supplier = (vendor.get("PARTN") or vendor.get("LIFNR") or "").strip()
    if not supplier:
        raise NotPosted("No E1EDKA1 segment with PARVW LF or RS names the "
                        "supplier who billed us, so there is nobody to owe")

    _refuse_old_codes(sums, dates, items)

    def total(sumid):
        return _stated_number((sums.get(sumid) or {}).get("SUMME", ""),
                              "The total in E1EDS01 SUMID %s" % sumid)

    gross = total("011") or total("010")
    stated = [_stated_number(raw, "The tax in E1EDK04 MWSBT")
              for raw in taxes if raw]
    tax = sum(stated) if stated else None
    for position, item in enumerate(items, start=1):
        _stated_number(item["_amount"],
                       "The amount in E1EDP26 of item %d" % position)
        _stated_number(item.get("MENGE"),
                       "The quantity in E1EDP01 MENGE of item %d" % position)
    if not gross:
        # An invoice with no total is not an invoice: posting one would owe the
        # supplier nothing, which is indistinguishable from not posting it.
        raise NotPosted("No E1EDS01 segment with SUMID 011 or 010 gives an "
                        "invoice total above zero, so this INVOIC bills nothing")
    if gross < 0:
        # A credit memo is BSART CRME with a positive total, as SAP writes
        # one: a negative total is neither (#242).
        raise NotPosted("E1EDS01 gives a total of %s, and a %s is stated for "
                        "more than nothing (a credit memo is BSART CRME with a "
                        "positive total), so this INVOIC posts nothing"
                        % (gross, noun))
    if tax is not None and tax < 0:
        # This mock's choice: SAP's page does not mention one. The lines and
        # the tax can still come to the total, so no balance check stops it.
        raise NotPosted("E1EDK04 MWSBT gives a tax of %s, and this mock does "
                        "not post a tax below zero, so this INVOIC posts "
                        "nothing" % tax)
    if tax is not None and tax > gross:
        raise NotPosted("E1EDK04 MWSBT gives a tax of %s, which is more than "
                        "the total of %s, so this INVOIC posts nothing"
                        % (tax, gross))

    # Eight digits that are no day of any month - 20261345 - used to get as
    # far as the due date and fail there, with the document half written.
    def day(iddat, name):
        raw = dates.get(iddat, {}).get("DATUM")
        if not raw:
            return None
        try:
            return documents.as_date(_idoc_date(raw)).isoformat()
        except ValueError:
            raise NotPosted("E1EDK03 IDDAT %s gives the %s date as %s, which "
                            "is not a date, so this INVOIC posts nothing"
                            % (iddat, name, raw))

    dated = day("012", "document")
    baseline = day("024", "baseline") or dated

    # Resolved before the invoice is built, so an INVOIC quoting a goods
    # receipt that does not exist posts nothing at all rather than a payable
    # with a reference missing from it.
    receipts = {}
    for position, item in enumerate(items, start=1):
        note = (item.get("_delivery_note") or "").strip()
        if not note:
            continue
        found = documents.receipt_for(ctx.conn, note,
                                     item["_order"], item["_order_item"])
        if found is None:
            raise NotPosted(
                "E1EDP02 QUALF %s on item %d gives the delivery note %s, and "
                "no goods receipt of this company received anything against "
                "purchase order %s item %s under it, so there is nothing for "
                "this invoice to bill" % (
                    DELIVERY_NOTE, position, note,
                    item["_order"] or "(none)",
                    item["_order_item"] or "(none)"))
        receipts[position] = found

    invoice = {
        "credit_memo": credit,
        "supplier": supplier,
        "reference": (references.get("009", {}).get("BELNR")
                      or header.get("BELNR") or ""),
        "currency": header.get("CURCY") or "EUR",
        "terms": header.get("ZTERM") or "",
        # The days and discounts E1EDK18 states, if it states any; the key
        # answers for the rest in `post_supplier_invoice`.
        **(_stated_terms(terms) or {"net_payment_days": None}),
        "gross": gross, "net": None, "tax": tax,
        "document_date": dated,
        "baseline_date": baseline,
        "items": [{
            "purchase_order": item["_order"],
            "purchase_order_item": item["_order_item"],
            "amount": item["_amount"] or None,
            "quantity": item.get("MENGE") or 0,
            "unit": item.get("MENEE", ""),
            "text": item.get("KTEXT", ""),
            # Blank unless the item quoted a delivery note that found a
            # receipt, which is why the refusal above runs first.
            "reference_document": receipts.get(position, {}).get("document", ""),
            "reference_year": receipts.get(position, {}).get("year", ""),
            "reference_item": receipts.get(position, {}).get("item", ""),
        } for position, item in enumerate(items, start=1)],
    }
    try:
        posted = documents.post_supplier_invoice(ctx, invoice)
    except documents.Unbalanced as unbalanced:
        # FI writes no document that does not balance, and the IDoc is where
        # the supplier's arithmetic arrives to be found out.
        raise NotPosted("%s, so this INVOIC posts nothing (E1EDS01 SUMID 011, "
                        "E1EDK04 MWSBT, E1EDP26 QUALF 003)" % unbalanced.message)
    gross_text = money.text(posted["gross"], money.CURRENCY_SCALE)
    applied = [{
        "SUPPLIERINVOICE": posted["supplier_invoice"],
        "FISCALYEAR": posted["fiscal_year"],
        "ACCOUNTINGDOCUMENT": posted["accounting_document"],
        "INVOICINGPARTY": supplier,
        "MESSAGE": outcome.invoice_message(posted["supplier_invoice"],
                                           posted["currency"], gross_text,
                                           supplier),
    }]
    if docnum:
        outcome.file_invoice(ctx.conn, docnum, applied, posted["currency"],
                             gross_text)
    return applied


def receive(ctx, content_type: str, body: bytes, posting=None) -> dict:
    """Store an inbound IDoc and return its status record.

    ``posting`` is an optional :class:`PostingRules`: the IDoc is received
    either way -- that is what the receipt says -- but the application may
    decline to post it, and then none of what posting it would have done
    happens.
    """
    if not body.strip():
        raise SapError("The IDoc payload is empty", 400)
    is_xml = "xml" in (content_type or "").lower() or body.lstrip()[:1] == b"<"
    info = parse_xml(body) if is_xml else parse_flat(body)

    docnum = db.next_number(ctx.conn, "IDOC", 16)
    rule = posting.match(info.get("mestyp", ""), info.get("idoctyp", "")) if posting else None
    status = rule["status"] if rule else "53"
    status_text = (rule and rule["message"]) or STATUS_TEXT[status]

    # Post before the IDoc is filed, so the status stored is the one that
    # happened. An application that declines says why, and 51 carries the
    # reason; deciding the status first and applying afterwards is how an IDoc
    # that posted nothing came to be filed as "Application document posted".
    applied = None
    if status == "53":
        try:
            applied = _apply(ctx, info, body, is_xml, docnum)
        except NotPosted as declined:
            status, status_text = "51", str(declined)
            # What it tried, when it got far enough to try: a refusal that
            # names an order keeps that on the receipt as well as in the text.
            applied = declined.applied
        except SapError as refused:
            # A field too long for SAP's own dictionary is a posting failure,
            # not a transport one (#101). The IDoc *was* received and a docnum
            # *was* issued, so answering 400 with a Gateway error envelope
            # tells a client the opposite of what happened - and leaves the
            # status-record handling it will need in production unexercised by
            # the very case most likely to hit it. Length and type checks
            # belong to the OData surface and stay there; here the same input
            # becomes 51 with the field and its limit in the text.
            #
            # Only `_apply` is inside this: a malformed IDoc is refused before
            # it, where a transport error is the right answer.
            status = "51"
            status_text = "%s not posted: %s" % (
                info.get("mestyp") or "IDoc", refused.message)

    now = clock.now().replace(microsecond=0)
    ctx.conn.execute(
        "INSERT INTO idoc(docnum,direction,idoctyp,mestyp,status,status_text,"
        "created_at,content_type,payload) VALUES(?,?,?,?,?,?,?,?,?)",
        (docnum, "2", info.get("idoctyp", ""), info.get("mestyp", ""), status,
         status_text, now.isoformat() + "Z",
         "xml" if is_xml else "flat", body.decode("utf-8", "replace")),
    )
    ctx.conn.commit()
    receipt = {
        "DOCNUM": docnum,
        "IDOCTYP": info.get("idoctyp", ""),
        "MESTYP": info.get("mestyp", ""),
        "STATUS": status,
        "STATUS_TEXT": status_text,
        "DIRECT": "2",
        "SEGMENTS": info.get("segments", 0),
        "CREDAT": now.strftime("%Y%m%d"),
        "CRETIM": now.strftime("%H%M%S"),
        "MANDT": ctx.client,
    }

    if applied:
        receipt["APPLIED"] = applied
    return receipt


def _apply(ctx, info: dict, body: bytes, is_xml: bool,
           docnum: str = "") -> Optional[List[dict]]:
    """Do what posting this IDoc means, or raise NotPosted saying why not.

    Only the message types with something to post are here. An ORDERS05 is
    filed and nothing else, so it has no entry and posts as 53 on its own.

    Posting reads the segments, and reading them needs the XML: a flat-file
    IDoc would need every segment's fixed-width layout, which this mock does
    not have. So a flat one that would post something is refused by name rather
    than filed as posted, the way ``statement.parse`` already refuses a flat
    FINSTA01.
    """
    mestyp = info.get("mestyp", "").upper()
    posts = ("DELVRY", "INVOIC", "FINSTA")
    if not is_xml and mestyp.startswith(posts):
        raise NotPosted("A %s can only be posted as IDoc XML; this one arrived "
                        "as a flat file, whose segment layouts this mock does "
                        "not have" % mestyp)
    # A delivery is not just filed: posting it moves the order it came from.
    # An IDoc that did not post has done nothing to the order, which is the
    # whole difference between status 53 and status 51.
    if mestyp.startswith("DELVRY"):
        return _apply_delivery(ctx, body, docnum)
    # An INVOIC is a bill: posting it owes somebody money, and that payable is
    # what a payment run later selects. A failed posting owes nobody anything.
    if mestyp.startswith("INVOIC"):
        with ctx.conn.whole():
            return _apply_invoice(ctx, body, docnum)
    # A FINSTA is the bank telling us what happened to the money. Posting it
    # clears what it paid and reopens what came back; a failed posting clears
    # nothing, because an item cleared by an IDoc that did not post would be
    # an invoice nobody can find and nobody will pay again.
    if mestyp.startswith("FINSTA"):
        with ctx.conn.whole():
            return [reconcile.apply_statement(ctx, body, docnum)]
    return None


def receipt_xml(receipt: dict) -> str:
    inner = "".join("<%s>%s</%s>" % (k, escape(str(v)), k) for k, v in receipt.items())
    return ('<?xml version="1.0" encoding="utf-8"?><IDOC_STATUS>%s</IDOC_STATUS>' % inner)


def get(ctx, docnum: str) -> Optional[dict]:
    """One IDoc, and - if posting it decided anything - what that was.

    ``APPLIED`` is the same list the POST receipt carried, read back from where
    posting filed it rather than recomputed, so the two agree: the statement's
    lines (#105), the sales orders a DELVRY moved or could not find, or the
    invoice and payable an INVOIC posted (#116). An ORDERS05 is only filed, so
    it has no outcome and the key is absent rather than empty.

    It is on the by-docnum read and deliberately not on the listing: one IDoc
    has one outcome, where a listing of 50 would carry 50.
    """
    row = ctx.conn.execute("SELECT * FROM idoc WHERE docnum=?",
                           (docnum.zfill(16),)).fetchone()
    if row is None:
        return None
    record = dict(row)
    applied = outcome.of(ctx.conn, record["docnum"])
    if applied is not None:
        record["APPLIED"] = applied
    return record


def listing(ctx, limit: int = 50, mestyp: str = "", settled: str = "") -> list:
    """The IDocs, newest first, seven columns and no payload.

    ``settled`` narrows to the IDocs whose statement named one accounting
    document - the reverse of the by-docnum read, and the question an
    integration actually asks: not "what did this IDoc do?" but "what settled
    my invoice?" Without it that answer costs a read of every IDoc, which is
    the reason the outcome is a table and not a column (#105).
    """
    sql = "SELECT docnum,direction,idoctyp,mestyp,status,status_text,created_at FROM idoc"
    where, params = [], []
    if mestyp:
        where.append("mestyp = ?")
        params.append(mestyp.upper())
    if settled:
        where.append("docnum IN (SELECT docnum FROM idoc_statement_line "
                     "WHERE accounting_document = ?)")
        params.append(settled)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY docnum DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in ctx.conn.execute(sql, params).fetchall()]


def set_status(ctx, docnum: str, status: str, text: str = "") -> dict:
    record = get(ctx, docnum)
    if record is None:
        raise SapError("IDoc %s does not exist" % docnum, 404)
    text = text or STATUS_TEXT.get(status, "Status set by mock")
    ctx.conn.execute("UPDATE idoc SET status=?, status_text=? WHERE docnum=?",
                     (status, text, record["docnum"]))
    ctx.conn.commit()
    record.update({"status": status, "status_text": text})
    return record


# --------------------------------------------------------------------------
# Outbound generation
# --------------------------------------------------------------------------


def _seg(name: str, fields: Dict[str, str], children: str = "") -> str:
    inner = "".join(
        "<%s>%s</%s>" % (k, escape(str(v)), k) for k, v in fields.items() if v not in (None, ""))
    return '<%s SEGMENT="1">%s%s</%s>' % (name, inner, children, name)


def _control_record(docnum: str, idoctyp: str, mestyp: str, client: str) -> str:
    now = clock.now()
    return _seg("EDI_DC40", {
        "TABNAM": "EDI_DC40", "MANDT": client, "DOCNUM": docnum, "DOCREL": "756",
        "STATUS": "30", "DIRECT": "1", "OUTMOD": "2", "IDOCTYP": idoctyp,
        "MESTYP": mestyp, "SNDPOR": "SAPMCK", "SNDPRT": "LS", "SNDPRN": "MCKCLNT100",
        "RCVPOR": "A000000001", "RCVPRT": "LS", "RCVPRN": "PARTNER01",
        "CREDAT": now.strftime("%Y%m%d"), "CRETIM": now.strftime("%H%M%S"),
    })


def generate_orders05(ctx, sales_order: str) -> dict:
    """Render a stored sales order as an outbound ORDERS05 IDoc."""
    so_type = ENTITY_TYPES["A_SalesOrder"]
    row = (store.get(ctx.conn, so_type, {"SalesOrder": sales_order.zfill(10)})
           or store.get(ctx.conn, so_type, {"SalesOrder": sales_order}))
    if row is None:
        raise SapError("Sales order %s does not exist" % sales_order, 404)
    items = store.children(ctx.conn, row, so_type, so_type.nav("to_Item"))

    bp_type = ENTITY_TYPES["A_BusinessPartner"]
    bp = store.get(ctx.conn, bp_type, {"BusinessPartner": row["SoldToParty"]})
    addr = store.children(ctx.conn, bp, bp_type, bp_type.nav("to_BusinessPartnerAddress"),
                          limit=1) if bp else []
    a = addr[0] if addr else None

    docnum = db.next_number(ctx.conn, "IDOC", 16)
    doc_date = str(row["SalesOrderDate"] or "")[:10].replace("-", "")

    segments = [
        _control_record(docnum, "ORDERS05", "ORDERS", ctx.client),
        _seg("E1EDK01", {
            "CURCY": row["TransactionCurrency"], "HWAER": row["TransactionCurrency"],
            "WKURS": "1.00000", "ZTERM": row["CustomerPaymentTerms"],
            "BELNR": row["SalesOrder"],
            "NTGEW": money.text(row["TotalNetAmount"], 3),
        }),
        _seg("E1EDK14", {"QUALF": "008", "ORGID": row["SalesOrganization"]}),
        _seg("E1EDK14", {"QUALF": "007", "ORGID": row["DistributionChannel"]}),
        _seg("E1EDK14", {"QUALF": "006", "ORGID": row["OrganizationDivision"]}),
        _seg("E1EDK14", {"QUALF": "012", "ORGID": row["SalesOrderType"]}),
        _seg("E1EDK03", {"IDDAT": "012", "DATUM": doc_date}),
        _seg("E1EDKA1", {
            "PARVW": "AG", "PARTN": row["SoldToParty"],
            "NAME1": bp["BusinessPartnerFullName"] if bp else "",
            "STRAS": a["StreetName"] if a else "", "HAUSN": a["HouseNumber"] if a else "",
            "ORT01": a["CityName"] if a else "", "PSTLZ": a["PostalCode"] if a else "",
            "LAND1": a["Country"] if a else "", "SPRAS_ISO": "EN",
        }),
    ]
    for it in items:
        child = _seg("E1EDP19", {
            "QUALF": "002", "IDTNR": it["Material"], "KTEXT": it["SalesOrderItemText"]})
        segments.append(_seg("E1EDP01", {
            "POSEX": it["SalesOrderItem"],
            "MENGE": money.text(it["RequestedQuantity"], 3),
            "MENEE": it["RequestedQuantityUnit"], "PSTYV": it["SalesOrderItemCategory"],
            "WERKS": it["Plant"], "NTGEW": money.text(it["NetAmount"], 3),
            "CURCY": it["TransactionCurrency"],
        }, child))

    xml = ('<?xml version="1.0" encoding="utf-8"?><ORDERS05><IDOC BEGIN="1">%s</IDOC></ORDERS05>'
           % "".join(segments))

    ctx.conn.execute(
        "INSERT INTO idoc(docnum,direction,idoctyp,mestyp,status,status_text,"
        "created_at,content_type,payload) VALUES(?,?,?,?,?,?,?,?,?)",
        (docnum, "1", "ORDERS05", "ORDERS", "03", STATUS_TEXT["03"],
         clock.stamp(), "xml", xml),
    )
    ctx.conn.commit()
    return {"docnum": docnum, "xml": xml}


def _sales_order_context(ctx, sales_order: str):
    """The order, its items and its sold-to party, or a 404."""
    so_type = ENTITY_TYPES["A_SalesOrder"]
    row = (store.get(ctx.conn, so_type, {"SalesOrder": sales_order.zfill(10)})
           or store.get(ctx.conn, so_type, {"SalesOrder": sales_order}))
    if row is None:
        raise SapError("Sales order %s does not exist" % sales_order, 404)
    items = store.children(ctx.conn, row, so_type, so_type.nav("to_Item"))
    bp_type = ENTITY_TYPES["A_BusinessPartner"]
    partner = store.get(ctx.conn, bp_type, {"BusinessPartner": row["SoldToParty"]})
    addresses = store.children(ctx.conn, partner, bp_type,
                               bp_type.nav("to_BusinessPartnerAddress"),
                               limit=1) if partner else []
    return row, items, partner, (addresses[0] if addresses else None)


def _partner_segment(role: str, number: str, partner, address) -> str:
    return _seg("E1EDKA1", {
        "PARVW": role, "PARTN": number,
        "NAME1": partner["BusinessPartnerFullName"] if partner else "",
        "STRAS": address["StreetName"] if address else "",
        "HAUSN": address["HouseNumber"] if address else "",
        "ORT01": address["CityName"] if address else "",
        "PSTLZ": address["PostalCode"] if address else "",
        "LAND1": address["Country"] if address else "",
        "SPRAS_ISO": "EN",
    })


def _store_idoc(ctx, docnum, idoctyp, mestyp, xml, direction="1", status="03") -> None:
    ctx.conn.execute(
        "INSERT INTO idoc(docnum,direction,idoctyp,mestyp,status,status_text,"
        "created_at,content_type,payload) VALUES(?,?,?,?,?,?,?,?,?)",
        (docnum, direction, idoctyp, mestyp, status, STATUS_TEXT[status],
         clock.stamp(), "xml", xml),
    )
    ctx.conn.commit()


def generate_invoic02(ctx, sales_order: str) -> dict:
    """Render a stored sales order as an outbound INVOIC02, the way a billing
    document for it would leave the system.

    Written with the codes SAP reads an inbound invoice by (#210), so that the
    file a client learns from is one SAP would read for the same amounts: the
    total with tax in E1EDS01 ``011``, the tax in E1EDK04 ``MWSBT``, the date
    in E1EDK03 ``012``, a line's amount in E1EDP26 ``003`` and the customer's
    purchase order in E1EDK02 and E1EDP02 ``001``. Our own order is ``002``.
    """
    row, items, partner, address = _sales_order_context(ctx, sales_order)
    # The invoice is a document, not a number: create it, then render it. An
    # order billed already is rendered from the document it has. Each call
    # billed it again, with a receivable each time (#228).
    invoice = documents.billing_document_of(ctx, row)
    if invoice is None:
        invoice = documents.create_billing_document(ctx, row, items)
        today = clock.now().strftime("%Y%m%d")
    else:
        today = invoice["date"].replace("-", "") or clock.now().strftime("%Y%m%d")
    docnum = db.next_number(ctx.conn, "IDOC", 16)
    billing = invoice["billing_document"]
    doc_date = str(row["SalesOrderDate"] or "")[:10].replace("-", "")
    currency = row["TransactionCurrency"]
    cents = money.CURRENCY_SCALE
    net, tax = invoice["net"], invoice["tax"]
    customer_po = row["PurchaseOrderByCustomer"] or ""

    segments = [
        _control_record(docnum, "INVOIC02", "INVOIC", ctx.client),
        _seg("E1EDK01", {
            "CURCY": currency, "HWAER": currency, "WKURS": "1.00000",
            "ZTERM": row["CustomerPaymentTerms"], "BELNR": billing,
            "NTGEW": money.text(net, 3), "BSART": "INVO",
        }),
        _seg("E1EDK02", {"QUALF": "009", "BELNR": billing, "DATUM": today}),
        _seg("E1EDK02", {"QUALF": "002", "BELNR": row["SalesOrder"], "DATUM": doc_date}),
    ]
    if customer_po:
        segments.append(_seg("E1EDK02", {"QUALF": "001", "BELNR": customer_po}))
    segments += [
        _seg("E1EDK03", {"IDDAT": "012", "DATUM": today}),
        _seg("E1EDK04", {"MWSBT": money.text(tax, cents),
                         "MSATZ": money.text(documents.TAX_RATE * 100, 2)}),
        _partner_segment("RE", row["SoldToParty"], partner, address),
        _partner_segment("RG", row["SoldToParty"], partner, address),
        _partner_segment("AG", row["SoldToParty"], partner, address),
    ]
    for item in items:
        quantity = money.of(item["RequestedQuantity"])
        amount = money.of(item["NetAmount"])
        price = (money.at(amount / quantity, money.CURRENCY_SCALE)
                 if quantity else amount)
        orders = [_seg("E1EDP02", {"QUALF": "002", "BELNR": row["SalesOrder"],
                                   "ZEILE": item["SalesOrderItem"]})]
        if customer_po:
            # Without ZEILE: the line of the customer's order is theirs, and
            # this order does not record it.
            orders.insert(0, _seg("E1EDP02", {"QUALF": "001", "BELNR": customer_po}))
        children = "".join(orders + [
            _seg("E1EDP19", {"QUALF": "002", "IDTNR": item["Material"],
                             "KTEXT": item["SalesOrderItemText"]}),
            _seg("E1EDP26", {"QUALF": "003", "BETRG": money.text(amount, cents)}),
            _seg("E1EDP26", {"QUALF": "011", "BETRG": money.text(price, cents)}),
        ])
        segments.append(_seg("E1EDP01", {
            "POSEX": item["SalesOrderItem"], "MENGE": money.text(quantity, 3),
            "MENEE": item["RequestedQuantityUnit"], "PSTYV": item["SalesOrderItemCategory"],
            "WERKS": item["Plant"], "VPREI": money.text(price, cents),
            "NETWR": money.text(amount, cents),
            "CURCY": currency,
        }, children))
    segments.append(_seg("E1EDS01", {"SUMID": "011", "SUMME": money.text(net + tax, cents),
                                     "SUNIT": currency}))

    xml = ('<?xml version="1.0" encoding="utf-8"?><INVOIC02><IDOC BEGIN="1">%s'
           "</IDOC></INVOIC02>" % "".join(segments))
    _store_idoc(ctx, docnum, "INVOIC02", "INVOIC", xml)
    return {"docnum": docnum, "xml": xml, "billing_document": billing,
            "accounting_document": invoice["accounting_document"]}


def generate_delvry07(ctx, sales_order: str) -> dict:
    """Render a delivery for a stored sales order as an outbound DELVRY07.

    It ships what the order still has open, not what it originally asked
    for, so generating one twice against the same order sends the rest and
    then refuses - where it used to send the whole quantity again and the
    order quietly received double.
    """
    row, items, partner, address = _sales_order_context(ctx, sales_order)
    already = documents.delivered_so_far(ctx, row)
    lines = [(item, documents.open_quantity(item, already)) for item in items]
    lines = [(item, quantity) for item, quantity in lines if quantity > 0]
    if not lines:
        raise SapError(
            "Sales order %s has nothing open to deliver" % row["SalesOrder"], 400)
    # likewise the delivery: it is created, and the IDoc describes it
    delivery = documents.create_delivery(ctx, row, lines)
    docnum = db.next_number(ctx.conn, "IDOC", 16)
    today = clock.now().strftime("%Y%m%d")
    weight = sum((quantity for _item, quantity in lines), Decimal(0))

    children = "".join([
        _seg("E1EDL21", {"LFART": "LF", "VSTEL": "1710", "VKORG": row["SalesOrganization"],
                         "ROUTE": "R00001", "BTGEW": money.text(weight, 3),
                         "GEWEI": "KGM"}),
        _seg("E1EDL22", {"VBELN": delivery, "VSTEL": "1710", "LFDAT": today,
                         "LFUHR": "120000", "KODAT": today}),
        _seg("E1ADRM1", {"PARTNER_Q": "WE", "PARTNER_ID": row["SoldToParty"],
                         "NAME1": partner["BusinessPartnerFullName"] if partner else "",
                         "STREET1": address["StreetName"] if address else "",
                         "CITY1": address["CityName"] if address else "",
                         "POSTL_COD1": address["PostalCode"] if address else "",
                         "COUNTRY1": address["Country"] if address else ""}),
    ])
    item_segments = []
    for item, quantity in lines:
        item_segments.append(_seg("E1EDL24", {
            "POSNR": item["SalesOrderItem"], "MATNR": item["Material"],
            "WERKS": item["Plant"], "LFIMG": money.text(quantity, 3),
            "VRKME": item["RequestedQuantityUnit"],
            "LGMNG": money.text(quantity, 3),
            "MEINS": item["RequestedQuantityUnit"],
            "ARKTX": item["SalesOrderItemText"],
            "VGBEL": row["SalesOrder"], "VGPOS": item["SalesOrderItem"],
        }, _seg("E1EDL18", {"QUALF": "ORI", "PARAM": "SALESORDER"})))

    segments = [
        _control_record(docnum, "DELVRY07", "DELVRY", ctx.client),
        _seg("E1EDL20", {"VBELN": delivery, "VSTEL": "1710", "VKORG": row["SalesOrganization"],
                         "LFART": "LF", "KUNNR": row["SoldToParty"],
                         "BTGEW": money.text(weight, 3), "GEWEI": "KGM",
                         "ANZPK": str(len(lines)).zfill(5)},
             children + "".join(item_segments)),
    ]
    xml = ('<?xml version="1.0" encoding="utf-8"?><DELVRY07><IDOC BEGIN="1">%s'
           "</IDOC></DELVRY07>" % "".join(segments))
    _store_idoc(ctx, docnum, "DELVRY07", "DELVRY", xml)
    return {"docnum": docnum, "xml": xml, "delivery": delivery}


def _money_out(amount) -> str:
    """An amount leaving this account, written the way SAP writes a negative.

    The minus goes after the number, and the sign is the whole direction: no
    `EDIF5025` qualifier says debit or credit, which `statement.py` sets out
    for the inbound side. An advice says the same thing the same way, so the
    mock has one convention for both rather than one per direction. A reader
    converting this to an X12 820 maps money out of the payer to `BPR03` `C`,
    a credit on the supplier's account; the perspective flips in the
    conversion, not here.
    """
    if amount < 0:
        # Money towards the payer: a credit memo netted against an invoice
        # (#242), which the advice takes off. No minus, so the rows still add up.
        return money.text(-amount, money.CURRENCY_SCALE)
    return money.text(amount, money.CURRENCY_SCALE) + "-"


def generate_pexr2002(ctx, clearing_document: str) -> dict:
    """Render what a payment document settled as an outbound REMADV (#106).

    The one generator whose source is not a sales order. A remittance advice
    tells a supplier which of their invoices one credit covered, and those
    facts belong to a payment, which is why `generate` asks `source_of` what
    a message type is generated from rather than assuming an order.

    The segments are the payment family's own, the ones `statement.py`
    already reads on a `FINSTA01` for the same kinds of fact: `E1IDKU1` for
    the advice, `E1EDK03` for its date, `E1EDKA1` for who is being paid,
    `E1EDP02` for the number they quote and `E1IDPU5` for an amount. This is
    a subset of what SAP sends and is deliberately short: nothing is emitted
    that the mock does not actually know. There is no `E1IDB02`, because the
    account the money left is not in this mock's data and inventing one would
    be output nothing wrote.

    Both of mock-edi's findings for a payer are answered by construction
    rather than checked afterwards. The total is `settlement_of`'s sum of the
    rows and nothing here recomputes it, so it cannot disagree with its parts.
    The date is the payment's own posting date, so the advice cannot claim a
    settlement the payment has not reached.
    """
    paid = reconcile.settlement_of(ctx, clearing_document)
    docnum = db.next_number(ctx.conn, "IDOC", 16)
    settled = str(paid["settled"] or "").replace("-", "")[:8]

    rows = []
    for row in paid["rows"]:
        # A settled item with no supplier invoice behind it has no number the
        # supplier would recognise. The row carries its amount and no
        # reference, rather than quoting our document as though it were theirs.
        reference = (_seg("E1EDP02", {"QUALF": "009", "BELNR": row["reference"]})
                     if row["reference"] else "")
        rows.append(_seg("E1IDPU1", {}, reference + _seg("E1IDPU5", {
            "MOAQUAL": "001", "MOABETR": _money_out(row["amount"]),
            "CUXWAERZ": paid["currency"]})))

    segments = [
        _control_record(docnum, "PEXR2002", "REMADV", ctx.client),
        _seg("E1IDKU1", {"BGMREF": paid["document"]},
             _seg("E1EDK03", {"IDDAT": "026", "DATUM": settled})
             + _seg("E1EDKA1", {"PARVW": "LF", "LIFNR": paid["payee"]})
             + _seg("E1IDPU5", {"MOAQUAL": "001",
                                "MOABETR": _money_out(paid["total"]),
                                "CUXWAERZ": paid["currency"]})
             + "".join(rows)),
    ]
    xml = ('<?xml version="1.0" encoding="utf-8"?><PEXR2002><IDOC BEGIN="1">%s'
           "</IDOC></PEXR2002>" % "".join(segments))
    _store_idoc(ctx, docnum, "PEXR2002", "REMADV", xml)
    return {"docnum": docnum, "xml": xml,
            "clearing_document": paid["document"],
            "payee": paid["payee"],
            "total": money.text(paid["total"], money.CURRENCY_SCALE),
            "invoices": [row["reference"] or row["invoice"]
                         for row in paid["rows"]]}


# message type -> (basic type, what it is generated *from*, the generator)
GENERATORS = {
    "ORDERS": ("ORDERS05", "SalesOrder",
               lambda ctx, order: generate_orders05(ctx, order)),
    "ORDERS05": ("ORDERS05", "SalesOrder",
                 lambda ctx, order: generate_orders05(ctx, order)),
    "INVOIC": ("INVOIC02", "SalesOrder", generate_invoic02),
    "INVOIC02": ("INVOIC02", "SalesOrder", generate_invoic02),
    "DELVRY": ("DELVRY07", "SalesOrder", generate_delvry07),
    "DELVRY07": ("DELVRY07", "SalesOrder", generate_delvry07),
    "REMADV": ("PEXR2002", "ClearingAccountingDocument", generate_pexr2002),
    "PEXR2002": ("PEXR2002", "ClearingAccountingDocument", generate_pexr2002),
}


def _generator_for(mestyp: str) -> tuple:
    entry = GENERATORS.get((mestyp or "ORDERS").upper())
    if entry is None:
        raise SapError(
            "Message type %s cannot be generated; this mock generates %s"
            % (mestyp, ", ".join(sorted({v[0] for v in GENERATORS.values()}))), 400)
    return entry


def source_of(mestyp: str) -> str:
    """What this message type is generated *from*.

    Three of the four read a sales order; a remittance advice reads a payment
    (#106). The route asks rather than assuming, so a generator with a new
    kind of source does not mean editing the route again.
    """
    return _generator_for(mestyp)[1]


def generate(ctx, mestyp: str, source: str) -> dict:
    """Generate an outbound IDoc of the requested message type."""
    return _generator_for(mestyp)[2](ctx, source)
