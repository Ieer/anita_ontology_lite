import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import mcp_mounts, mcp_sql_journal as journal


class MountedRollbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "source.db"
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                "CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT);"
                "INSERT INTO items VALUES(1,'old'),(2,'untouched');"
                "CREATE TABLE log(id INTEGER PRIMARY KEY, value TEXT);"
            )

    def tearDown(self):
        self.temp.cleanup()

    def write(self, key, sql, actor=1):
        return mcp_mounts._execute_external(self.path, "test", actor, key, key, sql)

    def undo(self, key, original, actor=1):
        return mcp_mounts._execute_external(self.path, "test", actor, key, key, "", (1, original))

    def query(self, sql):
        with sqlite3.connect(self.path) as conn:
            return conn.execute(sql).fetchall()

    def test_disjoint_agent_write_survives_and_retry_does_not_repeat(self):
        self.write("a", "UPDATE items SET value='new' WHERE id=1")
        self.write("b", "UPDATE items SET value='agent two' WHERE id=2", actor=2)
        self.undo("undo-a", "a", actor=2)
        self.assertEqual(self.query("SELECT * FROM items ORDER BY id"), [(1, "old"), (2, "agent two")])
        self.assertTrue(self.undo("undo-a", "a", actor=2)[1])
        self.assertTrue(self.write("a", "UPDATE items SET value='new' WHERE id=1")[1])
        with self.assertRaisesRegex(ValueError, "already rolled back"):
            self.undo("another-undo", "a")

    def test_row_conflict_and_aba_refuse_without_changes(self):
        self.write("a", "UPDATE items SET value='new' WHERE id=1")
        self.write("b", "UPDATE items SET value='intermediate' WHERE id=1", actor=2)
        self.write("c", "UPDATE items SET value='new' WHERE id=1", actor=2)
        with self.assertRaisesRegex(ValueError, "later operation"):
            self.undo("undo", "a")
        self.assertEqual(self.query("SELECT value FROM items WHERE id=1"), [("new",)])
        self.write("d", "UPDATE items SET value='changed' WHERE id=2")
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE items SET value='external' WHERE id=2")
        with self.assertRaisesRegex(ValueError, "row in items"):
            self.undo("undo-d", "d")
        self.assertEqual(self.query("SELECT value FROM items WHERE id=2"), [("external",)])

    def test_trigger_side_effects_blobs_and_without_rowid_are_reversed_once(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                "CREATE TABLE pairs(a TEXT,b INTEGER,v BLOB,PRIMARY KEY(a,b)) WITHOUT ROWID;"
                "INSERT INTO pairs VALUES('x',1,x'00ff');"
                "CREATE TRIGGER item_log AFTER UPDATE ON items BEGIN "
                "INSERT INTO log(value) VALUES(new.value);"
                "UPDATE pairs SET v=x'1234' WHERE a='x'; END;"
            )
        self.write("trigger", "UPDATE items SET value='new' WHERE id=1")
        self.assertEqual(self.query("SELECT COUNT(*) FROM log"), [(1,)])
        self.undo("undo", "trigger")
        self.assertEqual(self.query("SELECT * FROM log"), [])
        self.assertEqual(self.query("SELECT v FROM pairs"), [(b"\x00\xff",)])
        self.write("again", "UPDATE items SET value='another' WHERE id=1")
        self.assertEqual(self.query("SELECT value FROM log"), [("another",)])

    def test_ddl_rollback_preserves_other_table_writes(self):
        statements = [
            "ALTER TABLE items ADD COLUMN extra TEXT DEFAULT 'default'",
            "ALTER TABLE items RENAME TO renamed",
            "DROP TABLE items",
            "CREATE INDEX item_value ON items(value)",
            "CREATE VIEW item_view AS SELECT * FROM items",
        ]
        for i, sql in enumerate(statements):
            with self.subTest(sql=sql):
                key = f"ddl-{i}"
                self.write(key, sql)
                self.write(f"other-{i}", f"INSERT INTO log(value) VALUES('other-{i}')", actor=2)
                self.undo(f"undo-{i}", key)
                self.assertEqual(self.query("SELECT * FROM items ORDER BY id"), [(1, "old"), (2, "untouched")])
                self.assertEqual(self.query("SELECT COUNT(*) FROM log"), [(i + 1,)])

    def test_fts_shadow_changes_and_drop_restore_search(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE VIRTUAL TABLE docs USING fts5(content)")
            conn.execute("INSERT INTO docs(content) VALUES('original searchable')")
        self.write("fts", "UPDATE docs SET content='replacement' WHERE rowid=1")
        self.undo("undo-fts", "fts")
        self.assertEqual(self.query("SELECT content FROM docs WHERE docs MATCH 'original'"), [("original searchable",)])
        self.write("drop", "DROP TABLE docs")
        self.write("other", "INSERT INTO items VALUES(3,'later')", actor=2)
        self.undo("undo-drop", "drop")
        self.assertEqual(self.query("SELECT content FROM docs WHERE docs MATCH 'original'"), [("original searchable",)])
        self.assertEqual(self.query("SELECT value FROM items WHERE id=3"), [("later",)])

    def test_budget_failure_and_reserved_tables_leave_business_data_unchanged(self):
        with patch.object(mcp_mounts.local_data, "max_upload_bytes", return_value=self.path.stat().st_size):
            with self.assertRaisesRegex(ValueError, "configured size limit"):
                self.write("disk-budget", "UPDATE items SET value='new'")
        with patch.object(journal, "MAX_JOURNAL_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "size budget"):
                self.write("large", "UPDATE items SET value='new'")
        self.assertEqual(self.query("SELECT value FROM items WHERE id=1"), [("old",)])
        with sqlite3.connect(self.path) as conn:
            conn.executemany("INSERT INTO items VALUES(?,'keep')", ((i,) for i in range(3, 503)))
        with patch.object(journal, "MAX_JOURNAL_BYTES", 2000):
            with self.assertRaisesRegex(ValueError, "write set exceeds"):
                self.write("too-many-touches", "UPDATE items SET value='oversized'")
        self.assertEqual(self.query("SELECT COUNT(*) FROM items WHERE value='oversized'"), [(0,)])
        self.write("valid", "UPDATE items SET value='new' WHERE id=1")
        for sql in (
            f"DELETE FROM {journal.JOURNAL}",
            f"DROP TABLE {journal.TOUCHES}",
            f"ALTER TABLE {journal.JOURNAL} RENAME TO hidden",
        ):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                self.write(sql, sql)

    def test_foreign_key_dependency_blocks_rollback_and_autoincrement_survives_ddl(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                "CREATE TABLE parents(id INTEGER PRIMARY KEY AUTOINCREMENT);"
                "INSERT INTO parents VALUES(100); DELETE FROM parents;"
                "CREATE TABLE children(id INTEGER PRIMARY KEY,p INTEGER REFERENCES parents(id));"
            )
        self.write("parent", "INSERT INTO parents VALUES(101)")
        self.write("child", "INSERT INTO children VALUES(1,101)", actor=2)
        with self.assertRaisesRegex(ValueError, "depends"):
            self.undo("undo-parent", "parent")
        self.assertEqual(self.query("SELECT * FROM parents"), [(101,)])
        self.assertEqual(self.query("SELECT * FROM children"), [(1, 101)])
        self.write("drop", "DROP TABLE parents")
        self.undo("undo-drop", "drop")
        self.assertEqual(self.query("SELECT seq FROM sqlite_sequence WHERE name='parents'"), [(101,)])
        self.write("remove-child", "DELETE FROM children")
        self.write("empty", "DELETE FROM parents")
        self.write("empty-drop", "DROP TABLE parents")
        self.undo("empty-undo", "empty-drop")
        self.assertEqual(self.query("SELECT seq FROM sqlite_sequence WHERE name='parents'"), [(101,)])

    def test_tables_without_accessible_rowid_and_generated_columns(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                "CREATE TABLE hidden(rowid TEXT,oid TEXT,_rowid_ TEXT);"
                "INSERT INTO hidden VALUES('a','b','c'),('a','b','c');"
                "CREATE TABLE computed(id INTEGER PRIMARY KEY, x INTEGER, y INTEGER GENERATED ALWAYS AS(x*2));"
                "INSERT INTO computed(id,x) VALUES(1,3);"
            )
        self.write("hidden", "DELETE FROM hidden")
        self.undo("undo-hidden", "hidden")
        self.assertEqual(self.query("SELECT COUNT(*) FROM hidden"), [(2,)])
        self.write("generated", "UPDATE computed SET x=4 WHERE id=1")
        self.undo("undo-generated", "generated")
        self.assertEqual(self.query("SELECT x,y FROM computed"), [(3, 6)])

    def test_fts4_and_rtree_committed_state_is_restored(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                "CREATE VIRTUAL TABLE words USING fts4(content);"
                "INSERT INTO words VALUES('original');"
                "CREATE VIRTUAL TABLE boxes USING rtree(id,x1,x2,y1,y2);"
                "INSERT INTO boxes VALUES(1,0,1,0,1);"
            )
        self.write("words", "UPDATE words SET content='different'")
        self.undo("undo-words", "words")
        self.assertEqual(self.query("SELECT content FROM words WHERE words MATCH 'original'"), [("original",)])
        self.write("boxes", "UPDATE boxes SET x2=2 WHERE id=1")
        self.undo("undo-boxes", "boxes")
        self.assertEqual(self.query("SELECT x2 FROM boxes WHERE id=1"), [(1.0,)])

    def test_view_trigger_dependencies_and_shared_names_survive_rollback(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                "CREATE VIEW editable AS SELECT * FROM items;"
                "CREATE TRIGGER items INSTEAD OF UPDATE ON editable BEGIN "
                "UPDATE items SET value=new.value WHERE id=old.id; END;"
            )
        self.write("view", "UPDATE editable SET value='updated' WHERE id=1")
        self.undo("undo-view", "view")
        self.assertEqual(self.query("SELECT value FROM editable WHERE id=1"), [("old",)])
        self.write("view-again", "UPDATE editable SET value='again' WHERE id=1")
        self.assertEqual(self.query("SELECT value FROM items WHERE id=1"), [("again",)])

    def test_primary_key_collations_and_storage_types_are_preserved(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                "CREATE TABLE names(k TEXT COLLATE NOCASE PRIMARY KEY,v TEXT) WITHOUT ROWID;"
                "INSERT INTO names VALUES('A','value');"
                "CREATE TABLE mixed(k BLOB PRIMARY KEY,v TEXT) WITHOUT ROWID;"
                "INSERT INTO mixed VALUES(1,'value');"
            )
        self.write("case", "UPDATE names SET k='a'")
        self.undo("undo-case", "case")
        self.assertEqual(self.query("SELECT k FROM names"), [("A",)])
        self.write("type", "UPDATE mixed SET k=1.0")
        self.undo("undo-type", "type")
        self.assertEqual(self.query("SELECT typeof(k) FROM mixed"), [("integer",)])

    def test_cte_write_and_replace_capture_all_changed_rows(self):
        self.write("cte", "WITH target AS (SELECT 1 AS id) UPDATE items SET value='cte' WHERE id IN target")
        self.undo("undo-cte", "cte")
        self.assertEqual(self.query("SELECT value FROM items WHERE id=1"), [("old",)])
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE UNIQUE INDEX item_unique ON items(value)")
        self.write("replace", "INSERT OR REPLACE INTO items VALUES(3,'old')")
        self.undo("undo-replace", "replace")
        self.assertEqual(self.query("SELECT * FROM items ORDER BY id"), [(1, "old"), (2, "untouched")])

    def test_later_noop_write_is_a_conflict_even_with_other_changed_rows(self):
        self.write("first", "UPDATE items SET value='new' WHERE id=1")
        self.write("second", "UPDATE items SET value='new' WHERE id IN (1,2)", actor=2)
        with self.assertRaisesRegex(ValueError, "later operation"):
            self.undo("undo", "first")
        self.assertEqual(self.query("SELECT value FROM items ORDER BY id"), [("new",), ("new",)])


if __name__ == "__main__":
    unittest.main()
