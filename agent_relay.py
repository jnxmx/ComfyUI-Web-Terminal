"""Pod-side ComfyUI Agent relay embedded in ComfyUI-Web-Terminal.

Exposes authenticated /__rp_pod_agent/* routes on ComfyUI's PromptServer port
so RunPod-Desktop can route /api/agent/* and /api/workflows/* directly to the
pod's local comfy-agent without ever touching the user's local drive.
"""

from __future__ import annotations

import asyncio
import gzip
import hmac
import logging
import os
import shutil
import sqlite3
import sysconfig
import tempfile
import threading
import urllib.parse
from typing import Any, Optional

from aiohttp import web
from multidict import CIMultiDict

RELAY_VERSION = "3"
RELAY_PREFIX = "/__rp_pod_agent"
KEY_HEADER = "X-RP-Pod-Agent-Key"
KEY_FILENAME = ".rp_pod_agent.key"

_HOP_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "upgrade",
        "transfer-encoding",
        "content-length",
        "te",
        "trailer",
        "proxy-authorization",
        "sec-websocket-key",
        "sec-websocket-version",
        "sec-websocket-extensions",
        "sec-websocket-accept",
    }
)
_STRIP_FORWARD_HEADERS = _HOP_HEADERS | frozenset(
    {
        "origin",
        "x-rp-pod-agent-key",
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-real-ip",
    }
)

logger = logging.getLogger("ComfyUI-Web-Terminal.agent_relay")

_lock = threading.Lock()
_host_instance: Any = None
_key_cache: tuple[str, int, str] = ("", -1, "")  # (path, mtime_ns, value)


def _ensure_standard_path() -> None:
    """Ensure /usr/local/bin, /usr/bin, /bin are on PATH so ffmpeg/ffprobe are discovered."""
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    for std_dir in ("/usr/local/bin", "/usr/bin", "/bin"):
        if std_dir not in parts and os.path.isdir(std_dir):
            parts.append(std_dir)
    os.environ["PATH"] = os.pathsep.join(parts)


def _resolve_comfy_path() -> str:
    try:
        import folder_paths  # type: ignore

        base = getattr(folder_paths, "base_path", None)
        if isinstance(base, str) and base.strip() and os.path.isdir(base):
            return base.strip()
    except Exception:
        pass
    for candidate in (os.environ.get("COMFYUI_PATH"), "/workspace/ComfyUI", os.getcwd()):
        if isinstance(candidate, str) and candidate.strip() and os.path.isdir(candidate):
            return candidate.strip()
    return os.getcwd()


def _resolve_comfy_port() -> int:
    try:
        import server  # type: ignore

        inst = getattr(server.PromptServer, "instance", None)
        port = getattr(inst, "port", None)
        if isinstance(port, int) and 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return 8188


def _resolve_agent_data_dir(host: Any = None) -> str:
    data_dir = str(getattr(host, "_data_dir", "") or "").strip() if host is not None else ""
    if data_dir:
        return data_dir
    try:
        import folder_paths  # type: ignore

        return str(folder_paths.get_system_user_directory("agent"))
    except Exception:
        return os.path.join(_resolve_comfy_path(), "user", "__agent")


def _read_shared_key(key_path: str) -> str:
    global _key_cache
    try:
        st = os.stat(key_path)
    except OSError:
        return ""
    cached_path, cached_mtime, cached_val = _key_cache
    if cached_path == key_path and cached_mtime == st.st_mtime_ns and cached_val:
        return cached_val
    try:
        with open(key_path, "r", encoding="utf-8") as f:
            val = f.read().strip()
    except OSError:
        return ""
    if val:
        _key_cache = (key_path, st.st_mtime_ns, val)
    return val


def _is_authorized(request: web.Request, key_path: str) -> bool:
    expected = _read_shared_key(key_path)
    if not expected:
        return False
    provided = str(request.headers.get(KEY_HEADER) or "").strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _get_or_start_host() -> Any:
    """Return existing app.agent_host._host or start a dedicated AgentHost on the pod."""
    global _host_instance
    with _lock:
        if _host_instance is not None:
            return _host_instance

        try:
            from app import agent_host as core_agent_host  # type: ignore

            existing = getattr(core_agent_host, "_host", None)
            if existing is not None:
                _host_instance = existing
                return _host_instance
        except Exception:
            pass

        try:
            from comfy_agent import host as comfy_agent_host  # type: ignore
        except ImportError:
            return None

        _ensure_standard_path()
        os.environ.setdefault("AGENT_SANDBOX_UNENFORCED_OK", "true")
        if not os.environ.get("COMFY_BIN"):
            scripts_dir = sysconfig.get_path("scripts") or ""
            for cli_name in ("comfy-cli-slim", "comfy"):
                cand = os.path.join(scripts_dir, cli_name) if scripts_dir else ""
                if cand and os.path.isfile(cand):
                    os.environ["COMFY_BIN"] = cand
                    break
                found = shutil.which(cli_name)
                if found:
                    os.environ["COMFY_BIN"] = found
                    break
        comfy_path = _resolve_comfy_path()
        comfy_port = _resolve_comfy_port()
        comfy_url = f"http://127.0.0.1:{comfy_port}"
        inst = comfy_agent_host.create()
        inst.start(
            comfy_url=comfy_url,
            comfy_path=comfy_path,
            logger=logging.getLogger("comfy_agent.pod_relay"),
        )
        _host_instance = inst
        return _host_instance


def _restart_managed_host(stop_existing: bool = True) -> Any:
    global _host_instance
    if stop_existing:
        shutdown()
    return _get_or_start_host()


def _snapshot_db_gzip(db_path: str) -> Optional[bytes]:
    if not os.path.isfile(db_path):
        return None
    with tempfile.TemporaryDirectory(prefix="rp_pod_export_") as tmp_dir:
        snap = os.path.join(tmp_dir, "snap.db")
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        dst = sqlite3.connect(snap, timeout=10.0)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with open(snap, "rb") as f:
            return gzip.compress(f.read(), compresslevel=6)


def _table_columns(con: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [str(r[1]) for r in con.execute(f'PRAGMA "{schema}".table_info("{table}")').fetchall()]


def _table_exists(con: sqlite3.Connection, schema: str, table: str) -> bool:
    return (
        con.execute(
            f"SELECT 1 FROM \"{schema}\".sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        is not None
    )


def _merge_or_seed_db(incoming_path: str, target_db_path: str) -> dict[str, Any]:
    os.makedirs(os.path.dirname(target_db_path), exist_ok=True)
    need_seed = not os.path.isfile(target_db_path) or os.path.getsize(target_db_path) == 0
    if not need_seed:
        try:
            chk = sqlite3.connect(f"file:{target_db_path}?mode=ro", uri=True, timeout=5.0)
            try:
                if not _table_exists(chk, "main", "agent_threads"):
                    need_seed = True
                else:
                    need_seed = chk.execute("SELECT 1 FROM agent_threads LIMIT 1").fetchone() is None
            finally:
                chk.close()
        except sqlite3.Error:
            need_seed = True

    if need_seed:
        for suffix in ("-wal", "-shm", "-journal"):
            wal = target_db_path + suffix
            if os.path.exists(wal):
                try:
                    os.unlink(wal)
                except OSError:
                    pass
        shutil.copyfile(incoming_path, target_db_path)
        try:
            os.chmod(target_db_path, 0o600)
        except OSError:
            pass
        return {"ok": True, "action": "seeded"}

    inserted = 0
    updated = 0
    con = sqlite3.connect(target_db_path, timeout=15.0)
    try:
        con.execute("PRAGMA busy_timeout = 15000")
        con.execute("ATTACH DATABASE ? AS src_db", (incoming_path,))
        con.execute("BEGIN IMMEDIATE")
        try:
            for table in (
                "workflows",
                "agent_messages",
                "agent_tool_calls",
                "agent_asks",
                "agent_skills",
                "agent_run_mode_preferences",
                "agent_turn_budget_preferences",
            ):
                if not (_table_exists(con, "main", table) and _table_exists(con, "src_db", table)):
                    continue
                dst_cols = _table_columns(con, "main", table)
                src_cols = set(_table_columns(con, "src_db", table))
                common = [c for c in dst_cols if c in src_cols]
                if not common or "id" not in common:
                    continue
                cols_sql = ", ".join(f'"{c}"' for c in common)
                cur = con.execute(
                    f'INSERT OR IGNORE INTO main."{table}" ({cols_sql}) '
                    f'SELECT {cols_sql} FROM src_db."{table}"'
                )
                inserted += max(0, cur.rowcount)

            if _table_exists(con, "main", "agent_threads") and _table_exists(con, "src_db", "agent_threads"):
                dst_cols = _table_columns(con, "main", "agent_threads")
                src_cols = set(_table_columns(con, "src_db", "agent_threads"))
                common = [c for c in dst_cols if c in src_cols]
                if common and "id" in common:
                    cols_sql = ", ".join(f'"{c}"' for c in common)
                    cur = con.execute(
                        f'INSERT OR IGNORE INTO main.agent_threads ({cols_sql}) '
                        f'SELECT {cols_sql} FROM src_db.agent_threads'
                    )
                    inserted += max(0, cur.rowcount)
                    upd_cols = [c for c in ("title", "status", "last_message_at", "memory", "update_time") if c in common]
                    if upd_cols and "update_time" in common:
                        set_clause = ", ".join(
                            f'"{c}" = (SELECT s."{c}" FROM src_db.agent_threads s WHERE s.id = main.agent_threads.id)'
                            for c in upd_cols
                        )
                        cur = con.execute(
                            f"""
                            UPDATE main.agent_threads
                            SET {set_clause}
                            WHERE EXISTS (
                                SELECT 1 FROM src_db.agent_threads s
                                WHERE s.id = main.agent_threads.id
                                  AND COALESCE(s.update_time, '') > COALESCE(main.agent_threads.update_time, '')
                            )
                            """
                        )
                        updated += max(0, cur.rowcount)

            if _table_exists(con, "main", "workflow_docs") and _table_exists(con, "src_db", "workflow_docs"):
                dst_cols = _table_columns(con, "main", "workflow_docs")
                src_cols = set(_table_columns(con, "src_db", "workflow_docs"))
                common = [c for c in dst_cols if c in src_cols]
                if common and "id" in common:
                    cols_sql = ", ".join(f'"{c}"' for c in common)
                    cur = con.execute(
                        f'INSERT OR IGNORE INTO main.workflow_docs ({cols_sql}) '
                        f'SELECT {cols_sql} FROM src_db.workflow_docs'
                    )
                    inserted += max(0, cur.rowcount)

            if _table_exists(con, "main", "workflow_drafts") and _table_exists(con, "src_db", "workflow_drafts"):
                dst_cols = _table_columns(con, "main", "workflow_drafts")
                src_cols = set(_table_columns(con, "src_db", "workflow_drafts"))
                common = [c for c in dst_cols if c in src_cols]
                if common and "id" in common:
                    cols_sql = ", ".join(f'"{c}"' for c in common)
                    cur = con.execute(
                        f'INSERT OR IGNORE INTO main.workflow_drafts ({cols_sql}) '
                        f'SELECT {cols_sql} FROM src_db.workflow_drafts'
                    )
                    inserted += max(0, cur.rowcount)

            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    finally:
        con.close()
    return {"ok": True, "action": "merged", "inserted": inserted, "updated": updated}


def _resolve_upstream(host: Any, sub_path_qs: str) -> tuple[Optional[str], dict[str, str]] | None:
    path_only = sub_path_qs.split("?", 1)[0]
    if not any(
        path_only == prefix or path_only.startswith(prefix + "/")
        for prefix in ("/api/agent", "/api/workflows")
    ):
        return None
    segments = urllib.parse.unquote(path_only).split("/")
    if "." in segments or ".." in segments:
        return None

    upstream = getattr(host, "_upstream", None)
    handle = getattr(host, "_handle", None)
    if upstream is None or handle is None or getattr(handle, "returncode", None) is not None:
        return None, {}
    port, token = upstream
    return f"http://127.0.0.1:{port}{sub_path_qs[len('/api'):]}", {"X-Comfy-Agent-Session": token}


def register_routes(
    app: web.Application,
    *,
    host_getter: Optional[Any] = None,
    key_path_override: Optional[str] = None,
    data_dir_override: Optional[str] = None,
) -> None:
    """Register /__rp_pod_agent/* routes on an aiohttp application."""
    if getattr(app, "_rp_pod_agent_registered", False):
        return
    app._rp_pod_agent_registered = True  # type: ignore[attr-defined]

    def _get_host() -> Any:
        return host_getter() if host_getter is not None else _get_or_start_host()

    def _get_data_dir(host: Any) -> str:
        if data_dir_override:
            return data_dir_override
        return _resolve_agent_data_dir(host)

    def _get_key_path(host: Any) -> str:
        if key_path_override:
            return key_path_override
        return os.path.join(_get_data_dir(host), KEY_FILENAME)

    async def handle_status(request: web.Request) -> web.Response:
        host = _get_host()
        if not _is_authorized(request, _get_key_path(host)):
            return web.json_response(
                {"error": "Forbidden", "code": "pod_agent_forbidden"},
                status=403,
            )
        if host is None:
            agent_status = {"state": "failed", "reason": "package_missing"}
        else:
            try:
                agent_status = host.status()
            except Exception:
                agent_status = {"state": "failed", "reason": "status_error"}
        return web.json_response(
            {
                "ok": True,
                "relayVersion": RELAY_VERSION,
                "agent": agent_status,
                "ffmpeg": bool(shutil.which("ffmpeg")),
                "ffprobe": bool(shutil.which("ffprobe")),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def handle_db_export(request: web.Request) -> web.Response:
        host = _get_host()
        if not _is_authorized(request, _get_key_path(host)):
            return web.json_response(
                {"error": "Forbidden", "code": "pod_agent_forbidden"},
                status=403,
            )
        db_path = os.path.join(_get_data_dir(host), "agent.db")
        gz_bytes = await asyncio.to_thread(_snapshot_db_gzip, db_path)
        if gz_bytes is None:
            return web.json_response({"ok": False, "error": "agent.db not found"}, status=404)
        return web.Response(
            body=gz_bytes,
            content_type="application/gzip",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_db_sync(request: web.Request) -> web.Response:
        host = _get_host()
        if not _is_authorized(request, _get_key_path(host)):
            return web.json_response(
                {"error": "Forbidden", "code": "pod_agent_forbidden"},
                status=403,
            )
        raw_gz = await request.read()
        if not raw_gz:
            return web.json_response({"ok": False, "error": "Empty payload"}, status=400)
        try:
            raw_db = gzip.decompress(raw_gz)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"Invalid gzip payload: {exc}"}, status=400)

        db_path = os.path.join(_get_data_dir(host), "agent.db")

        def _apply() -> dict[str, Any]:
            with tempfile.TemporaryDirectory(prefix="rp_pod_import_") as tmp_dir:
                inc_path = os.path.join(tmp_dir, "incoming.db")
                with open(inc_path, "wb") as f:
                    f.write(raw_db)
                chk = sqlite3.connect(f"file:{inc_path}?mode=ro", uri=True, timeout=5.0)
                try:
                    if not _table_exists(chk, "main", "agent_threads"):
                        raise ValueError("Incoming database missing agent_threads table")
                finally:
                    chk.close()

                managed = host_getter is None
                if managed:
                    shutdown()
                try:
                    return _merge_or_seed_db(inc_path, db_path)
                finally:
                    if managed:
                        _restart_managed_host(stop_existing=False)

        try:
            res = await asyncio.to_thread(_apply)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response(res, headers={"Cache-Control": "no-store"})

    async def handle_proxy(request: web.Request) -> web.StreamResponse:
        host = _get_host()
        if not _is_authorized(request, _get_key_path(host)):
            return web.json_response(
                {"error": "Forbidden", "code": "pod_agent_forbidden"},
                status=403,
            )
        if host is None:
            return web.Response(status=503, text="comfy-agent package is not installed on pod")

        rel = str(request.rel_url)
        if not rel.startswith(RELAY_PREFIX):
            return web.Response(status=404)
        sub_path_qs = rel[len(RELAY_PREFIX):]

        target = _resolve_upstream(host, sub_path_qs)
        if target is None:
            return web.Response(status=404)
        url, auth_headers = target
        status = host.status()
        if status.get("state") == "failed":
            return web.Response(
                status=503,
                text=f"the pod agent is not available: {status.get('reason')}",
            )
        if url is None:
            return web.Response(
                status=503,
                headers={"Retry-After": "2"},
                text="the pod agent is not ready",
            )

        from comfy_agent import host as comfy_agent_host  # type: ignore

        forward = CIMultiDict(
            (k, v)
            for k, v in request.headers.items()
            if k.lower() not in _STRIP_FORWARD_HEADERS
        )
        for k, v in auth_headers.items():
            forward[k] = v

        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await comfy_agent_host._proxy_websocket(request, url, forward)
        return await comfy_agent_host._proxy_http(request, url, forward)

    app.router.add_get(f"{RELAY_PREFIX}/status", handle_status)
    app.router.add_get(f"{RELAY_PREFIX}/db/export", handle_db_export)
    app.router.add_post(f"{RELAY_PREFIX}/db/sync", handle_db_sync)
    for prefix in (f"{RELAY_PREFIX}/api/agent", f"{RELAY_PREFIX}/api/workflows"):
        app.router.add_route("*", prefix, handle_proxy)
        app.router.add_route("*", prefix + "/{tail:.*}", handle_proxy)


def setup(app: web.Application) -> None:
    """Start pod-local AgentHost (if comfy_agent is installed) and register relay routes."""
    _ensure_standard_path()
    _get_or_start_host()
    register_routes(app)


def shutdown() -> None:
    """Stop our managed pod-local AgentHost on PromptServer shutdown."""
    global _host_instance
    with _lock:
        inst = _host_instance
        _host_instance = None
    if inst is not None:
        try:
            inst.stop(10.0)
        except Exception:
            pass
