"""SQLite storage: schema creation, number ranges and deterministic seed data.

Tables are generated from :mod:`mocksap.schema`, so the database always
matches the OData metadata the mock advertises.
"""
from __future__ import annotations

import datetime as _dt
import random
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from decimal import Decimal
from typing import Optional

from . import bank, money
from .schema import ENTITY_TYPES, EntityType

_MEMORY_URI = "file:mocksap?mode=memory&cache=shared"
_keepalive = []  # holds the connection that keeps an in-memory DB alive
_lock = threading.Lock()


class Connection(sqlite3.Connection):
    """A connection on which several writes can be made to stand or fall together.

    Everything that writes a row here commits it, which is right for a request
    that writes one and wrong for a document that takes several: a refused
    second line left the first in the database (#224, #225). Inside `whole`,
    `commit` waits for the end of it.
    """

    _open = 0

    def commit(self) -> None:
        if not self._open:
            super().commit()

    @contextmanager
    def whole(self):
        """Keep all of what is written inside this, or, if it raises, none."""
        self.execute("SAVEPOINT whole")
        self._open += 1
        try:
            yield self
        except BaseException:
            self.execute("ROLLBACK TO whole")
            raise
        finally:
            self._open -= 1
            self.execute("RELEASE whole")
            self.commit()


def connect(path: str) -> sqlite3.Connection:
    """Open a connection.  ``:memory:`` maps to a shared-cache memory DB so
    that every request thread sees the same data."""
    if path in (":memory:", "memory"):
        conn = sqlite3.connect(_MEMORY_URI, uri=True, check_same_thread=False,
                               factory=Connection)
    else:
        conn = sqlite3.connect(path, check_same_thread=False, factory=Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL" if path not in (":memory:", "memory") else "PRAGMA synchronous=OFF")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def open_database(path: str) -> sqlite3.Connection:
    """Open the connection a mock system uses.

    An in-memory database gets a unique shared-cache name so that several
    mock systems in one process stay isolated from each other, and the
    connection is kept referenced for as long as the process lives.
    """
    if path in (":memory:", "memory"):
        uri = "file:mocksap_%s?mode=memory&cache=shared" % uuid.uuid4().hex
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False,
                               factory=Connection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        _keepalive.append(conn)
        return conn
    return connect(path)


def forget(conn: sqlite3.Connection) -> None:
    """Stop keeping an in-memory database alive."""
    while conn in _keepalive:
        _keepalive.remove(conn)


def ddl_for(et: EntityType) -> str:
    """The table for a type, wide enough for the views over it.

    A view declares properties its owner does not publish - the open-item
    fields are read through the cube, not through the journal entry service -
    so the columns come from the owner and every view of it, once each.
    """
    cols = []
    seen = set()
    for name, p in _columns_with_views(et):
        if name in seen:
            continue
        seen.add(name)
        col = '"%s" %s' % (name, p.sql_type)
        if p.key:
            col += " NOT NULL"
        cols.append(col)
    keys = ", ".join('"%s"' % p.name for p in et.keys)
    cols.append("PRIMARY KEY (%s)" % keys)
    return 'CREATE TABLE IF NOT EXISTS "%s" (\n  %s\n)' % (et.name, ",\n  ".join(cols))


def _columns_with_views(et: EntityType):
    """The owner's columns, then any a view over it adds."""
    for pair in et.columns():
        yield pair
    for other in ENTITY_TYPES.values():
        if other.view_of == et.name:
            for pair in other.columns():
                yield pair


def owns_a_table(et: EntityType) -> bool:
    """A view stores nothing: its rows belong to the type it reads."""
    return not et.view_of


def _add_missing_columns(cur: sqlite3.Cursor, et: EntityType) -> None:
    """Bring a table an older mock made up to the properties of this one.

    CREATE TABLE IF NOT EXISTS leaves such a table as it was, so with ``--db``
    the first write after an upgrade that added a property was a 500. The rows
    already there get the value a new row has when a client leaves it out.
    """
    from .store import initial_value     # store imports this module

    have = {row[1] for row in cur.execute('PRAGMA table_info("%s")' % et.name)}
    added = {}
    for name, p in _columns_with_views(et):
        if name in have:
            continue
        have.add(name)
        added[name] = p
        cur.execute('ALTER TABLE "%s" ADD COLUMN "%s" %s'
                    % (et.name, name, p.sql_type))
        cur.execute('UPDATE "%s" SET "%s" = ?' % (et.name, name),
                    (initial_value(p),))
    _discounts_from_terms(cur, et, added)


def _discounts_from_terms(cur: sqlite3.Cursor, et: EntityType, added: dict) -> None:
    """Give rows that predate the cash discount fields the discount of their key.

    Posting gives a document with no discount of its own the one its key
    offers (#215). A row posted before the fields existed has a key and no
    discount, and an initial 0 there would read as "no discount offered": a
    receivable on 0002, paid net of 2% in time, would be left short.
    """
    from . import documents             # documents imports this module
    from .odata import to_db_value

    names = [name for name in documents.CASH_DISCOUNTS if name in added]
    if not names:
        return
    have = {row[1] for row in cur.execute('PRAGMA table_info("%s")' % et.name)}
    if "PaymentTerms" not in have:
        return
    keys = [row[0] for row in cur.execute(
        'SELECT DISTINCT "PaymentTerms" FROM "%s"' % et.name)]
    for key in keys:
        offered = documents.cash_discounts(key or "", {})
        sets = ", ".join('"%s" = ?' % name for name in names)
        cur.execute('UPDATE "%s" SET %s WHERE "PaymentTerms" IS ?' % (et.name, sets),
                    [to_db_value(added[name], offered[name]) for name in names] + [key])


def init_schema(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    for et in ENTITY_TYPES.values():
        if owns_a_table(et):
            cur.execute(ddl_for(et))
            _add_missing_columns(cur, et)
    cur.execute(
        """CREATE TABLE IF NOT EXISTS number_range (
            object TEXT PRIMARY KEY,
            current INTEGER NOT NULL
        )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS request_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            method TEXT,
            path TEXT,
            query TEXT,
            headers TEXT,
            body TEXT,
            status INTEGER,
            duration_ms REAL
        )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS idoc (
            docnum TEXT PRIMARY KEY,
            direction TEXT,
            idoctyp TEXT,
            mestyp TEXT,
            status TEXT,
            status_text TEXT,
            created_at TEXT,
            content_type TEXT,
            payload TEXT
        )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS deleted_entity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            keys TEXT NOT NULL,
            deleted_at TEXT NOT NULL
        )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS bank_statement (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            statement TEXT NOT NULL,
            statement_date TEXT NOT NULL,
            opening TEXT,
            closing TEXT,
            interim INTEGER NOT NULL DEFAULT 0,
            findings TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )
    # What posting a FINSTA01 decided, per line. The decision is made in
    # reconcile.apply_statement and used to be returned on the POST receipt and
    # then dropped, so a client that did not keep the response had no way back
    # to it (#105).
    #
    # A header and its lines rather than one JSON column, because the question
    # worth asking runs backwards: "which statement line, on which IDoc,
    # cleared this invoice?" A blob would mean reading every IDoc to answer it.
    # Hence the index on accounting_document.
    cur.execute(
        """CREATE TABLE IF NOT EXISTS idoc_statement (
            docnum TEXT PRIMARY KEY,
            statement TEXT,
            account TEXT,
            findings TEXT NOT NULL
        )"""
    )
    # `related_document` is the clearing document on a CLEARED line and the
    # reversal document on a REOPENED one - the same relation read from either
    # side, so one column rather than two mutually exclusive ones.
    cur.execute(
        """CREATE TABLE IF NOT EXISTS idoc_statement_line (
            docnum TEXT NOT NULL,
            seq INTEGER NOT NULL,
            kind TEXT NOT NULL,
            line TEXT NOT NULL,
            reference TEXT,
            accounting_document TEXT,
            related_document TEXT,
            amount TEXT,
            reason TEXT,
            PRIMARY KEY (docnum, seq)
        )"""
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idoc_statement_line_by_document "
        "ON idoc_statement_line(accounting_document)"
    )
    # Posting a DELVRY moves one row per sales order it names, so this is a
    # line table with no header: there is nothing true of the delivery as a
    # whole that is not true of its orders. A blank `status` is an order the
    # mock could not find - `documents.apply_delivery_status` answers `C` or
    # `B` and never blank - which is how a read tells "moved nothing" from
    # "moved to partly delivered".
    cur.execute(
        """CREATE TABLE IF NOT EXISTS idoc_delivery (
            docnum TEXT NOT NULL,
            seq INTEGER NOT NULL,
            sales_order TEXT NOT NULL,
            status TEXT,
            delivery TEXT,
            -- the position a DELVRY named that the order does not have, so
            -- `outcome.delivery_message` can rebuild which it was. Blank
            -- when the order itself was the thing that did not exist.
            position TEXT,
            PRIMARY KEY (docnum, seq)
        )"""
    )
    # An INVOIC posts one invoice, so the docnum is the whole key. `currency`
    # and `gross` are not fields of the receipt; they are the words its
    # sentence needs, kept so `outcome.invoice_message` can rebuild it rather
    # than this storing a sentence that would go stale when the wording changes.
    cur.execute(
        """CREATE TABLE IF NOT EXISTS idoc_invoice (
            docnum TEXT PRIMARY KEY,
            supplier_invoice TEXT NOT NULL,
            fiscal_year TEXT,
            accounting_document TEXT,
            invoicing_party TEXT,
            currency TEXT,
            gross TEXT
        )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS rfc_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            function_name TEXT,
            protocol TEXT,
            request TEXT,
            response TEXT
        )"""
    )
    conn.commit()


def reset(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    for et in ENTITY_TYPES.values():
        if owns_a_table(et):
            cur.execute('DELETE FROM "%s"' % et.name)
    for t in ("number_range", "idoc", "idoc_statement", "idoc_statement_line",
              "idoc_delivery", "idoc_invoice", "rfc_log", "deleted_entity",
              "bank_statement", "request_log"):
        cur.execute("DELETE FROM %s" % t)
    # And the counters behind every AUTOINCREMENT id, which a DELETE leaves
    # where they were: without this the first request after a reset is not
    # request 1, and a suite that resets between tests gets ids that depend
    # on what ran before it (#158). The table exists once any such id has
    # been drawn, and init_schema's tables guarantee one could be.
    if cur.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'"
                   ).fetchone():
        cur.execute("DELETE FROM sqlite_sequence")
    conn.commit()


# --------------------------------------------------------------------------
# Number ranges (SAP hands out document numbers from a number range object)
# --------------------------------------------------------------------------

# Suppliers banked at mock-bank, with the accounts it holds. The IBANs are
# mock-bank's own; their check digits are real, so they pass the same
# validation a client's would.
_BANKED_SUPPLIERS = (
    ("GLOBEX", "NL14MOCK0000000002", "Operating account"),
    ("INITECH", "NL84MOCK0000000003", "Account closed at the bank"),
    ("EURODIS", "NL57MOCK0000000004", "Account the bank cannot identify"),
    ("Umbrella Logistics", "NL30MOCK0000000005", "Banked elsewhere"),
)

_RANGE_START = {
    "SALESORDER": 4711,
    "PURCHASEORDER": 4500000100,
    "BUSINESSPARTNER": 1000000,
    "PRODUCT": 100000,
    "DELIVERY": 80000001,
    "BILLINGDOCUMENT": 90000001,
    "ACCOUNTINGDOCUMENT": 100000001,
    "SUPPLIERINVOICE": 5100000001,
    "MATERIALDOCUMENT": 4900000001,
    "IDOC": 1000000000000001,
}


def next_number(conn: sqlite3.Connection, obj: str, width: int = 10) -> str:
    """Draw the next number from a number range object, zero padded like SAP."""
    with _lock:
        cur = conn.cursor()
        row = cur.execute("SELECT current FROM number_range WHERE object=?", (obj,)).fetchone()
        if row is None:
            nxt = _RANGE_START.get(obj, 1)
        else:
            nxt = row["current"] + 1
        cur.execute(
            "INSERT INTO number_range(object,current) VALUES(?,?) "
            "ON CONFLICT(object) DO UPDATE SET current=excluded.current",
            (obj, nxt),
        )
        conn.commit()
    return str(nxt).zfill(width)


# --------------------------------------------------------------------------
# Seed data
# --------------------------------------------------------------------------

_CITIES = [
    ("Walldorf", "69190", "DE", "BW"), ("Palo Alto", "94304", "US", "CA"),
    ("Newtown Square", "19073", "US", "PA"), ("Bangalore", "560103", "IN", "KA"),
    ("Tokyo", "141-0032", "JP", "13"), ("Dublin", "D02 XY45", "IE", ""),
    ("Sao Paulo", "04578-000", "BR", "SP"), ("Sydney", "2000", "AU", "NSW"),
]
_ORGS = [
    "Becker Berlin", "Talpa GmbH", "Panorama Studios", "Asia High tech",
    "Alpine Systems", "Meridian Trading", "Nordwind Logistics", "Delta Manufacturing",
    "Sunrise Retail Group", "Quantum Components", "Helios Energy", "Vector Analytics",
]
_PERSONS = [
    ("Karl", "Mueller"), ("Sophie", "Dubois"), ("Hiro", "Tanaka"), ("Ana", "Silva"),
    ("Priya", "Nair"), ("Liam", "O'Brien"), ("Mia", "Schneider"), ("Noah", "Andersson"),
]
_MATERIALS = [
    ("TG11", "Notebook Professional 15", "FERT", "L001", "PC", 4.2, 3.9),
    ("TG12", "Notebook Professional 17", "FERT", "L001", "PC", 4.9, 4.5),
    ("TG13", "ITelO Vault", "FERT", "L002", "PC", 0.6, 0.5),
    ("TG14", "Comfort Easy Keyboard", "FERT", "L003", "PC", 1.1, 0.9),
    ("TG21", "Flat Basic Monitor 24", "FERT", "L004", "PC", 6.4, 5.8),
    ("TG22", "Flat Pro Monitor 32", "FERT", "L004", "PC", 9.1, 8.4),
    ("MZ-FG-C100", "Cable Assembly C100", "HALB", "L005", "M", 0.3, 0.25),
    ("MZ-RM-S200", "Steel Sheet S200", "ROH", "L006", "KG", 12.0, 12.0),
    ("SRV-INST-01", "On-site Installation Service", "DIEN", "L009", "H", 0.0, 0.0),
    ("TG31", "Smart Multimedia Player", "FERT", "L007", "PC", 1.8, 1.5),
]
_PLANTS = ["1710", "1010", "2010"]


def _stored(table: str, row: dict) -> dict:
    """A seed row with its decimals written the way the columns declare them.

    The seed writes straight to SQLite rather than through `store`, so this is
    where an amount gets its scale: a `Decimal(16,3)` column holds `1190.000`
    and not `1190.0`, whoever wrote the row.
    """
    et = ENTITY_TYPES.get(table)
    if et is None:
        return row
    props = dict(_columns_with_views(et))
    out = {}
    for name, value in row.items():
        prop = props.get(name)
        if prop is not None and prop.type == "Edm.Decimal" and value is not None:
            value = money.text(value, money.scale_of(prop))
        out[name] = value
    return out


def _seed_insert(cur: sqlite3.Cursor, table: str, row: dict) -> None:
    """One seed row, replacing whatever was there before."""
    row = _stored(table, row)
    cols = ", ".join('"%s"' % c for c in row)
    marks = ", ".join("?" for _ in row)
    cur.execute('INSERT OR REPLACE INTO "%s" (%s) VALUES (%s)' % (table, cols, marks),
                list(row.values()))


def _iso(d: _dt.date) -> str:
    return _dt.datetime(d.year, d.month, d.day).isoformat()


def seed(conn: sqlite3.Connection, seed_value: int = 42, orders: int = 25, pos: int = 12) -> dict:
    """Populate the database with deterministic, SAP-looking demo data."""
    rnd = random.Random(seed_value)
    cur = conn.cursor()
    today = _dt.date(2026, 1, 15)

    def ins(table, row):
        _seed_insert(cur, table, row)

    # ---- business partners -------------------------------------------------
    customers, suppliers = [], []
    seeded_bank_accounts = False
    bp_no = 1000000
    for i, org in enumerate(_ORGS):
        bp_no += 1
        bp = str(bp_no)
        is_supplier = i >= len(_ORGS) - 4
        created = today - _dt.timedelta(days=rnd.randint(200, 1800))
        ins(
            "A_BusinessPartner",
            dict(
                BusinessPartner=bp,
                Customer="" if is_supplier else bp,
                Supplier=bp if is_supplier else "",
                BusinessPartnerCategory="2",
                BusinessPartnerFullName=org,
                BusinessPartnerName=org,
                BusinessPartnerGrouping="BP02" if is_supplier else "BP01",
                OrganizationBPName1=org,
                FirstName="",
                LastName="",
                SearchTerm1=org.split()[0].upper()[:20],
                Industry=rnd.choice(["0100", "0200", "0400", "0900"]),
                CreatedByUser="CB9980000001",
                CreationDate=_iso(created),
                LastChangedByUser="CB9980000001",
                LastChangeDate=_iso(created + _dt.timedelta(days=rnd.randint(1, 100))),
                BusinessPartnerIsBlocked=0,
            ),
        )
        (suppliers if is_supplier else customers).append(bp)
        city, postal, country, region = _CITIES[i % len(_CITIES)]
        ins(
            "A_BusinessPartnerAddress",
            dict(
                BusinessPartner=bp,
                AddressID=str(20000 + i).zfill(10),
                CityName=city,
                PostalCode=postal,
                StreetName=rnd.choice(["Dietmar-Hopp-Allee", "Hasso-Plattner-Ring", "Market Street", "Industrial Park Road"]),
                HouseNumber=str(rnd.randint(1, 120)),
                Country=country,
                Region=region,
                Language="EN",
                PhoneNumber="+%d-%d-%d" % (rnd.randint(1, 99), rnd.randint(100, 999), rnd.randint(100000, 999999)),
                EmailAddress="info@%s.example" % org.split()[0].lower(),
            ),
        )
        if is_supplier:
            # Every supplier has an account to be paid into, because a payment
            # run that has to look one up somewhere else is the shadow master
            # data this mock exists to make unnecessary. The first supplier
            # gets a second account as well: a client that pays whichever came
            # back first, rather than the one the invoice names, is right by
            # luck until a supplier has two.
            accounts = [("0001", "Operating account")]
            if not seeded_bank_accounts:
                accounts.append(("0002", "Account closed at the bank"))
            seeded_bank_accounts = True
            for index, (identification, note) in enumerate(accounts):
                bban = "%08d%010d" % (37040044 + index, int(bp) * 7 + index)
                ins(
                    "A_BusinessPartnerBank",
                    dict(
                        BusinessPartner=bp,
                        BankIdentification=identification,
                        BankCountryKey=country,
                        BankName=rnd.choice(["Deutsche Bank", "Commerzbank",
                                             "Sparkasse Heidelberg"]),
                        BankNumber=bban[:8],
                        # A German BIC on a US account is a shape no payment
                        # file would carry. A supplier outside the IBAN
                        # countries is paid on a bank number and an account
                        # number, and has no BIC here to give.
                        SWIFTCode=(rnd.choice(["DEUTDEFF", "COBADEFFXXX",
                                               "SOLADES1HDB"])
                                   if bank.uses_iban(country) else ""),
                        BankControlKey="",
                        BankAccountHolderName=org[:60],
                        BankAccountName=note,
                        # A supplier outside the IBAN countries is paid on a
                        # bank number and an account number, and has no IBAN
                        # to give - which a payment run has to cope with.
                        IBAN=(bank.iban(country, bban)
                              if bank.uses_iban(country) else ""),
                        IBANValidityStartDate=_iso(created),
                        BankAccount=bban[8:],
                        BankAccountReferenceText=note[:20],
                    ),
                )
        ins(
            "A_BusinessPartnerRole",
            dict(
                BusinessPartner=bp,
                BusinessPartnerRole="FLVN01" if is_supplier else "FLCU01",
                ValidFrom=_iso(created),
                ValidTo=_iso(_dt.date(9999, 12, 31)),
            ),
        )

    # Four suppliers whose accounts are the ones mock-bank holds, so the two
    # mocks line up without either side editing master data first. Three carry
    # mock-edi's partner names: the same trading partner in EDI, in SAP and at
    # the bank. The existing suppliers above are left exactly as they were,
    # because other projects' tests name them.
    for org, iban, note in _BANKED_SUPPLIERS:
        bp_no += 1
        bp = str(bp_no)
        created = today - _dt.timedelta(days=rnd.randint(200, 1800))
        suppliers.append(bp)
        ins("A_BusinessPartner", dict(
            BusinessPartner=bp, Customer="", Supplier=bp,
            BusinessPartnerCategory="2",
            BusinessPartnerFullName=org, BusinessPartnerName=org,
            BusinessPartnerGrouping="BP02", OrganizationBPName1=org,
            FirstName="", LastName="", SearchTerm1=org.upper()[:20],
            Industry="TRAD", CreatedByUser="CB9980000001",
            CreationDate=_iso(created), LastChangedByUser="CB9980000001",
            LastChangeDate=_iso(created), BusinessPartnerIsBlocked=False))
        ins("A_BusinessPartnerRole", dict(
            BusinessPartner=bp, BusinessPartnerRole="FLVN01",
            ValidFrom=_iso(created), ValidTo=_iso(_dt.date(9999, 12, 31))))
        ins("A_BusinessPartnerBank", dict(
            BusinessPartner=bp, BankIdentification="0001", BankCountryKey="NL",
            BankName="Mock Bank N.V.", BankNumber=iban[4:8],
            SWIFTCode="MOCKNL2A", BankControlKey="",
            BankAccountHolderName=org[:60], BankAccountName=note,
            IBAN=iban, IBANValidityStartDate=_iso(created),
            BankAccount=iban[8:], BankAccountReferenceText=note[:20]))

    for i, (first, last) in enumerate(_PERSONS):
        bp_no += 1
        bp = str(bp_no)
        created = today - _dt.timedelta(days=rnd.randint(30, 900))
        ins(
            "A_BusinessPartner",
            dict(
                BusinessPartner=bp,
                Customer=bp,
                Supplier="",
                BusinessPartnerCategory="1",
                BusinessPartnerFullName="%s %s" % (first, last),
                BusinessPartnerName=last,
                BusinessPartnerGrouping="BP01",
                OrganizationBPName1="",
                FirstName=first,
                LastName=last,
                SearchTerm1=last.upper()[:20],
                Industry="",
                CreatedByUser="CB9980000002",
                CreationDate=_iso(created),
                LastChangedByUser="CB9980000002",
                LastChangeDate=_iso(created),
                BusinessPartnerIsBlocked=0,
            ),
        )
        customers.append(bp)
        city, postal, country, region = _CITIES[(i + 3) % len(_CITIES)]
        ins(
            "A_BusinessPartnerAddress",
            dict(
                BusinessPartner=bp, AddressID=str(30000 + i).zfill(10), CityName=city,
                PostalCode=postal, StreetName="Main Street", HouseNumber=str(rnd.randint(1, 90)),
                Country=country, Region=region, Language="EN",
                PhoneNumber="+1-555-%d" % rnd.randint(1000, 9999),
                EmailAddress="%s.%s@example.com" % (first.lower(), last.lower().replace("'", "")),
            ),
        )

    # ---- products ----------------------------------------------------------
    for mat, desc, mtype, mgroup, unit, gross, net in _MATERIALS:
        created = today - _dt.timedelta(days=rnd.randint(400, 2000))
        ins(
            "A_Product",
            dict(
                Product=mat, ProductType=mtype, ProductGroup=mgroup, BaseUnit=unit,
                Division="00", ProductOldID="", GrossWeight=gross, NetWeight=net,
                WeightUnit="KG" if unit != "H" else "", ItemCategoryGroup="NORM",
                IsMarkedForDeletion=0, CreatedByUser="CB9980000001",
                CreationDate=_iso(created), LastChangeDate=_iso(created + _dt.timedelta(days=30)),
            ),
        )
        for lang, text in (("EN", desc), ("DE", desc)):
            ins("A_ProductDescription", dict(Product=mat, Language=lang, ProductDescription=text))
        for plant in _PLANTS[: rnd.randint(1, 3)]:
            ins(
                "A_ProductPlant",
                dict(
                    Product=mat, Plant=plant, PurchasingGroup="00%d" % rnd.randint(1, 9),
                    ProfitCenter="YB110", AvailabilityCheckType="02", MRPType="PD",
                    IsMarkedForDeletion=0,
                ),
            )

    # ---- sales orders ------------------------------------------------------
    so_no = _RANGE_START["SALESORDER"]
    for _ in range(orders):
        so_no += 1
        so = str(so_no).zfill(10)
        sold_to = rnd.choice(customers)
        doc_date = today - _dt.timedelta(days=rnd.randint(0, 180))
        currency = "EUR"
        total = Decimal(0)
        n_items = rnd.randint(1, 4)
        items = []
        for i in range(n_items):
            mat, desc, _t, mgroup, unit, _g, _n = rnd.choice(_MATERIALS)
            qty = Decimal(rnd.randint(1, 50))
            price = money.at(rnd.uniform(15, 2400), money.CURRENCY_SCALE)
            amount = money.at(qty * price, money.CURRENCY_SCALE)
            total += amount
            items.append(
                dict(
                    SalesOrder=so, SalesOrderItem=str((i + 1) * 10).zfill(6), HigherLevelItem="",
                    Material=mat, MaterialByCustomer="", SalesOrderItemText=desc,
                    SalesOrderItemCategory="TAN", RequestedQuantity=qty,
                    RequestedQuantityUnit=unit, NetAmount=amount, TransactionCurrency=currency,
                    MaterialGroup=mgroup, Plant=rnd.choice(_PLANTS), ShippingPoint="1710",
                    RequestedDeliveryDate=_iso(doc_date + _dt.timedelta(days=rnd.randint(3, 30))),
                )
            )
        ins(
            "A_SalesOrder",
            dict(
                SalesOrder=so, SalesOrderType="OR", SalesOrganization="1710",
                DistributionChannel="10", OrganizationDivision="00", SoldToParty=sold_to,
                PurchaseOrderByCustomer="PO-%d" % rnd.randint(10000, 99999),
                TransactionCurrency=currency, TotalNetAmount=total,
                SalesOrderDate=_iso(doc_date),
                RequestedDeliveryDate=_iso(doc_date + _dt.timedelta(days=14)),
                ShippingCondition="01", IncotermsClassification=rnd.choice(["EXW", "FOB", "CIF", "DAP"]),
                CustomerPaymentTerms="0001",
                OverallSDProcessStatus=rnd.choice(["A", "B", "C"]),
                # Nothing is delivered at this point, so this is A and
                # `seed_documents` moves the ones it then delivers. Rolled
                # at random, it contradicted the order's own deliveries -
                # an order could claim C with nothing shipped against it.
                OverallDeliveryStatus="A",
                CreatedByUser="CB9980000001", CreationDate=_iso(doc_date),
                LastChangeDate=_iso(doc_date + _dt.timedelta(days=1)),
            ),
        )
        for it in items:
            ins("A_SalesOrderItem", it)
        ins("A_SalesOrderHeaderPartner", dict(
            SalesOrder=so, PartnerFunction="AG", Customer=sold_to, Supplier="",
            Personnel="", ContactPerson="", AddressID=""))
        ins("A_SalesOrderHeaderPartner", dict(
            SalesOrder=so, PartnerFunction="WE", Customer=sold_to, Supplier="",
            Personnel="", ContactPerson="", AddressID=""))
        ins("A_SalesOrderText", dict(
            SalesOrder=so, Language="EN", LongTextID="0001",
            LongText="Delivered to the goods entrance."))
        for it in items:
            ins("A_SalesOrderItemPrElement", dict(
                SalesOrder=so, SalesOrderItem=it["SalesOrderItem"],
                PricingProcedureStep="010", PricingProcedureCounter="01",
                ConditionType="PPR0",
                ConditionRateValue=it["NetAmount"] / max(it["RequestedQuantity"], 1),
                ConditionCurrency=currency,
                ConditionQuantity=1, ConditionQuantityUnit=it["RequestedQuantityUnit"],
                ConditionAmount=it["NetAmount"], TransactionCurrency=currency))
    cur.execute(
        "INSERT INTO number_range(object,current) VALUES('SALESORDER',?) "
        "ON CONFLICT(object) DO UPDATE SET current=excluded.current", (so_no,))

    # ---- purchase orders ---------------------------------------------------
    po_no = _RANGE_START["PURCHASEORDER"]
    for _ in range(pos):
        po_no += 1
        po = str(po_no).zfill(10)
        supplier = rnd.choice(suppliers)
        doc_date = today - _dt.timedelta(days=rnd.randint(0, 200))
        ins(
            "A_PurchaseOrder",
            dict(
                PurchaseOrder=po, PurchaseOrderType="NB", CompanyCode="1710",
                PurchasingOrganization="1710", PurchasingGroup="001", Supplier=supplier,
                DocumentCurrency="EUR", Language="EN", PaymentTerms="0001", NetPaymentDays=30,
                PurchaseOrderDate=_iso(doc_date), CreatedByUser="CB9980000001",
                CreationDate=_iso(doc_date), PurchasingProcessingStatus=rnd.choice(["02", "05", "08"]),
            ),
        )
        for i in range(rnd.randint(1, 3)):
            mat, desc, _t, mgroup, unit, _g, _n = rnd.choice(_MATERIALS)
            ins(
                "A_PurchaseOrderItem",
                dict(
                    PurchaseOrder=po, PurchaseOrderItem=str((i + 1) * 10).zfill(5),
                    PurchaseOrderItemText=desc, Material=mat, MaterialGroup=mgroup,
                    Plant=rnd.choice(_PLANTS), StorageLocation="171%d" % rnd.randint(0, 9),
                    OrderQuantity=Decimal(rnd.randint(5, 500)),
                    PurchaseOrderQuantityUnit=unit,
                    NetPriceAmount=money.at(rnd.uniform(5, 900), money.CURRENCY_SCALE),
                    NetPriceQuantity=Decimal(1),
                    DocumentCurrency="EUR", TaxCode="V1",
                    IsCompletelyDelivered=rnd.choice([0, 0, 1]),
                ),
            )
    cur.execute(
        "INSERT INTO number_range(object,current) VALUES('PURCHASEORDER',?) "
        "ON CONFLICT(object) DO UPDATE SET current=excluded.current", (po_no,))
    cur.execute(
        "INSERT INTO number_range(object,current) VALUES('BUSINESSPARTNER',?) "
        "ON CONFLICT(object) DO UPDATE SET current=excluded.current", (bp_no,))
    conn.commit()

    seed_documents(conn, rnd, today)
    seed_gwsample(conn, rnd, today)
    return counts(conn)



_GW_COMPANIES = [
    ("0100000000", "SAP", "DE", "Walldorf", "69190", "Dietmar-Hopp-Allee", "16", "EUR"),
    ("0100000001", "Becker Berlin", "DE", "Berlin", "10785", "Potsdamer Platz", "1", "EUR"),
    ("0100000002", "DelBont Industries", "US", "Chicago", "60601", "Wacker Drive", "233", "USD"),
    ("0100000003", "Talpa", "DE", "Muenchen", "80331", "Marienplatz", "8", "EUR"),
    ("0100000004", "Panorama Studios", "IN", "Mumbai", "400051", "Bandra Kurla Complex", "9", "INR"),
    ("0100000005", "TECUM", "DE", "Hamburg", "20095", "Moenckebergstrasse", "7", "EUR"),
    ("0100000006", "Asia High tech", "JP", "Tokyo", "141-0032", "Osaki", "2", "JPY"),
    ("0100000007", "Laurent", "FR", "Paris", "75008", "Avenue des Champs-Elysees", "42", "EUR"),
]

_GW_PRODUCTS = [
    ("HT-1000", "PR", "Notebooks", "Notebook Basic 15", "Notebook Basic 15 with 1,7 GHz", 956.0, "EUR", 4.2, 30.0, 18.0, 3.0),
    ("HT-1001", "PR", "Notebooks", "Notebook Basic 17", "Notebook Basic 17 with 1,7 GHz", 1249.0, "EUR", 4.5, 31.0, 21.0, 3.0),
    ("HT-1002", "PR", "Notebooks", "Notebook Basic 18", "Notebook Basic 18 with 1,7 GHz", 1570.0, "EUR", 4.2, 32.0, 21.0, 4.0),
    ("HT-1010", "PR", "Mice", "ITelO Vault", "Digital Organizer with State-of-the-Art Storage", 299.0, "EUR", 0.2, 8.0, 5.0, 1.0),
    ("HT-1020", "PR", "Mice", "Comfort Easy", "32 GB Digital Assistant with high-resolution color screen", 1679.0, "EUR", 0.3, 9.0, 6.0, 1.0),
    ("HT-1030", "PR", "Printers", "Ergo Screen E-I", "19 Multifunction Monitor", 230.0, "EUR", 5.0, 45.0, 40.0, 20.0),
    ("HT-1040", "PR", "Speakers", "Flat Watch HD", "Flat Speaker with excellent sound", 59.0, "EUR", 1.0, 12.0, 12.0, 14.0),
    ("HT-2000", "PR", "Software", "Smart Office", "Office suite with word processor and spreadsheet", 149.0, "EUR", 0.0, 0.0, 0.0, 0.0),
]

_GW_TITLES = [("0001", "Mr", "M"), ("0002", "Mrs", "F")]


def seed_documents(conn: sqlite3.Connection, rnd: random.Random, today: _dt.date) -> None:
    """Turn some of the sales orders into the documents that follow them.

    A delivery, an invoice and its journal entry, each carrying the reference
    back to what it came from, so the order-to-cash chain can be walked in
    either direction.
    """
    # `documents` imports this module, so it is imported here rather than at
    # the top: the seed needs the one rate the mock bills at, and that number
    # belongs where billing happens rather than copied to where it is used.
    from . import documents

    cur = conn.cursor()

    def ins(table, row):
        _seed_insert(cur, table, row)

    orders = cur.execute(
        'SELECT * FROM "A_SalesOrder" ORDER BY "SalesOrder" LIMIT 8').fetchall()
    delivery_no, billing_no, accounting_no = (_RANGE_START["DELIVERY"],
                                              _RANGE_START["BILLINGDOCUMENT"],
                                              _RANGE_START["ACCOUNTINGDOCUMENT"])

    for index, order in enumerate(orders):
        items = cur.execute(
            'SELECT * FROM "A_SalesOrderItem" WHERE "SalesOrder" = ? '
            'ORDER BY "SalesOrderItem"', (order["SalesOrder"],)).fetchall()
        if not items:
            continue
        doc_date = _dt.date.fromisoformat(str(order["SalesOrderDate"])[:10])
        shipped = doc_date + _dt.timedelta(days=rnd.randint(2, 10))

        # ---- delivery
        #
        # Most are shipped in full; every third one goes out half short, so
        # the seeded data holds a genuine split shipment - an order at B
        # with something still open - for anyone testing that flow, and all
        # three of SAP's delivery statuses are represented truthfully.
        delivery = str(delivery_no).zfill(10)
        delivery_no += 1
        part_shipped = index % 3 == 1
        sent = {
            item["SalesOrderItem"]: (
                money.at(money.of(item["RequestedQuantity"]) / 2,
                         documents.QUANTITY_SCALE) if part_shipped
                else money.of(item["RequestedQuantity"]))
            for item in items}
        weight = sum(sent.values(), Decimal(0))
        ins("A_OutbDeliveryHeader", dict(
            DeliveryDocument=delivery, DeliveryDocumentType="LF", ShippingPoint="1710",
            SalesOrganization=order["SalesOrganization"], SoldToParty=order["SoldToParty"],
            ShipToParty=order["SoldToParty"], DeliveryDate=_iso(shipped),
            ActualGoodsMovementDate=_iso(shipped), OverallSDProcessStatus="C",
            OverallGoodsMovementStatus="C", TotalWeight=weight, WeightUnit="KG",
            CreatedByUser="CB9980000001", CreationDate=_iso(shipped),
            LastChangeDate=_iso(shipped)))
        for item in items:
            ins("A_OutbDeliveryItem", dict(
                DeliveryDocument=delivery, DeliveryDocumentItem=item["SalesOrderItem"],
                Material=item["Material"],
                DeliveryDocumentItemText=item["SalesOrderItemText"],
                ActualDeliveredQtyInOrderQtyUnit=sent[item["SalesOrderItem"]],
                OrderQuantityUnit=item["RequestedQuantityUnit"], Plant=item["Plant"],
                StorageLocation="171%d" % rnd.randint(0, 9),
                ReferenceSDDocument=order["SalesOrder"],
                ReferenceSDDocumentItem=item["SalesOrderItem"],
                ItemGrossWeight=sent[item["SalesOrderItem"]],
                ItemWeightUnit="KG"))

        # The one rule decides it, so the order cannot disagree with the
        # delivery just written. Updated rather than reinserted, because the
        # seed's own historical change date is worth keeping.
        cur.execute('UPDATE "A_SalesOrder" SET "OverallDeliveryStatus"=? '
                    'WHERE "SalesOrder"=?',
                    (documents.delivery_status(items, sent),
                     order["SalesOrder"]))

        # only some of the deliveries have been invoiced
        if index % 3 == 2:
            continue

        # ---- invoice
        billing = str(billing_no).zfill(10)
        billing_no += 1
        billed = shipped + _dt.timedelta(days=rnd.randint(1, 5))
        net = sum((money.of(item["NetAmount"]) for item in items), Decimal(0))
        # The items' taxes added up, as a billing document made later is (#228).
        tax = sum((money.at(money.of(item["NetAmount"]) * documents.TAX_RATE,
                            money.CURRENCY_SCALE) for item in items), Decimal(0))
        accounting = str(accounting_no).zfill(10)
        accounting_no += 1
        fiscal_year = str(billed.year)

        ins("A_BillingDocument", dict(
            BillingDocument=billing, BillingDocumentType="F2", SDDocumentCategory="M",
            SalesOrganization=order["SalesOrganization"], SoldToParty=order["SoldToParty"],
            PayerParty=order["SoldToParty"], BillingDocumentDate=_iso(billed),
            TransactionCurrency=order["TransactionCurrency"], TotalNetAmount=net,
            TotalTaxAmount=tax, TotalGrossAmount=net + tax,
            AccountingPostingStatus="C", AccountingDocument=accounting,
            CreatedByUser="CB9980000001", CreationDate=_iso(billed),
            LastChangeDate=_iso(billed)))
        for item in items:
            item_net = money.of(item["NetAmount"])
            ins("A_BillingDocumentItem", dict(
                BillingDocument=billing, BillingDocumentItem=item["SalesOrderItem"],
                Material=item["Material"],
                BillingDocumentItemText=item["SalesOrderItemText"],
                BillingQuantity=item["RequestedQuantity"],
                BillingQuantityUnit=item["RequestedQuantityUnit"],
                NetAmount=item_net,
                TaxAmount=money.at(item_net * documents.TAX_RATE,
                                   money.CURRENCY_SCALE),
                TransactionCurrency=item["TransactionCurrency"],
                SalesDocument=order["SalesOrder"], SalesDocumentItem=item["SalesOrderItem"]))

        # ---- the journal entry the invoice posted
        ins("A_JournalEntry", dict(
            AccountingDocument=accounting, CompanyCode="1710", FiscalYear=fiscal_year,
            AccountingDocumentType="RV", DocumentDate=_iso(billed),
            PostingDate=_iso(billed), FiscalPeriod=str(billed.month).zfill(3),
            TransactionCurrency=order["TransactionCurrency"],
            AccountingDocumentHeaderText="Invoice %s" % billing,
            ReferenceDocument=billing, CreatedByUser="CB9980000001",
            CreationDate=_iso(billed), LastChangeDate=_iso(billed)))
        lines = [
            ("000001", "0012100000", "S", net + tax, "Receivable",
             order["SoldToParty"], ""),
            ("000002", "0041000000", "H", net, "Revenue", "", ""),
            ("000003", "0022000000", "H", tax, "Output tax", "", ""),
        ]
        for number, account, side, amount, text, customer, supplier in lines:
            # A receivable line is an open item from the moment it posts: it
            # is owed, it is due, and nothing has cleared it. A G/L line is
            # not owed to anybody, so it carries none of that.
            owed = bool(customer or supplier)
            ins("A_JournalEntryItem", dict(
                AccountingDocument=accounting, CompanyCode="1710",
                FiscalYear=fiscal_year, AccountingDocumentItem=number,
                GLAccount=account, DebitCreditCode=side,
                AmountInTransactionCurrency=amount,
                TransactionCurrency=order["TransactionCurrency"],
                DocumentItemText=text, CostCenter="", ProfitCenter="YB110",
                Customer=customer, Supplier=supplier,
                AccountingDocumentItemType=(
                    "D" if customer else "K" if supplier else "S"),
                PostingDate=_iso(billed),
                PaymentTerms="NT30" if owed else "",
                PaymentBlockingReason="",
                PaymentRunID="", PaymentRunDate=None,
                # Derived from the terms rather than written out again: these
                # rows used to say "NT30" and "+30 days" as two literals that
                # agreed only because NT30 happens to mean thirty (#182).
                DueCalculationBaseDate=_iso(billed) if owed else None,
                NetDueDate=(documents.net_due_date(_iso(billed), "NT30")
                            if owed else None),
                # NT30 offers no discount, and a G/L line has none (#215).
                CashDiscount1Days=0, CashDiscount1Percent=0,
                CashDiscount2Days=0, CashDiscount2Percent=0,
                ClearingAccountingDocument="", ClearingDate=None,
                ClearingCreationDate=None, ClearingItem="",
                ClearingDocFiscalYear="", ClearingIsReversed=False))

    for obj, value in (("DELIVERY", delivery_no - 1), ("BILLINGDOCUMENT", billing_no - 1),
                       ("ACCOUNTINGDOCUMENT", accounting_no - 1)):
        cur.execute("INSERT INTO number_range(object,current) VALUES(?,?) "
                    "ON CONFLICT(object) DO UPDATE SET current=excluded.current",
                    (obj, value))
    conn.commit()

def seed_gwsample(conn: sqlite3.Connection, rnd: random.Random, today: _dt.date) -> None:
    """Seed the classic Gateway demo service, structured addresses and all."""
    from . import documents            # late, as in `seed_documents`

    cur = conn.cursor()

    def ins(table, row):
        _seed_insert(cur, table, row)

    for index, (bp, name, country, city, postal, street, building, currency) in enumerate(
            _GW_COMPANIES):
        created = today - _dt.timedelta(days=rnd.randint(100, 1500))
        ins("BusinessPartner", dict(
            BusinessPartnerID=bp, CompanyName=name,
            WebAddress="http://www.%s.example" % name.split()[0].lower(),
            EmailAddress="do.not.reply@%s.example" % name.split()[0].lower(),
            PhoneNumber="+%d 6227 %d" % (rnd.randint(1, 99), rnd.randint(100000, 999999)),
            FaxNumber="+%d 6227 %d" % (rnd.randint(1, 99), rnd.randint(100000, 999999)),
            LegalForm=rnd.choice(["AG", "Ltd.", "Inc.", "GmbH"]), CurrencyCode=currency,
            BusinessPartnerRole="01" if index % 3 else "02",
            Address_City=city, Address_PostalCode=postal, Address_Street=street,
            Address_Building=building, Address_Country=country, Address_AddressType="02",
            CreatedAt=_iso(created), ChangedAt=_iso(created + _dt.timedelta(days=30))))

        for contact_index in range(rnd.randint(1, 2)):
            title, title_text, sex = rnd.choice(_GW_TITLES)
            first, last = rnd.choice(_PERSONS)
            ins("Contact", dict(
                ContactGuid="005056A5-%04X-1ED4-%04X-%08X" % (
                    index, contact_index, rnd.randint(0, 0xFFFFFFF)),
                BusinessPartnerID=bp, Title=title_text, FirstName=first, MiddleName="",
                LastName=last, Sex=sex,
                PhoneNumber="+%d 6227 %d" % (rnd.randint(1, 99), rnd.randint(100000, 999999)),
                EmailAddress="%s.%s@%s.example" % (
                    first.lower(), last.lower().replace("'", ""), name.split()[0].lower()),
                Address_City=city, Address_PostalCode=postal, Address_Street=street,
                Address_Building=building, Address_Country=country, Address_AddressType="02",
                DateOfBirth=_iso(_dt.date(rnd.randint(1960, 1995), rnd.randint(1, 12), 15))))

    suppliers = [row[0] for row in _GW_COMPANIES]
    for pid, type_code, category, name, description, price, currency, weight, width, depth, height in _GW_PRODUCTS:
        supplier = rnd.choice(suppliers)
        supplier_name = dict((c[0], c[1]) for c in _GW_COMPANIES)[supplier]
        ins("Product", dict(
            ProductID=pid, TypeCode=type_code, Category=category, Name=name,
            NameLanguage="EN", Description=description, DescriptionLanguage="EN",
            SupplierID=supplier, SupplierName=supplier_name, TaxTarifCode=1,
            MeasureUnit="EA", WeightMeasure=weight, WeightUnit="KG",
            CurrencyCode=currency, Price=price, Width=width, Depth=depth, Height=height,
            DimUnit="CM", ProductPicUrl="/sap/public/bc/NWDEMO_MODEL/IMAGES/%s.jpg" % pid))

    statuses = [("N", "New", "P", "Pending"), ("P", "In Process", "P", "Pending"),
                ("C", "Completed", "C", "Completed")]
    order_id = 500000000
    for _ in range(12):
        order_id += 1
        order = str(order_id)
        bp, company = rnd.choice([(c[0], c[1]) for c in _GW_COMPANIES])
        lifecycle, lifecycle_text, billing, billing_text = rnd.choice(statuses)
        created = today - _dt.timedelta(days=rnd.randint(0, 120))
        net = Decimal(0)
        items = []
        for position in range(1, rnd.randint(2, 4)):
            product = rnd.choice(_GW_PRODUCTS)
            quantity = Decimal(rnd.randint(1, 12))
            item_net = money.at(quantity * money.of(product[5]),
                                money.CURRENCY_SCALE)
            item_tax = money.at(item_net * documents.TAX_RATE,
                                money.CURRENCY_SCALE)
            net += item_net
            items.append(dict(
                SalesOrderID=order, ItemPosition=str(position * 10).zfill(10),
                ProductID=product[0], Note=product[3], NoteLanguage="EN",
                CurrencyCode="EUR", GrossAmount=item_net + item_tax,
                NetAmount=item_net, TaxAmount=item_tax,
                DeliveryDate=_iso(created + _dt.timedelta(days=rnd.randint(3, 21))),
                Quantity=quantity, QuantityUnit="EA"))
        tax = money.at(net * documents.TAX_RATE, money.CURRENCY_SCALE)
        ins("SalesOrder", dict(
            SalesOrderID=order, Note="EPM DG: SO ID %s Deliver as fast as possible" % order,
            NoteLanguage="EN", CustomerID=bp, CustomerName=company, CurrencyCode="EUR",
            GrossAmount=net + tax, NetAmount=net, TaxAmount=tax,
            LifecycleStatus=lifecycle, LifecycleStatusDescription=lifecycle_text,
            BillingStatus=billing, BillingStatusDescription=billing_text,
            DeliveryStatus=rnd.choice(["N", "D"]),
            DeliveryStatusDescription=rnd.choice(["New", "Delivered"]),
            CreatedAt=_iso(created), ChangedAt=_iso(created + _dt.timedelta(days=1))))
        for item in items:
            ins("SalesOrderLineItem", item)
    conn.commit()

def counts(conn: sqlite3.Connection) -> dict:
    cur = conn.cursor()
    out = {}
    for name, et in ENTITY_TYPES.items():
        # a view is counted under the type whose rows it reads
        if owns_a_table(et):
            out[name] = cur.execute(
                'SELECT COUNT(*) c FROM "%s"' % name).fetchone()["c"]
    for name in ("idoc", "rfc_log", "request_log"):
        out[name] = cur.execute("SELECT COUNT(*) c FROM %s" % name).fetchone()["c"]
    return out


def log_request(conn: sqlite3.Connection, **kw) -> None:
    conn.execute(
        "INSERT INTO request_log(ts,method,path,query,headers,body,status,duration_ms) "
        "VALUES(:ts,:method,:path,:query,:headers,:body,:status,:duration_ms)",
        kw,
    )
    conn.commit()
