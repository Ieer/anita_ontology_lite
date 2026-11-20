import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db, search


class VectorRebuildTests(unittest.TestCase):
    def test_embedding_identity_and_dimension_changes_reindex_existing_chunks(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = str(Path(temp_dir) / "vectors.db")
            with patch("app.db.embeddings.get_fingerprint", return_value="model-a"):
                conn = db.init_db(path)
            search.index_document(conn, "indexed", "This chunk has a vector.")
            search.index_document(
                conn,
                "full text only",
                "This chunk must not be added to the vector index.",
                vector_index=False,
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0], 1)
            conn.close()

            with (
                patch("app.db.embeddings.get_fingerprint", return_value="model-b"),
                patch("app.db.embeddings.embed", wraps=db.embeddings.embed) as embed,
            ):
                conn = db.init_db(path)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0], 1)
                self.assertEqual(embed.call_count, 1)
                conn.close()

            with (
                patch("app.db.embeddings.get_fingerprint", return_value="model-c"),
                patch("app.db.embeddings.get_dim", return_value=4),
                patch("app.db.embeddings.embed", return_value=[1.0, 0.0, 0.0, 0.0]) as embed,
            ):
                conn = db.init_db(path)
                self.assertEqual(conn.execute("SELECT value FROM _meta WHERE key='embed_dim'").fetchone()[0], "4")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0], 1)
                self.assertEqual(embed.call_count, 1)
                conn.close()


if __name__ == "__main__":
    unittest.main()
