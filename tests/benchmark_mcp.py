"""Isolated CPU/allocation/FD benchmarks: python -m tests.benchmark_mcp."""

import gc
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

CASES = ("api-baseline", "api-current", "duplicates-baseline", "duplicates-current",
         "capture-full", "capture-targeted", "agents-1", "agents-4", "agents-8")


def measure(function):
    gc.collect()
    gc.disable()
    tracemalloc.start()
    fd_path = Path("/proc/self/fd")
    fd_before = len(list(fd_path.iterdir())) if fd_path.exists() else None
    wall, cpu = time.perf_counter(), time.process_time()
    try:
        details = function()
        result = {
            "wall_ms": round((time.perf_counter() - wall) * 1000, 2),
            "cpu_ms": round((time.process_time() - cpu) * 1000, 2),
            "python_peak_bytes": tracemalloc.get_traced_memory()[1],
            "fd_growth": len(list(fd_path.iterdir())) - fd_before if fd_before is not None else None,
            **details,
        }
        if sys.platform == "linux":
            import resource
            result["process_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        else:
            result["process_peak_rss_kib"] = None
    finally:
        tracemalloc.stop()
        gc.enable()
        gc.collect()
    return result


def run(case, root):
    from fastapi.testclient import TestClient
    from app import api, db, graph, mcp_mounts, mcp_sql_journal, mcp_writes, rbac, resolution

    conn = db.init_db()
    rbac.create_initial_owner(conn, "bench", "isolated benchmark password")
    owner = rbac.authenticate(conn, "bench", "isolated benchmark password")
    token = rbac.issue_session(conn, owner["id"])["access_token"]
    if case.startswith(("api-", "duplicates-")):
        for i in range(120):
            graph.add_entity(conn, f"Benchmark entity {i}")
    conn.close()
    if case.startswith("api-"):
        original = api.get_conn
        with patch.object(api, "get_conn", (lambda: db.init_db()) if case.endswith("baseline") else original):
            with TestClient(api.app, client=("mcp-agent", 1), headers={"Authorization": f"Bearer {token}"}) as client:
                def requests():
                    for _ in range(80):
                        assert client.get("/api/entities").status_code == 200
                    return {"requests": 80}
                result = measure(requests)
                if case.endswith("current") and result["fd_growth"] is not None:
                    assert result["fd_growth"] == 0, result
                return result
    if case.startswith("duplicates-"):
        conn = db.init_db()
        try:
            def duplicates():
                score = resolution._cos
                with patch.object(
                    resolution, "_cos",
                    (lambda a, b, na=None, nb=None: score(a, b)) if case.endswith("baseline") else score,
                ):
                    result = resolution.find_duplicates(conn)
                return {"entities": 120, "counts": {k: len(v) for k, v in result.items()}}
            return measure(duplicates)
        finally:
            conn.close()
    source = root / "source.db"
    import sqlite3
    with closing(sqlite3.connect(source)) as external, external:
        if case.startswith("capture-"):
            for i in range(6):
                external.execute(f"CREATE TABLE t{i}(id INTEGER PRIMARY KEY,v TEXT)")
                external.executemany(f"INSERT INTO t{i} VALUES(?,?)", ((j, "payload") for j in range(1000)))
        else:
            external.execute("CREATE TABLE items(id INTEGER PRIMARY KEY,v INTEGER)")
            external.executemany("INSERT INTO items VALUES(?,0)", ((j,) for j in range(40)))
    if case.startswith("capture-"):
        snapshot = mcp_sql_journal.Capture.snapshot
        with patch.object(
            mcp_sql_journal.Capture, "snapshot",
            (lambda self, c, tables=None: snapshot(self, c, None)) if case.endswith("full") else snapshot,
        ):
            def writes():
                for i in range(8):
                    mcp_mounts._execute_external(source, "benchmark", 1, str(i), str(i),
                                                 f"UPDATE t0 SET v='new' WHERE id={i}")
                return {"tables": 6, "rows_per_table": 1000, "writes": 8}
            return measure(writes)
    workers = int(case.split("-")[1])
    tokens = [token]
    conn = db.init_db()
    try:
        for i in range(1, workers):
            rbac.create_user(conn, f"agent-{i}", "isolated agent password", "admin")
            user = rbac.authenticate(conn, f"agent-{i}", "isolated agent password")
            tokens.append(rbac.issue_session(conn, user["id"])["access_token"])
    finally:
        conn.close()
    mcp_writes.mount_database(token, "source", str(source), "mount")

    def agents():
        def write(i):
            return mcp_mounts.write_sql(tokens[i % workers], "source", f"UPDATE items SET v=1 WHERE id={i}", f"write-{i}")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(write, range(20)))
        assert all(r["affected"] == 1 and not r["replayed"] for r in results)
        with closing(sqlite3.connect(source)) as external:
            assert external.execute("SELECT SUM(v) FROM items").fetchone()[0] == 20
        conn = db.init_db()
        try:
            actors = [rbac.session_user(conn, t)["id"] for t in tokens]
        finally:
            conn.close()
        for i in range(5):
            mcp_mounts.rollback_sql(token, actors[i % workers], f"write-{i}", f"undo-{i}")
        with closing(sqlite3.connect(source)) as external:
            assert external.execute("SELECT SUM(v) FROM items").fetchone()[0] == 15
            assert external.execute("SELECT SUM(v) FROM items WHERE id<5").fetchone()[0] == 0
        return {"agents": workers, "writes": 20, "rollbacks": 5}
    result = measure(agents)
    if result["fd_growth"] is not None:
        assert result["fd_growth"] == 0, result
    return result


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    if len(sys.argv) == 1:
        for case in CASES:
            subprocess.run([sys.executable, "-m", "tests.benchmark_mcp", case], check=True)
    else:
        from app import db

        case = sys.argv[1]
        if case not in CASES:
            raise SystemExit("Unknown benchmark case")
        with tempfile.TemporaryDirectory(prefix="utopia-benchmark-") as directory:
            root = Path(directory)
            with patch.object(db, "DB_PATH", str(root / "main.db")), patch.dict(os.environ, {
                "UTOPIA_EMBED_BACKEND": "hash", "UTOPIA_LITE_DB": str(root / "main.db"),
                "UTOPIA_DATA_ROOT": directory, "UTOPIA_SQLITE_ROOT": directory,
                "UTOPIA_ENABLE_MOUNT_WRITES": "1",
            }):
                print(json.dumps({"case": case, **run(case, root)}), flush=True)
