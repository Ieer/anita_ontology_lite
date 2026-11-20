import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import api, db


class RbacApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "rbac.db"
        self.get_conn_patcher = patch.object(
            api,
            "get_conn",
            lambda: db.init_db(str(self.database_path)),
        )
        self.get_conn_patcher.start()
        self.client = TestClient(api.app, client=("198.51.100.10", 12345))

    def tearDown(self):
        self.get_conn_patcher.stop()
        self.temp_dir.cleanup()

    def test_owner_bootstrap_tokens_roles_logout_and_scrypt(self):
        password = "correct horse battery"
        with patch.object(api, "_is_local_request", return_value=False), patch.dict(
            os.environ, {"UTOPIA_LOCAL_ADMIN_TOKEN": "bootstrap-secret"}
        ):
            bootstrap = self.client.post(
                "/api/users",
                json={"username": "owner", "password": password, "role": "viewer"},
                headers={"x-utopia-local-token": "bootstrap-secret"},
            )
            self.assertEqual(bootstrap.status_code, 200, bootstrap.text)
            self.assertEqual(bootstrap.json()["role"], "owner")

            unauthenticated = self.client.get("/api/entities")
            self.assertEqual(unauthenticated.status_code, 401)

            owner_login = self.client.post(
                "/api/users/auth",
                json={"username": "owner", "password": password},
            )
            self.assertEqual(owner_login.status_code, 200, owner_login.text)
            owner_token = owner_login.json()["access_token"]
            owner_headers = {"Authorization": f"Bearer {owner_token}"}

            created = self.client.post(
                "/api/users",
                json={"username": "editor", "password": "another strong password", "role": "editor"},
                headers=owner_headers,
            )
            self.assertEqual(created.status_code, 200, created.text)

            editor_login = self.client.post(
                "/api/users/auth",
                json={"username": "editor", "password": "another strong password"},
            )
            editor_headers = {"Authorization": f"Bearer {editor_login.json()['access_token']}"}
            self.assertEqual(self.client.get("/api/entities", headers=editor_headers).status_code, 200)
            self.assertEqual(self.client.get("/api/users", headers=editor_headers).status_code, 403)
            self.assertEqual(
                self.client.post(
                    "/api/entities",
                    json={"name": "Allowed editor write"},
                    headers=editor_headers,
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/api/resolution/merge",
                    json={"keep_id": 1, "merge_id": 2},
                    headers=editor_headers,
                ).status_code,
                403,
            )

            connection = db.init_db(str(self.database_path))
            stored = connection.execute("SELECT password_hash FROM users WHERE username='owner'").fetchone()
            stored_token = connection.execute("SELECT token_hash FROM auth_sessions").fetchone()
            connection.close()
            self.assertTrue(stored["password_hash"].startswith("scrypt$"))
            self.assertNotEqual(stored_token["token_hash"], owner_token)

            logout = self.client.post("/api/users/logout", headers=editor_headers)
            self.assertTrue(logout.json()["revoked"])
            self.assertEqual(self.client.get("/api/entities", headers=editor_headers).status_code, 401)

    def test_remote_owner_bootstrap_requires_admin_token(self):
        with patch.object(api, "_is_local_request", return_value=False), patch.dict(
            os.environ, {"UTOPIA_LOCAL_ADMIN_TOKEN": "bootstrap-secret"}
        ):
            denied = self.client.post(
                "/api/users",
                json={"username": "owner", "password": "correct horse battery"},
            )
            self.assertEqual(denied.status_code, 403)

    def test_forwarded_loopback_address_is_not_trusted_for_bootstrap(self):
        denied = self.client.post(
            "/api/users",
            json={"username": "owner", "password": "correct horse battery"},
            headers={"x-forwarded-for": "127.0.0.1"},
        )
        self.assertEqual(denied.status_code, 403)


if __name__ == "__main__":
    unittest.main()
