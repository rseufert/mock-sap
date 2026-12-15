"""CRUD primitives over SQLite for the OData entity sets."""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from typing import Any, Dict, List, Optional

from . import bank, clock, db, money
from .odata import SapError, to_db_value
from .schema import COMPLEX_TYPES, ENTITY_TYPES, EntityType

# Entity types whose key is drawn from a number range on create (as in SAP,
# where the document number is assigned by the system, not by the caller).
# Types whose rows are checked beyond what their properties can say: an IBAN's
# check digits are arithmetic, not a length or a nullable flag.
VALIDATORS = {
    "A_BusinessPartnerBank": bank.check_bank_details,
}

# The account type a line posts to, SAP's KOART: a G/L line, a customer line,
# a supplier line. Only the last two can be open items, because only they are
# owed to or by somebody.
#
# They live here rather than in `documents` because the queries that select
# open items are here, and `documents` imports this module rather than the
# other way round. `documents` re-exports them under the same names.
ITEM_TYPE_GL = "S"
ITEM_TYPE_CUSTOMER = "D"
ITEM_TYPE_SUPPLIER = "K"


# What a client writes on a supplier invoice that the open item has to agree
# with: whether it may be paid at all, and which payment run has it in flight.
_INVOICE_STATE_TO_ITEM = ("PaymentBlockingReason", "PaymentRunID",
                          "PaymentRunDate")


def _invoice_state_reaches_its_open_item(conn, row: dict) -> None:
    """A supplier invoice and the item that owes the money are one decision.

    Blocking the invoice and leaving its open item payable is the worst of
    both: the invoice says it is blocked, a payment run reads the item, and
    the money goes out anyway. They are separate rows - the invoice is a
    document, the item is a line of the accounting document it posted - so
    keeping them in step has to be done rather than assumed.

    The payment run's own key travels the same road (#90). A run that has
    selected an invoice writes its identification on the invoice; what the
    *next* run reads is the open item, so the claim has to arrive there or it
    says nothing to the reader it was written for.
    """
    document = row.get("AccountingDocument")
    if not document:
        return
    et = ENTITY_TYPES["A_OperationalAcctgDocItemCube"]
    sets = ", ".join('"%s" = ?' % name for name in _INVOICE_STATE_TO_ITEM)
    values = [row.get(name) if name == "PaymentRunDate"
              else (row.get(name) or "") for name in _INVOICE_STATE_TO_ITEM]
    conn.execute(
        'UPDATE "%s" SET %s WHERE "AccountingDocument" = ? '
        'AND "CompanyCode" = ? AND "FiscalYear" = ? '
        'AND "AccountingDocumentItemType" = ?' % (et.table, sets),
        values + [document, row.get("CompanyCode"), row.get("FiscalYear"), "K"])
    conn.commit()


def release_payment_run(conn, item: dict) -> None:
    """Forget which run had this item, on both rows that say it (#90).

    A claim is a statement about an item that is *waiting* to be paid, so it
    has to go when the item stops waiting - whether it was paid or the payment
    came back. Leaving it on a reopened item would be the opposite fault to
    the one the claim exists to prevent: an invoice paid, returned, and then
    never selected again because a run that finished still appeared to hold
    it.

    The invoice is cleared too, where there is one. A client writes the claim
    there, so an invoice still naming a run whose item is free would be the
    two rows disagreeing about one decision - the thing
    `_invoice_state_reaches_its_open_item` exists to stop. An item posted
    without an invoice behind it simply has no second row to clear.
    """
    cube = ENTITY_TYPES["A_OperationalAcctgDocItemCube"]
    conn.execute(
        'UPDATE "%s" SET "PaymentRunID" = \'\', "PaymentRunDate" = NULL '
        'WHERE "AccountingDocument" = ? AND "CompanyCode" = ? '
        'AND "FiscalYear" = ?' % cube.table,
        (item.get("AccountingDocument"), item.get("CompanyCode"),
         item.get("FiscalYear")))
    invoice = ENTITY_TYPES["A_SupplierInvoice"]
    conn.execute(
        'UPDATE "%s" SET "PaymentRunID" = \'\', "PaymentRunDate" = NULL '
        'WHERE "AccountingDocument" = ? AND "CompanyCode" = ? '
        'AND "FiscalYear" = ?' % invoice.table,
        (item.get("AccountingDocument"), item.get("CompanyCode"),
         item.get("FiscalYear")))
    conn.commit()


# Run after a row is written, on the merged row: for keeping two rows that
# describe one decision from disagreeing.
AFTER_WRITE = {
    "A_SupplierInvoice": _invoice_state_reaches_its_open_item,
}


def validator_for(et: EntityType):
    return VALIDATORS.get(et.name)


AUTO_KEY = {
    "A_SalesOrder": ("SalesOrder", "SALESORDER", 10),
    "A_PurchaseOrder": ("PurchaseOrder", "PURCHASEORDER", 10),
    "A_BusinessPartner": ("BusinessPartner", "BUSINESSPARTNER", 10),
    "A_OutbDeliveryHeader": ("DeliveryDocument", "DELIVERY", 10),
    "A_BillingDocument": ("BillingDocument", "BILLINGDOCUMENT", 10),
    "A_JournalEntry": ("AccountingDocument", "ACCOUNTINGDOCUMENT", 10),
}

# Status and document fields the system sets on creation, as SAP would.
DOCUMENT_DEFAULTS = {
    "A_SalesOrder": {
        "SalesOrderType": "OR",
        "OverallSDProcessStatus": "A",   # not yet processed
        "OverallDeliveryStatus": "A",    # not yet delivered
        "SalesOrderDate": lambda ctx: ctx["today"],
    },
    "A_PurchaseOrder": {
        "PurchaseOrderType": "NB",
        "PurchasingProcessingStatus": "02",
        "PurchaseOrderDate": lambda ctx: ctx["today"],
    },
    "A_SalesOrderItem": {"SalesOrderItemCategory": "TAN"},
}

# Fields the system fills in, mirroring SAP's administrative data.
ADMIN_DEFAULTS = {
    "CreatedByUser": lambda ctx: ctx.get("user", "MOCKUSER"),
    "LastChangedByUser": lambda ctx: ctx.get("user", "MOCKUSER"),
    "CreationDate": lambda ctx: ctx["now"],
    "LastChangeDate": lambda ctx: ctx["now"],
    # GWSAMPLE_BASIC's spelling of the same two fields
    "CreatedAt": lambda ctx: ctx["now"],
    "ChangedAt": lambda ctx: ctx["now"],
}

# The timestamp a write moves, under each name a service gives it. It is what
# the ETag is rendered from and what a delta read compares, so a type whose
# stamp stands still has an ETag that never changes and a delta that never
# reports it (#163).
CHANGE_STAMPS = ("LastChangeDate", "ChangedAt")


def initial_value(prop):
    """The ABAP initial value for a property's type."""
    if prop.type == "Edm.DateTime":
        return None
    if prop.type == "Edm.Decimal":
        # A zero amount is still an amount with a scale: 0.000, not 0.0.
        return money.text(0, money.scale_of(prop))
    if prop.type == "Edm.Double":
        return 0.0
    if prop.type in ("Edm.Int32", "Edm.Int16", "Edm.Int64", "Edm.Boolean"):
        return 0
    return ""


def _quote(name: str) -> str:
    return '"%s"' % name


def where_keys(et: EntityType, keys: Dict[str, Any]):
    clause = " AND ".join("%s = ?" % _quote(k) for k in keys)
    return clause, [keys[k] for k in keys]


def get(conn, et: EntityType, keys: Dict[str, Any]) -> Optional[sqlite3.Row]:
    clause, params = where_keys(et, keys)
    return conn.execute(
        'SELECT * FROM "%s" WHERE %s' % (et.table, clause), params
    ).fetchone()


def query(conn, et: EntityType, where: str = "", params=(), order: str = "",
          top: Optional[int] = None, skip: Optional[int] = None) -> List[sqlite3.Row]:
    sql = 'SELECT * FROM "%s"' % et.table
    if where:
        sql += " WHERE " + where
    if order:
        sql += " ORDER BY " + order
    else:
        sql += " ORDER BY " + ", ".join(_quote(k.name) for k in et.keys)
    if top is not None:
        sql += " LIMIT %d" % top
        if skip:
            sql += " OFFSET %d" % skip
    elif skip:
        sql += " LIMIT -1 OFFSET %d" % skip
    return conn.execute(sql, list(params)).fetchall()


def count(conn, et: EntityType, where: str = "", params=()) -> int:
    sql = 'SELECT COUNT(*) AS c FROM "%s"' % et.table
    if where:
        sql += " WHERE " + where
    return conn.execute(sql, list(params)).fetchone()["c"]


def children(conn, parent_row, et: EntityType, nav, limit: Optional[int] = None):
    target = ENTITY_TYPES[nav.target]
    clause = " AND ".join("%s = ?" % _quote(remote) for _l, remote in nav.join)
    params = [parent_row[local] for local, _r in nav.join]
    sql = 'SELECT * FROM "%s" WHERE %s ORDER BY %s' % (
        target.table, clause, ", ".join(_quote(k.name) for k in target.keys))
    if limit:
        sql += " LIMIT %d" % limit
    return conn.execute(sql, params).fetchall()


def _advance(previous, now: str) -> str:
    """Return a change timestamp strictly later than the previous one.

    The ETag is derived from LastChangeDate, so two updates inside the same
    millisecond would leave the ETag unchanged and a stale validator would
    wrongly match.  Nudging the timestamp forward keeps it monotonic.
    """
    if not previous or str(previous) < now:
        return now
    try:
        moment = _dt.datetime.fromisoformat(str(previous))
    except ValueError:
        return now
    return (moment + _dt.timedelta(milliseconds=1)).isoformat()


def _context(user: str) -> dict:
    moment = clock.now()
    now = moment.replace(microsecond=(moment.microsecond // 1000) * 1000)
    return {
        "user": user,
        "now": now.isoformat(),
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
    }


# The control information a V4 read puts on an entity, and so all that a client
# sending back what it read can be echoing. Passed over, and nothing else: an
# `@odata.bind` the mock ignored, or a misspelt annotation, would be a write
# answered 204 that did not do what was asked (#250).
_ECHOED_CONTROL_INFORMATION = ("@odata.context", "@odata.etag", "@odata.id")


def _echoed_control_information(et: EntityType, key: str) -> bool:
    if key in _ECHOED_CONTROL_INFORMATION:
        return True
    name, _, annotation = key.partition("@")
    return annotation == "odata.type" and et.prop(name) is not None


def split_payload(et: EntityType, payload: dict):
    """Separate flat properties from navigation properties (deep insert)."""
    flat, deep = {}, {}
    for key, value in payload.items():
        if key in ("__metadata", "__count", "__deferred"):
            continue
        if "@odata." in key:
            if _echoed_control_information(et, key):
                continue
            if key.endswith("@odata.bind"):
                raise SapError(
                    "'%s' asks for a link to be bound, and this mock does not bind "
                    "links with @odata.bind: nothing was written" % key, 501,
                    code="/IWBEP/CX_MGW_NOT_IMPL_EXC", target=key)
            raise SapError(
                "'%s' is not control information this service reads, nor a "
                "property: nothing was written" % key, 400, target=key)
        nav = et.nav(key)
        if nav is not None:
            if isinstance(value, dict) and set(value) == {"__deferred"}:
                # What a read gives for a link it did not expand: a pointer,
                # not entities. Sent back with the rest of what was read, it
                # asks for nothing to be written (#250).
                continue
            if isinstance(value, dict) and "results" in value:
                value = value["results"]
            if isinstance(value, dict):
                value = [value]
            if not isinstance(value, list):
                raise SapError("Invalid payload for navigation property '%s'" % key, 400, target=key)
            # What is in the list is held to the same: each entry is an
            # entity, and one that is a number or a string or a list used to
            # get as far as `insert` and fail there as a 500 (#151).
            for position, entry in enumerate(value, start=1):
                if not isinstance(entry, dict):
                    raise SapError(
                        "Invalid payload for navigation property '%s': entry "
                        "%d is not a JSON object" % (key, position), 400,
                        target=key)
            deep[key] = value
            continue
        prop = et.prop(key)
        if prop is None:
            raise SapError(
                "Property '%s' does not exist in type '%s'" % (key, et.name),
                400, target=key)
        if prop.complex_type:
            flat.update(_flatten_complex(et, prop, value))
            continue
        flat[key] = value
    return flat, deep


def _flatten_complex(et: EntityType, prop, value) -> Dict[str, Any]:
    """Turn `{"Address": {"City": …}}` into the columns that hold it."""
    if not isinstance(value, dict):
        raise SapError(
            "Property '%s' is a structured property and needs a JSON object"
            % prop.name, 400, target=prop.name)
    ct = COMPLEX_TYPES[prop.complex_type]
    out: Dict[str, Any] = {}
    for name, sub_value in value.items():
        if name == "__metadata":
            continue
        sub = ct.prop(name)
        if sub is None:
            raise SapError(
                "Property '%s' does not exist in the structured type '%s'"
                % (name, ct.name), 400, target="%s/%s" % (prop.name, name))
        out["%s_%s" % (prop.name, name)] = to_db_value(sub, sub_value)
    return out


# --------------------------------------------------------------------------
# Open items, through the mock's own control plane
#
# The open-item cube is read-only, as the real service is: a client cannot
# clear or block an item by writing to it. A test still needs to arrange an
# item that is blocked, or already cleared, without waiting for a payment and
# a bank statement - so it asks the mock, at /_mock/open-items, which is
# plainly not an SAP API and cannot be mistaken for one.
# --------------------------------------------------------------------------

OPEN_ITEM_FIELDS = (
    "PaymentBlockingReason", "PaymentRunID", "PaymentRunDate",
    "PaymentTerms", "NetDueDate", "DueCalculationBaseDate",
    "CashDiscount1Days", "CashDiscount1Percent",
    "CashDiscount2Days", "CashDiscount2Percent",
    "ClearingAccountingDocument", "ClearingDate", "ClearingCreationDate",
    "ClearingItem", "ClearingDocFiscalYear", "ClearingIsReversed",
)
_OPEN_ITEM_KEYS = ("AccountingDocument", "CompanyCode", "FiscalYear",
                   "AccountingDocumentItem")


def open_items(conn, supplier: str = "",
               item_type: str = ITEM_TYPE_SUPPLIER) -> List[dict]:
    """Every open item of one account type, for looking at rather than for a client.

    `item_type` defaults to the supplier side because that is what a payment
    run selects, and what this was for when it only knew one. The `supplier`
    filter is the account type's own partner column, so it only narrows a
    supplier-side query.
    """
    et = ENTITY_TYPES["A_OperationalAcctgDocItemCube"]
    sql = ('SELECT * FROM "%s" WHERE "AccountingDocumentItemType" = ? '
           'AND "ClearingAccountingDocument" = \'\'' % et.table)
    params: List[Any] = [item_type]
    if supplier:
        sql += ' AND "Supplier" = ?'
        params.append(supplier)
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def set_open_item(ctx, payload: dict) -> dict:
    """Set an open item's state directly, because a test needs to arrange it."""
    et = ENTITY_TYPES["A_OperationalAcctgDocItemCube"]
    keys = {name: str(payload.get(name) or "") for name in _OPEN_ITEM_KEYS}
    missing = [name for name, value in keys.items() if not value]
    if missing:
        raise SapError("Name the item to change: %s" % ", ".join(missing), 400)
    from .documents import CASH_DISCOUNTS, cash_discounts   # documents imports this
    # A null discount is one not given: stored, it read as no rate beside the
    # key's days, and the cube published it (#215).
    values = {name: payload[name] for name in OPEN_ITEM_FIELDS
              if name in payload and not (name in CASH_DISCOUNTS and payload[name] is None)}
    if not values:
        raise SapError(
            "Nothing to set; this route changes %s" % ", ".join(OPEN_ITEM_FIELDS), 400)
    if "PaymentTerms" in values or any(name in values for name in CASH_DISCOUNTS):
        # New terms bring their own discount, as posting with them would. A
        # request that gives any of the four gives all of them, with 0 for the
        # rest, as a document does, held to the same range with or without
        # new terms beside them (#215).
        terms = values.get("PaymentTerms") or ""
        for name, value in cash_discounts(terms, values).items():
            values.setdefault(name, value)
    update(ctx.conn, et, keys, values, user=ctx.user)
    row = get(ctx.conn, et, keys)
    return dict(row) if row else {}


def insert(conn, et: EntityType, payload: dict, user: str = "MOCKUSER",
           parent_keys: Optional[Dict[str, Any]] = None,
           _nested: bool = False) -> Dict[str, Any]:
    """Insert one entity (with children, if the payload is a deep insert).

    All of it or none of it: a deep insert whose third item is refused leaves
    no header and no first two items behind (#92). `_nested` is this function
    calling itself for a child, which writes inside its parent's savepoint
    and leaves the commit to it.
    """
    ctx = _context(user)
    flat, deep = split_payload(et, payload)
    row: Dict[str, Any] = {}

    columns = dict(et.columns())
    for name, value in flat.items():
        prop = et.prop(name)
        row[name] = to_db_value(prop, value) if prop is not None else value

    if parent_keys:
        row.update(parent_keys)

    auto = AUTO_KEY.get(et.name)
    if auto:
        field, obj, width = auto
        if not row.get(field):
            row[field] = db.next_number(conn, obj, width)

    for p in et.keys:
        if not row.get(p.name):
            # A key the server assigns is declared creatable=False: the client
            # does not send an item number or a pricing step, SAP hands them
            # out. Any other missing key is the client's mistake.
            if not p.creatable:
                row[p.name] = _next_child_number(conn, et, row, p)
                continue
            raise SapError(
                "Key property '%s' is missing in the payload" % p.name,
                400, target=p.name)

    for name, factory in ADMIN_DEFAULTS.items():
        prop = et.prop(name)
        if prop is not None and name not in flat:
            row[name] = factory(ctx)

    for name, default in DOCUMENT_DEFAULTS.get(et.name, {}).items():
        if not row.get(name):
            row[name] = default(ctx) if callable(default) else default

    # SAP hands back initial values, not nulls: '' for characters, 0 for numbers.
    for name, p in et.columns():
        if row.get(name) is None:
            row[name] = initial_value(p)

    keys = {p.name: row[p.name] for p in et.keys}
    if get(conn, et, keys) is not None:
        raise SapError(
            "An entity with the same key already exists in '%s'" % et.name, 409)

    check = validator_for(et)
    if check:
        check(row)

    cols = ", ".join(_quote(c) for c in row)
    marks = ", ".join("?" for _ in row)
    if not _nested:
        conn.execute("SAVEPOINT entity_insert")
    try:
        conn.execute('INSERT INTO "%s" (%s) VALUES (%s)' % (et.table, cols, marks),
                     list(row.values()))

        for nav_name, items in deep.items():
            nav = et.nav(nav_name)
            target = ENTITY_TYPES[nav.target]
            child_keys = {remote: row[local] for local, remote in nav.join}
            for item in items:
                insert(conn, target, item, user=user, parent_keys=child_keys,
                       _nested=True)
        if _nested:
            _recalculate_totals(conn, et, row, commit=False)
    except BaseException:
        # Whatever stopped a child - a refusal, or a fault nobody foresaw -
        # the header it belonged to goes with it.
        if not _nested:
            conn.execute("ROLLBACK TO entity_insert")
            conn.execute("RELEASE entity_insert")
        raise
    if _nested:
        return keys

    conn.execute("RELEASE entity_insert")
    conn.commit()
    _recalculate_totals(conn, et, row)
    return keys


def _next_child_number(conn, et: EntityType, row: Dict[str, Any], p) -> str:
    """The next number for a key the server assigns.

    Items are numbered 10, 20, 30 ... within their document, as in SAP; the
    other server-assigned keys - a pricing element's step and counter - simply
    count up. Either way the number is scoped to the keys the client *did*
    send, so two items' pricing elements are numbered independently.
    """
    step = 10 if p.name.endswith("Item") else 1
    width = p.max_length or 6
    scope = [k for k in et.keys if k.name != p.name and row.get(k.name) is not None]
    where = " AND ".join('"%s" = ?' % k.name for k in scope) or "1=1"
    cur = conn.execute(
        'SELECT MAX(CAST("%s" AS INTEGER)) m FROM "%s" WHERE %s'
        % (p.name, et.table, where), [row.get(k.name) for k in scope]).fetchone()
    highest = cur["m"] or 0
    return str(highest + step).zfill(width)


def _recalculate_totals(conn, et: EntityType, row: Dict[str, Any],
                        commit: bool = True) -> None:
    """Keep TotalNetAmount consistent with the items, like the SD pricing run."""
    if et.name == "A_SalesOrderItem":
        so = row.get("SalesOrder")
        # Summed here rather than in SQL: SQLite would add the items up as
        # doubles, and the order total is a figure a client reads back and
        # checks against the items it sent.
        items = conn.execute(
            'SELECT "NetAmount" FROM "A_SalesOrderItem" WHERE "SalesOrder"=?',
            (so,)).fetchall()
        total = sum((money.of(item["NetAmount"]) for item in items),
                    money.of(0))
        prop = ENTITY_TYPES["A_SalesOrder"].prop("TotalNetAmount")
        conn.execute('UPDATE "A_SalesOrder" SET "TotalNetAmount"=? WHERE "SalesOrder"=?',
                     (money.text(total, money.scale_of(prop)), so))
        if commit:
            conn.commit()
    elif et.name == "A_SalesOrder":
        _recalculate_totals(conn, ENTITY_TYPES["A_SalesOrderItem"],
                            {"SalesOrder": row.get("SalesOrder")}, commit)


def update(conn, et: EntityType, keys: Dict[str, Any], payload: dict,
           merge: bool = True, user: str = "MOCKUSER") -> None:
    existing = get(conn, et, keys)
    if existing is None:
        raise SapError("Resource not found for the segment '%s'" % et.name, 404)
    ctx = _context(user)
    flat, deep = split_payload(et, payload)
    if deep:
        raise SapError("Deep update of navigation properties is not supported", 501)
    values: Dict[str, Any] = {}
    for name, value in flat.items():
        prop = et.prop(name)
        if prop is None:            # a column of a structured property
            values[name] = value
            continue
        if prop.key:
            if str(existing[name]) != str(to_db_value(prop, value)):
                raise SapError("Key property '%s' cannot be changed" % name, 400, target=name)
            continue
        values[name] = to_db_value(prop, value)
    if not merge:  # PUT replaces: unspecified, non-key properties are reset
        for name, p in et.columns():
            if not p.key and name not in values and p.updatable:
                values[name] = initial_value(p)
    for stamp in CHANGE_STAMPS:
        if et.prop(stamp) is not None:
            values[stamp] = _advance(existing[stamp], ctx["now"])
    if et.prop("LastChangedByUser") is not None:
        values["LastChangedByUser"] = ctx["user"]
    if not values:
        return
    check = validator_for(et)
    if check:
        # against the row as it will be, not the fields that arrived: a PATCH
        # of one field still has to leave the whole account valid
        check(dict(existing, **values))
    clause, kparams = where_keys(et, keys)
    sets = ", ".join("%s = ?" % _quote(c) for c in values)
    conn.execute('UPDATE "%s" SET %s WHERE %s' % (et.table, sets, clause),
                 list(values.values()) + kparams)
    conn.commit()
    merged = dict(existing)
    merged.update(values)
    after = AFTER_WRITE.get(et.name)
    if after:
        after(conn, merged)
    _recalculate_totals(conn, et, merged)


def record_deletion(conn, et: EntityType, row) -> None:
    """Remember that a row was here.

    A deleted row leaves nothing behind, so a delta reader would never learn
    of it. This is the only place that knowledge can be kept.
    """
    keys = {p.name: row[p.name] for p in et.keys}
    # milliseconds, like every other timestamp here: a delta token carries them,
    # and comparing a second-precision stamp against one drops the deletion
    conn.execute(
        "INSERT INTO deleted_entity(entity_type,keys,deleted_at) VALUES(?,?,?)",
        (et.name, json.dumps(keys, sort_keys=True), _context("")["now"]))


def _delete_children(conn, et: EntityType, row) -> None:
    """Cascade along to-many navigations, as deleting a document does in SAP.

    All the way down. It used to stop after one level, so deleting a sales
    order took its items and left their pricing elements, and its partners
    and left their addresses: rows whose parent is gone, still served by their
    own entity set and counted by `/_mock/state`, and never reported to a
    delta read as deleted (#163).
    """
    for nav in et.navs:
        if nav.multiplicity != "*":
            continue
        target = ENTITY_TYPES[nav.target]
        clause = " AND ".join("%s = ?" % _quote(remote) for _l, remote in nav.join)
        params = [row[local] for local, _r in nav.join]
        children = conn.execute(
            'SELECT * FROM "%s" WHERE %s' % (target.table, clause), params).fetchall()
        conn.execute('DELETE FROM "%s" WHERE %s' % (target.table, clause), params)
        for child in children:
            record_deletion(conn, target, child)
            _delete_children(conn, target, child)


def delete(conn, et: EntityType, keys: Dict[str, Any]) -> None:
    existing = get(conn, et, keys)
    if existing is None:
        raise SapError("Resource not found for the segment '%s'" % et.name, 404)
    record_deletion(conn, et, existing)
    clause, params = where_keys(et, keys)
    conn.execute('DELETE FROM "%s" WHERE %s' % (et.table, clause), params)
    _delete_children(conn, et, existing)
    conn.commit()
    _recalculate_totals(conn, et, dict(existing))
