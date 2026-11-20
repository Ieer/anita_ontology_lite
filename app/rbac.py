"""Password storage, expiring bearer sessions, and role checks."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

ROLES = ("viewer", "editor", "admin", "owner")
_LEVEL = {"viewer": 0, "editor": 1, "admin": 2, "owner": 3}
SESSION_HOURS = 12


class LoginThrottled(ValueError):
    pass


def create_user(conn: sqlite3.Connection, username: str, password: str, role: str = "viewer") -> None:
    username = username.strip()
    if not username:
        raise ValueError("用户名不能为空")
    if len(password) < 12:
        raise ValueError("密码至少需要 12 个字符")
    if role not in ROLES:
        raise ValueError(f"role 必须是 {ROLES} 之一，收到 {role!r}")
    conn.execute(
        "INSERT INTO users(username, password_hash, role) VALUES (?, ?, ?)",
        (username, _hash(password), role),
    )
    conn.commit()


def create_initial_owner(
    conn: sqlite3.Connection, username: str, password: str, *, must_change_password: bool = False
) -> None:
    """Atomically bootstrap the only first owner."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if user_count(conn):
            raise PermissionError("初始 owner 已创建")
        username = username.strip()
        if not username:
            raise ValueError("用户名不能为空")
        minimum = 8 if must_change_password else 12
        if len(password) < minimum:
            raise ValueError(f"密码至少需要 {minimum} 个字符")
        conn.execute(
            "INSERT INTO users(username, password_hash, role, must_change_password) VALUES (?, ?, 'owner', ?)",
            (username, _hash(password), int(must_change_password)),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def user_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def authenticate(conn: sqlite3.Connection, username: str, password: str) -> dict | None:
    r = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if r and _verify(password, r["password_hash"]):
        if not r["password_hash"].startswith("scrypt$"):
            conn.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (_hash(password), r["id"]),
            )
            conn.commit()
        return dict(r)
    return None


def login(conn: sqlite3.Connection, username: str, password: str) -> dict | None:
    """Share the failed-login budget between browser and API entry points."""
    username = username.strip()
    identity = _token_hash(username)
    now = int(time.time())
    with conn:
        conn.execute("DELETE FROM auth_login_attempts WHERE window_start<=?", (now - 900,))
        row = conn.execute(
            "SELECT attempts FROM auth_login_attempts WHERE identity_hash=?", (identity,)
        ).fetchone()
        if row and row["attempts"] >= 5:
            raise LoginThrottled("尝试次数过多，请在 15 分钟后重试。")
        conn.execute(
            "INSERT INTO auth_login_attempts VALUES (?, ?, 1) "
            "ON CONFLICT(identity_hash) DO UPDATE SET attempts=attempts+1",
            (identity, now),
        )
    user = authenticate(conn, username, password)
    if user:
        with conn:
            conn.execute("DELETE FROM auth_login_attempts WHERE identity_hash=?", (identity,))
    return user


def change_credentials(
    conn: sqlite3.Connection, user_id: int, current_password: str,
    username: str, new_password: str = "",
) -> None:
    username = username.strip()
    if not username or len(username) > 80:
        raise ValueError("用户名需为 1–80 个字符")
    conn.execute("BEGIN IMMEDIATE")
    try:
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not user or not _verify(current_password, user["password_hash"]):
            raise ValueError("当前密码不正确")
        if user["must_change_password"] and not new_password:
            raise ValueError("首次登录必须设置新密码")
        if new_password:
            if len(new_password) < 12:
                raise ValueError("新密码至少需要 12 个字符")
            if _verify(new_password, user["password_hash"]):
                raise ValueError("新密码不能与当前密码相同")
        elif username == user["username"]:
            raise ValueError("请修改用户名或填写新密码")
        conn.execute(
            "UPDATE users SET username=?, password_hash=?, must_change_password=0 WHERE id=?",
            (username, _hash(new_password) if new_password else user["password_hash"], user_id),
        )
        conn.execute(
            "UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), user_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def issue_session(conn: sqlite3.Connection, user_id: int) -> dict[str, str]:
    token = secrets.token_urlsafe(32)
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO auth_sessions(user_id, token_hash, expires_at) VALUES (?, ?, ?)",
        (user_id, _token_hash(token), expires_at),
    )
    conn.commit()
    return {"access_token": token, "token_type": "bearer", "expires_at": expires_at}


def session_user(conn: sqlite3.Connection, token: str) -> dict | None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT u.id, u.username, u.role, u.must_change_password FROM auth_sessions s "
        "JOIN users u ON u.id=s.user_id "
        "WHERE s.token_hash=? AND s.revoked_at IS NULL AND s.expires_at>?",
        (_token_hash(token), now),
    ).fetchone()
    return dict(row) if row else None


def revoke_session(conn: sqlite3.Connection, token: str) -> bool:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cursor = conn.execute(
        "UPDATE auth_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
        (now, _token_hash(token)),
    )
    conn.commit()
    return cursor.rowcount > 0


def list_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT id, username, role FROM users ORDER BY id").fetchall()


def has_role(user: dict | None, *roles: str) -> bool:
    """判断用户是否具备 roles 中任一角色（按权限等级取最高）。"""
    if not user or user.get("role") not in _LEVEL:
        return False
    needed = min((_LEVEL.get(r, -1) for r in roles), default=-1)
    return _LEVEL[user["role"]] >= needed


def _hash(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def _verify(password: str, stored: str) -> bool:
    try:
        if stored.startswith("scrypt$"):
            algorithm, n, r, p, salt_hex, digest_hex = stored.split("$", 5)
            if algorithm != "scrypt":
                return False
            actual = hashlib.scrypt(
                password.encode(),
                salt=bytes.fromhex(salt_hex),
                n=int(n),
                r=int(r),
                p=int(p),
                dklen=len(bytes.fromhex(digest_hex)),
            )
            return hmac.compare_digest(actual.hex(), digest_hex)
        salt, digest = stored.split("$", 1)
        legacy = hashlib.sha256((salt + password).encode()).hexdigest()
        return hmac.compare_digest(legacy, digest)
    except (ValueError, TypeError):
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


if __name__ == "__main__":
    import argparse
    import getpass
    from . import db

    parser = argparse.ArgumentParser(description="初始化管理员；已有用户时拒绝覆盖。")
    parser.add_argument("--username", default="admin")
    args = parser.parse_args()
    password = os.environ.get("UTOPIA_INITIAL_ADMIN_PASSWORD") or getpass.getpass("初始管理员密码: ")
    connection = db.init_db()
    try:
        create_initial_owner(connection, args.username, password, must_change_password=True)
    except (ValueError, PermissionError) as error:
        parser.exit(1, f"{error}\n")
    finally:
        connection.close()
    print("管理员已创建，首次登录需修改密码。")
