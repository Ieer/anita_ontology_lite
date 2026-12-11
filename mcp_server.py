"""MCP 服务器：暴露知识底座查询与受控写入工具。

外部 Agent 可通过 MCP 协议查询知识图谱；写入要求已授权的用户会话。

运行（stdio，供 MCP 客户端 spawn）：
    python mcp_server.py

查询工具：
    search_documents        混合检索（FTS5 + 向量 + RRF）
    list_entities           列出实体
    get_entity_types        实体类型 + 推断超类
    get_graph               图谱（节点+边，可选 as_of）
    detect_axiom_violations 公理违反检测
    browse_semantics        按需发现术语、映射、关系与约束
    resolve_semantics       解析提及并返回关联语义对象
"""

import argparse
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Literal

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, BaseModel
import anyio
import uvicorn

from app import conflict, db, evidence, graph, local_data, mcp_api, mcp_maintenance, mcp_mounts, mcp_writes, ontology, ontosql, rbac, reason, search, semantic_tools, trajectory


def search_documents(query: str, k: int = 5) -> list[dict]:
    """混合检索（FTS5 + 向量 + RRF），返回相关分块（带来源文档与融合分）。"""
    conn = db.init_db()
    try:
        return search.hybrid_search(conn, query, k)
    finally:
        conn.close()


def list_entities() -> list[dict]:
    """列出所有实体（id / name / type）。"""
    conn = db.init_db()
    try:
        return [dict(r) for r in graph.list_entities(conn)]
    finally:
        conn.close()


def get_entity_types(entity_id: int) -> list[str]:
    """实体的声明类型 + 沿类型层级推断出的超类。"""
    conn = db.init_db()
    try:
        return sorted(ontology.infer_entity_types(conn, entity_id))
    finally:
        conn.close()


def get_graph(as_of: str | None = None) -> dict:
    """知识图谱：节点 + 边（可选按真实世界时间 as_of 过滤）。"""
    conn = db.init_db()
    try:
        nodes = [
            {"id": r["id"], "name": r["name"], "type": r["type"]}
            for r in graph.list_entities(conn)
        ]
        edges = [
            {
                "id": f["id"],
                "subject_id": f["subject_id"],
                "predicate": f["predicate"],
                "object_id": f["object_id"],
                "derived": f["derived"],
            }
            for f in graph.active_facts(conn, as_of=as_of)
        ]
        return {"nodes": nodes, "edges": edges}
    finally:
        conn.close()


def detect_axiom_violations() -> list[dict]:
    """检测公理违反（自环 / 反对称 / 传递环）。"""
    conn = db.init_db()
    try:
        return reason.detect_axiom_violations(conn)
    finally:
        conn.close()


def browse_semantics(
    query: str,
    kind: Literal["term", "mapping", "relation", "constraint", "all"] = "all",
    limit: int = semantic_tools.MAX_RESULTS,
    task_id: str | None = None,
) -> dict:
    """按需发现最多 6 个术语、字段映射、关系或运行时约束；task_id 用于选择性记录摘要。"""
    conn = db.init_db()
    try:
        try:
            result = semantic_tools.browse_semantics(conn, query, kind, limit)
        except ValueError:
            if task_id:
                _record_trajectory(conn, task_id, "browse_semantics", "error", query=query)
            raise
        if task_id:
            _record_trajectory(
                conn,
                task_id,
                "browse_semantics",
                "success" if result["results"] else "not_found",
                query=query,
                result_count=len(result["results"]),
                semantic_object_ids=[item["id"] for item in result["results"]],
            )
        return result
    finally:
        conn.close()


def resolve_semantics(
    mentions: list[str],
    context: str = "",
    as_of: str | None = None,
    believed_at: str | None = None,
    task_id: str | None = None,
) -> dict:
    """解析最多 5 个提及；同分歧义会返回候选而不会猜选；task_id 用于选择性记录摘要。"""
    conn = db.init_db()
    try:
        try:
            result = semantic_tools.resolve_semantics(conn, mentions, context, as_of, believed_at)
        except ValueError:
            if task_id:
                _record_trajectory(conn, task_id, "resolve_semantics", "error", query=" ".join(mentions) if isinstance(mentions, list) else "", context=context)
            raise
        for item in result["results"]:
            resolved = item.get("resolved")
            item["evidence"] = evidence.list_references(conn, resolved["id"]) if resolved else []
            if task_id:
                outcome = item["status"] if item["status"] in {"not_found", "ambiguous"} else "success"
                _record_trajectory(
                    conn,
                    task_id,
                    "resolve_semantics",
                    outcome,
                    query=item["mention"],
                    context=context,
                    result_count=len(item["candidates"]) if item["candidates"] else int(resolved is not None),
                    semantic_object_ids=[candidate["id"] for candidate in item["candidates"]] if item["candidates"] else ([resolved["id"]] if resolved else []),
                    evidence_ref_ids=[reference["id"] for reference in item["evidence"]],
                )
        return result
    finally:
        conn.close()


def _record_trajectory(conn, task_id, tool_name, outcome, **kwargs):
    trajectory.record_event(conn, task_id, tool_name, outcome, **kwargs)


class SessionTokenVerifier:
    def __init__(self, *, viewer_only: bool = False) -> None:
        self.viewer_only = viewer_only

    async def verify_token(self, token: str) -> AccessToken | None:
        return await anyio.to_thread.run_sync(self._verify, token)

    def _verify(self, token: str) -> AccessToken | None:
        uri = Path(db.DB_PATH).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            user = rbac.ontology_hub_token_user(conn, token) if self.viewer_only else None
            if user is None:
                user = rbac.session_user(conn, token)
        finally:
            conn.close()
        if not user or user["must_change_password"] or not rbac.has_role(user, "viewer"):
            return None
        if self.viewer_only and user["role"] != "viewer":
            return None
        principal = str(user["id"])
        return AccessToken(token=token, client_id=principal, subject=principal, scopes=[])


ONTOLOGY_HUB_READ_TOOLS = frozenset({
    "browse_semantics", "resolve_semantics", "search_documents", "query_entities", "query_facts",
})


class OntologyHubReadServer(MCPServer):
    def add_tool(self, fn: Callable[..., Any], name: str | None = None, *args: Any, **kwargs: Any) -> None:
        if (name or fn.__name__) in ONTOLOGY_HUB_READ_TOOLS:
            super().add_tool(fn, name, *args, **kwargs)


class WriteResult(BaseModel):
    id: int
    replayed: bool


class UserWriteResult(BaseModel):
    id: int
    username: str
    role: str
    replayed: bool


class MountWriteResult(BaseModel):
    status: str
    affected: int
    replayed: bool


class MountResult(BaseModel):
    name: str
    replayed: bool


class MappingResult(BaseModel):
    mount_name: str
    table: str
    column: str
    kind: str
    replayed: bool


class FactRollbackResult(BaseModel):
    fact_id: int
    status: str
    replayed: bool


class EntityRollbackResult(BaseModel):
    entity_id: int
    status: str
    replayed: bool


class DocumentRollbackResult(BaseModel):
    document_id: int
    status: str
    replayed: bool


class FactCorrectionResult(BaseModel):
    original_fact_id: int
    corrected_fact_id: int
    retracted: int
    replayed: bool


class EvidenceWriteResult(BaseModel):
    reference: dict[str, Any]
    replayed: bool


class ConflictResult(BaseModel):
    resolution: str
    new_fact_id: int | None
    conflicts: list[int]
    retracted: int
    replayed: bool


class ConflictPreview(BaseModel):
    conflicts: list[dict[str, Any]]
    has_more: bool


class FactCorrectionRollbackResult(BaseModel):
    corrected_fact_id: int
    compensating_fact_id: int
    retracted: int
    replayed: bool


class MaintenanceJob(BaseModel):
    id: str
    kind: str
    status: str
    result: dict[str, Any]
    error: str
    replayed: bool = False


class OntologyDraftResult(BaseModel):
    document_id: str
    draft_version: int
    replayed: bool


class OntologyCandidateResult(BaseModel):
    candidate_id: str
    draft_version: int
    replayed: bool


class OntologyPublishResult(BaseModel):
    candidate_id: str
    document_id: str
    replayed: bool


class OntologyEvaluationResult(BaseModel):
    report: dict[str, Any]
    replayed: bool


class OntologyActivationResult(BaseModel):
    document_id: str
    active_version_id: str
    replayed: bool


class OntologyDocumentResult(BaseModel):
    id: str
    name: str
    version: int
    document: dict[str, Any]


class OntologyDocumentPage(BaseModel):
    documents: list[dict[str, Any]]
    next_cursor: str | None


class GraphPage(BaseModel):
    items: list[dict[str, Any]]
    next_cursor: int | None


class OperationPage(BaseModel):
    operations: list[dict[str, Any]]
    next_cursor: int | None


def _read_ontology_document(document_id: str) -> OntologyDocumentResult:
    conn = db.init_db()
    try:
        row = conn.execute(
            "SELECT id, name, version, document_json FROM ontology_documents WHERE id=?",
            (document_id,),
        ).fetchone()
        if row is None:
            raise ResourceError("Ontology document does not exist")
        if len(row["document_json"].encode("utf-8")) > 256_000:
            raise ResourceError("Ontology document exceeds the response limit")
        return OntologyDocumentResult(
            id=row["id"], name=row["name"], version=row["version"],
            document=json.loads(row["document_json"]),
        )
    finally:
        conn.close()


def create_server(*, http: bool = False, ontology_hub_readonly: bool = False) -> MCPServer:
    if ontology_hub_readonly and not http:
        raise ValueError("The Ontology Hub read-only profile requires authenticated HTTP")
    if http:
        server_type = OntologyHubReadServer if ontology_hub_readonly else MCPServer
        server = server_type(
            "utopia-lite",
            auth=AuthSettings(
                issuer_url=AnyHttpUrl("http://127.0.0.1"),
                resource_server_url=None,
            ),
            token_verifier=SessionTokenVerifier(viewer_only=ontology_hub_readonly),
        )
    else:
        server = MCPServer("utopia-lite")
    for tool in (
        search_documents,
        list_entities,
        get_entity_types,
        get_graph,
        detect_axiom_violations,
    ):
        server.tool()(tool)

    def credential() -> str:
        if http:
            access_token = get_access_token()
            return access_token.token if access_token is not None else ""
        return os.environ.get("UTOPIA_MCP_STDIO_TOKEN", "")

    def require_trajectory_writer() -> None:
        if ontology_hub_readonly:
            raise ToolError("Trajectory recording is disabled in the Ontology Hub read-only profile")
        token = credential()
        conn = db.init_db()
        try:
            user = rbac.session_user(conn, token) if token else None
            if not user or user["must_change_password"] or not rbac.has_role(user, "editor"):
                raise ToolError("A valid editor session is required for trajectory recording")
        finally:
            conn.close()

    def require_admin(conn: sqlite3.Connection) -> None:
        token = credential()
        user = rbac.session_user(conn, token) if token else None
        if not user or user["must_change_password"] or not rbac.has_role(user, "admin"):
            raise ToolError("A valid admin session is required")

    @server.tool()
    def list_mounted(cursor: str = "", limit: int = 50) -> dict[str, Any]:
        """List mounted database metadata without exposing filesystem paths."""
        if len(cursor) > 80 or not 1 <= limit <= 100:
            raise ToolError("cursor must be at most 80 characters and limit must be 1 to 100")
        conn = db.init_db()
        try:
            rows = conn.execute(
                "SELECT m.name, COALESCE(s.source_kind, 'path') AS source_kind, "
                "COALESCE(s.source_filename, '') AS source_filename, "
                "COALESCE(s.source_sha256, '') AS source_sha256 FROM mounted_dbs m "
                "LEFT JOIN mounted_source_metadata s ON s.mount_name=m.name "
                "WHERE m.name > ? ORDER BY m.name LIMIT ?", (cursor, limit + 1),
            ).fetchall()
            return {"items": [dict(row) for row in rows[:limit]],
                    "next_cursor": rows[limit - 1]["name"] if len(rows) > limit else None}
        finally:
            conn.close()

    @server.tool()
    def mount_database(name: str, path: str, idempotency_key: str) -> MountResult:
        """Mount an allowed local SQLite file; requires admin."""
        try:
            return MountResult(**mcp_writes.mount_database(credential(), name, path, idempotency_key))
        except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def query_mounted_sql(mount_name: str, sql: str, limit: int = 100) -> dict[str, Any]:
        """Execute a bounded read-only SQL query against a mounted source; requires admin."""
        if not 1 <= limit <= 500:
            raise ToolError("limit must be 1 to 500")
        conn = db.init_db()
        try:
            require_admin(conn)
            path = ontosql.mounted_source_path(conn, mount_name)
            result = local_data.execute_readonly(path, sql, row_limit=limit + 1)
            result["has_more"] = len(result["rows"]) > limit
            result["rows"] = result["rows"][:limit]
            return result
        except (ValueError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error
        finally:
            conn.close()

    @server.tool()
    def get_mounted_schema(mount_name: str) -> list[dict[str, Any]]:
        """Inspect the schema of an allowed mounted SQLite source."""
        conn = db.init_db()
        try:
            path = ontosql.mounted_source_path(conn, mount_name)
            return local_data.sqlite_schema(path)
        except (ValueError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error
        finally:
            conn.close()

    @server.tool()
    def preview_mounted_materialization(mount_name: str) -> dict[str, Any]:
        """Preview materialization and obtain source and mapping hashes."""
        conn = db.init_db()
        try:
            return ontosql.preview_materialization(conn, mount_name)
        except (ValueError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error
        finally:
            conn.close()

    @server.tool()
    def materialize_mounted(
        mount_name: str, source_sha256: str, mapping_sha256: str, confirmed: bool, idempotency_key: str,
    ) -> dict[str, Any]:
        """Materialize a confirmed, unchanged preview atomically; requires admin."""
        try:
            return mcp_writes.materialize_mounted(
                credential(), mount_name, source_sha256, mapping_sha256, confirmed, idempotency_key,
            )
        except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def write_mounted_sql(mount_name: str, sql: str, idempotency_key: str) -> MountWriteResult:
        """Execute one mounted SQLite write once; requires admin and UTOPIA_ENABLE_MOUNT_WRITES=1."""
        try:
            return MountWriteResult(**mcp_mounts.write_sql(credential(), mount_name, sql, idempotency_key))
        except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def rollback_mounted_sql(
        original_actor_id: int, original_key: str, idempotency_key: str,
    ) -> MountWriteResult:
        """Undo a journaled mounted write, rejecting conflicts with later writes; requires admin."""
        try:
            return MountWriteResult(**mcp_mounts.rollback_sql(
                credential(), original_actor_id, original_key, idempotency_key,
            ))
        except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def map_mounted_table(
        mount_name: str, table: str, entity_type: str, name_col: str, idempotency_key: str,
        key_col: str = "",
    ) -> MappingResult:
        """Map a mounted table to an entity type; requires admin."""
        try:
            return MappingResult(**mcp_writes.map_mounted_table(
                credential(), mount_name, table, entity_type, name_col, key_col, idempotency_key,
            ))
        except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def map_mounted_column(
        mount_name: str, table: str, column: str, idempotency_key: str,
        target_type: str = "", predicate: str = "", attr_name: str = "",
    ) -> MappingResult:
        """Map a mounted column to an entity attribute or relation; requires admin."""
        try:
            return MappingResult(**mcp_writes.map_mounted_column(
                credential(), mount_name, table, column, target_type, predicate, attr_name, idempotency_key,
            ))
        except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def rollback_mounted_mapping(
        original_actor_id: int, original_key: str, idempotency_key: str,
    ) -> MappingResult:
        """Restore a mapping if it has no subsequent modifications or materialization; requires admin."""
        try:
            return MappingResult(**mcp_writes.rollback_mounted_mapping(
                credential(), original_actor_id, original_key, idempotency_key,
            ))
        except (ValueError, PermissionError, OSError, sqlite3.Error) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def list_users(cursor: int = 0, limit: int = 50) -> GraphPage:
        """List user IDs, names and roles; requires admin."""
        if cursor < 0 or not 1 <= limit <= 100:
            raise ToolError("cursor must be non-negative and limit must be 1 to 100")
        conn = db.init_db()
        try:
            token = credential()
            user = rbac.session_user(conn, token) if token else None
            if not user or user["must_change_password"] or not rbac.has_role(user, "admin"):
                raise ToolError("A valid admin session is required")
            rows = conn.execute(
                "SELECT id, username, role FROM users WHERE id > ? ORDER BY id LIMIT ?",
                (cursor, limit + 1),
            ).fetchall()
            return GraphPage(
                items=[dict(row) for row in rows[:limit]],
                next_cursor=rows[limit - 1]["id"] if len(rows) > limit else None,
            )
        finally:
            conn.close()

    @server.tool()
    def create_user(
        username: str, password: str, role: Literal["viewer", "editor", "admin", "owner"],
        idempotency_key: str,
    ) -> UserWriteResult:
        """Create a user; requires admin, or owner when creating an owner. Protect tool arguments."""
        try:
            return UserWriteResult(**mcp_writes.create_user(
                credential(), username, password, role, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def list_write_operations(cursor: int = 0, limit: int = 50) -> OperationPage:
        """List audited MCP write operations for rollback discovery; requires admin."""
        if cursor < 0 or not 1 <= limit <= 100:
            raise ToolError("cursor must be non-negative and limit must be 1 to 100")
        conn = db.init_db()
        try:
            token = credential()
            user = rbac.session_user(conn, token) if token else None
            if not user or user["must_change_password"] or not rbac.has_role(user, "admin"):
                raise ToolError("A valid admin session is required")
            rows = conn.execute(
                "SELECT rowid, actor_user_id, idempotency_key, operation, input_sha256, "
                "result_json, created_at FROM mcp_write_operations WHERE rowid > ? "
                "ORDER BY rowid LIMIT ?", (cursor, limit + 1)
            ).fetchall()
            operations = [
                {"cursor": row["rowid"], "actor_user_id": row["actor_user_id"],
                 "idempotency_key": row["idempotency_key"], "operation": row["operation"],
                 "input_sha256": row["input_sha256"], "result": json.loads(row["result_json"]),
                 "created_at": row["created_at"]}
                for row in rows[:limit]
            ]
            return OperationPage(
                operations=operations,
                next_cursor=rows[limit - 1]["rowid"] if len(rows) > limit else None,
            )
        finally:
            conn.close()

    @server.tool(name="browse_semantics")
    def browse_semantics_tool(
        query: str,
        kind: Literal["term", "mapping", "relation", "constraint", "all"] = "all",
        limit: int = semantic_tools.MAX_RESULTS,
        task_id: str | None = None,
    ) -> dict:
        """Find bounded semantic records; task_id requires an editor session."""
        if task_id:
            require_trajectory_writer()
        return browse_semantics(query, kind, limit, task_id)

    @server.tool(name="resolve_semantics")
    def resolve_semantics_tool(
        mentions: list[str],
        context: str = "",
        as_of: str | None = None,
        believed_at: str | None = None,
        task_id: str | None = None,
    ) -> dict:
        """Resolve semantic mentions; task_id requires an editor session."""
        if task_id:
            require_trajectory_writer()
        return resolve_semantics(mentions, context, as_of, believed_at, task_id)

    @server.tool()
    def list_agent_tasks(limit: int = 50) -> list[dict[str, Any]]:
        """List at most 100 shared trajectory tasks; requires editor."""
        require_trajectory_writer()
        conn = db.init_db()
        try:
            return trajectory.list_tasks(conn, limit)
        except ValueError as error:
            raise ToolError(str(error)) from error
        finally:
            conn.close()

    @server.tool()
    def get_agent_task(task_id: str) -> dict[str, Any]:
        """Read a shared trajectory task and its bounded events; requires editor."""
        require_trajectory_writer()
        if not task_id or len(task_id) > 80:
            raise ToolError("task_id must contain 1 to 80 characters")
        conn = db.init_db()
        try:
            task = trajectory.get_task(conn, task_id)
            if task is None:
                raise ToolError("Agent task not found")
            return task
        finally:
            conn.close()

    @server.tool()
    def create_agent_task(idempotency_key: str, ontology_version_id: str | None = None) -> dict[str, Any]:
        """Create a trajectory task once; requires editor."""
        try:
            return mcp_writes.create_agent_task(credential(), ontology_version_id, idempotency_key)
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def complete_agent_task(task_id: str, idempotency_key: str) -> dict[str, Any]:
        """Complete a shared trajectory task once; requires editor."""
        try:
            return mcp_writes.complete_agent_task(credential(), task_id, idempotency_key)
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def delete_agent_task(task_id: str, idempotency_key: str) -> dict[str, Any]:
        """Delete a shared trajectory task and its events; requires editor."""
        try:
            return mcp_writes.delete_agent_task(credential(), task_id, idempotency_key)
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def create_entity(name: str, entity_type: str, idempotency_key: str) -> WriteResult:
        """Create an entity once using an editor session and an idempotency key."""
        try:
            return WriteResult(**mcp_writes.create_entity(credential(), name, entity_type, idempotency_key))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def ingest_document(
        title: str, content: str, document_type: Literal["text", "markdown", "html", "csv", "json"],
        idempotency_key: str,
    ) -> WriteResult:
        """Ingest and index a bounded document exactly once."""
        try:
            return WriteResult(**mcp_writes.ingest_document(
                credential(), title, content, document_type, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def add_evidence(
        semantic_object_id: str, source_type: Literal["fact", "document", "markdown", "materialization"],
        source_id: str, idempotency_key: str, locator: str = "", label: str = "",
    ) -> EvidenceWriteResult:
        """Attach an existing evidence source to a semantic object exactly once."""
        try:
            return EvidenceWriteResult(**mcp_writes.add_evidence(
                credential(), semantic_object_id, source_type, source_id, locator, label, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def create_fact(
        subject_id: int,
        predicate: str,
        object_id: int,
        valid_from: str,
        idempotency_key: str,
        valid_to: str | None = None,
        source: str | None = None,
    ) -> WriteResult:
        """Create a fact once using an editor session and an idempotency key."""
        try:
            return WriteResult(**mcp_writes.create_fact(
                credential(), subject_id, predicate, object_id, valid_from,
                valid_to, source, idempotency_key,
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def detect_conflicts(
        subject_id: int, predicate: str, object_id: int, valid_from: str,
        valid_to: str | None = None, limit: int = 50,
    ) -> ConflictPreview:
        """Preview potentially conflicting active facts, bounded to 100 results."""
        if subject_id < 1 or object_id < 1 or not 1 <= limit <= 100:
            raise ToolError("Fact IDs must be positive and limit must be 1 to 100")
        conn = db.init_db()
        try:
            rows = conflict.detect(
                conn, subject_id, predicate, object_id, valid_from, valid_to, limit=limit + 1
            )
            return ConflictPreview(conflicts=[dict(row) for row in rows[:limit]], has_more=len(rows) > limit)
        finally:
            conn.close()

    @server.tool()
    def resolve_conflict(
        subject_id: int, predicate: str, object_id: int, valid_from: str,
        resolution: Literal["close", "keep", "reject"], idempotency_key: str,
        valid_to: str | None = None, source: str | None = None, note: str = "",
    ) -> ConflictResult:
        """Resolve a conflict atomically, validating published ontology constraints."""
        try:
            return ConflictResult(**mcp_writes.resolve_conflict(
                credential(), subject_id, predicate, object_id, valid_from,
                valid_to, source, resolution, note, idempotency_key,
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def rollback_created_fact(
        original_actor_id: int, original_key: str, idempotency_key: str,
    ) -> FactRollbackResult:
        """Retract an unchanged MCP-created fact only if it has no dependent data; requires admin."""
        try:
            return FactRollbackResult(**mcp_writes.rollback_created_fact(
                credential(), original_actor_id, original_key, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def rollback_created_entity(
        original_actor_id: int, original_key: str, idempotency_key: str,
    ) -> EntityRollbackResult:
        """Delete an unchanged MCP-created entity only if it has no dependent data; requires admin."""
        try:
            return EntityRollbackResult(**mcp_writes.rollback_created_entity(
                credential(), original_actor_id, original_key, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def rollback_ingested_document(
        original_actor_id: int, original_key: str, idempotency_key: str,
    ) -> DocumentRollbackResult:
        """Delete an unchanged MCP-ingested document and index if unreferenced; requires admin."""
        try:
            return DocumentRollbackResult(**mcp_writes.rollback_ingested_document(
                credential(), original_actor_id, original_key, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def correct_fact(
        fact_id: int, new_object_id: int, idempotency_key: str, note: str = "",
    ) -> FactCorrectionResult:
        """Correct a fact and retract dependent inferences in one transaction."""
        try:
            return FactCorrectionResult(**mcp_writes.correct_fact(
                credential(), fact_id, new_object_id, note, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def rollback_fact_correction(
        original_actor_id: int, original_key: str, idempotency_key: str,
    ) -> FactCorrectionRollbackResult:
        """Compensate an unchanged correction with a new temporal fact; requires admin."""
        try:
            return FactCorrectionRollbackResult(**mcp_writes.rollback_fact_correction(
                credential(), original_actor_id, original_key, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def create_database_snapshot(idempotency_key: str) -> MaintenanceJob:
        """Create and verify an on-demand main database snapshot; requires admin."""
        try:
            return MaintenanceJob(**mcp_maintenance.create_snapshot(credential(), idempotency_key))
        except (ValueError, PermissionError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def create_mounted_snapshot(mount_name: str, idempotency_key: str) -> MaintenanceJob:
        """Create an on-demand snapshot of a mounted SQLite database; requires admin."""
        try:
            return MaintenanceJob(**mcp_maintenance.create_mounted_snapshot(
                credential(), mount_name, idempotency_key
            ))
        except (ValueError, PermissionError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def check_database_integrity(idempotency_key: str) -> MaintenanceJob:
        """Run an on-demand bounded SQLite integrity check; requires admin."""
        try:
            return MaintenanceJob(**mcp_maintenance.check_integrity(credential(), idempotency_key))
        except (ValueError, PermissionError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def get_maintenance_job(job_id: str) -> MaintenanceJob:
        """Get a maintenance job's persisted status; requires admin."""
        try:
            return MaintenanceJob(**mcp_maintenance.get_job(credential(), job_id))
        except (ValueError, PermissionError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def query_entities(cursor: int = 0, limit: int = 50) -> GraphPage:
        """List entities in ID order, with at most 100 results per page."""
        if cursor < 0 or not 1 <= limit <= 100:
            raise ToolError("cursor must be non-negative and limit must be 1 to 100")
        conn = db.init_db()
        try:
            rows = conn.execute(
                "SELECT id, name, type, merged_into FROM entities WHERE id > ? ORDER BY id LIMIT ?",
                (cursor, limit + 1),
            ).fetchall()
            return GraphPage(
                items=[dict(row) for row in rows[:limit]],
                next_cursor=rows[limit - 1]["id"] if len(rows) > limit else None,
            )
        finally:
            conn.close()

    @server.tool()
    def query_facts(
        cursor: int = 0,
        limit: int = 50,
        entity_id: int | None = None,
        as_of: str | None = None,
        believed_at: str | None = None,
    ) -> GraphPage:
        """List graph facts by ID, optionally filtering entity and both time axes."""
        if cursor < 0 or not 1 <= limit <= 100 or (entity_id is not None and entity_id < 1):
            raise ToolError("cursor must be non-negative, limit 1 to 100 and entity_id positive")
        conn = db.init_db()
        try:
            rows = graph.page_active_facts(conn, cursor, limit + 1, as_of, believed_at, entity_id)
            return GraphPage(
                items=[dict(row) for row in rows[:limit]],
                next_cursor=rows[limit - 1]["id"] if len(rows) > limit else None,
            )
        finally:
            conn.close()

    @server.tool()
    def list_ontology_documents(limit: int = 50, cursor: str = "") -> OntologyDocumentPage:
        """List ontology drafts in stable ID order, with at most 100 results per page."""
        if not 1 <= limit <= 100 or len(cursor) > 100:
            raise ToolError("limit must be 1 to 100 and cursor at most 100 characters")
        conn = db.init_db()
        try:
            rows = conn.execute(
                "SELECT id, name, version, updated_at FROM ontology_documents "
                "WHERE id > ? ORDER BY id LIMIT ?", (cursor, limit + 1)
            ).fetchall()
            return OntologyDocumentPage(
                documents=[dict(row) for row in rows[:limit]],
                next_cursor=rows[limit - 1]["id"] if len(rows) > limit else None,
            )
        finally:
            conn.close()

    @server.tool()
    def get_ontology_document(document_id: str) -> OntologyDocumentResult:
        """Read a draft ontology and its version for optimistic updates."""
        return _read_ontology_document(document_id)

    def ontology_document_resource(document_id: str) -> str:
        """Read the current draft ontology."""
        return _read_ontology_document(document_id).model_dump_json()

    if not ontology_hub_readonly:
        server.resource("ontology://document/{document_id}", mime_type="application/json")(ontology_document_resource)

    @server.tool()
    def create_ontology_document(document: dict[str, Any], idempotency_key: str) -> OntologyDraftResult:
        """Create an ontology draft with current source evidence."""
        try:
            return OntologyDraftResult(**mcp_writes.create_ontology_document(
                credential(), document, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def save_ontology_draft(
        document_id: str, expected_version: int, document: dict[str, Any], idempotency_key: str,
    ) -> OntologyDraftResult:
        """Replace an existing draft if its version and source evidence are current."""
        try:
            return OntologyDraftResult(**mcp_writes.save_ontology_draft(
                credential(), document_id, expected_version, document, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def create_ontology_candidate(
        document_id: str, expected_draft_version: int, idempotency_key: str,
    ) -> OntologyCandidateResult:
        """Snapshot an ontology draft at the expected version for evaluation."""
        try:
            return OntologyCandidateResult(**mcp_writes.create_ontology_candidate(
                credential(), document_id, expected_draft_version, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def publish_ontology_candidate(candidate_id: str, idempotency_key: str) -> OntologyPublishResult:
        """Evaluate and automatically publish an evidence-backed candidate; requires admin."""
        try:
            return OntologyPublishResult(**mcp_writes.publish_ontology_candidate(
                credential(), candidate_id, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def evaluate_ontology_candidate(candidate_id: str, idempotency_key: str) -> OntologyEvaluationResult:
        """Evaluate a candidate without publishing it."""
        try:
            return OntologyEvaluationResult(**mcp_writes.evaluate_ontology_candidate(
                credential(), candidate_id, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    @server.tool()
    def activate_ontology_version(
        document_id: str, version_id: str, expected_active_version_id: str, idempotency_key: str,
    ) -> OntologyActivationResult:
        """Activate an accepted ontology version if the expected active version still matches."""
        try:
            return OntologyActivationResult(**mcp_writes.activate_ontology_version(
                credential(), document_id, version_id, expected_active_version_id, idempotency_key
            ))
        except (ValueError, PermissionError, sqlite3.IntegrityError) as error:
            raise ToolError(str(error)) from error

    if not ontology_hub_readonly:
        mcp_api.register(server, credential)
    return server


mcp = create_server()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Utopia Lite MCP server")
    parser.add_argument("--transport", choices=("stdio", "streamable-http", "sse"), default="stdio")
    parser.add_argument("--port", type=int, default=18060)
    parser.add_argument("--allowed-host", action="append", default=[])
    parser.add_argument("--allowed-origin", action="append", default=[])
    parser.add_argument("--ontology-hub-readonly", action="store_true", help="Expose only Ontology Hub query tools to viewer sessions")
    args = parser.parse_args()
    if args.transport == "stdio":
        if args.ontology_hub_readonly:
            parser.error("--ontology-hub-readonly requires an HTTP transport")
        mcp.run()
    else:
        server = create_server(http=True, ontology_hub_readonly=args.ontology_hub_readonly)
        security = None
        if args.allowed_host or args.allowed_origin:
            if not args.allowed_host:
                parser.error("--allowed-origin requires at least one --allowed-host")
            security = TransportSecuritySettings(
                allowed_hosts=args.allowed_host,
                allowed_origins=args.allowed_origin,
            )
        if args.transport == "streamable-http":
            app = server.streamable_http_app(transport_security=security)
        else:
            app = server.sse_app(transport_security=security)
        uvicorn.run(app, host="127.0.0.1", port=args.port)
