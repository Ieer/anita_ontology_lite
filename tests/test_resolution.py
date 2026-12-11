import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db, graph, resolution


class ResolutionTests(unittest.TestCase):
    def test_precomputed_norms_preserve_scores_and_handle_zero_vectors(self):
        with tempfile.TemporaryDirectory() as directory:
            conn = db.init_db(str(Path(directory) / "resolution.db"))
            try:
                ids = [graph.add_entity(conn, name) for name in ("A", "B", "C", "D")]
                vectors = {"A": [3.0, 4.0], "B": [0.0, 5.0], "C": [0.0, 0.0], "D": [-3.0, -4.0]}
                with patch.object(resolution, "embed", side_effect=lambda name: vectors[name]):
                    result = resolution.find_duplicates(conn, threshold=0.8, low=0.5)
                self.assertEqual(result, {
                    "exact": [], "embedding": [{"ids": ids[:2], "score": 0.8}], "doubtful": [],
                })
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
