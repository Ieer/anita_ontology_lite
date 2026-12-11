"""On-demand database snapshots and non-destructive offline restore."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import sqlite_vec

from . import db, local_data, ontosql, rbac


def _admin(conn: sqlite3.Connection, token: str) -> dict:
    user = rbac.session_user(conn, token) if token else None
    if not user or user["must_change_password"] or not rbac.has_role(user, "admin"):
        raise PermissionError("A valid admin session is required")
    return user


def _start_job(token: str, key: str, kind: str) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(key, str) or not key.strip() or len(key) > 200:
        raise ValueError("idempotency_key must contain 1 to 200 characters")
    key = key.strip()
    conn = db.init_db()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            user = _admin(conn, token)
            existing = conn.execute(
                "SELECT * FROM mcp_maintenance_jobs WHERE actor_user_id=? AND idempotency_key=?",
                (user["id"], key),
            ).fetchone()
            if existing:
                if existing["kind"] != kind:
                    raise ValueError("idempotency_key was used for another maintenance job")
                return existing["id"], {**_job(existing), "replayed": True}
            job_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO mcp_maintenance_jobs(id, actor_user_id, idempotency_key, kind, status) "
                "VALUES (?, ?, ?, ?, 'running')",
                (job_id, user["id"], key, kind),
            )
    finally:
        conn.close()
    return job_id, None


def create_snapshot(token: str, key: str) -> dict[str, Any]:
    job_id, existing = _start_job(token, key, "snapshot")
    if existing is not None:
        return existing
    try:
        directory = local_data.data_root() / "backups"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = directory / f"{job_id}.sqlite"
        _backup_new(Path(db.DB_PATH), destination)
        digest = _sha256(destination)
    except Exception as error:
        _finish(job_id, "failed", {}, type(error).__name__)
        raise
    result = {"snapshot_id": job_id, "sha256": digest}
    _finish(job_id, "succeeded", result, "")
    return {"id": job_id, "kind": "snapshot", "status": "succeeded",
            "result": result, "error": "", "replayed": False}


def create_mounted_snapshot(token: str, mount_name: str, key: str) -> dict[str, Any]:
    if not isinstance(mount_name, str) or not mount_name.strip() or len(mount_name) > 80:
        raise ValueError("mount_name must contain 1 to 80 characters")
    mount_name = mount_name.strip()
    kind = f"mounted_snapshot:{mount_name}"
    job_id, existing = _start_job(token, key, kind)
    if existing is not None:
        return existing
    try:
        conn = db.init_db()
        try:
            _admin(conn, token)
            source = Path(ontosql.mounted_source_path(conn, mount_name))
        finally:
            conn.close()
        directory = local_data.data_root() / "backups"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = directory / f"{job_id}.sqlite"
        _backup_new(source, destination)
        digest = _sha256(destination)
    except Exception as error:
        _finish(job_id, "failed", {}, type(error).__name__)
        raise
    result = {"snapshot_id": job_id, "sha256": digest, "mount_name": mount_name}
    _finish(job_id, "succeeded", result, "")
    return {"id": job_id, "kind": kind, "status": "succeeded",
            "result": result, "error": "", "replayed": False}


def check_integrity(token: str, key: str) -> dict[str, Any]:
    job_id, existing = _start_job(token, key, "integrity_check")
    if existing is not None:
        return existing
    try:
        source = Path(db.DB_PATH).resolve(strict=True)
        conn = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            conn.enable_load_extension(True)
            try:
                sqlite_vec.load(conn)
            finally:
                conn.enable_load_extension(False)
            deadline = time.monotonic() + 60
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            rows = conn.execute("PRAGMA quick_check(10)").fetchall()
            if rows != [("ok",)]:
                raise RuntimeError("Database integrity check failed")
        finally:
            conn.close()
    except Exception as error:
        _finish(job_id, "failed", {}, type(error).__name__)
        raise
    result = {"integrity": "ok"}
    _finish(job_id, "succeeded", result, "")
    return {"id": job_id, "kind": "integrity_check", "status": "succeeded",
            "result": result, "error": "", "replayed": False}


def get_job(token: str, job_id: str) -> dict[str, Any]:
    conn = db.init_db()
    try:
        _admin(conn, token)
        row = conn.execute("SELECT * FROM mcp_maintenance_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError("Maintenance job does not exist")
        return _job(row)
    finally:
        conn.close()


def _job(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"], "kind": row["kind"], "status": row["status"],
        "result": json.loads(row["result_json"]), "error": row["error"],
    }


def _finish(job_id: str, status: str, result: dict[str, Any], error: str) -> None:
    conn = db.init_db()
    try:
        with conn:
            cursor = conn.execute(
                "UPDATE mcp_maintenance_jobs SET status=?, result_json=?, error=?, "
                "completed_at=datetime('now') WHERE id=? AND status='running'",
                (status, json.dumps(result), error, job_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Maintenance job state changed unexpectedly")
    finally:
        conn.close()


def _backup_new(source: Path, destination: Path) -> None:
    source = source.expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Source database is not a regular file")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Destination already exists")
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        source_conn = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            target_conn = sqlite3.connect(destination)
            try:
                deadline = time.monotonic() + 60

                def progress(_status: int, _remaining: int, _total: int) -> None:
                    if time.monotonic() > deadline:
                        raise TimeoutError("Database backup exceeded 60 seconds")

                source_conn.backup(target_conn, pages=256, progress=progress, sleep=0.05)
                target_conn.enable_load_extension(True)
                try:
                    sqlite_vec.load(target_conn)
                finally:
                    target_conn.enable_load_extension(False)
                target_conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                result = target_conn.execute("PRAGMA quick_check").fetchall()
                if result != [("ok",)]:
                    raise RuntimeError("Snapshot integrity check failed")
            finally:
                target_conn.close()
        finally:
            source_conn.close()
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restore_to_new_file(snapshot_id: str, destination: Path, expected_sha256: str) -> None:
    if len(snapshot_id) != 32 or any(ch not in "0123456789abcdef" for ch in snapshot_id):
        raise ValueError("Invalid snapshot ID")
    if len(expected_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in expected_sha256):
        raise ValueError("Invalid SHA-256 digest")
    source = local_data.data_root() / "backups" / f"{snapshot_id}.sqlite"
    if source.is_symlink():
        raise ValueError("Snapshot must not be a symbolic link")
    if not hmac.compare_digest(_sha256(source), expected_sha256):
        raise ValueError("Snapshot digest does not match")
    destination = destination.expanduser()
    _backup_new(source, destination)
    if not hmac.compare_digest(_sha256(source), expected_sha256):
        destination.unlink()
        raise ValueError("Snapshot changed during restore")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot_id")
    parser.add_argument("destination", type=Path)
    parser.add_argument("--sha256", required=True, help="Expected digest from the completed maintenance job")
    parser.add_argument("--confirm-new-file", action="store_true", required=True)
    args = parser.parse_args()
    restore_to_new_file(args.snapshot_id, args.destination, args.sha256)
    print(f"Restored snapshot to new file: {args.destination}")


if __name__ == "__main__":
    main()
