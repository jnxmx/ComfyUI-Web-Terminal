"""Pod-side provisioning helpers integrated into ComfyUI-Web-Terminal.

Exposes /api/terminal/capabilities and /api/terminal/provision/* endpoints
that verify local models/inputs on the pod and delegate model downloads,
URL resolution, status polling, and cancellation to ComfyUI_HuggingFace_Downloader.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Iterable, Optional

import aiohttp
from aiohttp import web

logger = logging.getLogger("ComfyUI-Web-Terminal.provisioner")

_DEFAULT_MODELS_DIR = "/workspace/ComfyUI/models"
_DEFAULT_INPUT_DIR = "/workspace/ComfyUI/input"


def _get_comfy_version() -> str:
    try:
        import comfyui_version  # type: ignore

        ver = getattr(comfyui_version, "__version__", "")
        if isinstance(ver, str):
            return ver.strip()
    except Exception:
        pass
    return ""


def _get_models_root() -> str:
    try:
        import folder_paths  # type: ignore

        models_dir = getattr(folder_paths, "models_dir", None)
        if isinstance(models_dir, str) and models_dir.strip():
            return models_dir
    except Exception:
        pass
    return _DEFAULT_MODELS_DIR


def _get_input_dir() -> str:
    try:
        import folder_paths  # type: ignore

        getter = getattr(folder_paths, "get_input_directory", None)
        if callable(getter):
            val = getter()
            if isinstance(val, str) and val.strip():
                return val
    except Exception:
        pass
    return _DEFAULT_INPUT_DIR


def _get_folder_search_paths(directory: str) -> list[Path]:
    clean_dir = _sanitize_rel_subpath(directory) or "checkpoints"
    paths: list[Path] = []
    seen: set[str] = set()

    def _add(p: str | Path) -> None:
        resolved = str(p)
        if resolved and resolved not in seen:
            seen.add(resolved)
            paths.append(Path(resolved))

    try:
        import folder_paths  # type: ignore

        getter = getattr(folder_paths, "get_folder_paths", None)
        if callable(getter):
            try:
                for p in getter(clean_dir) or ():
                    _add(p)
            except Exception:
                pass
    except Exception:
        pass

    models_root = Path(_get_models_root())
    _add(models_root / clean_dir)
    return paths


def _sanitize_rel_subpath(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.replace("\\", "/").strip().strip("/")
    if not cleaned:
        return ""
    parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
    return "/".join(parts)


def _sanitize_filename(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    normalized = raw.replace("\\", "/").strip()
    if not normalized:
        return ""
    # Preserve relative subpaths if valid, strip traversal segments
    parts = [p for p in normalized.split("/") if p and p not in (".", "..")]
    if not parts:
        return ""
    return "/".join(parts)


def _model_exists_on_pod(directory: str, filename: str) -> Optional[str]:
    clean_name = _sanitize_filename(filename)
    if not clean_name:
        return None
    basename = os.path.basename(clean_name)
    for base_dir in _get_folder_search_paths(directory):
        for candidate_rel in (clean_name, basename):
            candidate = base_dir / candidate_rel
            try:
                st = candidate.stat()
                if candidate.is_file() and st.st_size > 0:
                    return str(candidate)
            except OSError:
                continue
    return None


def _input_exists_on_pod(filename: str) -> Optional[str]:
    clean_name = _sanitize_filename(filename)
    if not clean_name:
        return None
    input_root = Path(_get_input_dir())
    candidate = input_root / clean_name
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return str(candidate)
    except OSError:
        pass
    return None


def _detect_hf_downloader(app: Optional[web.Application]) -> bool:
    if app is not None:
        try:
            for resource in app.router.resources():
                canon = getattr(resource, "canonical", "")
                if canon in ("/queue_download", "/download_status", "/api/hf_downloader/resolve_model_url"):
                    return True
        except Exception:
            pass
    try:
        custom_nodes_dir = Path(__file__).resolve().parent.parent
        if (custom_nodes_dir / "ComfyUI_HuggingFace_Downloader").is_dir():
            return True
    except Exception:
        pass
    return False


def _local_server_origin(request: Optional[web.Request] = None) -> str:
    port: Optional[int] = None
    try:
        import server  # type: ignore

        inst = getattr(server.PromptServer, "instance", None)
        if inst is not None:
            raw_port = getattr(inst, "port", None)
            if isinstance(raw_port, int) and 1 <= raw_port <= 65535:
                port = raw_port
    except Exception:
        pass
    if port is None and request is not None:
        url_port = getattr(request.url, "port", None)
        if isinstance(url_port, int) and 1 <= url_port <= 65535:
            port = url_port
    if port is None:
        env_port = os.environ.get("COMFYUI_PORT") or os.environ.get("PORT") or ""
        try:
            parsed = int(env_port)
            if 1 <= parsed <= 65535:
                port = parsed
        except (TypeError, ValueError):
            pass
    if port is None:
        port = 8188
    return f"http://127.0.0.1:{port}"


def _normalize_download_items(raw_data: Any) -> tuple[bool, list[dict[str, Any]]]:
    downloads = raw_data.get("downloads") if isinstance(raw_data, dict) else None
    if not isinstance(downloads, dict):
        return False, []
    items: list[dict[str, Any]] = []
    active = False
    for download_id, info in downloads.items():
        if not isinstance(info, dict):
            continue
        status = str(info.get("status") or "unknown").strip().lower()
        if status in ("queued", "downloading", "verifying", "downloaded"):
            active = True
        downloaded = info.get("downloaded_bytes")
        total = info.get("total_bytes")
        if not isinstance(downloaded, (int, float)):
            downloaded = 0
        if not isinstance(total, (int, float)) or total <= 0:
            total = info.get("expected_size") if isinstance(info.get("expected_size"), (int, float)) else 0
        percent = 0.0
        if total and total > 0:
            percent = min(100.0, max(0.0, round((float(downloaded) / float(total)) * 100.0, 2)))
        elif status == "completed":
            percent = 100.0
        entry: dict[str, Any] = {
            "id": str(download_id),
            "filename": str(info.get("filename") or info.get("display_name") or ""),
            "folder": str(info.get("folder") or ""),
            "status": status,
            "downloaded": int(downloaded),
            "total": int(total) if total else 0,
            "percent": percent,
        }
        if info.get("error"):
            entry["error"] = str(info["error"])
        if info.get("message"):
            entry["message"] = str(info["message"])
        items.append(entry)
    return active, items


async def _call_local_hf_downloader(
    request: web.Request,
    method: str,
    path: str,
    *,
    json_body: Optional[dict[str, Any]] = None,
    timeout_s: float = 20.0,
) -> tuple[int, Any]:
    origin = _local_server_origin(request)
    url = f"{origin}{path}"
    timeout = aiohttp.ClientTimeout(total=timeout_s, connect=5.0)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(method, url, json=json_body) as resp:
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {"error": await resp.text()}
            return resp.status, data


async def api_capabilities(request: web.Request) -> web.Response:
    """Return pod ComfyUI + Web Terminal + HF Downloader capability metadata."""
    hf_ok = _detect_hf_downloader(request.app)
    return web.json_response(
        {
            "ok": True,
            "webTerminal": True,
            "provisioner": True,
            "hfDownloader": hf_ok,
            "comfyVersion": _get_comfy_version(),
            "modelsRoot": _get_models_root(),
            "inputDir": _get_input_dir(),
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_provision_check(request: web.Request) -> web.Response:
    """Check which required models and input assets exist or are missing on the pod."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "JSON object expected."}, status=400)

    raw_models = body.get("models")
    raw_inputs = body.get("inputs")
    models: list[dict[str, Any]] = raw_models if isinstance(raw_models, list) else []
    inputs: list[Any] = raw_inputs if isinstance(raw_inputs, list) else []

    missing_models: list[dict[str, Any]] = []
    present_models: list[dict[str, Any]] = []

    for m in models:
        if not isinstance(m, dict):
            continue
        name = _sanitize_filename(m.get("name") or m.get("filename"))
        directory = _sanitize_rel_subpath(m.get("directory") or m.get("folder")) or "checkpoints"
        url = str(m.get("url") or "").strip()
        if not name:
            continue
        found_path = _model_exists_on_pod(directory, name)
        if found_path is not None:
            present_models.append({"name": name, "directory": directory, "path": found_path})
            continue
        item: dict[str, Any] = {"name": name, "directory": directory}
        if url:
            if "civitai.com" in url.lower():
                try:
                    st, resolved = await _call_local_hf_downloader(
                        request,
                        "POST",
                        "/api/hf_downloader/resolve_model_url",
                        json_body={"url": url},
                        timeout_s=15.0,
                    )
                    if st == 200 and isinstance(resolved, dict) and resolved.get("ok") and resolved.get("download_url"):
                        url = str(resolved["download_url"])
                except Exception as exc:
                    logger.debug("URL resolve skipped for %s: %s", name, exc)
            item["url"] = url
        missing_models.append(item)

    missing_inputs: list[str] = []
    present_inputs: list[str] = []
    for inp in inputs:
        clean_inp = _sanitize_filename(inp)
        if not clean_inp:
            continue
        if _input_exists_on_pod(clean_inp) is not None:
            present_inputs.append(clean_inp)
        else:
            missing_inputs.append(clean_inp)

    return web.json_response(
        {
            "ok": True,
            "missingModels": missing_models,
            "presentModels": present_models,
            "missingInputs": missing_inputs,
            "presentInputs": present_inputs,
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_provision_models(request: web.Request) -> web.Response:
    """Queue model downloads via ComfyUI_HuggingFace_Downloader."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "JSON object expected."}, status=400)

    raw_models = body.get("models")
    if not isinstance(raw_models, list) or not raw_models:
        return web.json_response({"ok": False, "error": "Field 'models' must be a non-empty list."}, status=400)

    hf_payload_models: list[dict[str, Any]] = []
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        filename = _sanitize_filename(m.get("filename") or m.get("name"))
        folder = _sanitize_rel_subpath(m.get("folder") or m.get("directory")) or "checkpoints"
        entry: dict[str, Any] = {
            "folder": folder,
            "download_mode": "file",
        }
        if filename:
            entry["filename"] = os.path.basename(filename)
            entry["target_filename"] = filename
        if isinstance(m.get("url"), str) and m["url"].strip():
            entry["url"] = m["url"].strip()
        if isinstance(m.get("hf_repo"), str) and m["hf_repo"].strip():
            entry["hf_repo"] = m["hf_repo"].strip()
        if isinstance(m.get("hf_path"), str) and m["hf_path"].strip():
            entry["hf_path"] = m["hf_path"].strip()
        if entry.get("url") or (entry.get("hf_repo") and entry.get("hf_path")):
            hf_payload_models.append(entry)

    if not hf_payload_models:
        return web.json_response(
            {"ok": True, "queued": [], "rejected": [{"error": "No downloadable model URLs or HF coordinates provided."}]},
            headers={"Cache-Control": "no-store"},
        )

    try:
        status, data = await _call_local_hf_downloader(
            request,
            "POST",
            "/queue_download",
            json_body={"models": hf_payload_models},
            timeout_s=30.0,
        )
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": f"ComfyUI_HuggingFace_Downloader unavailable: {exc}"},
            status=502,
        )

    if status >= 400 or not isinstance(data, dict):
        return web.json_response(
            {"ok": False, "error": str((data or {}).get("error") if isinstance(data, dict) else f"HTTP {status}")},
            status=502 if status >= 500 else status,
        )

    return web.json_response(
        {
            "ok": True,
            "queued": data.get("queued") or [],
            "rejected": data.get("rejected") or [],
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_provision_status(request: web.Request) -> web.Response:
    """Return normalized download status from ComfyUI_HuggingFace_Downloader."""
    ids = str(request.query.get("ids") or "").strip()
    path = f"/download_status?ids={ids}" if ids else "/download_status"
    try:
        status, data = await _call_local_hf_downloader(request, "GET", path, timeout_s=15.0)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "active": False, "items": [], "error": f"Failed to query download status: {exc}"},
            status=502,
        )
    if status >= 400 or not isinstance(data, dict):
        return web.json_response(
            {"ok": False, "active": False, "items": [], "error": f"HTTP {status}"},
            status=502 if status >= 500 else status,
        )
    active, items = _normalize_download_items(data)
    return web.json_response(
        {
            "ok": True,
            "active": active,
            "items": items,
            "raw": data,
        },
        headers={"Cache-Control": "no-store"},
    )


async def api_provision_cancel(request: web.Request) -> web.Response:
    """Forward download cancellation to ComfyUI_HuggingFace_Downloader."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        status, data = await _call_local_hf_downloader(
            request,
            "POST",
            "/cancel_download",
            json_body=body,
            timeout_s=15.0,
        )
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=502)
    return web.json_response(
        {"ok": status < 400, **(data if isinstance(data, dict) else {"result": data})},
        status=status if status < 500 else 502,
        headers={"Cache-Control": "no-store"},
    )


async def api_provision_upload_input(request: web.Request) -> web.Response:
    """Save an uploaded input asset (image/video/audio/3D) into ComfyUI's input directory."""
    raw_name = str(request.query.get("filename") or "").strip()
    file_bytes: Optional[bytes] = None

    content_type = request.headers.get("Content-Type", "").lower()
    if "multipart/form-data" in content_type:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name in ("file", "image", "asset") or part.filename:
                if not raw_name and part.filename:
                    raw_name = part.filename
                file_bytes = await part.read()
                break
    else:
        file_bytes = await request.read()

    safe_rel = _sanitize_filename(raw_name)
    if not safe_rel or safe_rel in (".", ".."):
        return web.json_response({"ok": False, "error": "Invalid filename."}, status=400)
    if file_bytes is None:
        return web.json_response({"ok": False, "error": "Missing file payload."}, status=400)

    input_dir = Path(_get_input_dir())
    input_dir.mkdir(parents=True, exist_ok=True)
    target = (input_dir / safe_rel).resolve()
    try:
        target.relative_to(input_dir.resolve())
    except ValueError:
        return web.json_response({"ok": False, "error": "Path traversal rejected."}, status=403)

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(file_bytes)
    return web.json_response(
        {"ok": True, "name": safe_rel, "bytes": len(file_bytes), "path": str(target)},
        headers={"Cache-Control": "no-store"},
    )


def _safe_add_route(app: web.Application, method: str, path: str, handler: Any) -> None:
    for route in app.router.routes():
        if route.method == method and getattr(route.resource, "canonical", None) == path:
            return
    app.router.add_route(method, path, handler)


def setup(app: web.Application) -> None:
    """Register pod capability and provisioning routes on ComfyUI's aiohttp app."""
    _safe_add_route(app, "GET", "/api/terminal/capabilities", api_capabilities)
    _safe_add_route(app, "POST", "/api/terminal/provision/check", api_provision_check)
    _safe_add_route(app, "POST", "/api/terminal/provision/models", api_provision_models)
    _safe_add_route(app, "GET", "/api/terminal/provision/status", api_provision_status)
    _safe_add_route(app, "POST", "/api/terminal/provision/cancel", api_provision_cancel)
    _safe_add_route(app, "POST", "/api/terminal/provision/upload_input", api_provision_upload_input)
