"""A ``--db`` file that an older mock-sap made."""

import os
import sqlite3
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
