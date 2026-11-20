import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import db
from app.archive_graph import import_archive


class ArchiveGraphTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        (self.root / "docs" / "architecture").mkdir(parents=True)
        (self.root / "schema.sql").write_text(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE items (id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL "
            "REFERENCES runs(id));\n"
            "CREATE TABLE new_sku_records (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE process_runs (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE batch_items (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE batch_steps (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE bom_items (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE bom_packaging_results (id INTEGER PRIMARY KEY);\n"
            "CREATE TABLE packaging_maintenance (id INTEGER PRIMARY KEY);\n",
            encoding="utf-8",
        )
        (self.root / "docs" / "architecture" / "data-model.md").write_text(
            "# Data model\nRuns own items.\n", encoding="utf-8"
        )
        (self.root / "docs" / "requirements").mkdir()
        (self.root / "docs" / "requirements" / "需求文档.md").write_text(
            "#### Step 10: POR upload preview in WiMES; no submit.\n"
            "#### Step 15-16: BULK N IN 1 barcode packaging maintenance; do not save.\n",
            encoding="utf-8",
        )
        self.db_path = self.root / "utopia.db"
        self.conn = db.init_db(str(self.db_path))

    def tearDown(self):
        self.conn.close()
        self.temp_dir.cleanup()

    def test_imports_schema_and_evidence_idempotently(self):
        first = import_archive(self.conn, self.root)
        second = import_archive(self.conn, self.root)

        self.assertEqual(first["tables"], 9)
        self.assertEqual(first["foreign_keys"], 1)
        self.assertEqual(first["facts_created"], 1)
        self.assertEqual(first["business_entities_created"], 7)
        self.assertEqual(first["business_facts_created"], 14)
        self.assertEqual(second["facts_created"], 0)
        self.assertEqual(second["business_entities_created"], 0)
        self.assertEqual(second["business_facts_created"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM entities WHERE type='DatabaseTable'").fetchone()[0], 9)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM facts WHERE predicate='references'").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM facts WHERE source LIKE '%:business:%'").fetchone()[0], 14)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_evidence_refs").fetchone()[0], 41)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM facts f "
                "JOIN entities s ON s.id=f.subject_id "
                "JOIN entities o ON o.id=f.object_id "
                "WHERE s.name='条码多合一维护' AND o.name='PME::packaging_maintenance'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM facts f "
                "JOIN entities s ON s.id=f.subject_id "
                "JOIN entities o ON o.id=f.object_id "
                "WHERE s.name='POR上传预览' AND o.name='PME::batch_steps'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT value FROM entity_attributes "
                "JOIN entities ON entities.id=entity_attributes.entity_id "
                "WHERE entities.name='POR上传预览' AND entity_attributes.key='submission_policy'"
            ).fetchone()[0],
            "可选文件并取消；不保存、不确认、不提交",
        )

    def test_rejects_archive_without_schema(self):
        with tempfile.TemporaryDirectory() as empty_dir:
            with self.assertRaisesRegex(ValueError, "archive schema not found"):
                import_archive(self.conn, empty_dir)


if __name__ == "__main__":
    unittest.main()