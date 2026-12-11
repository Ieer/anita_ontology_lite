import json
import os
import base64
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import anyio
import httpx2
from mcp import Client, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from starlette.testclient import TestClient
import uvicorn

from app import api, db, mcp_api, mcp_maintenance, mcp_mounts, mcp_writes, ontology_documents, ontology_versions, ontosql, rbac, reason, trajectory
from fastapi.routing import APIRoute
import mcp_server


class McpHttpTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "mcp-http.db"
        self.db_patcher = patch.object(db, "DB_PATH", str(self.database_path))
        self.db_patcher.start()
        conn = db.init_db()
        try:
            rbac.create_initial_owner(conn, "owner", "strong owner password")
            user = rbac.authenticate(conn, "owner", "strong owner password")
            self.token = rbac.issue_session(conn, user["id"])["access_token"]
        finally:
            conn.close()

    def tearDown(self):
        self.db_patcher.stop()
        self.temp_dir.cleanup()

    def test_streamable_http_requires_revocable_session(self):
        server = mcp_server.create_server(http=True)
        with TestClient(server.streamable_http_app(), base_url="http://localhost:8000") as client:
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            }
            headers = {"Accept": "application/json, text/event-stream"}
            self.assertEqual(client.post("/mcp", json=request, headers=headers).status_code, 401)
            headers["Authorization"] = f"Bearer {self.token}"
            response = client.post("/mcp", json=request, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("Mcp-Session-Id", response.headers)
            conn = db.init_db()
            try:
                rbac.create_user(conn, "other", "another strong password", "viewer")
                other = rbac.authenticate(conn, "other", "another strong password")
                other_token = rbac.issue_session(conn, other["id"])["access_token"]
                other_headers = {
                    **headers,
                    "Authorization": f"Bearer {other_token}",
                    "Mcp-Session-Id": response.headers["Mcp-Session-Id"],
                }
                other_response = client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    headers=other_headers,
                )
                self.assertIn(other_response.status_code, (403, 404))
                bad_host = client.post(
                    "/mcp", json=request, headers={**headers, "Host": "untrusted.example"}
                )
                self.assertEqual(bad_host.status_code, 421)
                rbac.revoke_session(conn, self.token)
            finally:
                conn.close()
            self.assertEqual(client.post("/mcp", json=request, headers=headers).status_code, 401)

    def test_sse_requires_authentication(self):
        server = mcp_server.create_server(http=True)
        with TestClient(server.sse_app(), base_url="http://localhost:8000") as client:
            self.assertEqual(client.get("/sse").status_code, 401)

    def test_ontology_hub_readonly_profile(self):
        conn = db.init_db()
        try:
            rbac.create_user(conn, "reader", "strong reader password", "viewer")
            viewer = rbac.authenticate(conn, "reader", "strong reader password")
            legacy_token = rbac.issue_session(conn, viewer["id"])["access_token"]
            viewer_token = rbac.issue_ontology_hub_token(conn, viewer["id"])["access_token"]
            self.assertIsNone(rbac.session_user(conn, viewer_token))
            self.assertIsNone(mcp_server.SessionTokenVerifier()._verify(viewer_token))
            verifier = mcp_server.SessionTokenVerifier(viewer_only=True)
            self.assertIsNotNone(verifier._verify(legacy_token))
            conn.execute("UPDATE ontology_hub_tokens SET expires_at=?", ("2000-01-01T00:00:00+00:00",))
            conn.commit()
            self.assertIsNone(verifier._verify(viewer_token))
            viewer_token = rbac.issue_ontology_hub_token(conn, viewer["id"])["access_token"]
        finally:
            conn.close()
        server = mcp_server.create_server(http=True, ontology_hub_readonly=True)
        with TestClient(server.streamable_http_app(), base_url="http://localhost:8000") as client:
            headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {viewer_token}"}

            def post(method, params=None, request_headers=None):
                message = {"jsonrpc": "2.0", "method": method}
                if method != "notifications/initialized":
                    message["id"] = 1
                if params is not None:
                    message["params"] = params
                return client.post("/mcp", json=message, headers=request_headers or headers)

            def result(response):
                self.assertEqual(response.status_code, 200, response.text)
                for line in response.text.splitlines():
                    if line.startswith("data:"):
                        return json.loads(line[5:])["result"]
                return response.json()["result"]

            initialize = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
            owner_headers = {**headers, "Authorization": f"Bearer {self.token}"}
            self.assertEqual(post("initialize", initialize, owner_headers).status_code, 401)
            response = post("initialize", initialize)
            result(response)
            headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            self.assertEqual(post("notifications/initialized").status_code, 202)
            tools = result(post("tools/list"))["tools"]
            self.assertEqual({tool["name"] for tool in tools}, {
                "browse_semantics", "resolve_semantics", "search_documents", "query_entities", "query_facts",
            })
            self.assertEqual(result(post("resources/templates/list"))["resourceTemplates"], [])
            query = {"name": "query_entities", "arguments": {"limit": 1}}
            self.assertFalse(result(post("tools/call", query))["isError"])
            for name in ("create_entity", "api_add_entity", "publish_ontology_candidate", "mount_database"):
                self.assertTrue(result(post("tools/call", {"name": name, "arguments": {}}))["isError"], name)
            query = {"name": "browse_semantics", "arguments": {"query": "test", "task_id": "unexpected"}}
            self.assertTrue(result(post("tools/call", query))["isError"])
            conn = db.init_db()
            try:
                self.assertTrue(rbac.revoke_ontology_hub_token(conn, viewer["id"]))
            finally:
                conn.close()
            self.assertEqual(post("tools/list").status_code, 401)

    def test_stdio_supports_current_and_legacy_protocols(self):
        project = Path(mcp_server.__file__).parent
        conn = db.init_db()
        try:
            task_id = trajectory.create_task(conn)["id"]
        finally:
            conn.close()
        environment = os.environ.copy()
        environment.pop("UTOPIA_MCP_STDIO_TOKEN", None)
        environment["UTOPIA_LITE_DB"] = str(self.database_path)
        environment["UTOPIA_EMBED_BACKEND"] = "hash"
        target = StdioServerParameters(
            command=sys.executable,
            args=[str(project / "mcp_server.py")],
            cwd=project,
            env=environment,
        )

        async def check():
            for mode in ("auto", "legacy"):
                async with Client(target, mode=mode) as client:
                    tools = await client.list_tools()
                    self.assertIn("browse_semantics", {tool.name for tool in tools.tools})
                    result = await client.call_tool("list_entities", {})
                    self.assertFalse(result.is_error)
                    denied = await client.call_tool("create_entity", {
                        "name": "Denied", "entity_type": "Test", "idempotency_key": "missing-token"
                    })
                    self.assertTrue(denied.is_error)
                    denied_trajectory = await client.call_tool(
                        "browse_semantics", {"query": "Account", "task_id": task_id}
                    )
                    self.assertTrue(denied_trajectory.is_error)
                    self.assertEqual(
                        client.protocol_version,
                        "2026-07-28" if mode == "auto" else "2025-11-25",
                    )
            target.env["UTOPIA_MCP_STDIO_TOKEN"] = self.token
            async with Client(target) as client:
                written = await client.call_tool("create_entity", {
                    "name": "Stdio", "entity_type": "Test", "idempotency_key": "stdio-write"
                })
                self.assertFalse(written.is_error, written.content)
                recorded = await client.call_tool(
                    "browse_semantics", {"query": "Account", "task_id": task_id}
                )
                self.assertFalse(recorded.is_error, recorded.content)

        anyio.run(check)
        conn = db.init_db()
        try:
            self.assertEqual(len(trajectory.get_task(conn, task_id)["events"]), 1)
        finally:
            conn.close()

    def test_authenticated_network_transports(self):
        conn = db.init_db()
        try:
            source_id = conn.execute(
                "INSERT INTO documents(title, content) VALUES (?, ?)", ("Source", "Account definition")
            ).lastrowid
            conn.commit()
        finally:
            conn.close()

        async def check(transport, url):
            headers = {"Authorization": f"Bearer {self.token}"}
            async def exercise(client):
                self.assertIn("get_graph", {tool.name for tool in (await client.list_tools()).tools})
                self.assertFalse((await client.call_tool("list_entities", {})).is_error)
                arguments = {
                    "name": transport, "entity_type": "Test",
                    "idempotency_key": f"{transport}-entity",
                }
                first = await client.call_tool("create_entity", arguments)
                self.assertFalse(first.is_error, first.content)
                second = await client.call_tool("create_entity", arguments)
                self.assertFalse(second.is_error, second.content)
                self.assertEqual(first.structured_content["id"], second.structured_content["id"])
                self.assertTrue(second.structured_content["replayed"])
                task = await client.call_tool(
                    "create_agent_task", {"idempotency_key": f"{transport}-task"}
                )
                self.assertFalse(task.is_error, task.content)
                task_id = task.structured_content["task_id"]
                task_retry = await client.call_tool(
                    "create_agent_task", {"idempotency_key": f"{transport}-task"}
                )
                self.assertEqual(task_retry.structured_content["task_id"], task_id)
                self.assertTrue(task_retry.structured_content["replayed"])
                task_read = await client.call_tool("get_agent_task", {"task_id": task_id})
                self.assertEqual(task_read.structured_content["status"], "active")
                task_complete = await client.call_tool(
                    "complete_agent_task",
                    {"task_id": task_id, "idempotency_key": f"{transport}-task-complete"},
                )
                self.assertFalse(task_complete.is_error, task_complete.content)
                self.assertEqual(task_complete.structured_content["status"], "completed")
                task_delete = await client.call_tool(
                    "delete_agent_task",
                    {"task_id": task_id, "idempotency_key": f"{transport}-task-delete"},
                )
                self.assertFalse(task_delete.is_error, task_delete.content)
                self.assertTrue((await client.call_tool("get_agent_task", {"task_id": task_id})).is_error)
                operations = await client.call_tool("list_write_operations", {"limit": 1})
                self.assertFalse(operations.is_error, operations.content)
                self.assertTrue(operations.structured_content["operations"])
                target = await client.call_tool(
                    "create_entity", {"name": f"{transport}-target", "entity_type": "Test",
                                      "idempotency_key": f"{transport}-target"}
                )
                self.assertFalse(target.is_error, target.content)
                fact = await client.call_tool("create_fact", {
                    "subject_id": first.structured_content["id"], "predicate": "related",
                    "object_id": target.structured_content["id"], "valid_from": "2020-01-01",
                    "valid_to": "2021-01-01", "idempotency_key": f"{transport}-fact",
                })
                self.assertFalse(fact.is_error, fact.content)
                facts = await client.call_tool("query_facts", {
                    "entity_id": first.structured_content["id"], "as_of": "2020-06-01"
                })
                self.assertEqual(facts.structured_content["items"][0]["id"], fact.structured_content["id"])
                expired = await client.call_tool("query_facts", {
                    "entity_id": first.structured_content["id"], "as_of": "2022-01-01"
                })
                self.assertEqual(expired.structured_content["items"], [])
                page = await client.call_tool("query_entities", {"limit": 1})
                following = await client.call_tool(
                    "query_entities", {"limit": 1, "cursor": page.structured_content["next_cursor"]}
                )
                self.assertNotEqual(
                    page.structured_content["items"][0]["id"],
                    following.structured_content["items"][0]["id"],
                )
                conflict = await client.call_tool(
                    "create_entity", {**arguments, "name": "different"}
                )
                self.assertTrue(conflict.is_error)
                draft = {
                    "name": f"Ontology {transport}",
                    "entityTypes": [{"id": "account", "name": "Account", "properties": []}],
                    "relationships": [],
                    "sourceEvidence": [{
                        "element_id": "account", "source_id": f"document:{source_id}",
                        "locator": "Account definition",
                    }],
                }
                created = await client.call_tool(
                    "create_ontology_document",
                    {"document": draft, "idempotency_key": f"{transport}-draft"},
                )
                self.assertFalse(created.is_error, created.content)
                document_id = created.structured_content["document_id"]
                document = await client.call_tool("get_ontology_document", {"document_id": document_id})
                self.assertFalse(document.is_error, document.content)
                self.assertEqual(document.structured_content["document"], draft)
                resource = await client.read_resource(f"ontology://document/{document_id}")
                self.assertTrue(resource.contents)
                candidate = await client.call_tool(
                    "create_ontology_candidate",
                    {"document_id": document_id, "expected_draft_version": 1,
                     "idempotency_key": f"{transport}-candidate"},
                )
                self.assertFalse(candidate.is_error, candidate.content)
                published = await client.call_tool(
                    "publish_ontology_candidate",
                    {"candidate_id": candidate.structured_content["candidate_id"],
                     "idempotency_key": f"{transport}-publish"},
                )
                self.assertFalse(published.is_error, published.content)

            if transport == "sse":
                async with Client(sse_client(url, headers=headers), mode="legacy") as client:
                    await exercise(client)
            else:
                async with httpx2.AsyncClient(headers=headers) as http_client:
                    async with Client(streamable_http_client(url, http_client=http_client)) as client:
                        self.assertEqual(client.protocol_version, "2026-07-28")
                        await exercise(client)

        for transport in ("streamable-http", "sse"):
            server = mcp_server.create_server(http=True)
            app = server.sse_app() if transport == "sse" else server.streamable_http_app()
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            runner = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=runner.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not runner.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(runner.started, "MCP server did not start")
                path = "sse" if transport == "sse" else "mcp"
                anyio.run(check, transport, f"http://127.0.0.1:{port}/{path}")
            finally:
                runner.should_exit = True
                thread.join(timeout=10)
                listener.close()
                self.assertFalse(thread.is_alive(), "MCP server did not stop")

    def test_write_authorization_and_concurrent_idempotency(self):
        conn = db.init_db()
        try:
            rbac.create_user(conn, "viewer", "another strong password", "viewer")
            viewer = rbac.authenticate(conn, "viewer", "another strong password")
            viewer_token = rbac.issue_session(conn, viewer["id"])["access_token"]
        finally:
            conn.close()
        with self.assertRaises(PermissionError):
            mcp_writes.create_entity(viewer_token, "Denied", "Test", "denied")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda _: mcp_writes.create_entity(self.token, "Once", "Test", "same-key"),
                range(2),
            ))
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(sorted(result["replayed"] for result in results), [False, True])
        conn = db.init_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM entities WHERE name='Once'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mcp_write_operations").fetchone()[0], 1)
        finally:
            conn.close()

    def test_agent_task_writes_are_atomic_idempotent_and_minimize_audit(self):
        conn = db.init_db()
        try:
            rbac.create_user(conn, "task-viewer", "strong viewer password", "viewer")
            viewer = rbac.authenticate(conn, "task-viewer", "strong viewer password")
            viewer_token = rbac.issue_session(conn, viewer["id"])["access_token"]
        finally:
            conn.close()
        with self.assertRaises(PermissionError):
            mcp_writes.create_agent_task(viewer_token, None, "forbidden-task")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda _: mcp_writes.create_agent_task(self.token, None, "task-create"),
                range(2),
            ))
        self.assertEqual(results[0]["task_id"], results[1]["task_id"])
        self.assertEqual(sorted(result["replayed"] for result in results), [False, True])
        task_id = results[0]["task_id"]
        conn = db.init_db()
        try:
            trajectory.record_event(
                conn, task_id, "browse_semantics", "success", semantic_object_ids=["private-marker"]
            )
            conn.execute(
                "CREATE TRIGGER fail_task_audit BEFORE INSERT ON mcp_write_operations "
                "WHEN NEW.operation='complete_agent_task' BEGIN SELECT RAISE(ABORT, 'audit failed'); END"
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "audit failed"):
            mcp_writes.complete_agent_task(self.token, task_id, "task-complete")
        conn = db.init_db()
        try:
            self.assertEqual(trajectory.get_task(conn, task_id)["status"], "active")
            conn.execute("DROP TRIGGER fail_task_audit")
            conn.commit()
        finally:
            conn.close()
        completed = mcp_writes.complete_agent_task(self.token, task_id, "task-complete")
        self.assertEqual(completed["status"], "completed")
        self.assertTrue(mcp_writes.complete_agent_task(self.token, task_id, "task-complete")["replayed"])
        deleted = mcp_writes.delete_agent_task(self.token, task_id, "task-delete")
        self.assertTrue(deleted["deleted"])
        self.assertTrue(mcp_writes.delete_agent_task(self.token, task_id, "task-delete")["replayed"])
        conn = db.init_db()
        try:
            self.assertIsNone(trajectory.get_task(conn, task_id))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_task_events").fetchone()[0], 0)
            audit = conn.execute("SELECT result_json FROM mcp_write_operations").fetchall()
            self.assertNotIn("private-marker", str([row["result_json"] for row in audit]))
        finally:
            conn.close()

    def test_user_creation_permissions_and_secret_safe_idempotency(self):
        created = mcp_writes.create_user(self.token, "agent-admin", "long agent password", "admin", "agent-user")
        self.assertTrue(mcp_writes.create_user(
            self.token, "agent-admin", "long agent password", "admin", "agent-user"
        )["replayed"])
        with self.assertRaisesRegex(ValueError, "different request"):
            mcp_writes.create_user(self.token, "agent-admin", "different password", "admin", "agent-user")
        conn = db.init_db()
        try:
            row = conn.execute(
                "SELECT input_sha256, result_json FROM mcp_write_operations WHERE idempotency_key='agent-user'"
            ).fetchone()
            self.assertNotIn("long agent password", str(tuple(row)))
            user = rbac.authenticate(conn, "agent-admin", "long agent password")
            admin_token = rbac.issue_session(conn, user["id"])["access_token"]
        finally:
            conn.close()
        with self.assertRaisesRegex(PermissionError, "Only an owner"):
            mcp_writes.create_user(admin_token, "other-owner", "long other password", "owner", "owner-create")
        conn = db.init_db()
        try:
            rbac.change_credentials(
                conn, created["id"], "long agent password", "agent-admin", "new agent password"
            )
        finally:
            conn.close()
        for password in ("long agent password", "new agent password"):
            with self.assertRaisesRegex(ValueError, "password has changed"):
                mcp_writes.create_user(self.token, "agent-admin", password, "admin", "agent-user")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda _: mcp_writes.create_user(
                    self.token, "parallel", "parallel password", "viewer", "parallel-user"
                ), range(2),
            ))
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(sorted(result["replayed"] for result in results), [False, True])
        self.assertNotEqual(created["id"], results[0]["id"])

    def test_user_tools_enforce_roles_through_mcp(self):
        conn = db.init_db()
        try:
            rbac.create_user(conn, "viewer-tools", "viewer tool password", "viewer")
            user = rbac.authenticate(conn, "viewer-tools", "viewer tool password")
            viewer_token = rbac.issue_session(conn, user["id"])["access_token"]
        finally:
            conn.close()

        async def check(token, allowed):
            with patch.dict(os.environ, {"UTOPIA_MCP_STDIO_TOKEN": token}):
                async with Client(mcp_server.create_server()) as client:
                    users = await client.call_tool("list_users", {})
                    self.assertEqual(users.is_error, not allowed)
                    if allowed:
                        self.assertTrue(all("password_hash" not in row for row in users.structured_content["items"]))
                    result = await client.call_tool("create_user", {
                        "username": "tool-user", "password": "tool user password", "role": "viewer",
                        "idempotency_key": "user-tool",
                    })
                    self.assertEqual(result.is_error, not allowed)

        anyio.run(check, viewer_token, False)
        anyio.run(check, self.token, True)

    def test_mounted_writes_are_concurrent_idempotent_and_recoverable(self):
        source = Path(self.temp_dir.name) / "external.db"
        with sqlite3.connect(source) as external:
            external.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
        with patch.dict(os.environ, {"UTOPIA_SQLITE_ROOT": self.temp_dir.name, "UTOPIA_ENABLE_MOUNT_WRITES": "1"}):
            mounted = mcp_writes.mount_database(self.token, "external", str(source), "mount")
            self.assertEqual(mounted["name"], "external")
            self.assertTrue(mcp_writes.mount_database(self.token, "external", str(source), "mount")["replayed"])
            statement = "INSERT INTO items(name) VALUES ('once')"
            args = (self.token, "external", statement, "write")
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(lambda _: mcp_mounts.write_sql(*args), range(4)))
            self.assertEqual(sum(not item["replayed"] for item in results), 1)
            self.assertTrue(all(item["affected"] == 1 for item in results))
            with self.assertRaisesRegex(ValueError, "different request"):
                mcp_mounts.write_sql(self.token, "external", "DELETE FROM items", "write")
            original_execute = mcp_mounts._execute_external

            def interrupted(*arguments):
                original_execute(*arguments)
                raise OSError("simulated interruption after external commit")

            recovery_args = (self.token, "external", "INSERT INTO items(name) VALUES ('recovery')", "recover")
            with patch.object(mcp_mounts, "_execute_external", side_effect=interrupted):
                with self.assertRaises(OSError):
                    mcp_mounts.write_sql(*recovery_args)
            self.assertTrue(mcp_mounts.write_sql(*recovery_args)["replayed"])
            conn = db.init_db()
            try:
                rbac.create_user(conn, "external-admin", "external admin password", "admin")
                user = rbac.authenticate(conn, "external-admin", "external admin password")
                second_token = rbac.issue_session(conn, user["id"])["access_token"]
            finally:
                conn.close()
            with ThreadPoolExecutor(max_workers=2) as executor:
                independent = list(executor.map(
                    lambda token: mcp_mounts.write_sql(
                        token, "external", "INSERT INTO items(name) VALUES ('independent')", "agent-key"
                    ), (self.token, second_token),
                ))
            self.assertTrue(all(not result["replayed"] for result in independent))
            with sqlite3.connect(source) as external:
                self.assertEqual(external.execute("SELECT COUNT(*) FROM items").fetchone()[0], 4)
            for statement in (
                "DROP TABLE _utopia_mcp_write_ledger",
                "DELETE FROM _utopia_mcp_write_ledger",
                "CREATE TRIGGER t AFTER INSERT ON items BEGIN DELETE FROM items; END",
                "INSERT INTO items(name) VALUES ('returning') RETURNING id",
            ):
                with self.subTest(statement=statement), self.assertRaises((ValueError, sqlite3.Error)):
                    mcp_mounts.write_sql(self.token, "external", statement, f"blocked-{statement}")
            conn = db.init_db()
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    ontosql.write_mounted(conn, "external", "DELETE FROM _utopia_mcp_write_ledger")
                with self.assertRaises(sqlite3.DatabaseError):
                    ontosql.write_mounted(
                        conn, "external", "CREATE TRIGGER t AFTER INSERT ON items BEGIN DELETE FROM items; END"
                    )
            finally:
                conn.close()
            with sqlite3.connect(source) as external:
                self.assertEqual(external.execute("SELECT COUNT(*) FROM items").fetchone()[0], 4)
            with patch.dict(os.environ, {"UTOPIA_ENABLE_MOUNT_WRITES": "0"}):
                with self.assertRaises(PermissionError):
                    mcp_mounts.write_sql(*args)

    def test_mapping_rollback_rejects_later_changes_and_materialization(self):
        source = Path(self.temp_dir.name) / "mapping.db"
        with sqlite3.connect(source) as external:
            external.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT, label TEXT)")
        with patch.dict(os.environ, {"UTOPIA_SQLITE_ROOT": self.temp_dir.name}):
            mcp_writes.mount_database(self.token, "source", str(source), "mapping-mount")
            conn = db.init_db()
            try:
                owner_id = rbac.session_user(conn, self.token)["id"]
            finally:
                conn.close()
            mcp_writes.map_mounted_table(self.token, "source", "items", "Thing", "name", "id", "map-first")
            mcp_writes.map_mounted_table(self.token, "source", "items", "Other", "label", "id", "map-second")
            restored = mcp_writes.rollback_mounted_mapping(self.token, owner_id, "map-second", "undo-second")
            self.assertEqual(restored["kind"], "table")
            self.assertTrue(mcp_writes.rollback_mounted_mapping(
                self.token, owner_id, "map-second", "undo-second"
            )["replayed"])
            conn = db.init_db()
            try:
                self.assertEqual(conn.execute(
                    "SELECT entity_type FROM table_mappings WHERE mount_name='source'"
                ).fetchone()[0], "Thing")
            finally:
                conn.close()
            with self.assertRaisesRegex(ValueError, "changed"):
                mcp_writes.rollback_mounted_mapping(self.token, owner_id, "map-first", "undo-first")
            mcp_writes.map_mounted_column(self.token, "source", "items", "label", "", "", "title", "map-column")
            conn = db.init_db()
            try:
                conn.execute(
                    "INSERT INTO materialization_batches(mount_name, source_sha256, mapping_sha256) VALUES (?, ?, ?)",
                    ("source", "hash", "mapping"),
                )
                conn.commit()
            finally:
                conn.close()
            with self.assertRaisesRegex(ValueError, "materialization"):
                mcp_writes.rollback_mounted_mapping(self.token, owner_id, "map-column", "undo-column")

    def test_mounted_workflow_through_mcp(self):
        source = Path(self.temp_dir.name) / "workflow.db"
        with sqlite3.connect(source) as external:
            external.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
            external.execute("INSERT INTO items VALUES (1, 'Item')")

        async def check():
            async with Client(mcp_server.create_server()) as client:
                mounted = await client.call_tool(
                    "mount_database", {"name": "workflow", "path": str(source), "idempotency_key": "mount-workflow"}
                )
                self.assertFalse(mounted.is_error, mounted.content)
                schema = await client.call_tool("get_mounted_schema", {"mount_name": "workflow"})
                self.assertFalse(schema.is_error, schema.content)
                mapped = await client.call_tool("map_mounted_table", {
                    "mount_name": "workflow", "table": "items", "entity_type": "Item",
                    "name_col": "name", "key_col": "id", "idempotency_key": "map-workflow",
                })
                self.assertFalse(mapped.is_error, mapped.content)
                preview = await client.call_tool("preview_mounted_materialization", {"mount_name": "workflow"})
                self.assertFalse(preview.is_error, preview.content)
                payload = preview.structured_content
                arguments = {
                    "mount_name": "workflow", "source_sha256": payload["source_sha256"],
                    "mapping_sha256": payload["mapping_sha256"], "confirmed": True,
                    "idempotency_key": "materialize-workflow",
                }
                materialized = await client.call_tool("materialize_mounted", arguments)
                self.assertFalse(materialized.is_error, materialized.content)
                self.assertEqual(materialized.structured_content["entities_created"], 1)
                self.assertTrue((await client.call_tool("materialize_mounted", arguments)).structured_content["replayed"])
                query = await client.call_tool(
                    "query_mounted_sql", {"mount_name": "workflow", "sql": "SELECT name FROM items"}
                )
                self.assertEqual(query.structured_content["rows"][0]["name"], "Item")
                snapshot = await client.call_tool("create_mounted_snapshot", {
                    "mount_name": "workflow", "idempotency_key": "snapshot-workflow",
                })
                self.assertFalse(snapshot.is_error, snapshot.content)
                written = await client.call_tool("write_mounted_sql", {
                    "mount_name": "workflow",
                    "sql": "WITH target AS (SELECT 1 AS id) UPDATE items SET name='Updated' WHERE id IN target",
                    "idempotency_key": "update-workflow",
                })
                self.assertFalse(written.is_error, written.content)
                self.assertEqual(written.structured_content["affected"], 1)
                operations = await client.call_tool("list_write_operations", {})
                operation = next(r for r in operations.structured_content["operations"]
                                 if r["idempotency_key"] == "update-workflow")
                rollback_args = {
                    "original_actor_id": operation["actor_user_id"], "original_key": "update-workflow",
                    "idempotency_key": "undo-workflow",
                }
                rolled_back = await client.call_tool("rollback_mounted_sql", rollback_args)
                self.assertFalse(rolled_back.is_error, rolled_back.content)
                self.assertTrue((await client.call_tool(
                    "rollback_mounted_sql", rollback_args
                )).structured_content["replayed"])
                after_rollback = await client.call_tool(
                    "query_mounted_sql", {"mount_name": "workflow", "sql": "SELECT name FROM items"}
                )
                self.assertEqual(after_rollback.structured_content["rows"][0]["name"], "Item")
                restored = Path(self.temp_dir.name) / "external-restored.db"
                mcp_maintenance.restore_to_new_file(
                    snapshot.structured_content["result"]["snapshot_id"], restored,
                    snapshot.structured_content["result"]["sha256"],
                )
                with sqlite3.connect(restored) as connection:
                    self.assertEqual(connection.execute("SELECT name FROM items").fetchone()[0], "Item")

        with patch.dict(os.environ, {
            "UTOPIA_SQLITE_ROOT": self.temp_dir.name, "UTOPIA_ENABLE_MOUNT_WRITES": "1",
            "UTOPIA_MCP_STDIO_TOKEN": self.token, "UTOPIA_DATA_ROOT": self.temp_dir.name,
        }):
            anyio.run(check)

    def test_all_business_routes_have_typed_tools_and_native_api_behavior(self):
        async def check():
            async with Client(mcp_server.create_server()) as client:
                tools = {t.name: t for t in (await client.list_tools()).tools}
                routes = [r for r in api.app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/")]
                self.assertEqual(len(routes), len({r.name for r in routes}))
                self.assertTrue(all(r.name in tools for r in routes))
                self.assertIn("file", tools["api_upload_mounted_database"].input_schema["properties"])

                async def call(name, arguments):
                    result = await client.call_tool(name, arguments)
                    self.assertFalse(result.is_error, result.content)
                    return result.structured_content["body"]

                first = await call("api_add_entity", {"body": {"name": "First", "type": "Thing"}})
                second = await call("api_add_entity", {"body": {"name": "Second"}})
                await call("api_add_alias", {"entity_id": first["id"], "body": {"alias": "Alias"}})
                merged = await call("api_merge", {"body": {"keep_id": first["id"], "merge_id": second["id"]}})
                await call("api_undo", {"merge_id": merged["merge_id"]})
                await call("api_add_type_equivalence", {"body": {"type_a": "Person", "type_b": "Human"}})
                await call("api_remove_type_equivalence", {"type_a": "Person", "type_b": "Human"})
                markdown = await call("api_local_markdown_upload", {"file": {
                    "filename": "note.md", "content_base64": base64.b64encode(b"# Agent note\n\nEvidence.").decode(),
                    "content_type": "text/markdown",
                }})
                await call("api_local_markdown_sync", {"file_id": markdown["file_id"]})
                deleted = await call("api_local_markdown_delete", {"file_id": markdown["file_id"]})
                self.assertTrue(deleted["deleted"])
                with patch.object(api.ontology_suggestions, "generate", return_value={"status": "tested"}) as generate:
                    await call("api_generate_ontology_suggestion", {
                        "body": {"provider": "local", "confirmed": True},
                        "local_admin_token": "test-only-header",
                    })
                    self.assertEqual(generate.call_args.args[-1], "test-only-header")
                invalid = await client.call_tool("api_get_agent_task", {"task_id": "../users"})
                self.assertTrue(invalid.is_error)
                with patch.object(api.llm, "is_configured", return_value=True), patch.object(
                    api.llm, "stream_chat", return_value=iter([{"type": "token", "text": "local test"}]),
                ):
                    stream = await client.call_tool("api_chat", {"body": {"query": "test"}})
                    self.assertFalse(stream.is_error, stream.content)
                    self.assertEqual(stream.structured_content["encoding"], "text")
                    self.assertIn("local test", stream.structured_content["body"])
                with patch.object(mcp_api, "MAX_RESPONSE_BYTES", 1):
                    bounded = await client.call_tool("api_entities", {})
                    self.assertTrue(bounded.is_error)

        with patch.dict(os.environ, {
            "UTOPIA_MCP_STDIO_TOKEN": self.token, "UTOPIA_DATA_ROOT": self.temp_dir.name,
            "UTOPIA_MARKDOWN_ROOT": str(Path(self.temp_dir.name) / "markdown"),
        }):
            anyio.run(check)

    def test_business_api_tools_do_not_bypass_roles_or_revocation(self):
        conn = db.init_db()
        try:
            rbac.create_user(conn, "api-viewer", "viewer api password", "viewer")
            user = rbac.authenticate(conn, "api-viewer", "viewer api password")
            token = rbac.issue_session(conn, user["id"])["access_token"]
        finally:
            conn.close()

        async def check():
            async with Client(mcp_server.create_server()) as client:
                self.assertFalse((await client.call_tool("api_entities", {})).is_error)
                denied = await client.call_tool("api_add_entity", {"body": {"name": "Forbidden"}})
                self.assertTrue(denied.is_error)
                await client.call_tool("api_logout", {})
                self.assertTrue((await client.call_tool("api_entities", {})).is_error)

        with patch.dict(os.environ, {"UTOPIA_MCP_STDIO_TOKEN": token}):
            anyio.run(check)

    def test_business_api_closes_worker_connections_after_responses(self):
        connections = []
        original_init = db.init_db

        def track(*args, **kwargs):
            conn = original_init(*args, **kwargs)
            if kwargs.get("check_same_thread") is False:
                connections.append(conn)
            return conn

        with patch.object(db, "init_db", side_effect=track):
            with TestClient(api.app, client=("mcp-agent", 1), headers={
                "Authorization": f"Bearer {self.token}",
            }) as client:
                self.assertEqual(client.get("/api/entities").status_code, 200)
                self.assertEqual(client.get("/api/agent-tasks/missing").status_code, 404)
        self.assertTrue(connections)
        for conn in connections:
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
                conn.execute("SELECT 1")

    def test_mounted_rollback_recovers_after_external_commit_and_tracks_legacy_writes(self):
        source = Path(self.temp_dir.name) / "rollback.db"
        with sqlite3.connect(source) as external:
            external.executescript("CREATE TABLE items(id INTEGER PRIMARY KEY,v TEXT);INSERT INTO items VALUES(1,'old');")
        with patch.dict(os.environ, {"UTOPIA_SQLITE_ROOT": self.temp_dir.name, "UTOPIA_ENABLE_MOUNT_WRITES": "1"}):
            mcp_writes.mount_database(self.token, "rollback", str(source), "rollback-mount")
            conn = db.init_db()
            try:
                actor = rbac.session_user(conn, self.token)["id"]
            finally:
                conn.close()
            mcp_mounts.write_sql(self.token, "rollback", "UPDATE items SET v='new'", "original")
            original_execute = mcp_mounts._execute_external

            def interrupted(*args):
                original_execute(*args)
                raise OSError("interrupted rollback after external commit")

            with patch.object(mcp_mounts, "_execute_external", side_effect=interrupted):
                with self.assertRaises(OSError):
                    mcp_mounts.rollback_sql(self.token, actor, "original", "undo")
            self.assertTrue(mcp_mounts.rollback_sql(self.token, actor, "original", "undo")["replayed"])
            mcp_mounts.write_sql(self.token, "rollback", "UPDATE items SET v='new'", "second")
            conn = db.init_db()
            try:
                ontosql.write_mounted(conn, "rollback", "-- legacy client\nUPDATE items SET v='legacy'")
                ontosql.write_mounted(conn, "rollback", "UPDATE items SET v='new'")
            finally:
                conn.close()
            with self.assertRaisesRegex(ValueError, "later operation"):
                mcp_mounts.rollback_sql(self.token, actor, "second", "undo-second")

    def test_materialization_requires_current_preview_and_atomic_audit(self):
        source = Path(self.temp_dir.name) / "materialize.db"
        with sqlite3.connect(source) as external:
            external.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
            external.execute("INSERT INTO items VALUES (1, 'Item')")
        with patch.dict(os.environ, {"UTOPIA_SQLITE_ROOT": self.temp_dir.name}):
            mcp_writes.mount_database(self.token, "test-source", str(source), "mount-source")
            mcp_writes.map_mounted_table(
                self.token, "test-source", "items", "Item", "name", "id", "map-source"
            )
            conn = db.init_db()
            try:
                preview = ontosql.preview_materialization(conn, "test-source")
                conn.execute(
                    "CREATE TRIGGER fail_materialization_audit BEFORE INSERT ON mcp_write_operations "
                    "WHEN NEW.operation='materialize_mounted' BEGIN SELECT RAISE(ABORT, 'audit failed'); END"
                )
                conn.commit()
            finally:
                conn.close()
            args = (
                self.token, "test-source", preview["source_sha256"], preview["mapping_sha256"], True,
            )
            with self.assertRaises(sqlite3.IntegrityError):
                mcp_writes.materialize_mounted(*args, "fail-audit")
            conn = db.init_db()
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM materialization_batches").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0], 0)
            finally:
                conn.close()
            with sqlite3.connect(source) as external:
                external.execute("INSERT INTO items VALUES (2, 'Changed')")
            with self.assertRaisesRegex(ValueError, "重新预览"):
                mcp_writes.materialize_mounted(*args, "stale-preview")

    def test_multiple_agents_write_independently_and_record_ordered_events(self):
        conn = db.init_db()
        try:
            rbac.create_user(conn, "agent-one", "agent one password", "editor")
            rbac.create_user(conn, "agent-two", "agent two password", "editor")
            tokens = [
                rbac.issue_session(conn, rbac.authenticate(conn, name, password)["id"])["access_token"]
                for name, password in (("agent-one", "agent one password"), ("agent-two", "agent two password"))
            ]
            task_id = trajectory.create_task(conn)["id"]
        finally:
            conn.close()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda token: mcp_writes.create_entity(token, "Independent", "Test", "shared-key"), tokens
            ))
        self.assertNotEqual(results[0]["id"], results[1]["id"])

        def append_event(index):
            connection = db.init_db()
            try:
                return trajectory.record_event(connection, task_id, "browse_semantics", "success")["sequence"]
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=8) as executor:
            sequences = list(executor.map(append_event, range(20)))
        self.assertEqual(sorted(sequences), list(range(1, 21)))

    def test_multiple_network_agents_use_separate_sessions(self):
        conn = db.init_db()
        try:
            tokens = []
            for name in ("network-one", "network-two"):
                rbac.create_user(conn, name, "network user password", "editor")
                user = rbac.authenticate(conn, name, "network user password")
                tokens.append(rbac.issue_session(conn, user["id"])["access_token"])
        finally:
            conn.close()
        server = mcp_server.create_server(http=True)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
        runner = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), log_level="error"))
        thread = threading.Thread(target=runner.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not runner.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(runner.started, "MCP server did not start")

            async def check():
                results = []

                async def agent(token):
                    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http_client:
                        async with Client(streamable_http_client(url, http_client=http_client)) as client:
                            arguments = {"name": "Network agent", "entity_type": "Test", "idempotency_key": "same"}
                            first = await client.call_tool("create_entity", arguments)
                            second = await client.call_tool("create_entity", arguments)
                            self.assertFalse(first.is_error, first.content)
                            self.assertFalse(second.is_error, second.content)
                            self.assertTrue(second.structured_content["replayed"])
                            results.append(first.structured_content["id"])

                async with anyio.create_task_group() as group:
                    for token in tokens:
                        group.start_soon(agent, token)
                self.assertEqual(len(set(results)), 2)

            anyio.run(check)
        finally:
            runner.should_exit = True
            thread.join(timeout=10)
            listener.close()
            self.assertFalse(thread.is_alive(), "MCP server did not stop")

    def test_fact_retry_and_failed_write_are_atomic(self):
        first = mcp_writes.create_entity(self.token, "Subject", "Test", "subject")
        second = mcp_writes.create_entity(self.token, "Object", "Test", "object")
        args = (self.token, first["id"], "related", second["id"], "2025-01-01", None, None, "fact")
        fact = mcp_writes.create_fact(*args)
        replay = mcp_writes.create_fact(*args)
        self.assertEqual(fact["id"], replay["id"])
        self.assertTrue(replay["replayed"])
        with self.assertRaises(sqlite3.IntegrityError):
            mcp_writes.create_fact(
                self.token, first["id"], "related", 999999, "2025-01-01", None, None, "invalid"
            )
        conn = db.init_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 1)
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM mcp_write_operations WHERE idempotency_key='invalid'"
            ).fetchone())
        finally:
            conn.close()

    def test_fact_compensation_preserves_history_and_rejects_dependencies(self):
        first = mcp_writes.create_entity(self.token, "Subject", "Test", "sub")
        second = mcp_writes.create_entity(self.token, "Object", "Test", "obj")
        fact = mcp_writes.create_fact(
            self.token, first["id"], "related", second["id"], "2025-01-01", None, None, "fact-one"
        )
        conn = db.init_db()
        try:
            owner_id = rbac.session_user(conn, self.token)["id"]
            conn.execute("INSERT INTO fact_attributes(fact_id, key, value) VALUES (?, 'k', 'v')", (fact["id"],))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaisesRegex(ValueError, "dependent data"):
            mcp_writes.rollback_created_fact(self.token, owner_id, "fact-one", "undo-blocked")
        conn = db.init_db()
        try:
            conn.execute("DELETE FROM fact_attributes WHERE fact_id=?", (fact["id"],))
            conn.commit()
        finally:
            conn.close()
        result = mcp_writes.rollback_created_fact(self.token, owner_id, "fact-one", "undo")
        self.assertEqual(result["status"], "retracted")
        self.assertTrue(mcp_writes.rollback_created_fact(self.token, owner_id, "fact-one", "undo")["replayed"])
        conn = db.init_db()
        try:
            row = conn.execute("SELECT status, recorded_to FROM facts WHERE id=?", (fact["id"],)).fetchone()
            self.assertEqual(row["status"], "retracted")
            self.assertIsNotNone(row["recorded_to"])
        finally:
            conn.close()
        with self.assertRaisesRegex(ValueError, "already been rolled back"):
            mcp_writes.rollback_created_fact(self.token, owner_id, "fact-one", "undo-again")

    def test_entity_compensation_rejects_dependencies_and_is_idempotent(self):
        created = mcp_writes.create_entity(self.token, "Temporary", "Test", "entity-to-undo")
        other = mcp_writes.create_entity(self.token, "Other", "Test", "other-entity")
        conn = db.init_db()
        try:
            owner_id = rbac.session_user(conn, self.token)["id"]
            conn.execute("INSERT INTO aliases(entity_id, alias) VALUES (?, ?)", (created["id"], "dependency"))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaisesRegex(ValueError, "dependent data"):
            mcp_writes.rollback_created_entity(self.token, owner_id, "entity-to-undo", "blocked-entity-undo")
        conn = db.init_db()
        try:
            conn.execute("DELETE FROM aliases WHERE entity_id=?", (created["id"],))
            conn.commit()
        finally:
            conn.close()
        result = mcp_writes.rollback_created_entity(self.token, owner_id, "entity-to-undo", "entity-undo")
        self.assertEqual(result["status"], "deleted")
        self.assertTrue(mcp_writes.rollback_created_entity(
            self.token, owner_id, "entity-to-undo", "entity-undo"
        )["replayed"])
        conn = db.init_db()
        try:
            self.assertIsNone(conn.execute("SELECT id FROM entities WHERE id=?", (created["id"],)).fetchone())
            self.assertIsNotNone(conn.execute("SELECT id FROM entities WHERE id=?", (other["id"],)).fetchone())
        finally:
            conn.close()

    def test_snapshot_and_offline_restore_to_new_file(self):
        source = mcp_writes.create_entity(self.token, "Snapshot item", "Test", "snapshot-item")
        with patch.dict(os.environ, {"UTOPIA_DATA_ROOT": self.temp_dir.name}):
            job = mcp_maintenance.create_snapshot(self.token, "snapshot")
            self.assertEqual(job["status"], "succeeded")
            self.assertTrue(mcp_maintenance.create_snapshot(self.token, "snapshot")["replayed"])
            self.assertEqual(mcp_maintenance.get_job(self.token, job["id"])["status"], "succeeded")
            target = Path(self.temp_dir.name) / "restored.db"
            digest = job["result"]["sha256"]
            mcp_maintenance.restore_to_new_file(job["id"], target, digest)
            conn = db.init_db(str(target))
            try:
                self.assertEqual(conn.execute(
                    "SELECT name FROM entities WHERE id=?", (source["id"],)
                ).fetchone()["name"], "Snapshot item")
            finally:
                conn.close()
            with self.assertRaises(FileExistsError):
                mcp_maintenance.restore_to_new_file(job["id"], target, digest)
            with self.assertRaises(ValueError):
                mcp_maintenance.restore_to_new_file("../escape", Path(self.temp_dir.name) / "other.db", digest)
            with self.assertRaisesRegex(ValueError, "digest does not match"):
                mcp_maintenance.restore_to_new_file(job["id"], Path(self.temp_dir.name) / "other.db", "0" * 64)

    def test_correct_fact_and_compensate_without_erasing_history(self):
        subject = mcp_writes.create_entity(self.token, "Subject", "Test", "cs")
        before = mcp_writes.create_entity(self.token, "Before", "Test", "cb")
        after = mcp_writes.create_entity(self.token, "After", "Test", "ca")
        fact = mcp_writes.create_fact(
            self.token, subject["id"], "related", before["id"], "2025-01-01", None, None, "cf"
        )
        correction = mcp_writes.correct_fact(self.token, fact["id"], after["id"], "", "correct")
        self.assertEqual(
            correction["corrected_fact_id"],
            mcp_writes.correct_fact(self.token, fact["id"], after["id"], "", "correct")["corrected_fact_id"],
        )
        conn = db.init_db()
        try:
            owner_id = rbac.session_user(conn, self.token)["id"]
        finally:
            conn.close()
        result = mcp_writes.rollback_fact_correction(self.token, owner_id, "correct", "undo-correction")
        conn = db.init_db()
        try:
            rows = conn.execute(
                "SELECT id, object_id, status FROM facts WHERE subject_id=? ORDER BY id", (subject["id"],)
            ).fetchall()
            self.assertEqual([row["status"] for row in rows], ["superseded", "superseded", "active"])
            self.assertEqual(rows[-1]["object_id"], before["id"])
            self.assertEqual(rows[-1]["id"], result["compensating_fact_id"])
        finally:
            conn.close()
        self.assertTrue(mcp_writes.rollback_fact_correction(
            self.token, owner_id, "correct", "undo-correction"
        )["replayed"])
        with self.assertRaisesRegex(ValueError, "already been rolled back"):
            mcp_writes.rollback_fact_correction(self.token, owner_id, "correct", "undo-new-key")

    def test_correction_failure_does_not_commit_partial_changes(self):
        subject = mcp_writes.create_entity(self.token, "Subject", "Test", "fs")
        before = mcp_writes.create_entity(self.token, "Before", "Test", "fb")
        after = mcp_writes.create_entity(self.token, "After", "Test", "fa")
        fact = mcp_writes.create_fact(
            self.token, subject["id"], "related", before["id"], "2025-01-01", None, None, "ff"
        )
        with patch("app.mcp_writes.reason.retract_derived", side_effect=ValueError("inference failure")):
            with self.assertRaisesRegex(ValueError, "inference failure"):
                mcp_writes.correct_fact(self.token, fact["id"], after["id"], "", "failed-correct")
        conn = db.init_db()
        try:
            rows = conn.execute("SELECT id, status FROM facts WHERE subject_id=?", (subject["id"],)).fetchall()
            self.assertEqual([(row["id"], row["status"]) for row in rows], [(fact["id"], "active")])
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM mcp_write_operations WHERE idempotency_key='failed-correct'"
            ).fetchone())
        finally:
            conn.close()

    def test_snapshot_failure_is_recorded(self):
        with patch.dict(os.environ, {"UTOPIA_DATA_ROOT": self.temp_dir.name}), patch.object(
            mcp_maintenance, "_backup_new", side_effect=OSError("disk unavailable")
        ):
            with self.assertRaises(OSError):
                mcp_maintenance.create_snapshot(self.token, "failed-snapshot")
            result = mcp_maintenance.create_snapshot(self.token, "failed-snapshot")
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["error"], "OSError")
            self.assertTrue(result["replayed"])

    def test_maintenance_and_compensation_through_mcp(self):
        async def check():
            async with Client(mcp_server.create_server()) as client:
                first = await client.call_tool(
                    "create_entity", {"name": "First", "entity_type": "Test", "idempotency_key": "mcp-first"}
                )
                second = await client.call_tool(
                    "create_entity", {"name": "Second", "entity_type": "Test", "idempotency_key": "mcp-second"}
                )
                self.assertFalse(first.is_error, first.content)
                self.assertFalse(second.is_error, second.content)
                fact = await client.call_tool("create_fact", {
                    "subject_id": first.structured_content["id"], "object_id": second.structured_content["id"],
                    "predicate": "related", "valid_from": "2025-01-01", "idempotency_key": "mcp-fact"
                })
                self.assertFalse(fact.is_error, fact.content)
                operations = await client.call_tool("list_write_operations", {})
                record = next(
                    entry for entry in operations.structured_content["operations"]
                    if entry["idempotency_key"] == "mcp-fact"
                )
                undo = await client.call_tool("rollback_created_fact", {
                    "original_actor_id": record["actor_user_id"], "original_key": "mcp-fact",
                    "idempotency_key": "mcp-undo",
                })
                self.assertFalse(undo.is_error, undo.content)
                self.assertEqual(undo.structured_content["status"], "retracted")
                document = await client.call_tool("ingest_document", {
                    "title": "Source", "content": "Evidence source", "document_type": "text",
                    "idempotency_key": "mcp-ingest",
                })
                self.assertFalse(document.is_error, document.content)
                reference = await client.call_tool("add_evidence", {
                    "semantic_object_id": "runtime_type:Test", "source_type": "document",
                    "source_id": str(document.structured_content["id"]), "idempotency_key": "mcp-reference",
                })
                self.assertFalse(reference.is_error, reference.content)
                active = await client.call_tool("create_fact", {
                    "subject_id": first.structured_content["id"], "object_id": second.structured_content["id"],
                    "predicate": "related", "valid_from": "2025-01-01", "idempotency_key": "mcp-active",
                })
                self.assertFalse(active.is_error, active.content)
                candidate = {
                    "subject_id": first.structured_content["id"], "object_id": first.structured_content["id"],
                    "predicate": "related", "valid_from": "2025-01-01",
                }
                preview = await client.call_tool("detect_conflicts", candidate)
                self.assertFalse(preview.is_error, preview.content)
                self.assertEqual(len(preview.structured_content["conflicts"]), 1)
                resolved = await client.call_tool("resolve_conflict", {
                    **candidate, "resolution": "reject", "idempotency_key": "mcp-resolve",
                })
                self.assertFalse(resolved.is_error, resolved.content)
                self.assertEqual(resolved.structured_content["resolution"], "reject")
                snapshot = await client.call_tool("create_database_snapshot", {"idempotency_key": "mcp-backup"})
                self.assertFalse(snapshot.is_error, snapshot.content)
                status = await client.call_tool("get_maintenance_job", {"job_id": snapshot.structured_content["id"]})
                self.assertEqual(status.structured_content["status"], "succeeded")
                integrity = await client.call_tool("check_database_integrity", {"idempotency_key": "mcp-check"})
                self.assertFalse(integrity.is_error, integrity.content)
                self.assertEqual(integrity.structured_content["result"]["integrity"], "ok")

        with patch.dict(os.environ, {"UTOPIA_DATA_ROOT": self.temp_dir.name, "UTOPIA_MCP_STDIO_TOKEN": self.token}):
            anyio.run(check)

    def test_ingest_and_evidence_are_atomic_and_idempotent(self):
        created = mcp_writes.ingest_document(self.token, "Policy", "Accounts reviewed monthly", "text", "ingest")
        replay = mcp_writes.ingest_document(self.token, "Policy", "Accounts reviewed monthly", "text", "ingest")
        self.assertEqual(created["id"], replay["id"])
        self.assertTrue(replay["replayed"])
        ref = mcp_writes.add_evidence(
            self.token, "runtime_type:Account", "document", str(created["id"]), "paragraph:1", "Policy", "ref"
        )
        replay_ref = mcp_writes.add_evidence(
            self.token, "runtime_type:Account", "document", str(created["id"]), "paragraph:1", "Policy", "ref"
        )
        self.assertEqual(ref["reference"]["id"], replay_ref["reference"]["id"])
        self.assertTrue(replay_ref["replayed"])
        with self.assertRaises(ValueError):
            mcp_writes.ingest_document(self.token, "Invalid", "{", "json", "invalid-json")
        conn = db.init_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM semantic_evidence_refs").fetchone()[0], 1)
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM mcp_write_operations WHERE idempotency_key='invalid-json'"
            ).fetchone())
        finally:
            conn.close()

    def test_document_rollback_checks_evidence_and_index(self):
        created = mcp_writes.ingest_document(self.token, "Temporary", "Temporary source text", "text", "doc-undo")
        conn = db.init_db()
        try:
            owner_id = rbac.session_user(conn, self.token)["id"]
        finally:
            conn.close()
        mcp_writes.add_evidence(
            self.token, "runtime_type:Thing", "document", str(created["id"]), "", "", "doc-evidence",
        )
        with self.assertRaisesRegex(ValueError, "dependent data"):
            mcp_writes.rollback_ingested_document(self.token, owner_id, "doc-undo", "blocked-doc-undo")
        clean = mcp_writes.ingest_document(self.token, "Unused", "Unused source text", "text", "doc-clean")
        result = mcp_writes.rollback_ingested_document(self.token, owner_id, "doc-clean", "undo-doc-clean")
        self.assertEqual(result["status"], "deleted")
        self.assertTrue(mcp_writes.rollback_ingested_document(
            self.token, owner_id, "doc-clean", "undo-doc-clean"
        )["replayed"])
        conn = db.init_db()
        try:
            self.assertIsNone(conn.execute("SELECT id FROM documents WHERE id=?", (clean["id"],)).fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?", (clean["id"],)).fetchone()[0], 0)
            self.assertIsNotNone(conn.execute("SELECT id FROM documents WHERE id=?", (created["id"],)).fetchone())
        finally:
            conn.close()

    def test_conflict_close_retracts_dependent_inferences_atomically(self):
        subject = mcp_writes.create_entity(self.token, "Subject", "Thing", "x")
        old = mcp_writes.create_entity(self.token, "Old", "Thing", "y")
        new = mcp_writes.create_entity(self.token, "New", "Thing", "z")
        parent = mcp_writes.create_entity(self.token, "Parent", "Thing", "w")
        original = mcp_writes.create_fact(
            self.token, subject["id"], "located_in", old["id"], "2025-01-01", None, None, "old-fact"
        )
        mcp_writes.create_fact(
            self.token, old["id"], "located_in", parent["id"], "2025-01-01", None, None, "parent-fact"
        )
        conn = db.init_db()
        try:
            self.assertEqual(reason.derive_transitive(conn), 1)
        finally:
            conn.close()
        args = (
            self.token, subject["id"], "located_in", new["id"], "2025-01-01",
            None, None, "close", "", "resolve",
        )
        result = mcp_writes.resolve_conflict(*args)
        self.assertEqual(result["conflicts"], [original["id"]])
        self.assertEqual(result["retracted"], 1)
        self.assertTrue(mcp_writes.resolve_conflict(*args)["replayed"])
        conn = db.init_db()
        try:
            self.assertEqual(conn.execute(
                "SELECT status FROM facts WHERE subject_id=? AND object_id=? AND derived=1",
                (subject["id"], parent["id"]),
            ).fetchone()["status"], "retracted")
        finally:
            conn.close()

    def test_maintenance_and_compensation_require_admin(self):
        conn = db.init_db()
        try:
            tokens = {}
            for role in ("viewer", "editor"):
                rbac.create_user(conn, role, "strong role password", role)
                user = rbac.authenticate(conn, role, "strong role password")
                tokens[role] = rbac.issue_session(conn, user["id"])["access_token"]
        finally:
            conn.close()
        with patch.dict(os.environ, {"UTOPIA_DATA_ROOT": self.temp_dir.name}):
            for role in ("viewer", "editor"):
                with self.subTest(role=role):
                    with self.assertRaises(PermissionError):
                        mcp_maintenance.create_snapshot(tokens[role], "no-snapshot")
                    with self.assertRaises(PermissionError):
                        mcp_maintenance.check_integrity(tokens[role], "no-check")
                    with self.assertRaises(PermissionError):
                        mcp_writes.rollback_created_fact(tokens[role], 1, "missing", "no-rollback")
            with self.assertRaises(PermissionError):
                mcp_writes.ingest_document(tokens["viewer"], "Denied", "text", "text", "no-ingest")

    def test_ontology_candidate_auto_publish_checks_evidence_and_parent(self):
        conn = db.init_db()
        try:
            source_id = conn.execute(
                "INSERT INTO documents(title, content) VALUES (?, ?)",
                ("Glossary", "An account identifies a customer"),
            ).lastrowid
            draft = {
                "name": "Business",
                "entityTypes": [{"id": "account", "name": "Account", "properties": []}],
                "relationships": [],
                "sourceEvidence": [{
                    "element_id": "account", "source_id": f"document:{source_id}",
                    "locator": "An account identifies a customer",
                }],
            }
            document = ontology_documents.create_document(conn, draft)
            rbac.create_user(conn, "editor", "another strong password", "editor")
            editor = rbac.authenticate(conn, "editor", "another strong password")
            editor_token = rbac.issue_session(conn, editor["id"])["access_token"]
        finally:
            conn.close()

        updated = mcp_writes.save_ontology_draft(
            editor_token, document["id"], document["version"], draft, "save"
        )
        with self.assertRaisesRegex(ValueError, "version changed"):
            mcp_writes.save_ontology_draft(editor_token, document["id"], document["version"], draft, "stale")
        first = mcp_writes.create_ontology_candidate(
            editor_token, document["id"], updated["draft_version"], "candidate-one"
        )
        second = mcp_writes.create_ontology_candidate(
            editor_token, document["id"], updated["draft_version"], "candidate-two"
        )
        with self.assertRaises(PermissionError):
            mcp_writes.publish_ontology_candidate(editor_token, first["candidate_id"], "publish-editor")
        evaluation = mcp_writes.evaluate_ontology_candidate(editor_token, first["candidate_id"], "evaluate")
        self.assertTrue(evaluation["report"]["passed"])
        published = mcp_writes.publish_ontology_candidate(self.token, first["candidate_id"], "publish")
        self.assertFalse(published["replayed"])
        self.assertTrue(mcp_writes.publish_ontology_candidate(
            self.token, first["candidate_id"], "publish"
        )["replayed"])
        with self.assertRaisesRegex(ValueError, "Active parent changed"):
            mcp_writes.publish_ontology_candidate(self.token, second["candidate_id"], "old-parent")

        third = mcp_writes.create_ontology_candidate(
            editor_token, document["id"], updated["draft_version"], "candidate-three"
        )
        mcp_writes.publish_ontology_candidate(self.token, third["candidate_id"], "publish-three")
        with self.assertRaisesRegex(ValueError, "Active ontology version changed"):
            mcp_writes.activate_ontology_version(
                self.token, document["id"], first["candidate_id"], first["candidate_id"], "old-active"
            )
        activated = mcp_writes.activate_ontology_version(
            self.token, document["id"], first["candidate_id"], third["candidate_id"], "rollback"
        )
        self.assertEqual(activated["active_version_id"], first["candidate_id"])
        fourth = mcp_writes.create_ontology_candidate(
            editor_token, document["id"], updated["draft_version"], "candidate-four"
        )
        conn = db.init_db()
        try:
            conn.execute("UPDATE documents SET content='changed' WHERE id=?", (source_id,))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaisesRegex(ValueError, "evaluation failed"):
            mcp_writes.publish_ontology_candidate(self.token, fourth["candidate_id"], "stale-evidence")
        conn = db.init_db()
        try:
            active = ontology_versions.get_active_version(conn, document["id"])
            self.assertEqual(active["id"], first["candidate_id"])
            failed = ontology_versions.get_version(conn, fourth["candidate_id"])
            self.assertEqual(failed["status"], "candidate")
            self.assertFalse(failed["evaluation"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
