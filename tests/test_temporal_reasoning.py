import tempfile
import unittest
from pathlib import Path

from app import db, graph, reason


class TemporalReasoningTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.conn = db.init_db(str(Path(self.temp_dir.name) / "temporal.db"))

    def tearDown(self):
        self.conn.close()
        self.temp_dir.cleanup()

    def test_belief_time_reconstructs_superseded_value_without_changing_valid_time(self):
        subject = graph.add_entity(self.conn, "Product")
        old_value = graph.add_entity(self.conn, "beta")
        new_value = graph.add_entity(self.conn, "released")
        cursor = self.conn.execute(
            "INSERT INTO facts(subject_id, predicate, object_id, valid_from, asserted_at) "
            "VALUES (?, 'status', ?, '2020-01-01', '2020-01-01')",
            (subject, old_value),
        )
        old_fact_id = cursor.lastrowid
        self.conn.commit()

        new_fact_id = graph.correct_fact(self.conn, old_fact_id, new_value, "corrected status")

        believed_before = graph.active_facts(
            self.conn,
            as_of="2021-01-01",
            believed_at="2021-01-01",
        )
        believed_after = graph.active_facts(
            self.conn,
            as_of="2021-01-01",
            believed_at="2999-01-01",
        )
        self.assertEqual([fact["id"] for fact in believed_before], [old_fact_id])
        self.assertEqual([fact["id"] for fact in believed_after], [new_fact_id])
        self.assertEqual(believed_after[0]["valid_from"], "2020-01-01")
        self.assertEqual(believed_after[0]["object_id"], new_value)

    def test_transitive_inference_ignores_empty_intersections(self):
        a = graph.add_entity(self.conn, "A")
        b = graph.add_entity(self.conn, "B")
        c = graph.add_entity(self.conn, "C")
        graph.add_fact(self.conn, a, "located_in", b, "2020-01-01", "2021-01-01")
        graph.add_fact(self.conn, b, "located_in", c, "2021-01-01", "2022-01-01")

        self.assertEqual(reason.derive_transitive(self.conn), 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM facts WHERE subject_id=? AND object_id=? AND derived=1",
                (a, c),
            ).fetchone()[0],
            0,
        )

    def test_disjoint_existing_fact_does_not_hide_a_valid_derived_interval(self):
        a = graph.add_entity(self.conn, "A")
        b = graph.add_entity(self.conn, "B")
        c = graph.add_entity(self.conn, "C")
        graph.add_fact(self.conn, a, "located_in", c, "2010-01-01", "2015-01-01")
        graph.add_fact(self.conn, a, "located_in", b, "2020-01-01", "2022-01-01")
        graph.add_fact(self.conn, b, "located_in", c, "2021-01-01", "2023-01-01")

        self.assertEqual(reason.derive_transitive(self.conn), 1)
        derived = self.conn.execute(
            "SELECT valid_from, valid_to FROM facts "
            "WHERE subject_id=? AND object_id=? AND derived=1 AND status='active'",
            (a, c),
        ).fetchone()
        self.assertEqual((derived["valid_from"], derived["valid_to"]), ("2021-01-01", "2022-01-01"))

    def test_migration_backfills_only_missing_recorded_times(self):
        a = graph.add_entity(self.conn, "A")
        b = graph.add_entity(self.conn, "B")
        self.conn.execute(
            "INSERT INTO facts(subject_id,predicate,object_id,valid_from,status,recorded_to) "
            "VALUES (?, 'p', ?, '2020-01-01', 'retracted', NULL)", (a, b)
        )
        self.conn.execute(
            "INSERT INTO facts(subject_id,predicate,object_id,valid_from,status,recorded_to) "
            "VALUES (?, 'p', ?, '2020-01-01', 'retracted', '2022-01-01')", (a, b)
        )
        self.conn.commit()
        reopened = db.init_db(str(Path(self.temp_dir.name) / "temporal.db"))
        try:
            rows = reopened.execute("SELECT recorded_to FROM facts ORDER BY id").fetchall()
            self.assertIsNotNone(rows[0]["recorded_to"])
            self.assertEqual(rows[1]["recorded_to"], "2022-01-01")
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
