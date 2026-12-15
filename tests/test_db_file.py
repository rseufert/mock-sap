"""A ``--db`` file that an older mock-sap made."""

import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal

from mocksap import db
from mocksap.schema import ENTITY_TYPES


class TestAnOlderFile(unittest.TestCase):
    """One whose A_SalesOrderItem has no StorageLocation, as up to 0.23.0."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "mock.db")
        conn = self.opened()
        db.seed(conn)
        table = ENTITY_TYPES["A_SalesOrderItem"]
        ddl = db.ddl_for(table)
        self.assertIn('  "StorageLocation" TEXT,\n', ddl)
        conn.execute('ALTER TABLE "A_SalesOrderItem" RENAME TO "newer"')
        conn.execute(ddl.replace('  "StorageLocation" TEXT,\n', ""))
        kept = ", ".join('"%s"' % c for c in self.columns(conn))
        conn.execute('INSERT INTO "A_SalesOrderItem" (%s) SELECT %s FROM "newer"'
                     % (kept, kept))
        conn.execute('DROP TABLE "newer"')
        conn.commit()
        self.assertNotIn("StorageLocation", self.columns(conn))
        self.rows = conn.execute('SELECT COUNT(*) FROM "A_SalesOrderItem"').fetchone()[0]
        conn.close()

    def opened(self):
        conn = db.open_database(self.path)
        self.addCleanup(conn.close)
        db.init_schema(conn)
        return conn

    @staticmethod
    def columns(conn):
        return [row[1] for row in conn.execute('PRAGMA table_info("A_SalesOrderItem")')]

    def test_the_column_is_added_and_the_rows_are_kept(self):
        conn = self.opened()
        self.assertIn("StorageLocation", self.columns(conn))
        found = conn.execute('SELECT "StorageLocation", COUNT(*) FROM '
                             '"A_SalesOrderItem" GROUP BY 1').fetchall()
        self.assertEqual([tuple(row) for row in found], [("", self.rows)],
                         "an empty string, as a new item without one has, and not a null")

    def test_opening_it_again_keeps_what_was_written_since(self):
        conn = self.opened()
        conn.execute('UPDATE "A_SalesOrderItem" SET "StorageLocation" = \'0002\'')
        conn.commit()
        conn.close()
        left = self.opened().execute(
            'SELECT DISTINCT "StorageLocation" FROM "A_SalesOrderItem"').fetchall()
        self.assertEqual([row[0] for row in left], ["0002"])


class TestAFileFromBeforeCashDiscounts(unittest.TestCase):
    """#215: open items and supplier invoices made before the four fields.

    Added with their initial 0, a receivable on 0002 offered no discount any
    more, and a customer paying it net of 2% in time was left short.
    """

    DISCOUNTS = ("CashDiscount1Days", "CashDiscount1Percent",
                 "CashDiscount2Days", "CashDiscount2Percent")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "mock.db")
        conn = db.open_database(self.path)
        db.init_schema(conn)
        db.seed(conn)
        items = conn.execute(
            'SELECT "AccountingDocument", "AccountingDocumentItem" FROM "A_JournalEntryItem" '
            'WHERE "Customer" != \'\' ORDER BY 1, 2 LIMIT 3').fetchall()
        self.assertEqual(len(items), 3)
        self.items = {}
        for (document, item), key in zip(items, ("0002", "0003", "NT30")):
            conn.execute('UPDATE "A_JournalEntryItem" SET "PaymentTerms" = ? '
                         'WHERE "AccountingDocument" = ? AND "AccountingDocumentItem" = ?',
                         (key, document, item))
            self.items[key] = (document, item)
        conn.execute('INSERT INTO "A_SupplierInvoice" ("SupplierInvoice", "FiscalYear", '
                     '"PaymentTerms") VALUES (\'5105600999\', \'2026\', \'0002\')')
        for table in ("A_JournalEntryItem", "A_SupplierInvoice"):
            for name in self.DISCOUNTS:
                conn.execute('ALTER TABLE "%s" DROP COLUMN "%s"' % (table, name))
        conn.commit()
        conn.close()

    def opened(self):
        conn = db.open_database(self.path)
        self.addCleanup(conn.close)
        db.init_schema(conn)
        return conn

    def discounts(self, conn, table, where, params):
        row = conn.execute('SELECT %s FROM "%s" WHERE %s' % (
            ", ".join('"%s"' % name for name in self.DISCOUNTS), table, where),
            params).fetchone()
        return tuple(Decimal(str(value)) for value in row)

    def test_each_row_gets_its_key_s_discount(self):
        conn = self.opened()
        item = '"AccountingDocument" = ? AND "AccountingDocumentItem" = ?'
        self.assertEqual(self.discounts(conn, "A_JournalEntryItem", item, self.items["0002"]),
                         (10, 2, 0, 0))
        self.assertEqual(self.discounts(conn, "A_JournalEntryItem", item, self.items["0003"]),
                         (14, 3, 0, 0))
        self.assertEqual(self.discounts(conn, "A_JournalEntryItem", item, self.items["NT30"]),
                         (0, 0, 0, 0))
        self.assertEqual(self.discounts(conn, "A_SupplierInvoice", '"SupplierInvoice" = ?',
                                        ("5105600999",)), (10, 2, 0, 0))
        nulls = conn.execute('SELECT COUNT(*) FROM "A_JournalEntryItem" WHERE '
                             '"CashDiscount1Percent" IS NULL').fetchone()[0]
        self.assertEqual(nulls, 0)

    def test_opening_it_again_keeps_what_was_written_since(self):
        conn = self.opened()
        conn.execute('UPDATE "A_JournalEntryItem" SET "CashDiscount1Days" = 5 '
                     'WHERE "AccountingDocument" = ? AND "AccountingDocumentItem" = ?',
                     self.items["0002"])
        conn.commit()
        conn.close()
        days = self.opened().execute(
            'SELECT "CashDiscount1Days" FROM "A_JournalEntryItem" WHERE '
            '"AccountingDocument" = ? AND "AccountingDocumentItem" = ?',
            self.items["0002"]).fetchone()[0]
        self.assertEqual(Decimal(str(days)), 5)


if __name__ == "__main__":
    unittest.main()
