"""Transactional, bounded SQLite before/after journals for mounted writes."""

from __future__ import annotations

import base64
import json
import secrets
import sqlite3
import time
from typing import Any

PREFIX = "_utopia_mcp_"
JOURNAL = PREFIX + "sql_journal"
TOUCHES = PREFIX + "sql_touches"
MAX_JOURNAL_BYTES = 8 * 1024 * 1024
MAX_VALUE_BYTES = 8 * 1024 * 1024
MAX_SCAN_BYTES = 256 * 1024 * 1024


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"blob": base64.b64encode(value).decode("ascii")}
    if isinstance(value, float):
        return {"float": value.hex()}
    return value


def _unvalue(value: Any) -> Any:
    if isinstance(value, dict):
        if "blob" in value:
            return base64.b64decode(value["blob"], validate=True)
        return float.fromhex(value["float"])
    return value


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def initialize(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {JOURNAL} ("
        "id INTEGER PRIMARY KEY, namespace TEXT NOT NULL, actor_id INTEGER NOT NULL, "
        "operation_key TEXT NOT NULL, delta TEXT NOT NULL, reverted_by INTEGER, "
        "UNIQUE(namespace, actor_id, operation_key))"
    )
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TOUCHES} ("
        "journal_id INTEGER NOT NULL, table_name TEXT NOT NULL, row_key TEXT NOT NULL, "
        "PRIMARY KEY(journal_id,table_name,row_key)) WITHOUT ROWID"
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS {PREFIX}sql_touches_lookup "
        f"ON {TOUCHES}(table_name,row_key,journal_id)"
    )
    for table, expected in (
        (JOURNAL, ["id", "namespace", "actor_id", "operation_key", "delta", "reverted_by"]),
        (TOUCHES, ["journal_id", "table_name", "row_key"]),
    ):
        if [r[1] for r in conn.execute(f"PRAGMA table_info({quote(table)})")] != expected:
            raise ValueError("Mounted rollback journal has an incompatible schema")
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND "
        "(tbl_name=? OR tbl_name=?)", (JOURNAL, TOUCHES),
    ).fetchone():
        raise ValueError("Mounted rollback journal must not have triggers")


def schema(conn: sqlite3.Connection) -> list[list[str]]:
    result = []
    size = 0
    for row in conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"
    ):
        if row[1].lower().startswith((PREFIX, "sqlite_")):
            continue
        size += sum(len(v.encode("utf-8")) for v in row)
        if size > MAX_JOURNAL_BYTES:
            raise ValueError("Database schema exceeds the rollback journal size budget")
        result.append(list(row))
    return result


class Capture:
    """Spill unchanged rows to a private SQLite temporary file, not Python lists."""

    def __init__(self) -> None:
        self.temp = sqlite3.connect("")
        self.temp.execute("PRAGMA cache_size=-1024")
        self.temp.execute(
            "CREATE TABLE images(side INTEGER,tbl TEXT,k TEXT,v TEXT,PRIMARY KEY(side,tbl,k)) WITHOUT ROWID"
        )
        self.schemas: list[list[list[str]]] = []
        self.tables: list[dict[str, dict[str, Any]]] = []
        self.sequences: list[dict[str, int]] = []
        self.observed: dict[str, set[str]] = {}
        self.watch_names: list[str] = []
        self.watch_function = "utopia_journal_watch_" + secrets.token_hex(8)
        self.watch_bytes = 0
        self.watch_error = ""
        self.deadline = time.monotonic() + 30
        self.temp.set_progress_handler(lambda: int(time.monotonic() > self.deadline), 1000)

    def close(self) -> None:
        self.temp.close()

    def watch(self, conn: sqlite3.Connection) -> None:
        def touched(table: str, *values: Any) -> int:
            key = _dump([_value(v) for v in values]) if values else "*"
            keys = self.observed.setdefault(table, set())
            if key not in keys:
                self.watch_bytes += len(table.encode()) + len(key)
                if self.watch_bytes > MAX_JOURNAL_BYTES:
                    self.watch_error = "Mounted write set exceeds its size budget"
                    raise ValueError(self.watch_error)
                keys.add(key)
            return 0

        conn.create_function(self.watch_function, -1, touched)
        for table, meta in self.tables[0].items():
            if meta["virtual"] or meta.get("shadow"):
                continue
            literal = "'" + table.replace("'", "''") + "'"
            for event, images in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
                name = "utopia_watch_" + secrets.token_hex(8)
                statements = []
                for image in images:
                    values = ",".join(f"{image}.{quote(k)}" for k in meta["keys"])
                    args = literal + ("," + values if values else "")
                    statements.append(f"SELECT {quote(self.watch_function)}({args});")
                conn.execute(
                    f"CREATE TEMP TRIGGER {quote(name)} AFTER {event} ON main.{quote(table)} "
                    f"BEGIN {' '.join(statements)} END"
                )
                self.watch_names.append(name)

    def unwatch(self, conn: sqlite3.Connection) -> None:
        for name in self.watch_names:
            conn.execute(f"DROP TRIGGER IF EXISTS temp.{quote(name)}")
        self.watch_names.clear()
        conn.create_function(self.watch_function, -1, None)

    def record_virtual_writes(self, touched: set[str]) -> None:
        if any(name in touched and (meta["virtual"] or meta.get("shadow"))
               for name, meta in self.tables[0].items()):
            for name, meta in self.tables[0].items():
                if meta.get("shadow"):
                    self.observed.setdefault(name, set()).add("*")

    def snapshot(self, conn: sqlite3.Connection, tables: set[str] | None = None) -> None:
        conn.set_progress_handler(lambda: int(time.monotonic() > self.deadline), 1000)
        try:
            self._snapshot(conn, tables)
        finally:
            conn.set_progress_handler(None, 0)

    def _snapshot(self, conn: sqlite3.Connection, tables: set[str] | None) -> None:
        side = len(self.schemas)
        current_schema = schema(conn)
        table_info = {r[1]: r for r in conn.execute("PRAGMA main.table_list")}
        metadata: dict[str, dict[str, Any]] = {}
        scanned = 0
        for kind, name, _, sql in current_schema:
            if kind != "table" or (tables is not None and name not in tables):
                continue
            if table_info[name][2] == "virtual":
                metadata[name] = {"sql": sql, "virtual": True}
                continue
            info = conn.execute(f"PRAGMA table_xinfo({quote(name)})").fetchall()
            columns = [r[1] for r in info if r[6] == 0]
            primary = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]
            lower_columns = {r[1].lower() for r in info}
            without_rowid = table_info[name][4]
            alias = next((a for a in ("_rowid_", "rowid", "oid") if a not in lower_columns), None)
            rowid = alias if not without_rowid else None
            keys = [rowid] if rowid else primary
            full = not keys
            selected = ([rowid] if rowid else []) + columns
            metadata[name] = {
                "sql": sql, "virtual": False, "columns": selected,
                "keys": keys, "full": full, "shadow": table_info[name][2] == "shadow",
            }
            fields = ",".join(quote(c) for c in selected)
            order = ",".join(quote(c) for c in (keys or columns))
            key_positions = [selected.index(k) for k in keys]

            def rows():
                nonlocal scanned
                for i, row in enumerate(conn.execute(f"SELECT {fields} FROM {quote(name)} ORDER BY {order}")):
                    encoded = [_value(v) for v in row]
                    key = _dump([encoded[p] for p in key_positions]) if keys else str(i)
                    value = _dump(encoded)
                    scanned += len(key) + len(value)
                    if scanned > MAX_SCAN_BYTES or time.monotonic() > self.deadline:
                        raise ValueError("Mounted rollback capture exceeds its size or time budget")
                    yield side, name, key, value

            self.temp.executemany("INSERT INTO images VALUES (?,?,?,?)", rows())
        self.schemas.append(current_schema)
        self.tables.append(metadata)
        self.sequences.append(dict(conn.execute("SELECT name,seq FROM sqlite_sequence")) if
                              "sqlite_sequence" in table_info else {})

    def delta(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "version": 1, "schema_before": self.schemas[0], "schema_after": self.schemas[1], "tables": {},
            "sequences_before": self.sequences[0], "sequences_after": self.sequences[1],
            "writes": {table: sorted(keys) for table, keys in self.observed.items()},
        }
        size = len(_dump(result))
        for name in self.tables[0].keys() | self.tables[1].keys():
            before, after = self.tables[0].get(name), self.tables[1].get(name)
            whole = before != after or bool(before and before.get("full"))
            changes = []
            if whole:
                query = (
                    "SELECT k, CASE WHEN side=0 THEN v END, CASE WHEN side=1 THEN v END "
                    "FROM images WHERE tbl=? ORDER BY side,k"
                )
                records = self.temp.execute(query, (name,))
            else:
                records = self.temp.execute(
                    "SELECT a.k,a.v,b.v FROM images a LEFT JOIN images b "
                    "ON b.side=1 AND b.tbl=a.tbl AND b.k=a.k "
                    "WHERE a.side=0 AND a.tbl=? AND (b.v IS NULL OR a.v!=b.v) "
                    "UNION ALL SELECT b.k,NULL,b.v FROM images b LEFT JOIN images a "
                    "ON a.side=0 AND a.tbl=b.tbl AND a.k=b.k "
                    "WHERE b.side=1 AND b.tbl=? AND a.v IS NULL", (name, name),
                )
            for key, old, new in records:
                size += len(key) + len(old or "") + len(new or "")
                if size > MAX_JOURNAL_BYTES:
                    raise ValueError("Mounted rollback journal exceeds its size budget")
                changes.append([key, json.loads(old) if old else None, json.loads(new) if new else None])
            if whole or changes:
                if whole and before == after:
                    old_rows = [r[1] for r in changes if r[1] is not None]
                    new_rows = [r[2] for r in changes if r[2] is not None]
                    if old_rows == new_rows:
                        continue
                result["tables"][name] = {
                    "before": before, "after": after, "whole": whole, "rows": changes,
                }
        if len(_dump(result).encode()) > MAX_JOURNAL_BYTES:
            raise ValueError("Mounted rollback journal exceeds its size budget")
        return result


def save(conn: sqlite3.Connection, namespace: str, actor: int, key: str, delta: dict[str, Any]) -> int:
    cursor = conn.execute(
        f"INSERT INTO {JOURNAL}(namespace,actor_id,operation_key,delta) VALUES (?,?,?,?)",
        (namespace, actor, key, _dump(delta)),
    )
    journal_id = cursor.lastrowid
    assert journal_id is not None
    write_set = {table: set(keys) for table, keys in delta.get("writes", {}).items()}
    if delta["schema_before"] != delta["schema_after"]:
        write_set.setdefault("@schema", set()).add("*")
    for table, patch in delta["tables"].items():
        keys = {"*"} if patch["whole"] else {r[0] for r in patch["rows"]}
        write_set.setdefault(table, set()).update(keys)
    conn.executemany(
        f"INSERT INTO {TOUCHES} VALUES (?,?,?)",
        ((journal_id, table, key) for table, keys in write_set.items() for key in keys),
    )
    return journal_id


def _check_whole(conn: sqlite3.Connection, name: str, patch: dict[str, Any]) -> None:
    meta = patch["after"]
    expected = {key: new for key, _, new in patch["rows"] if new is not None}
    if conn.execute(f"SELECT COUNT(*) FROM {quote(name)}").fetchone()[0] != len(expected):
        raise ValueError(f"Rollback conflict: table {name} changed")
    columns = ",".join(quote(c) for c in meta["columns"])
    order = ",".join(quote(c) for c in (meta["keys"] or meta["columns"]))
    positions = [meta["columns"].index(k) for k in meta["keys"]]
    for i, row in enumerate(conn.execute(
        f"SELECT {columns} FROM {quote(name)} ORDER BY {order}"
    )):
        encoded = [_value(v) for v in row]
        key = _dump([encoded[p] for p in positions]) if positions else str(i)
        if expected.get(key) != encoded:
            raise ValueError(f"Rollback conflict: table {name} changed")


def _lookup(conn: sqlite3.Connection, table: str, meta: dict[str, Any], key: str) -> list[Any] | None:
    fields = ",".join(quote(c) for c in meta["columns"])
    where, values = _key_filter(meta, key)
    row = conn.execute(
        f"SELECT {fields} FROM {quote(table)} WHERE {where}", values,
    ).fetchone()
    return [_value(v) for v in row] if row is not None else None


def _key_filter(meta: dict[str, Any], key: str) -> tuple[str, list[Any]]:
    where = " AND ".join(
        f"({quote(c)} IS ? COLLATE BINARY AND typeof({quote(c)})=typeof(?))" for c in meta["keys"]
    )
    values = [_unvalue(v) for v in json.loads(key)]
    return where, [v for value in values for v in (value, value)]


def _insert(conn: sqlite3.Connection, table: str, meta: dict[str, Any], rows) -> None:
    fields = ",".join(quote(c) for c in meta["columns"])
    placeholders = ",".join("?" for _ in meta["columns"])
    conn.executemany(
        f"INSERT INTO {quote(table)}({fields}) VALUES ({placeholders})",
        ([_unvalue(v) for v in row] for row in rows),
    )


def undo(conn: sqlite3.Connection, namespace: str, actor: int, key: str) -> tuple[int, dict[str, Any]]:
    original = conn.execute(
        f"SELECT id,delta,reverted_by FROM {JOURNAL} WHERE namespace=? AND actor_id=? AND operation_key=?",
        (namespace, actor, key),
    ).fetchone()
    if original is None:
        raise ValueError("This operation has no rollback journal (legacy operation or wrong database)")
    journal_id, encoded, reverted_by = original
    if reverted_by is not None:
        raise ValueError("This mounted operation was already rolled back")
    delta = json.loads(encoded)
    if delta["version"] != 1:
        raise ValueError("Unsupported mounted rollback journal version")
    if schema(conn) != delta["schema_after"]:
        raise ValueError("Rollback conflict: database schema has changed")
    if conn.execute(
        f"SELECT 1 FROM {TOUCHES} WHERE journal_id>? AND table_name='@schema' LIMIT 1", (journal_id,),
    ).fetchone():
        raise ValueError("Rollback conflict: a later operation changed the schema")
    for table, patch in delta["tables"].items():
        if patch["whole"]:
            later = conn.execute(
                f"SELECT 1 FROM {TOUCHES} WHERE journal_id>? AND table_name=? LIMIT 1", (journal_id, table),
            ).fetchone()
        else:
            later = conn.execute(
                f"SELECT 1 FROM {TOUCHES} a JOIN {TOUCHES} b ON a.table_name=b.table_name "
                "AND (a.row_key=b.row_key OR b.row_key='*') "
                "WHERE a.journal_id=? AND b.journal_id>? AND a.table_name=? LIMIT 1",
                (journal_id, journal_id, table),
            ).fetchone()
        if later:
            raise ValueError(f"Rollback conflict: later operation touched {table}")
        after = patch["after"]
        if patch["whole"]:
            if after and not after["virtual"]:
                _check_whole(conn, table, patch)
        else:
            for row_key, _, expected in patch["rows"]:
                if _lookup(conn, table, after, row_key) != expected:
                    raise ValueError(f"Rollback conflict: row in {table} changed")

    # Triggers must not replay side effects that are already in the before-image.
    for kind, name, _, _ in delta["schema_after"]:
        if kind in {"trigger", "view"}:
            conn.execute(f"DROP {kind.upper()} {quote(name)}")
    whole_tables = {name for name, p in delta["tables"].items() if p["whole"]}
    for name in sorted(whole_tables, key=lambda n: not bool(
        delta["tables"][n]["after"] and delta["tables"][n]["after"]["virtual"]
    )):
        if delta["tables"][name]["after"]:
            conn.execute(f"DROP TABLE IF EXISTS {quote(name)}")
    before_indexes = {r[1]: r for r in delta["schema_before"] if r[0] == "index"}
    after_indexes = {r[1]: r for r in delta["schema_after"] if r[0] == "index"}
    for name, entry in after_indexes.items():
        if entry != before_indexes.get(name) and entry[2] not in whole_tables:
            conn.execute(f"DROP INDEX {quote(name)}")
    for name in sorted(whole_tables, key=lambda n: not bool(
        delta["tables"][n]["before"] and delta["tables"][n]["before"]["virtual"]
    )):
        meta = delta["tables"][name]["before"]
        if meta and not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
        ).fetchone():
            conn.execute(meta["sql"])
    for table, patch in delta["tables"].items():
        before, after = patch["before"], patch["after"]
        if patch["whole"]:
            if before and not before["virtual"]:
                conn.execute(f"DELETE FROM {quote(table)}")
        else:
            for row_key, _, new in patch["rows"]:
                if new is not None:
                    where, values = _key_filter(after, row_key)
                    conn.execute(f"DELETE FROM {quote(table)} WHERE {where}", values)
    for table, patch in delta["tables"].items():
        before = patch["before"]
        if before and not before["virtual"]:
            _insert(conn, table, before, (r[1] for r in patch["rows"] if r[1] is not None))
    for table in whole_tables:
        high_water = delta.get("sequences_before", {}).get(table)
        if high_water is not None and delta["tables"][table]["before"]:
            conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name=?", (high_water, table))
            if not conn.execute("SELECT 1 FROM sqlite_sequence WHERE name=?", (table,)).fetchone():
                conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (table, high_water))
    for kind, name, table, sql in sorted(
        delta["schema_before"], key=lambda entry: {"view": 0, "index": 1, "trigger": 2}.get(entry[0], 3),
    ):
        if kind in {"trigger", "view"} or (
            kind == "index" and (table in whole_tables or before_indexes[name] != after_indexes.get(name))
        ):
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type=? AND name=?", (kind, name),
            ).fetchone():
                conn.execute(sql)
    if schema(conn) != delta["schema_before"]:
        raise ValueError("Rollback could not reproduce the original schema")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Rollback conflict: data depends on the reverted operation or violates foreign keys")
    if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
        raise ValueError("Rollback failed SQLite integrity verification")
    inverse = {
        "version": 1, "schema_before": delta["schema_after"], "schema_after": delta["schema_before"],
        "sequences_before": delta.get("sequences_after", {}),
        "sequences_after": delta.get("sequences_before", {}),
        "tables": {
            table: {**patch, "before": patch["after"], "after": patch["before"],
                    "rows": [[k, new, old] for k, old, new in patch["rows"]]}
            for table, patch in delta["tables"].items()
        },
    }
    return journal_id, inverse
