"""Atomic, idempotent MCP graph writes."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from . import conflict, db, evidence, graph, ingest, ontology_documents, ontology_suggestions, ontology_versions, ontosql, rbac, reason, search, trajectory


def execute(
    token: str,
    operation: str,
    key: str,
    arguments: dict[str, Any],
    apply: Callable[[sqlite3.Connection], dict[str, Any]],
    *,
    required_role: str = "editor",
    verify_replay: Callable[[sqlite3.Connection, int, str], None] | None = None,
    record_extra: Callable[[sqlite3.Connection, int, str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if not isinstance(key, str) or not key.strip() or len(key) > 200:
        raise ValueError("idempotency_key must contain 1 to 200 characters")
    key = key.strip()
    payload = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    conn = db.init_db()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            user = rbac.session_user(conn, token) if token else None
            if not user or user["must_change_password"] or not rbac.has_role(user, required_role):
                raise PermissionError(f"A valid {required_role} session is required")
            previous = conn.execute(
                "SELECT operation, input_sha256, result_json FROM mcp_write_operations "
                "WHERE actor_user_id=? AND idempotency_key=?",
                (user["id"], key),
            ).fetchone()
            if previous:
                if previous["operation"] != operation or previous["input_sha256"] != digest:
                    raise ValueError("idempotency_key was already used for a different request")
                if verify_replay:
                    verify_replay(conn, user["id"], key)
                result = json.loads(previous["result_json"])
                return {**result, "replayed": True}
            result = apply(conn)
            conn.execute(
                "INSERT INTO mcp_write_operations"
                "(actor_user_id, idempotency_key, operation, input_sha256, result_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (user["id"], key, operation, digest, json.dumps(result, ensure_ascii=False)),
            )
            if record_extra:
                record_extra(conn, user["id"], key, result)
            if operation == "create_entity":
                entity = conn.execute("SELECT * FROM entities WHERE id=?", (result["id"],)).fetchone()
                conn.execute(
                    "INSERT INTO mcp_entity_compensations"
                    "(actor_user_id, idempotency_key, entity_id, original_sha256) VALUES (?, ?, ?, ?)",
                    (user["id"], key, result["id"], _row_digest(entity)),
                )
            elif operation == "ingest_document":
                document = conn.execute("SELECT * FROM documents WHERE id=?", (result["id"],)).fetchone()
                conn.execute(
                    "INSERT INTO mcp_document_compensations"
                    "(actor_user_id, idempotency_key, document_id, original_sha256, chunks_sha256) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user["id"], key, result["id"], _row_digest(document), _chunks_digest(conn, result["id"])),
                )
            elif operation == "create_fact":
                fact = conn.execute("SELECT * FROM facts WHERE id=?", (result["id"],)).fetchone()
                conn.execute(
                    "INSERT INTO mcp_fact_compensations"
                    "(actor_user_id, idempotency_key, fact_id, original_sha256) VALUES (?, ?, ?, ?)",
                    (user["id"], key, result["id"], _row_digest(fact)),
                )
            elif operation == "correct_fact":
                original = conn.execute("SELECT * FROM facts WHERE id=?", (result["original_fact_id"],)).fetchone()
                corrected = conn.execute("SELECT * FROM facts WHERE id=?", (result["corrected_fact_id"],)).fetchone()
                conn.execute(
                    "INSERT INTO mcp_fact_corrections"
                    "(actor_user_id, idempotency_key, original_fact_id, corrected_fact_id, "
                    "original_sha256, corrected_sha256) VALUES (?, ?, ?, ?, ?, ?)",
                    (user["id"], key, original["id"], corrected["id"],
                     _row_digest(original), _row_digest(corrected)),
                )
            return {**result, "replayed": False}
    finally:
        conn.close()


def create_agent_task(token: str, ontology_version_id: str | None, key: str) -> dict[str, Any]:
    if ontology_version_id is not None:
        ontology_version_id = _required(ontology_version_id, "ontology_version_id", 100)

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        task = trajectory.create_task(conn, ontology_version_id, commit=False)
        return {"task_id": task["id"], "status": task["status"]}

    return execute(
        token, "create_agent_task", key, {"ontology_version_id": ontology_version_id},
        apply,
    )


def complete_agent_task(token: str, task_id: str, key: str) -> dict[str, Any]:
    task_id = _required(task_id, "task_id", 80)

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        task = trajectory.complete_task(conn, task_id, commit=False)
        return {"task_id": task["id"], "status": task["status"]}

    return execute(
        token, "complete_agent_task", key, {"task_id": task_id},
        apply,
    )


def delete_agent_task(token: str, task_id: str, key: str) -> dict[str, Any]:
    task_id = _required(task_id, "task_id", 80)

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        if not trajectory.delete_task(conn, task_id, commit=False):
            raise ValueError("Task does not exist")
        return {"task_id": task_id, "deleted": True}

    return execute(token, "delete_agent_task", key, {"task_id": task_id}, apply)


def create_user(token: str, username: str, password: str, role: str, key: str) -> dict[str, Any]:
    username = _required(username, "username", 80)
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise ValueError("password must contain 12 to 1024 characters")
    if role not in rbac.ROLES:
        raise ValueError("Invalid user role")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        actor = rbac.session_user(conn, token)
        if role == "owner" and (actor is None or actor["role"] != "owner"):
            raise PermissionError("Only an owner can create another owner")
        rbac.create_user(conn, username, password, role, commit=False)
        row = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        return {"id": row["id"], "username": username, "role": role}

    def verify(conn: sqlite3.Connection, actor_id: int, operation_key: str) -> None:
        record = conn.execute(
            "SELECT o.result_json, f.credential_fingerprint FROM mcp_write_operations o "
            "JOIN mcp_user_creation_fingerprints f "
            "ON f.actor_user_id=o.actor_user_id AND f.idempotency_key=o.idempotency_key "
            "WHERE o.actor_user_id=? AND o.idempotency_key=?",
            (actor_id, operation_key),
        ).fetchone()
        created_id = json.loads(record["result_json"])["id"] if record is not None else None
        user = conn.execute("SELECT password_hash FROM users WHERE id=?", (created_id,)).fetchone()
        if (
            user is None or record is None
            or not hmac.compare_digest(hashlib.sha256(user["password_hash"].encode()).hexdigest(),
                                       record["credential_fingerprint"])
            or not rbac.password_matches(password, user["password_hash"])
        ):
            raise ValueError("idempotency_key was used for a different request or the password has changed")

    def record(conn: sqlite3.Connection, actor_id: int, operation_key: str, result: dict[str, Any]) -> None:
        user = conn.execute("SELECT password_hash FROM users WHERE id=?", (result["id"],)).fetchone()
        fingerprint = hashlib.sha256(user["password_hash"].encode()).hexdigest()
        conn.execute(
            "INSERT INTO mcp_user_creation_fingerprints(actor_user_id, idempotency_key, credential_fingerprint) "
            "VALUES (?, ?, ?)", (actor_id, operation_key, fingerprint),
        )

    return execute(
        token, "create_user", key, {"username": username, "role": role}, apply,
        required_role="admin", verify_replay=verify, record_extra=record,
    )


def create_entity(token: str, name: str, entity_type: str, key: str) -> dict[str, Any]:
    name = _required(name, "name", 200)
    entity_type = _required(entity_type, "entity_type", 200)
    return execute(
        token, "create_entity", key, {"name": name, "entity_type": entity_type},
        lambda conn: {"id": graph.add_entity(conn, name, entity_type, commit=False)},
    )


def rollback_created_entity(token: str, original_actor_id: int, original_key: str, key: str) -> dict[str, Any]:
    original_key = _required(original_key, "original_key", 200)
    if original_actor_id < 1:
        raise ValueError("original_actor_id must be positive")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        record = conn.execute(
            "SELECT * FROM mcp_entity_compensations WHERE actor_user_id=? AND idempotency_key=?",
            (original_actor_id, original_key),
        ).fetchone()
        if record is None:
            raise ValueError("No reversible entity creation found for this operation")
        if record["reverted_at"]:
            raise ValueError("Entity creation has already been rolled back")
        entity_id = record["entity_id"]
        row = conn.execute("SELECT * FROM entities WHERE id=?", (entity_id,)).fetchone()
        if row is None or _row_digest(row) != record["original_sha256"]:
            raise ValueError("Entity changed since creation; rollback refused")
        if conn.execute(
            "SELECT 1 FROM entity_merges WHERE kept_id=? OR merged_id=? LIMIT 1", (entity_id, entity_id),
        ).fetchone():
            raise ValueError("Entity has dependent data; rollback refused")
        try:
            conn.execute("DELETE FROM entities WHERE id=?", (entity_id,))
        except sqlite3.IntegrityError as error:
            raise ValueError("Entity has dependent data; rollback refused") from error
        conn.execute(
            "UPDATE mcp_entity_compensations SET reverted_at=? "
            "WHERE actor_user_id=? AND idempotency_key=?",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), original_actor_id, original_key),
        )
        return {"entity_id": entity_id, "status": "deleted"}

    return execute(
        token, "rollback_created_entity", key,
        {"original_actor_id": original_actor_id, "original_key": original_key},
        apply, required_role="admin",
    )


def mount_database(token: str, name: str, path: str, key: str) -> dict[str, Any]:
    name = _required(name, "name", 80)
    path = _required(path, "path", 4096)

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        ontosql.mount_db(conn, name, path, commit=False)
        return {"name": name}

    return execute(token, "mount_database", key, {"name": name, "path": path}, apply, required_role="admin")


def map_mounted_table(
    token: str, mount_name: str, table: str, entity_type: str, name_col: str, key_col: str, key: str,
) -> dict[str, Any]:
    arguments = {
        "mount_name": _required(mount_name, "mount_name", 80),
        "table": _required(table, "table", 200),
        "entity_type": _required(entity_type, "entity_type", 200),
        "name_col": _required(name_col, "name_col", 200),
        "key_col": key_col,
    }
    if not isinstance(key_col, str) or len(key_col) > 200:
        raise ValueError("key_col must be at most 200 characters")
    return _write_mapping(token, "table", arguments, key)


def map_mounted_column(
    token: str, mount_name: str, table: str, column: str, target_type: str,
    predicate: str, attr_name: str, key: str,
) -> dict[str, Any]:
    for label, value in (("target_type", target_type), ("predicate", predicate), ("attr_name", attr_name)):
        if not isinstance(value, str) or len(value) > 200:
            raise ValueError(f"{label} must be at most 200 characters")
    arguments = {
        "mount_name": _required(mount_name, "mount_name", 80),
        "table": _required(table, "table", 200),
        "column": _required(column, "column", 200),
        "target_type": target_type, "predicate": predicate, "attr_name": attr_name,
    }
    return _write_mapping(token, "column", arguments, key)


def _mapping_row(conn: sqlite3.Connection, kind: str, mount: str, table: str, column: str) -> sqlite3.Row | None:
    if kind == "table":
        return conn.execute(
            "SELECT * FROM table_mappings WHERE mount_name=? AND table_name=?", (mount, table),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM column_mappings WHERE mount_name=? AND table_name=? AND column_name=?",
        (mount, table, column),
    ).fetchone()


def _write_mapping(token: str, kind: str, arguments: dict[str, Any], key: str) -> dict[str, Any]:
    before: dict[str, Any] | None = None
    last_batch_id = 0
    mount, table, column = arguments["mount_name"], arguments["table"], arguments.get("column", "")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        nonlocal before, last_batch_id
        previous = _mapping_row(conn, kind, mount, table, column)
        before = dict(previous) if previous is not None else None
        last_batch_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM materialization_batches").fetchone()[0]
        if kind == "table":
            ontosql.map_table(
                conn, mount, table, arguments["entity_type"], arguments["name_col"],
                arguments["key_col"], commit=False,
            )
        else:
            ontosql.map_column(
                conn, mount, table, column, arguments["target_type"],
                arguments["predicate"], arguments["attr_name"], commit=False,
            )
        return {"mount_name": mount, "table": table, "column": column, "kind": kind}

    def record(conn: sqlite3.Connection, actor_id: int, operation_key: str, _result: dict[str, Any]) -> None:
        after = _mapping_row(conn, kind, mount, table, column)
        if after is None:
            raise RuntimeError("Mapping was not saved")
        revision = conn.execute(
            "SELECT revision FROM mcp_mapping_revisions "
            "WHERE mapping_kind=? AND mount_name=? AND table_name=? AND column_name=?",
            (kind, mount, table, column),
        ).fetchone()
        if revision is None:
            raise RuntimeError("Mapping revision is missing")
        conn.execute(
            "INSERT INTO mcp_mapping_compensations"
            "(actor_user_id, idempotency_key, mapping_kind, mount_name, table_name, column_name, "
            "before_json, after_sha256, after_revision, last_batch_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (actor_id, operation_key, kind, mount, table, column,
             json.dumps(before, ensure_ascii=False) if before is not None else None,
             _row_digest(after), revision["revision"], last_batch_id),
        )

    return execute(
        token, f"map_mounted_{kind}", key, arguments, apply, required_role="admin", record_extra=record,
    )


def rollback_mounted_mapping(token: str, original_actor_id: int, original_key: str, key: str) -> dict[str, Any]:
    original_key = _required(original_key, "original_key", 200)
    if original_actor_id < 1:
        raise ValueError("original_actor_id must be positive")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        record = conn.execute(
            "SELECT * FROM mcp_mapping_compensations WHERE actor_user_id=? AND idempotency_key=?",
            (original_actor_id, original_key),
        ).fetchone()
        if record is None:
            raise ValueError("No reversible mapping found for this operation")
        if record["reverted_at"]:
            raise ValueError("Mapping has already been rolled back")
        kind, mount, table, column = (
            record["mapping_kind"], record["mount_name"], record["table_name"], record["column_name"]
        )
        current = _mapping_row(conn, kind, mount, table, column)
        revision = conn.execute(
            "SELECT revision FROM mcp_mapping_revisions "
            "WHERE mapping_kind=? AND mount_name=? AND table_name=? AND column_name=?",
            (kind, mount, table, column),
        ).fetchone()
        if (
            current is None or _row_digest(current) != record["after_sha256"]
            or revision is None or revision["revision"] != record["after_revision"]
        ):
            raise ValueError("Mapping changed since the operation; rollback refused")
        if conn.execute(
            "SELECT 1 FROM materialization_batches WHERE mount_name=? AND id>? LIMIT 1",
            (mount, record["last_batch_id"]),
        ).fetchone():
            raise ValueError("Mapping has subsequent materialization; rollback refused")
        before = json.loads(record["before_json"]) if record["before_json"] else None
        if before is None:
            if kind == "table":
                conn.execute("DELETE FROM table_mappings WHERE mount_name=? AND table_name=?", (mount, table))
            else:
                conn.execute(
                    "DELETE FROM column_mappings WHERE mount_name=? AND table_name=? AND column_name=?",
                    (mount, table, column),
                )
        elif kind == "table":
            ontosql.map_table(conn, mount, table, before["entity_type"], before["name_col"], before["key_col"], commit=False)
        else:
            ontosql.map_column(
                conn, mount, table, column, before["target_type"], before["predicate"], before["attr_name"],
                commit=False,
            )
        conn.execute(
            "UPDATE mcp_mapping_compensations SET reverted_at=? "
            "WHERE actor_user_id=? AND idempotency_key=?",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), original_actor_id, original_key),
        )
        return {"mount_name": mount, "table": table, "column": column, "kind": kind}

    return execute(
        token, "rollback_mounted_mapping", key,
        {"original_actor_id": original_actor_id, "original_key": original_key},
        apply, required_role="admin",
    )


def materialize_mounted(
    token: str, mount_name: str, source_sha256: str, mapping_sha256: str, confirmed: bool, key: str,
) -> dict[str, Any]:
    mount_name = _required(mount_name, "mount_name", 80)
    if not confirmed or not source_sha256 or not mapping_sha256:
        raise ValueError("Materialization requires confirmation and both preview hashes")
    if any(len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value)
           for value in (source_sha256, mapping_sha256)):
        raise ValueError("Invalid preview SHA-256")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        return ontosql.materialize_mappings(
            conn, mount_name, commit=False, expected_source_sha256=source_sha256,
            expected_mapping_sha256=mapping_sha256,
        )

    return execute(
        token, "materialize_mounted", key,
        {"mount_name": mount_name, "source_sha256": source_sha256,
         "mapping_sha256": mapping_sha256, "confirmed": confirmed},
        apply, required_role="admin",
    )


def ingest_document(token: str, title: str, content: str, document_type: str, key: str) -> dict[str, Any]:
    title = _required(title, "title", 200)
    if not isinstance(content, str) or not content.strip() or len(content.encode("utf-8")) > 256_000:
        raise ValueError("content must contain text and be at most 256000 bytes")
    handlers = {
        "text": ingest.ingest_text,
        "markdown": ingest.ingest_markdown,
        "html": ingest.ingest_html,
        "csv": ingest.ingest_csv,
        "json": ingest.ingest_json,
    }
    if document_type not in handlers:
        raise ValueError("Unsupported document_type")
    return execute(
        token, "ingest_document", key,
        {"title": title, "content": content, "document_type": document_type},
        lambda conn: {"id": handlers[document_type](conn, title, content, commit=False)},
    )


def rollback_ingested_document(token: str, original_actor_id: int, original_key: str, key: str) -> dict[str, Any]:
    original_key = _required(original_key, "original_key", 200)
    if original_actor_id < 1:
        raise ValueError("original_actor_id must be positive")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        record = conn.execute(
            "SELECT * FROM mcp_document_compensations WHERE actor_user_id=? AND idempotency_key=?",
            (original_actor_id, original_key),
        ).fetchone()
        if record is None:
            raise ValueError("No reversible document ingestion found for this operation")
        if record["reverted_at"]:
            raise ValueError("Document ingestion has already been rolled back")
        document_id = record["document_id"]
        row = conn.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
        if (row is None or _row_digest(row) != record["original_sha256"]
                or _chunks_digest(conn, document_id) != record["chunks_sha256"]):
            raise ValueError("Document or indexed chunks changed since ingestion; rollback refused")
        source_id = f"document:{document_id}"
        if (
            conn.execute("SELECT 1 FROM local_markdown_files WHERE document_id=? LIMIT 1", (document_id,)).fetchone()
            or conn.execute(
                "SELECT 1 FROM facts WHERE source=? OR source LIKE ? LIMIT 1",
                (source_id, f"{source_id}:%"),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM semantic_evidence_refs WHERE source_type='document' AND source_id=? LIMIT 1",
                (str(document_id),),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM ontology_documents d, json_tree(d.document_json) j "
                "WHERE j.key='source_id' AND j.value=? LIMIT 1", (source_id,),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM ontology_documents d, json_tree(d.rdf_source_document_json) j "
                "WHERE j.key='source_id' AND j.value=? LIMIT 1", (source_id,),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM ontology_versions v, json_tree(v.snapshot_json) j "
                "WHERE j.key='source_id' AND j.value=? LIMIT 1", (source_id,),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM ontology_suggestion_requests WHERE NOT json_valid(source_ids_json) LIMIT 1"
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM ontology_suggestion_requests r, json_each(r.source_ids_json) j "
                "WHERE j.value=? LIMIT 1", (source_id,),
            ).fetchone()
        ):
            raise ValueError("Document has dependent data; rollback refused")
        if not search.delete_indexed_document(conn, document_id, commit=False):
            raise RuntimeError("Document disappeared during rollback")
        conn.execute(
            "UPDATE mcp_document_compensations SET reverted_at=? "
            "WHERE actor_user_id=? AND idempotency_key=?",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), original_actor_id, original_key),
        )
        return {"document_id": document_id, "status": "deleted"}

    return execute(
        token, "rollback_ingested_document", key,
        {"original_actor_id": original_actor_id, "original_key": original_key},
        apply, required_role="admin",
    )


def add_evidence(
    token: str, semantic_object_id: str, source_type: str, source_id: str,
    locator: str, label: str, key: str,
) -> dict[str, Any]:
    arguments = {
        "semantic_object_id": semantic_object_id, "source_type": source_type,
        "source_id": source_id, "locator": locator, "label": label,
    }
    return execute(
        token, "add_evidence", key, arguments,
        lambda conn: {"reference": evidence.add_reference(
            conn, semantic_object_id, source_type, source_id, locator, label, commit=False
        )},
    )


def create_fact(
    token: str,
    subject_id: int,
    predicate: str,
    object_id: int,
    valid_from: str,
    valid_to: str | None,
    source: str | None,
    key: str,
) -> dict[str, Any]:
    predicate = _required(predicate, "predicate", 200)
    valid_from = _required(valid_from, "valid_from", 40)
    if valid_to is not None:
        valid_to = _required(valid_to, "valid_to", 40)
    if source is not None:
        source = _required(source, "source", 500)
    arguments = {
        "subject_id": subject_id, "predicate": predicate, "object_id": object_id,
        "valid_from": valid_from, "valid_to": valid_to, "source": source,
    }
    return execute(
        token, "create_fact", key, arguments,
        lambda conn: {
            "id": graph.add_fact(
                conn, subject_id, predicate, object_id, valid_from, valid_to, source, commit=False
            )
        },
    )


def correct_fact(token: str, fact_id: int, new_object_id: int, note: str, key: str) -> dict[str, Any]:
    if fact_id < 1 or new_object_id < 1 or not isinstance(note, str) or len(note) > 500:
        raise ValueError("Fact IDs must be positive and note at most 500 characters")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        corrected_id = graph.correct_fact(conn, fact_id, new_object_id, note, commit=False)
        retracted = reason.retract_derived(
            conn, fact_id, reason=f"premise #{fact_id} superseded", commit=False
        )
        return {"original_fact_id": fact_id, "corrected_fact_id": corrected_id, "retracted": retracted}

    return execute(token, "correct_fact", key,
                   {"fact_id": fact_id, "new_object_id": new_object_id, "note": note}, apply)


def resolve_conflict(
    token: str, subject_id: int, predicate: str, object_id: int, valid_from: str,
    valid_to: str | None, source: str | None, resolution: str, note: str, key: str,
) -> dict[str, Any]:
    if subject_id < 1 or object_id < 1:
        raise ValueError("Fact IDs must be positive")
    predicate = _required(predicate, "predicate", 200)
    valid_from = _required(valid_from, "valid_from", 40)
    if valid_to is not None:
        valid_to = _required(valid_to, "valid_to", 40)
    if source is not None:
        source = _required(source, "source", 500)
    if not isinstance(note, str) or len(note) > 500:
        raise ValueError("note must be at most 500 characters")
    arguments = {
        "subject_id": subject_id, "predicate": predicate, "object_id": object_id,
        "valid_from": valid_from, "valid_to": valid_to, "source": source,
        "resolution": resolution, "note": note,
    }

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        fact = {
            "subject_id": subject_id, "predicate": predicate, "object_id": object_id,
            "valid_from": valid_from, "valid_to": valid_to, "source": source,
        }
        result = conflict.resolve(conn, fact, resolution, note, commit=False)
        if result["new_fact_id"] is not None:
            ontology_documents.validate_runtime_fact(
                conn, predicate, subject_id, object_id, valid_from, valid_to,
                exclude_fact_id=result["new_fact_id"],
            )
        retracted = 0
        if resolution == "close":
            for old_id in result["conflicts"]:
                retracted += reason.retract_derived(
                    conn, old_id, reason=f"premise #{old_id} superseded", commit=False
                )
        return {**result, "retracted": retracted}

    return execute(token, "resolve_conflict", key, arguments, apply)


def rollback_fact_correction(
    token: str, original_actor_id: int, original_key: str, key: str,
) -> dict[str, Any]:
    original_key = _required(original_key, "original_key", 200)
    if original_actor_id < 1:
        raise ValueError("original_actor_id must be positive")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        record = conn.execute(
            "SELECT * FROM mcp_fact_corrections WHERE actor_user_id=? AND idempotency_key=?",
            (original_actor_id, original_key),
        ).fetchone()
        if record is None:
            raise ValueError("No reversible fact correction found for this operation")
        if record["reverted_at"]:
            raise ValueError("Fact correction has already been rolled back")
        original = conn.execute("SELECT * FROM facts WHERE id=?", (record["original_fact_id"],)).fetchone()
        corrected = conn.execute("SELECT * FROM facts WHERE id=?", (record["corrected_fact_id"],)).fetchone()
        if (
            original is None or corrected is None
            or _row_digest(original) != record["original_sha256"]
            or _row_digest(corrected) != record["corrected_sha256"]
        ):
            raise ValueError("Fact changed since correction; rollback refused")
        new_id = graph.correct_fact(
            conn, corrected["id"], original["object_id"], "MCP compensation", commit=False
        )
        retracted = reason.retract_derived(
            conn, corrected["id"], reason=f"premise #{corrected['id']} compensated", commit=False
        )
        conn.execute(
            "UPDATE mcp_fact_corrections SET reverted_at=? "
            "WHERE actor_user_id=? AND idempotency_key=?",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), original_actor_id, original_key),
        )
        return {"corrected_fact_id": corrected["id"], "compensating_fact_id": new_id, "retracted": retracted}

    return execute(
        token, "rollback_fact_correction", key,
        {"original_actor_id": original_actor_id, "original_key": original_key},
        apply, required_role="admin",
    )


def rollback_created_fact(
    token: str, original_actor_id: int, original_key: str, key: str,
) -> dict[str, Any]:
    original_key = _required(original_key, "original_key", 200)
    if original_actor_id < 1:
        raise ValueError("original_actor_id must be positive")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        record = conn.execute(
            "SELECT fact_id, original_sha256, reverted_at FROM mcp_fact_compensations "
            "WHERE actor_user_id=? AND idempotency_key=?",
            (original_actor_id, original_key),
        ).fetchone()
        if record is None:
            raise ValueError("No reversible fact creation found for this operation")
        if record["reverted_at"]:
            raise ValueError("Fact creation has already been rolled back")
        fact_id = record["fact_id"]
        fact = conn.execute("SELECT * FROM facts WHERE id=?", (fact_id,)).fetchone()
        if fact is None or _row_digest(fact) != record["original_sha256"]:
            raise ValueError("Fact changed since creation; rollback refused")
        dependencies = conn.execute(
            "SELECT 1 FROM facts WHERE superseded_by=? OR "
            "(',' || replace(COALESCE(derived_from, ''), ' ', '') || ',') LIKE ? LIMIT 1",
            (fact_id, f"%,{fact_id},%"),
        ).fetchone()
        if dependencies or conn.execute(
            "SELECT 1 FROM fact_attributes WHERE fact_id=? LIMIT 1", (fact_id,)
        ).fetchone() or conn.execute(
            "SELECT 1 FROM semantic_evidence_refs WHERE source_type='fact' AND source_id=? LIMIT 1",
            (str(fact_id),),
        ).fetchone() or conn.execute(
            "SELECT 1 FROM conflicts WHERE fact_old=? OR fact_new=? LIMIT 1",
            (fact_id, fact_id),
        ).fetchone() or conn.execute(
            "SELECT 1 FROM axiom_violations WHERE fact_id=? LIMIT 1", (fact_id,)
        ).fetchone():
            raise ValueError("Fact has dependent data; rollback refused")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE facts SET status='retracted', recorded_to=?, retracted_because=? WHERE id=?",
            (now, "MCP compensation", fact_id),
        )
        conn.execute(
            "UPDATE mcp_fact_compensations SET reverted_at=? "
            "WHERE actor_user_id=? AND idempotency_key=?",
            (now, original_actor_id, original_key),
        )
        return {"fact_id": fact_id, "status": "retracted"}

    return execute(
        token, "rollback_created_fact", key,
        {"original_actor_id": original_actor_id, "original_key": original_key},
        apply, required_role="admin",
    )


def _row_digest(row: sqlite3.Row) -> str:
    value = json.dumps(dict(row), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _chunks_digest(conn: sqlite3.Connection, document_id: int) -> str:
    digest = hashlib.sha256()
    for row in conn.execute(
        "SELECT id, document_id, seq, content, vector_indexed FROM chunks WHERE document_id=? ORDER BY id",
        (document_id,),
    ):
        digest.update(_row_digest(row).encode("ascii"))
    return digest.hexdigest()


def save_ontology_draft(
    token: str,
    document_id: str,
    expected_version: int,
    document: dict[str, Any],
    key: str,
) -> dict[str, Any]:
    document_id = _required(document_id, "document_id", 100)
    if len(json.dumps(document, ensure_ascii=False).encode("utf-8")) > 256_000:
        raise ValueError("ontology document exceeds 256000 bytes")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        existing = ontology_documents.get_document(conn, document_id)
        if existing is None:
            raise ValueError("Ontology document does not exist")
        if existing["version"] != expected_version:
            raise ValueError("Ontology draft version changed")
        _validate_ontology_draft(conn, document)
        updated = ontology_documents.update_document(conn, document_id, document, commit=False)
        if updated is None:
            raise ValueError("Ontology document does not exist")
        return {"document_id": document_id, "draft_version": updated["version"]}

    return execute(
        token, "save_ontology_draft", key,
        {"document_id": document_id, "expected_version": expected_version, "document": document},
        apply,
    )


def create_ontology_document(token: str, document: dict[str, Any], key: str) -> dict[str, Any]:
    if len(json.dumps(document, ensure_ascii=False).encode("utf-8")) > 256_000:
        raise ValueError("ontology document exceeds 256000 bytes")

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        _validate_ontology_draft(conn, document)
        created = ontology_documents.create_document(conn, document, commit=False)
        return {"document_id": created["id"], "draft_version": created["version"]}

    return execute(token, "create_ontology_document", key, {"document": document}, apply)


def create_ontology_candidate(
    token: str, document_id: str, expected_draft_version: int, key: str,
) -> dict[str, Any]:
    document_id = _required(document_id, "document_id", 100)

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        document = ontology_documents.get_document(conn, document_id)
        if document is None:
            raise ValueError("Ontology document does not exist")
        if document["version"] != expected_draft_version:
            raise ValueError("Ontology draft version changed")
        candidate = ontology_versions.create_candidate(conn, document_id, commit=False)
        return {"candidate_id": candidate["id"], "draft_version": candidate["draft_version"]}

    return execute(
        token, "create_ontology_candidate", key,
        {"document_id": document_id, "expected_draft_version": expected_draft_version}, apply,
    )


def publish_ontology_candidate(token: str, candidate_id: str, key: str) -> dict[str, Any]:
    candidate_id = _required(candidate_id, "candidate_id", 100)

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        candidate = ontology_versions.get_version(conn, candidate_id)
        if candidate is None:
            raise ValueError("Candidate version does not exist")
        evidence = candidate["snapshot"].get("sourceEvidence")
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("Automatic publication requires sourceEvidence")
        report = ontology_versions.evaluate_candidate(conn, candidate_id, commit=False)
        if not report["passed"]:
            raise ValueError(f"Candidate evaluation failed: {report['validation_errors']}")
        version = ontology_versions.decide_candidate(
            conn, candidate_id, "accept", "Automatically published via MCP", commit=False
        )
        return {"candidate_id": version["id"], "document_id": version["document_id"]}

    return execute(
        token, "publish_ontology_candidate", key, {"candidate_id": candidate_id},
        apply, required_role="admin",
    )


def evaluate_ontology_candidate(token: str, candidate_id: str, key: str) -> dict[str, Any]:
    candidate_id = _required(candidate_id, "candidate_id", 100)
    return execute(
        token, "evaluate_ontology_candidate", key, {"candidate_id": candidate_id},
        lambda conn: {"report": ontology_versions.evaluate_candidate(conn, candidate_id, commit=False)},
    )


def activate_ontology_version(
    token: str, document_id: str, version_id: str, expected_active_version_id: str, key: str,
) -> dict[str, Any]:
    document_id = _required(document_id, "document_id", 100)
    version_id = _required(version_id, "version_id", 100)
    expected_active_version_id = _required(expected_active_version_id, "expected_active_version_id", 100)

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        active = ontology_versions.get_active_version(conn, document_id)
        if active is None or active["id"] != expected_active_version_id:
            raise ValueError("Active ontology version changed")
        version = ontology_versions.activate_accepted_version(conn, document_id, version_id, commit=False)
        return {"document_id": document_id, "active_version_id": version["id"]}

    return execute(
        token, "activate_ontology_version", key,
        {"document_id": document_id, "version_id": version_id,
         "expected_active_version_id": expected_active_version_id},
        apply, required_role="admin",
    )


def _validate_ontology_draft(conn: sqlite3.Connection, document: dict[str, Any]) -> None:
    errors = ontology_documents.validate_document(document)
    if errors:
        raise ValueError(f"Ontology validation failed: {errors[0]}")
    if not isinstance(document.get("sourceEvidence"), list) or not document["sourceEvidence"]:
        raise ValueError("Ontology draft requires sourceEvidence")
    errors = ontology_suggestions.validate_evidence(conn, document)
    if errors:
        raise ValueError(f"Ontology evidence validation failed: {errors[0]}")


def _required(value: str, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{label} must contain 1 to {maximum} characters")
    return value.strip()
