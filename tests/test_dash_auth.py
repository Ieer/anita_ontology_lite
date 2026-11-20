import re
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import dash_app
from app import api, db, rbac
from fastapi.testclient import TestClient


class DashAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = str(Path(self.temp.name) / "auth.db")
        self.db_patch = patch.object(db, "DB_PATH", self.database)
        self.db_patch.start()
        self.initial_password = secrets.token_urlsafe(6)
        with closing(db.init_db()) as conn:
            rbac.create_initial_owner(conn, "admin", self.initial_password, must_change_password=True)
        self.client = dash_app.app.server.test_client()

    def tearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    def csrf(self, client, path="/login"):
        page = client.get(path)
        match = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))
        self.assertIsNotNone(match, page.get_data(as_text=True))
        return match.group(1)

    def login(self, client=None, username="admin", password=None, next_path="/"):
        client = client or self.client
        return client.post("/login", data={
            "username": username, "password": password or self.initial_password,
            "csrf_token": self.csrf(client), "next": next_path,
        })

    def change(self, **overrides):
        data = {
            "csrf_token": self.csrf(self.client, "/account"),
            "username": "administrator", "current_password": self.initial_password,
            "new_password": "a new private passphrase", "confirm_password": "a new private passphrase",
        }
        data.update(overrides)
        return self.client.post("/account", data=data)

    def test_anonymous_pages_and_dash_data_require_login(self):
        for path in ("/", "/designer", "/data", "/account", "/share/snapshot"):
            self.assertTrue(self.client.get(path).location.startswith("/login"), path)
        for path in ("/_dash-layout", "/_dash-dependencies", "/auth/status"):
            self.assertEqual(self.client.get(path).status_code, 401, path)
        self.assertEqual(self.client.post("/_dash-update-component", json={}).status_code, 401)
        login = self.client.get("/login")
        self.assertEqual(login.status_code, 200)
        self.assertIn("欢迎回来", login.get_data(as_text=True))
        self.assertEqual(login.headers["Cache-Control"], "no-store")
        self.assertIn("HttpOnly", login.headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", login.headers["Set-Cookie"])
        self.assertNotIn(self.initial_password, login.get_data(as_text=True))
        with self.client.get("/assets/auth.css") as response:
            self.assertEqual(response.status_code, 200)

    def test_rotation_changes_identity_revokes_all_sessions_and_persists(self):
        self.assertEqual(self.login().location, "/account")
        other = dash_app.app.server.test_client()
        self.assertEqual(self.login(other).status_code, 303)
        self.assertEqual(self.client.get("/").location, "/account")
        self.assertEqual(self.client.get("/_dash-layout").status_code, 428)
        self.assertEqual(self.client.post("/_dash-update-component", json={}).status_code, 428)
        with closing(db.init_db()) as conn:
            token = rbac.issue_session(conn, 1)["access_token"]
        self.assertEqual(self.change().location, "/login?updated=1")
        self.assertEqual(other.get("/auth/status").status_code, 401)
        self.assertEqual(self.client.get("/auth/status").status_code, 401)
        with closing(db.init_db()) as conn:
            self.assertIsNone(rbac.session_user(conn, token))
            self.assertIsNone(rbac.authenticate(conn, "admin", self.initial_password))
            self.assertFalse(rbac.authenticate(conn, "administrator", "a new private passphrase")["must_change_password"])
            with self.assertRaises(PermissionError):
                rbac.create_initial_owner(conn, "admin", self.initial_password, must_change_password=True)
        self.assertEqual(self.login(username="administrator", password="a new private passphrase").location, "/")
        self.assertEqual(self.client.get("/_dash-layout").status_code, 200)
        with self.client.session_transaction() as session:
            browser_token = session["access_token"]
        logout = self.client.post("/logout", data={"csrf_token": self.csrf(self.client, "/account")})
        self.assertEqual(logout.location, "/login")
        with closing(db.init_db()) as conn:
            self.assertIsNone(rbac.session_user(conn, browser_token))

    def test_invalid_changes_leave_credentials_and_sessions_intact(self):
        self.login()
        for changes in (
            {"current_password": "incorrect"},
            {"new_password": "", "confirm_password": ""},
            {"new_password": "short", "confirm_password": "short"},
            {"confirm_password": "mismatch"},
            {"username": " "},
        ):
            self.assertEqual(self.change(**changes).status_code, 400)
        with closing(db.init_db()) as conn:
            rbac.create_user(conn, "taken", "a separate private password")
        self.assertEqual(self.change(username="taken").status_code, 409)
        with closing(db.init_db()) as conn:
            self.assertTrue(rbac.authenticate(conn, "admin", self.initial_password)["must_change_password"])
        self.assertEqual(self.client.get("/account").status_code, 200)

    def test_csrf_and_cross_origin_requests_are_rejected(self):
        self.client.get("/login")
        self.assertEqual(self.client.post("/login", data={
            "username": "admin", "password": self.initial_password,
        }).status_code, 400)
        self.login()
        self.assertEqual(self.client.post("/account", data={}).status_code, 400)
        self.assertEqual(self.client.post("/logout", data={}).status_code, 400)
        self.assertEqual(self.client.post("/logout", data={
            "csrf_token": self.csrf(self.client, "/account"),
        }, headers={"Origin": "https://other.invalid"}).status_code, 403)
        self.change()
        self.login(username="administrator", password="a new private passphrase")
        self.assertEqual(self.client.post("/_dash-update-component", json={}).status_code, 403)
        self.assertEqual(self.client.post("/_dash-update-component", json={},
            headers={"Origin": "https://other.invalid"}).status_code, 403)

    def test_login_throttle_is_shared_with_api_and_expires(self):
        with patch("app.rbac.time.time", return_value=10000):
            for _ in range(5):
                self.assertEqual(self.login(password="incorrect").status_code, 401)
            self.assertEqual(self.login().status_code, 429)
            response = TestClient(api.app).post("/api/users/auth", json={
                "username": "admin", "password": self.initial_password,
            })
            self.assertEqual(response.status_code, 429)
        with patch("app.rbac.time.time", return_value=10901):
            self.assertEqual(self.login().status_code, 303)

    def test_api_cannot_bypass_first_login_password_change(self):
        client = TestClient(api.app, client=("198.51.100.10", 12345))
        response = client.post("/api/users/auth", json={
            "username": "admin", "password": self.initial_password,
        })
        self.assertTrue(response.json()["must_change_password"])
        headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
        self.assertEqual(client.get("/api/entities", headers=headers).status_code, 403)
        self.assertEqual(client.post("/api/users/logout", headers=headers).status_code, 200)

    def test_expired_session_and_viewer_cannot_access_workbench(self):
        self.login()
        with closing(db.init_db()) as conn:
            conn.execute("UPDATE auth_sessions SET expires_at='2000-01-01'")
            conn.commit()
            rbac.create_user(conn, "viewer", "a read only password")
        self.assertEqual(self.client.get("/auth/status").status_code, 401)
        self.assertEqual(self.login(username="viewer", password="a read only password").status_code, 403)

    def test_username_only_change_and_safe_return_path(self):
        self.login()
        self.change()
        self.assertEqual(self.login(
            username="administrator", password="a new private passphrase",
            next_path="//untrusted.invalid",
        ).location, "/")
        self.assertEqual(self.change(
            username="renamed", current_password="a new private passphrase",
            new_password="", confirm_password="",
        ).status_code, 303)
        self.assertEqual(self.login(
            username="renamed", password="a new private passphrase", next_path="/catalogue",
        ).location, "/catalogue")

    def test_existing_users_migrate_without_changing_password(self):
        old_path = str(Path(self.temp.name) / "old.db")
        password_hash = rbac._hash("an existing passphrase")
        with sqlite3.connect(old_path) as conn:
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT, role TEXT)")
            conn.execute("INSERT INTO users VALUES (1, 'existing', ?, 'owner')", (password_hash,))
        with closing(db.init_db(old_path)) as conn:
            user = rbac.authenticate(conn, "existing", "an existing passphrase")
            self.assertEqual(user["password_hash"], password_hash)
            self.assertEqual(user["must_change_password"], 0)


if __name__ == "__main__":
    unittest.main()
