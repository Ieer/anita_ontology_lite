"""Persistent ontology design documents, separate from instance type inference."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any


CARDINALITIES = {"one-to-one", "one-to-many", "many-to-one", "many-to-many"}
PROPERTY_TYPES = {"string", "integer", "decimal", "double", "date", "datetime", "boolean", "enum"}


def validate_document(document: Any) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    if not isinstance(document, dict):
        return [{"path": "$", "message": "Ontology document must be an object."}]

    if not isinstance(document.get("name"), str) or not document["name"].strip():
        errors.append({"path": "name", "message": "Ontology name is required."})

    entity_types = document.get("entityTypes")
    if not isinstance(entity_types, list):
        errors.append({"path": "entityTypes", "message": "Entity types must be a list."})
        entity_types = []

    entity_ids: set[str] = set()
    entity_names: set[str] = set()
    for index, entity in enumerate(entity_types):
        path = f"entityTypes[{index}]"
        if not isinstance(entity, dict):
            errors.append({"path": path, "message": "Entity type must be an object."})
            continue
        entity_id = entity.get("id")
        if not isinstance(entity_id, str) or not entity_id.strip():
            errors.append({"path": f"{path}.id", "message": "Entity type ID is required."})
        elif entity_id in entity_ids:
            errors.append({"path": f"{path}.id", "message": f"Duplicate entity type ID: {entity_id}."})
        else:
            entity_ids.add(entity_id)
        if not isinstance(entity.get("name"), str) or not entity["name"].strip():
            errors.append({"path": f"{path}.name", "message": "Entity type name is required."})
        else:
            normalized_name = entity["name"].strip().casefold()
            if normalized_name in entity_names:
                errors.append({"path": f"{path}.name", "message": f"Duplicate entity type name: {entity['name']}."})
            entity_names.add(normalized_name)

        properties = entity.get("properties", [])
        if not isinstance(properties, list):
            errors.append({"path": f"{path}.properties", "message": "Properties must be a list."})
            continue
        property_names: set[str] = set()
        for property_index, prop in enumerate(properties):
            property_path = f"{path}.properties[{property_index}]"
            if not isinstance(prop, dict):
                errors.append({"path": property_path, "message": "Property must be an object."})
                continue
            property_name = prop.get("name")
            if not isinstance(property_name, str) or not property_name.strip():
                errors.append({"path": f"{property_path}.name", "message": "Property name is required."})
            elif property_name in property_names:
                errors.append({"path": f"{property_path}.name", "message": f"Duplicate property name: {property_name}."})
            else:
                property_names.add(property_name)
            if prop.get("type") not in PROPERTY_TYPES:
                errors.append({"path": f"{property_path}.type", "message": "Unsupported property type."})

    relationships = document.get("relationships", [])
    if not isinstance(relationships, list):
        errors.append({"path": "relationships", "message": "Relationships must be a list."})
        relationships = []

    relationship_ids: set[str] = set()
    relationship_names: set[str] = set()
    for index, relationship in enumerate(relationships):
        path = f"relationships[{index}]"
        if not isinstance(relationship, dict):
            errors.append({"path": path, "message": "Relationship must be an object."})
            continue
        relationship_id = relationship.get("id")
        if not isinstance(relationship_id, str) or not relationship_id.strip():
            errors.append({"path": f"{path}.id", "message": "Relationship ID is required."})
        elif relationship_id in relationship_ids:
            errors.append({"path": f"{path}.id", "message": f"Duplicate relationship ID: {relationship_id}."})
        else:
            relationship_ids.add(relationship_id)
        if not isinstance(relationship.get("name"), str) or not relationship["name"].strip():
            errors.append({"path": f"{path}.name", "message": "Relationship name is required."})
        else:
            normalized_name = relationship["name"].strip().casefold()
            if normalized_name in relationship_names:
                errors.append({
                    "path": f"{path}.name",
                    "message": f"Duplicate relationship name: {relationship['name']}.",
                })
            relationship_names.add(normalized_name)
        for endpoint in ("from", "to"):
            if relationship.get(endpoint) not in entity_ids:
                errors.append({"path": f"{path}.{endpoint}", "message": f"Relationship {endpoint} must reference an entity type."})
        if relationship.get("cardinality") not in CARDINALITIES:
            errors.append({"path": f"{path}.cardinality", "message": "Unsupported relationship cardinality."})

    return errors


def register_runtime_entity_type(conn: sqlite3.Connection, type_name: str) -> None:
    """Keep instance types and the runtime type vocabulary in sync."""
    type_name = type_name.strip()
    if not type_name:
        raise ValueError("实体类型不能为空")
    conn.execute("INSERT OR IGNORE INTO types(name) VALUES (?)", (type_name,))


def validate_runtime_fact(
    conn: sqlite3.Connection,
    predicate: str,
    subject_id: int,
    object_id: int,
    valid_from: str,
    valid_to: str | None,
    *,
    exclude_fact_id: int | None = None,
    check_cardinality: bool = True,
) -> None:
    documents = _active_runtime_documents(conn)
    if not documents:
        return
    error = _runtime_fact_error(
        conn,
        documents,
        predicate,
        subject_id,
        object_id,
        valid_from,
        valid_to,
        exclude_fact_id=exclude_fact_id,
        check_cardinality=check_cardinality,
    )
    if error:
        raise ValueError(error)


def validate_runtime_transition(
    conn: sqlite3.Connection,
    document_id: str,
    candidate: dict[str, Any],
) -> list[dict[str, str]]:
    """Prevent publishing a schema revision that invalidates its existing graph data."""
    active = conn.execute(
        "SELECT v.snapshot_json FROM ontology_active_versions a "
        "JOIN ontology_versions v ON v.id=a.version_id WHERE a.document_id=?",
        (document_id,),
    ).fetchone()
    previous = json.loads(active["snapshot_json"]) if active else None
    errors: list[dict[str, str]] = []
    if previous:
        old_types = {
            item["id"]: item["name"]
            for item in previous.get("entityTypes", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("name"), str)
        }
        new_types = {
            item["id"]: item["name"]
            for item in candidate.get("entityTypes", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("name"), str)
        }
        for type_id, old_name in old_types.items():
            if new_types.get(type_id) == old_name:
                continue
            used = conn.execute("SELECT COUNT(*) FROM entities WHERE type=?", (old_name,)).fetchone()[0]
            if used:
                errors.append({
                    "path": f"entityTypes[{type_id}].name",
                    "message": f"Type {old_name!r} is used by {used} entities; migrate those entities before renaming or removing it.",
                })

    candidate_relation_names = {
        item["name"]
        for item in candidate.get("relationships", [])
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    relevant_names = set(candidate_relation_names)
    if previous:
        relevant_names.update(
            item["name"]
            for item in previous.get("relationships", [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        )

    active_documents = []
    for row in conn.execute(
        "SELECT a.document_id, v.snapshot_json FROM ontology_active_versions a "
        "JOIN ontology_versions v ON v.id=a.version_id ORDER BY a.document_id"
    ):
        if row["document_id"] != document_id:
            active_documents.append(json.loads(row["snapshot_json"]))
    active_documents.append(candidate)

    for predicate in sorted(relevant_names):
        facts = conn.execute(
            "SELECT id, subject_id, object_id, valid_from, valid_to FROM facts "
            "WHERE predicate=? AND status='active' ORDER BY id",
            (predicate,),
        ).fetchall()
        if predicate not in candidate_relation_names:
            if facts:
                errors.append({
                    "path": f"relationships[{predicate}]",
                    "message": f"Relationship {predicate!r} is used by {len(facts)} active facts; remove or migrate those facts first.",
                })
            continue
        for fact in facts:
            error = _runtime_fact_error(
                conn,
                active_documents,
                predicate,
                int(fact["subject_id"]),
                int(fact["object_id"]),
                fact["valid_from"],
                fact["valid_to"],
                exclude_fact_id=int(fact["id"]),
                check_cardinality=True,
            )
            if error:
                errors.append({"path": f"facts[{fact['id']}]", "message": error})
    return errors


def _active_runtime_documents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT v.snapshot_json FROM ontology_active_versions a "
        "JOIN ontology_versions v ON v.id=a.version_id "
        "WHERE v.status='accepted' ORDER BY a.document_id"
    ).fetchall()
    return [json.loads(row["snapshot_json"]) for row in rows]


def _matches_any_supertype(
    conn: sqlite3.Connection,
    actual_type: str,
    expected_types: set[str],
) -> bool:
    from .ontology import supertypes

    return bool(supertypes(conn, actual_type) & expected_types)


def _runtime_fact_error(
    conn: sqlite3.Connection,
    documents: list[dict[str, Any]],
    predicate: str,
    subject_id: int,
    object_id: int,
    valid_from: str,
    valid_to: str | None,
    *,
    exclude_fact_id: int | None,
    check_cardinality: bool,
) -> str | None:
    schemas: dict[str, dict[str, str]] = {}
    for document in documents:
        type_names = {
            entity["id"]: entity["name"]
            for entity in document.get("entityTypes", [])
            if isinstance(entity, dict) and isinstance(entity.get("id"), str) and isinstance(entity.get("name"), str)
        }
        for relationship in document.get("relationships", []):
            if not isinstance(relationship, dict) or relationship.get("name") != predicate:
                continue
            source_type = type_names.get(relationship.get("from"))
            target_type = type_names.get(relationship.get("to"))
            if source_type and target_type:
                schemas[f"{source_type}|{target_type}|{relationship.get('cardinality')}"] = {
                    "from": source_type,
                    "to": target_type,
                    "cardinality": relationship["cardinality"],
                }
    if not schemas:
        return None
    if len(schemas) > 1:
        return f"关系 {predicate!r} 在已发布本体中的定义有歧义"
    schema = next(iter(schemas.values()))
    subject = conn.execute("SELECT type FROM entities WHERE id=?", (subject_id,)).fetchone()
    object_ = conn.execute("SELECT type FROM entities WHERE id=?", (object_id,)).fetchone()
    if subject is None or object_ is None:
        return "事实的主体和客体必须是存在的实体"
    if subject["type"] != schema["from"] and not _matches_any_supertype(conn, subject["type"], {schema["from"]}):
        return f"关系 {predicate!r} 的主体必须属于 {schema['from']} 类型"
    if object_["type"] != schema["to"] and not _matches_any_supertype(conn, object_["type"], {schema["to"]}):
        return f"关系 {predicate!r} 的客体必须属于 {schema['to']} 类型"
    if not check_cardinality or schema["cardinality"] == "many-to-many":
        return None

    existing = conn.execute(
        "SELECT id, subject_id, object_id, valid_from, valid_to FROM facts "
        "WHERE status='active' AND predicate=? AND (? IS NULL OR id<>?)",
        (predicate, exclude_fact_id, exclude_fact_id),
    ).fetchall()
    for fact in existing:
        if int(fact["subject_id"]) == subject_id and int(fact["object_id"]) == object_id:
            continue
        overlaps = (
            (valid_to is None or fact["valid_from"] < valid_to)
            and (fact["valid_to"] is None or fact["valid_to"] > valid_from)
        )
        if not overlaps:
            continue
        same_subject = int(fact["subject_id"]) == subject_id
        same_object = int(fact["object_id"]) == object_id
        cardinality = schema["cardinality"]
        if (cardinality in {"one-to-one", "many-to-one"} and same_subject) or (
            cardinality in {"one-to-one", "one-to-many"} and same_object
        ):
            return f"关系 {predicate!r} 的 {cardinality} 基数与事实 #{fact['id']} 冲突"
    return None


def _prepare_rdf_source(document, rdf_source_xml, rdf_source_document):
    if not rdf_source_xml:
        return None, None
    from . import ontology_rdf

    source_document = rdf_source_document or document
    preserved_xml = ontology_rdf.serialize_document(document, rdf_source_xml, source_document)
    snapshot = json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    return preserved_xml, snapshot


def create_document(
    conn: sqlite3.Connection,
    document: dict[str, Any],
    rdf_source_xml: str | None = None,
    rdf_source_document: dict[str, Any] | None = None,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    document_id = uuid.uuid4().hex
    name = str(document.get("name", "Untitled ontology")).strip() or "Untitled ontology"
    source_xml, source_snapshot = _prepare_rdf_source(document, rdf_source_xml, rdf_source_document)
    conn.execute(
        "INSERT INTO ontology_documents(id, name, document_json, rdf_source_xml, rdf_source_document_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            document_id,
            name,
            json.dumps(document, ensure_ascii=False, separators=(",", ":")),
            source_xml,
            source_snapshot,
        ),
    )
    if commit:
        conn.commit()
    return get_document(conn, document_id)  # type: ignore[return-value]


def list_documents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, name, version, created_at, updated_at FROM ontology_documents ORDER BY updated_at DESC, name"
    ).fetchall()
    return [dict(row) for row in rows]


def get_document(conn: sqlite3.Connection, document_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, name, document_json, rdf_source_xml, rdf_source_document_json, version, created_at, updated_at "
        "FROM ontology_documents WHERE id = ?",
        (document_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "document": json.loads(row["document_json"]),
        "rdf_source_xml": row["rdf_source_xml"],
        "rdf_source_document": json.loads(row["rdf_source_document_json"])
        if row["rdf_source_document_json"]
        else None,
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def update_document(
    conn: sqlite3.Connection,
    document_id: str,
    document: dict[str, Any],
    rdf_source_xml: str | None = None,
    rdf_source_document: dict[str, Any] | None = None,
    *,
    commit: bool = True,
) -> dict[str, Any] | None:
    name = str(document.get("name", "Untitled ontology")).strip() or "Untitled ontology"
    if rdf_source_xml is None:
        existing = conn.execute(
            "SELECT rdf_source_xml, rdf_source_document_json FROM ontology_documents WHERE id = ?",
            (document_id,),
        ).fetchone()
        if existing is not None and existing["rdf_source_xml"]:
            rdf_source_xml = existing["rdf_source_xml"]
            rdf_source_document = (
                json.loads(existing["rdf_source_document_json"])
                if existing["rdf_source_document_json"]
                else document
            )
    source_xml, source_snapshot = _prepare_rdf_source(document, rdf_source_xml, rdf_source_document)
    cursor = conn.execute(
        "UPDATE ontology_documents SET name = ?, document_json = ?, rdf_source_xml = ?, "
        "rdf_source_document_json = ?, version = version + 1, "
        "updated_at = datetime('now') WHERE id = ?",
        (
            name,
            json.dumps(document, ensure_ascii=False, separators=(",", ":")),
            source_xml,
            source_snapshot,
            document_id,
        ),
    )
    if commit:
        conn.commit()
    if cursor.rowcount == 0:
        return None
    return get_document(conn, document_id)


def delete_document(conn: sqlite3.Connection, document_id: str) -> bool:
    cursor = conn.execute("DELETE FROM ontology_documents WHERE id = ?", (document_id,))
    conn.commit()
    return cursor.rowcount > 0