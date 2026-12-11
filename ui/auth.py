"""Browser authentication layered over the shared RBAC sessions."""

from __future__ import annotations

import hmac
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import timedelta
from urllib.parse import urlsplit

from flask import Blueprint, Flask, abort, g, jsonify, redirect, render_template, request, session, url_for

from app import db, rbac


def _next_path(value: str) -> str:
    if (
        not value.startswith("/") or value.startswith("//")
        or "\\" in value or any(ord(char) < 32 for char in value)
    ):
        return "/"
    if urlsplit(value).path.startswith(("/login", "/logout", "/account", "/_dash", "/auth/")):
        return "/"
    return value


def _csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def _check_csrf() -> None:
    expected = session.get("csrf_token", "")
    supplied = request.form.get("csrf_token", "")
    if not expected or not hmac.compare_digest(supplied, expected):
        abort(400, description="页面验证已失效，请刷新后重试。")


def _establish_session(conn: sqlite3.Connection, user_id: int) -> None:
    previous = session.get("access_token")
    if previous:
        rbac.revoke_session(conn, previous)
    session.clear()
    session.permanent = True
    session["access_token"] = rbac.issue_session(conn, user_id)["access_token"]
    _csrf_token()


def register_auth(server: Flask) -> None:
    secret = os.environ.get("UTOPIA_SESSION_SECRET")
    if secret and len(secret) < 32:
        raise ValueError("UTOPIA_SESSION_SECRET 至少需要 32 个字符")
    server.config.update(
        SECRET_KEY=secret or secrets.token_hex(32),
        SESSION_COOKIE_NAME="utopia_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("UTOPIA_COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=rbac.SESSION_HOURS),
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    if not secret:
        server.logger.info("未配置 UTOPIA_SESSION_SECRET；重启 UI 后需重新登录。")

    auth = Blueprint("auth", __name__, template_folder="templates")

    @server.before_request
    def require_login():
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("Origin")
            if (
                request.headers.get("Sec-Fetch-Site") == "cross-site"
                or (origin and origin != request.host_url.rstrip("/"))
            ):
                abort(403, description="不允许跨站提交。")
        if request.path.startswith(("/assets/", "/_dash-component-suites/")) or request.path in {
            "/login", "/_favicon.ico",
        }:
            return None
        token = session.get("access_token", "")
        with closing(db.init_db()) as conn:
            user = rbac.session_user(conn, token) if token else None
        target = "/login"
        status = 401
        if user:
            if not rbac.has_role(user, "admin"):
                abort(403, description="知识工程工作台需要管理员权限。")
            g.user = user
            if not user["must_change_password"] or request.path in {"/account", "/logout"}:
                if request.path == "/_dash-update-component" and (
                    not request.is_json or not request.headers.get("Origin")
                ):
                    abort(403, description="图谱回调需要同源 JSON 请求。")
                return None
            target, status = "/account", 428
        else:
            session.clear()
        if request.path.startswith(("/_dash", "/auth/")) or request.method != "GET":
            return jsonify(error="请登录并完成账号验证。", redirect=target), status
        if target == "/login":
            return redirect(url_for("auth.login_page", next=request.path))
        return redirect(target)

    @server.after_request
    def protect_private_responses(response):
        if not request.path.startswith(("/assets/", "/_dash-component-suites/")):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @auth.route("/login", methods=["GET", "POST"])
    def login_page():
        error = ""
        status = 200
        username = ""
        next_path = _next_path(request.values.get("next", "/"))
        with closing(db.init_db()) as conn:
            user = rbac.session_user(conn, session.get("access_token", ""))
            if user and rbac.has_role(user, "admin"):
                return redirect("/account" if user["must_change_password"] else next_path)
            initialized = rbac.user_count(conn) > 0
            if not initialized:
                error, status = "管理员尚未初始化，请联系部署管理员完成配置。", 503
            elif request.method == "POST":
                _check_csrf()
                username = request.form.get("username", "").strip()
                try:
                    user = rbac.login(conn, username, request.form.get("password", ""))
                except rbac.LoginThrottled as exc:
                    error, status = str(exc), 429
                else:
                    if not user:
                        error, status = "用户名或密码不正确，请重试。", 401
                    elif not rbac.has_role(user, "admin"):
                        error, status = "此账号没有工作台访问权限，请联系管理员。", 403
                    else:
                        _establish_session(conn, user["id"])
                        return redirect("/account" if user["must_change_password"] else next_path, code=303)
        return render_template(
            "auth.html", csrf_token=_csrf_token(), error=error,
            username=username, next_path=next_path, initialized=initialized,
            updated=request.args.get("updated") == "1",
        ), status

    def render_account(username, error="", status=200, issued=None):
        must_change = bool(g.user["must_change_password"])
        with closing(db.init_db()) as conn:
            viewers = [] if must_change else rbac.list_ontology_hub_viewers(conn)
        return render_template(
            "account.html", csrf_token=_csrf_token(), error=error,
            username=username, must_change=must_change, mcp_viewers=viewers, mcp_issued=issued,
        ), status

    @auth.route("/account", methods=["GET", "POST"])
    def account_page():
        error = ""
        status = 200
        username = g.user["username"]
        if request.method == "POST":
            _check_csrf()
            username = request.form.get("username", "").strip()
            password = request.form.get("new_password", "")
            if password != request.form.get("confirm_password", ""):
                error, status = "两次输入的新密码不一致。", 400
            else:
                with closing(db.init_db()) as conn:
                    try:
                        rbac.change_credentials(
                            conn, g.user["id"], request.form.get("current_password", ""),
                            username, password,
                        )
                    except ValueError as exc:
                        error, status = str(exc), 400
                    except sqlite3.IntegrityError:
                        error, status = "该用户名已被使用，请选择其他用户名。", 409
                    else:
                        session.clear()
                        return redirect("/login?updated=1", code=303)
        return render_account(username, error, status)

    @auth.post("/account/mcp-tokens")
    def manage_mcp_tokens():
        _check_csrf()
        action = request.form.get("action")
        if action not in {"create", "issue", "renew", "revoke"}:
            abort(400)
        with closing(db.init_db()) as conn:
            try:
                if action == "create":
                    viewer_name = request.form.get("viewer_name", "").strip()
                    if not viewer_name or len(viewer_name) > 80:
                        raise ValueError("Agent 名称必须为 1 至 80 个字符。")
                    with conn:
                        rbac.create_user(conn, viewer_name, secrets.token_urlsafe(32), "viewer", commit=False)
                        user_id = conn.execute("SELECT id FROM users WHERE username=?", (viewer_name,)).fetchone()["id"]
                        issued = rbac.issue_ontology_hub_token(conn, user_id)
                else:
                    user_id = request.form.get("user_id", type=int)
                    if user_id is None:
                        abort(400)
                    if action == "renew":
                        rbac.renew_ontology_hub_token(conn, user_id)
                        return redirect(url_for("auth.account_page", _anchor="mcp-tokens"), code=303)
                    if action == "revoke":
                        rbac.revoke_ontology_hub_token(conn, user_id)
                        return redirect(url_for("auth.account_page", _anchor="mcp-tokens"), code=303)
                    issued = rbac.issue_ontology_hub_token(conn, user_id)
            except ValueError as exc:
                return render_account(g.user["username"], str(exc), 400)
            except sqlite3.IntegrityError:
                return render_account(g.user["username"], "Agent 名称已存在。", 409)
        return render_account(g.user["username"], issued=issued)

    @auth.post("/logout")
    def logout():
        _check_csrf()
        with closing(db.init_db()) as conn:
            rbac.revoke_session(conn, session.get("access_token", ""))
        session.clear()
        return redirect("/login", code=303)

    @auth.get("/auth/status")
    def auth_status():
        return jsonify(authenticated=True)

    server.register_blueprint(auth)
