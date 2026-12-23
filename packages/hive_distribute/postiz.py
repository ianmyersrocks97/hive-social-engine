"""Postiz client: MCP (streamable HTTP) for tools, REST for upload/lists. Loopback only. Never publishes `now`."""
from __future__ import annotations

import asyncio
import html
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:4007"
MCP_URL = f"{BASE}/api/mcp"
REST = f"{BASE}/api/public/v1"
MOM_PY = "C:/Users/ianmy/AppData/Local/Programs/Python/Python311/python.exe"
MOM_DIR = "D:/MOM Rig/mom-station/pipeline"
SCHEDULE_TOOLS = ("integrationSchedulePostTool", "schedulePostTool")

_key_cache: list[str] = []


class PostizError(RuntimeError):
    """Postiz definitely did not take the post: safe to retry later."""


class Uncertain(PostizError):
    """The request left this process and the outcome is unknown: never auto-retry."""


def key() -> str:
    if not _key_cache:
        k = os.environ.get("POSTIZ_API_KEY", "").strip()
        if not k:
            r = subprocess.run(
                [MOM_PY, "-c", "import sys; from mom_pipeline import postiz; sys.stdout.write(postiz._load_key())"],
                cwd=MOM_DIR, capture_output=True, text=True, timeout=60)
            k = r.stdout.strip()
            if r.returncode or not k:
                raise PostizError("Postiz API key unavailable (set POSTIZ_API_KEY or connect it in mom-station)")
        _key_cache.append(k)
    return _key_cache[0]


def _unpack(res):
    if res.isError:
        raise PostizError("tool error: " + " ".join(getattr(c, "text", "") for c in res.content)[:500])
    if res.structuredContent is not None:
        return res.structuredContent
    text = "".join(getattr(c, "text", "") for c in res.content)
    try:
        return json.loads(text)
    except ValueError:
        return text


async def _session(fn, send: bool):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    hc = httpx.AsyncClient(headers={"Authorization": f"Bearer {key()}"}, timeout=60)
    async with hc, streamable_http_client(MCP_URL, http_client=hc) as (r, w, *_):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await fn(s)


def _definite(ex: BaseException) -> PostizError | None:
    """anyio wraps errors in ExceptionGroup: dig out a clear rejection so it is not mistaken for an unknown outcome."""
    if isinstance(ex, PostizError):
        return ex
    return next((d for e in getattr(ex, "exceptions", ()) if (d := _definite(e))), None)


def call(tool: str, args: dict | None = None):
    """One MCP tool call. Raises Uncertain if the call may have reached Postiz and failed afterwards."""
    state = {"sent": False}

    async def run(s):
        state["sent"] = True
        return _unpack(await s.call_tool(tool, args or {}))
    try:
        return asyncio.run(_session(run, True))
    except BaseException as ex:
        if isinstance(ex, (KeyboardInterrupt, SystemExit)):
            raise
        if d := _definite(ex):
            raise d from None
        raise (Uncertain if state["sent"] else PostizError)(f"{type(ex).__name__}: {str(ex)[:300]}") from None


def tools() -> list[dict]:
    """Live tool names + input schemas (read-only)."""
    async def run(s):
        return [{"name": t.name, "schema": t.inputSchema} for t in (await s.list_tools()).tools]
    try:
        return asyncio.run(_session(run, False))
    except Exception as ex:   # read-only, so nothing was sent: safe to retry
        raise _definite(ex) or PostizError(f"Postiz MCP unreachable: {type(ex).__name__}") from None


def _rest(method: str, path: str, **kw):
    try:
        r = httpx.request(method, REST + path, headers={"Authorization": key()}, timeout=kw.pop("timeout", 30), **kw)
    except httpx.TransportError as ex:
        raise PostizError(f"Postiz unreachable: {type(ex).__name__}") from None
    if r.status_code >= 400:
        raise PostizError(f"Postiz REST {method} {path} -> HTTP {r.status_code}")
    return r.json() if r.content else None


def health() -> bool:
    return bool((_rest("GET", "/is-connected") or {}).get("connected"))


def integrations() -> list[dict]:
    """[{id, identifier, name, profile, disabled}]; `identifier` is the platform (youtube, mastodon, ...)."""
    return [{"id": i["id"], "identifier": str(i.get("identifier", "")).lower(), "name": i.get("name", ""),
             "profile": i.get("profile", ""), "disabled": bool(i.get("disabled"))} for i in _rest("GET", "/integrations")]


def provider_settings(integration_id: str) -> dict:
    return _rest("GET", f"/integration-settings/{integration_id}")


def upload(path) -> dict:
    """Upload a rendered clip; returns {id, path}. Failure here is always definite (nothing is scheduled yet)."""
    p = Path(path)
    with p.open("rb") as f:
        out = _rest("POST", "/upload", files={"file": (p.name, f, "video/mp4")}, timeout=300)
    if not isinstance(out, dict) or not out.get("path"):
        raise PostizError("upload response had no path")
    return {"id": out.get("id"), "path": out["path"]}


def _html(body: str) -> str:
    return "".join(f"<p>{html.escape(par)}</p>" for par in body.replace("\r", "").split("\n")) or "<p></p>"


def schedule(integration: str, when_utc: datetime, body: str, media_url: str | None, settings: dict | None = None,
             kind: str = "schedule") -> dict:
    """Create a draft or a scheduled post. `kind` is only draft|schedule: Postiz `now` is refused here."""
    if kind not in ("draft", "schedule"):
        raise ValueError("kind must be 'draft' or 'schedule'")
    when = when_utc.astimezone(timezone.utc)
    if when <= datetime.now(timezone.utc) and kind == "schedule":
        raise ValueError("schedule time is in the past")
    name = next((t["name"] for t in tools() if t["name"] in SCHEDULE_TOOLS), None)
    if not name:
        raise PostizError("no schedule tool on the Postiz MCP server")
    post = {"integrationId": integration, "isPremium": False, "date": when.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "shortLink": False, "type": kind,
            "postsAndComments": [{"content": _html(body), "attachments": [media_url] if media_url else []}],
            "settings": [{"key": k, "value": v} for k, v in (settings or {}).items()]}
    out = call(name, {"socialPost": [post]})
    res = out.get("output") if isinstance(out, dict) else None
    if isinstance(res, dict) and res.get("errors"):
        raise PostizError("Postiz rejected: " + json.dumps(res["errors"])[:500])
    if not isinstance(res, list) or not res or not res[0].get("postId"):
        raise Uncertain("Postiz answered without a post id: " + json.dumps(out)[:300])
    return res[0]
