"""Idempotent MCP writes to mounted SQLite databases."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import db, local_data, mcp_sql_journal as journal, ontosql, rbac

_LEDGER = "_utopia_mcp_write_ledger"
_OPERATION = "write_mounted_sql"


def authorize_mounted_sql(
    action: int, arg1: str | None, arg2: str | None, _database: str | None, _source: str | None,
    *, strict: bool,
) -> int:
    if action in {sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_TRIGGER}:
        return sqlite3.SQLITE_DENY
    if strict and action in {
        sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
        sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT,
        sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_CREATE_TEMP_VIEW, sqlite3.SQLITE_CREATE_TEMP_INDEX,
    }:
        return sqlite3.SQLITE_DENY
    if strict and action == sqlite3.SQLITE_PRAGMA and not (
        arg1 == "data_version" and arg2 is None and _database == "main"
    ):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and (arg1 or "").lower() == "writable_schema":
        return sqlite3.SQLITE_DENY
    if any((arg or "").lower().startswith(journal.PREFIX) for arg in (arg1, arg2)):
        return sqlite3.SQLITE_DENY
    if strict and _database not in (None, "main") and not (
        _database == "temp" and arg1 == "sqlite_temp_master"
        and action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_UPDATE}
    ):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or arg1 or "").lower() in {
        "load_extension", "writefile", "readfile",
    }:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _admin(conn: sqlite3.Connection, token: str) -> dict:
    user = rbac.session_user(conn, token) if token else None
    if not user or user["must_change_password"] or not rbac.has_role(user, "admin"):
        raise PermissionError("A valid admin session is required")
    return user


def _enabled() -> None:
    if os.environ.get("UTOPIA_ENABLE_MOUNT_WRITES") != "1":
        raise PermissionError("Mounted database writes are disabled")


def write_sql(token: str, mount_name: str, sql: str, key: str) -> dict[str, Any]:
    return _run(token, mount_name, sql, key)


def rollback_sql(token: str, original_actor_id: int, original_key: str, key: str) -> dict[str, Any]:
    _enabled()
    conn = db.init_db()
    try:
        _admin(conn, token)
        original = conn.execute(
            "SELECT i.*,w.operation,w.result_json FROM mcp_mounted_write_intents i "
            "JOIN mcp_write_operations w USING(actor_user_id,idempotency_key) "
            "WHERE i.actor_user_id=? AND i.idempotency_key=?", (original_actor_id, original_key),
        ).fetchone()
        if original is None or original["operation"] != _OPERATION:
            raise ValueError("Original mounted SQL operation does not exist")
        if json.loads(original["result_json"]).get("status") != "completed":
            raise ValueError("Complete the original pending operation with its original key before rollback")
        path = Path(ontosql.mounted_source_path(conn, original["mount_name"]))
        stat = path.stat()
        if (str(path), stat.st_dev, stat.st_ino) != (
            original["source_path"], original["source_device"], original["source_inode"],
        ):
            raise ValueError("Original mounted database was replaced")
        return _run(token, original["mount_name"], "", key, (original_actor_id, original_key))
    finally:
        conn.close()


def _run(
    token: str, mount_name: str, sql: str, key: str, original: tuple[int, str] | None = None,
) -> dict[str, Any]:
    _enabled()
    if not isinstance(key, str) or not key.strip() or len(key) > 200:
        raise ValueError("idempotency_key must contain 1 to 200 characters")
    if not isinstance(mount_name, str) or not mount_name.strip() or len(mount_name) > 80:
        raise ValueError("mount_name must contain 1 to 80 characters")
    if not isinstance(sql, str) or len(sql.encode("utf-8")) > 100_000:
        raise ValueError("SQL must be at most 100000 bytes")
    sql = sql.strip()
    if original is None and not re.match(r"(?is)^(insert|replace|update|delete|create|alter|drop|with)\b", sql):
        raise ValueError("Only one SQLite DML or DDL statement (optionally using WITH) is allowed")
    operation = "rollback_mounted_sql" if original else _OPERATION
    key, mount_name = key.strip(), mount_name.strip()
    conn = db.init_db()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            user = _admin(conn, token)
            secret = conn.execute("SELECT value FROM _meta WHERE key='mcp_mount_hmac_key'").fetchone()
            if secret is None:
                secret_value = secrets.token_hex(32)
                conn.execute("INSERT INTO _meta(key, value) VALUES ('mcp_mount_hmac_key', ?)", (secret_value,))
            else:
                secret_value = secret["value"]
            payload = json.dumps(
                {"mount_name": mount_name, "original": original} if original else {"mount_name": mount_name, "sql": sql},
                sort_keys=True, ensure_ascii=False,
            )
            digest = hmac.new(bytes.fromhex(secret_value), payload.encode("utf-8"), hashlib.sha256).hexdigest()
            previous = conn.execute(
                "SELECT operation, input_sha256, result_json FROM mcp_write_operations "
                "WHERE actor_user_id=? AND idempotency_key=?", (user["id"], key),
            ).fetchone()
            if previous:
                if previous["operation"] != operation or previous["input_sha256"] != digest:
                    raise ValueError("idempotency_key was already used for a different request")
                result = json.loads(previous["result_json"])
                if result.get("status") == "completed":
                    return {**result, "replayed": True}
            else:
                path = Path(ontosql.mounted_source_path(conn, mount_name))
                if os.path.samefile(path, Path(db.DB_PATH).resolve()):
                    raise ValueError("The main database cannot be used as a mounted write target")
                stat = path.stat()
                namespace = conn.execute("SELECT value FROM _meta WHERE key='mcp_mount_namespace'").fetchone()
                if namespace is None:
                    namespace_value = secrets.token_hex(32)
                    conn.execute(
                        "INSERT INTO _meta(key, value) VALUES ('mcp_mount_namespace', ?)", (namespace_value,)
                    )
                else:
                    namespace_value = namespace["value"]
                conn.execute(
                    "INSERT INTO mcp_write_operations"
                    "(actor_user_id, idempotency_key, operation, input_sha256, result_json) VALUES (?, ?, ?, ?, ?)",
                    (user["id"], key, operation, digest, '{"status":"pending"}'),
                )
                conn.execute(
                    "INSERT INTO mcp_mounted_write_intents"
                    "(actor_user_id, idempotency_key, mount_name, source_path, source_device, source_inode, namespace) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user["id"], key, mount_name, str(path), stat.st_dev, stat.st_ino, namespace_value),
                )

        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _enabled()
            user = _admin(conn, token)
            previous = conn.execute(
                "SELECT result_json FROM mcp_write_operations WHERE actor_user_id=? AND idempotency_key=?",
                (user["id"], key),
            ).fetchone()
            result = json.loads(previous["result_json"])
            if result.get("status") == "completed":
                return {**result, "replayed": True}
            intent = conn.execute(
                "SELECT * FROM mcp_mounted_write_intents WHERE actor_user_id=? AND idempotency_key=?",
                (user["id"], key),
            ).fetchone()
            if intent is None:
                raise RuntimeError("Mounted write intent is missing")
            path = Path(ontosql.mounted_source_path(conn, mount_name))
            stat = path.stat()
            if (str(path), stat.st_dev, stat.st_ino) != (
                intent["source_path"], intent["source_device"], intent["source_inode"]
            ):
                raise ValueError("Mounted database changed since the write was requested")
            affected, replayed = _execute_external(path, intent["namespace"], user["id"], key, digest, sql, original)
            result = {"status": "completed", "affected": affected}
            conn.execute(
                "UPDATE mcp_write_operations SET result_json=? WHERE actor_user_id=? AND idempotency_key=?",
                (json.dumps(result), user["id"], key),
            )
            return {**result, "replayed": replayed}
    finally:
        conn.close()


def _execute_external(
    path: Path, namespace: str, actor_id: int, key: str, digest: str, sql: str,
    original: tuple[int, str] | None = None,
) -> tuple[int, bool]:
    if len(sql.encode("utf-8")) > 100_000:
        raise ValueError("SQL must be at most 100000 bytes")
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)
    try:
        if not hasattr(conn, "setlimit"):
            raise ValueError("Mounted write journaling requires Python 3.11 or newer")
        if sqlite3.sqlite_version_info < (3, 37, 0):
            raise ValueError("Mounted write journaling requires SQLite 3.37 or newer")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, journal.MAX_VALUE_BYTES)
        conn.execute("PRAGMA cache_size=-2048")
        conn.execute("PRAGMA temp_store=FILE")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS "{_LEDGER}" ('
                "namespace TEXT NOT NULL, actor_id INTEGER NOT NULL, operation_key TEXT NOT NULL, "
                "digest TEXT NOT NULL, affected INTEGER NOT NULL, "
                "PRIMARY KEY(namespace, actor_id, operation_key))"
            )
            columns = conn.execute(f'PRAGMA table_info("{_LEDGER}")').fetchall()
            if [(row[1], row[5]) for row in columns] != [
                ("namespace", 1), ("actor_id", 2), ("operation_key", 3), ("digest", 0), ("affected", 0)
            ]:
                raise ValueError("Mounted write ledger has an incompatible schema")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=? COLLATE NOCASE LIMIT 1", (_LEDGER,)
            ).fetchone():
                raise ValueError("Mounted write ledger must not have triggers")
            existing = conn.execute(
                f'SELECT digest, affected FROM "{_LEDGER}" '
                "WHERE namespace=? AND actor_id=? AND operation_key=?", (namespace, actor_id, key),
            ).fetchone()
            if existing:
                if not hmac.compare_digest(existing[0], digest):
                    raise ValueError("Mounted write ledger does not match the request")
                return existing[1], True

            journal.initialize(conn)
            deadline = time.monotonic() + 10
            if original:
                conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                try:
                    original_id, delta = journal.undo(conn, namespace, *original)
                    rollback_id = journal.save(conn, namespace, actor_id, key, delta)
                    conn.execute(
                        f"UPDATE {journal.JOURNAL} SET reverted_by=? WHERE id=?", (rollback_id, original_id),
                    )
                    affected = sum(len(p["rows"]) for p in delta["tables"].values())
                finally:
                    conn.set_progress_handler(None, 0)
            else:
                capture = journal.Capture()
                try:
                    touched: set[str] = set()
                    dropping = False
                    ddl = False
                    schema_actions = {
                        sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE,
                        sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX,
                        sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DROP_VIEW,
                        sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_DROP_TRIGGER,
                        sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE,
                    }

                    def authorize(action, arg1, arg2, database, source):
                        nonlocal dropping, ddl
                        if action in schema_actions:
                            ddl = True
                        if action == sqlite3.SQLITE_DROP_TABLE:
                            dropping = True
                        if action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}:
                            if (arg1 or "").lower().startswith(("sqlite_sequence", "sqlite_stat")):
                                if not (dropping and action == sqlite3.SQLITE_DELETE):
                                    return sqlite3.SQLITE_DENY
                            if arg1 and not arg1.lower().startswith(("sqlite_", journal.PREFIX)):
                                touched.add(arg1)
                        return authorize_mounted_sql(action, arg1, arg2, database, source, strict=True)

                    conn.set_authorizer(authorize)
                    try:
                        conn.execute("EXPLAIN " + sql).close()
                    finally:
                        conn.set_authorizer(None)
                    dml = not ddl
                    selected = set(touched) if dml else None
                    if any(r[2] == "virtual" for r in conn.execute("PRAGMA main.table_list")):
                        selected = None
                    capture.snapshot(conn, selected)
                    if dml:
                        capture.watch(conn)
                    deadline = time.monotonic() + 10
                    conn.set_authorizer(authorize)
                    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                    try:
                        cursor = conn.execute(sql)
                        if cursor.description is not None:
                            raise ValueError("Statements returning rows are not supported")
                        affected = cursor.rowcount
                        if affected < 0 and re.match(r"(?is)^with\b", sql):
                            affected = conn.execute("SELECT changes()").fetchone()[0]
                    except sqlite3.Error as error:
                        if capture.watch_error:
                            raise ValueError(capture.watch_error) from error
                        raise
                    finally:
                        conn.set_authorizer(None)
                        conn.set_progress_handler(None, 0)
                    if selected is not None and not touched <= selected:
                        raise ValueError("SQL changed tables outside its prepared rollback capture")
                    conn.execute("SAVEPOINT utopia_capture_flush")
                    conn.execute("RELEASE utopia_capture_flush")
                    if dml:
                        capture.unwatch(conn)
                        capture.record_virtual_writes(touched)
                    capture.snapshot(conn, selected)
                    if dml and capture.schemas[0] != capture.schemas[1]:
                        raise ValueError("SQL changed schema outside its prepared rollback capture")
                    journal.save(conn, namespace, actor_id, key, capture.delta())
                finally:
                    capture.close()
            conn.execute(
                f'INSERT INTO "{_LEDGER}"(namespace, actor_id, operation_key, digest, affected) '
                "VALUES (?, ?, ?, ?, ?)", (namespace, actor_id, key, digest, affected),
            )
            size = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
            if size > local_data.max_upload_bytes():
                raise ValueError("Mounted database including its journals would exceed the configured size limit")
            return affected, False
    finally:
        conn.close()
