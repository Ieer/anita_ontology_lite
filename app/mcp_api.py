"""Named, typed MCP adapters for the existing authenticated business API."""

from __future__ import annotations

import base64
import binascii
import inspect
import sys
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import anyio
import httpx2
from fastapi import UploadFile
from fastapi.routing import APIRoute
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from .api import app

if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup

MAX_REQUEST_BYTES = 12 * 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class FileInput(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(max_length=MAX_REQUEST_BYTES)
    content_type: str = Field(default="application/octet-stream", max_length=100)


class APIResult(BaseModel):
    status_code: int
    content_type: str
    body: Any
    encoding: str = "json"


class ResponseLimitError(ValueError):
    pass


def _json(value: Any) -> Any:
    return value.model_dump(mode="json") if isinstance(value, BaseModel) else value


def _adapter(route: APIRoute, method: str, credential: Callable[[], str]):
    parameters = []
    multipart = any(f.field_info.annotation is UploadFile for f in route.dependant.body_params)
    for field in route.dependant.path_params + route.dependant.query_params + route.dependant.body_params:
        annotation = field.field_info.annotation
        if annotation is UploadFile:
            annotation = FileInput
        parameters.append(inspect.Parameter(
            field.name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation,
            default=inspect.Parameter.empty if field.field_info.is_required() else field.field_info.default,
        ))
    needs_local_token = route.name in {"api_generate_ontology_suggestion", "api_create_user"}
    if needs_local_token:
        parameters.append(inspect.Parameter(
            "local_admin_token", inspect.Parameter.KEYWORD_ONLY, annotation=str, default="",
        ))

    async def invoke(**arguments: Any) -> APIResult:
        token = credential()
        local_token = arguments.get("local_admin_token", "") if needs_local_token else ""
        if not token and route.name != "api_auth" and not (route.name == "api_create_user" and local_token):
            raise ToolError("Business API tools require a Bearer session, including over stdio")
        path = route.path
        for field in route.dependant.path_params:
            value = str(arguments[field.name])
            if value in {".", ".."} or any(c in value for c in ("/", "\\", "\x00")):
                raise ToolError(f"Invalid path parameter: {field.name}")
            path = path.replace("{" + field.alias + "}", quote(value, safe=""))
        query = {
            f.alias: _json(arguments[f.name]) for f in route.dependant.query_params
            if f.name in arguments and arguments[f.name] is not None
        }
        data: dict[str, Any] = {}
        files: dict[str, Any] = {}
        body: Any = None
        for field in route.dependant.body_params:
            value = arguments.get(field.name)
            if multipart and isinstance(value, FileInput):
                try:
                    content = base64.b64decode(value.content_base64, validate=True)
                except (ValueError, binascii.Error) as error:
                    raise ToolError("Upload content_base64 must be valid base64") from error
                files[field.alias] = (value.filename, content, value.content_type)
            elif multipart:
                data[field.alias] = value
            elif len(route.dependant.body_params) == 1:
                body = _json(value)
            else:
                if body is None:
                    body = {}
                body[field.alias] = _json(value)

        async def bounded_app(scope, receive, send):
            total = 0

            async def bounded_send(message):
                nonlocal total
                if message["type"] == "http.response.body":
                    total += len(message.get("body", b""))
                    if total > MAX_RESPONSE_BYTES:
                        raise ResponseLimitError("Business API response exceeds the MCP response limit")
                await send(message)

            await app(scope, receive, bounded_send)

        transport = httpx2.ASGITransport(app=bounded_app, client=("mcp-agent", 0))
        async with httpx2.AsyncClient(transport=transport, base_url="http://mcp.internal") as client:
            request = client.build_request(
                method, path, params=query, json=body if not multipart else None,
                data=data if multipart else None, files=files if multipart else None,
                headers={"Authorization": f"Bearer {token}", "x-utopia-local-token": local_token},
            )
            if int(request.headers.get("content-length", "0")) > MAX_REQUEST_BYTES:
                raise ToolError("Business API request exceeds the MCP request limit")
            try:
                with anyio.fail_after(60):
                    response = await client.send(request)
            except TimeoutError as error:
                raise ToolError("API timed out; a write may have committed. Check state before retrying.") from error
            except ResponseLimitError as error:
                raise ToolError(
                    "API response failed or exceeded its limit; a write may have committed. Check state before retrying."
                ) from error
            except ExceptionGroup as error:
                matched, remaining = error.split(ResponseLimitError)
                if matched is None or remaining is not None:
                    raise
                raise ToolError(
                    "API response exceeded its limit; a write may have committed. Check state before retrying."
                ) from error
        if not response.is_success:
            if response.status_code == 422:
                # Validation responses can echo passwords and uploaded input.
                raise ToolError("HTTP 422: business API input validation failed")
            raise ToolError(f"HTTP {response.status_code}: {response.text[:1000]}")
        content_type = response.headers.get("content-type", "")
        if "json" in content_type:
            return APIResult(status_code=response.status_code, content_type=content_type, body=response.json())
        if content_type.startswith("text/") or any(t in content_type for t in ("xml", "rdf")):
            return APIResult(
                status_code=response.status_code, content_type=content_type, body=response.text, encoding="text",
            )
        return APIResult(
            status_code=response.status_code, content_type=content_type,
            body=base64.b64encode(response.content).decode("ascii"), encoding="base64",
        )

    invoke.__name__ = route.name
    setattr(invoke, "__signature__", inspect.Signature(parameters, return_annotation=APIResult))
    return invoke


def register(server: MCPServer, credential: Callable[[], str]) -> None:
    """Register each business endpoint separately; never accept an arbitrary URL or method."""
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/"):
            continue
        for method in sorted(route.methods):
            description = (
                f"{method} {route.path}. Uses the existing API authentication, roles and behavior. "
                "Mutations retain native API semantics and are not automatically idempotent; "
                "prefer dedicated MCP write tools for idempotency and rollback. "
                "Uploads use base64; response is wrapped with status_code, content_type, body and encoding."
            )
            server.add_tool(_adapter(route, method, credential), name=route.name, description=description)
