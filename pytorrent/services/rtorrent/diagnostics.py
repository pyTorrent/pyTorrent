from __future__ import annotations
from .client import *
from .. import poller_control, profile_status_cache
def passive_profile_diagnostics(profile: dict) -> dict:
    """Return the latest passive poller snapshot without running an active SCGI test."""
    # Note: Automatic profile-list health is rebuilt from the current poller/status snapshot on every request; explicit Diagnostics remains fully live and never reads or writes a diagnostics cache.
    profile_id = int(profile.get("id") or 0)
    status = profile_status_cache.get_status(profile_id) or {}
    try:
        settings = poller_control.get_settings(profile_id)
        runtime = poller_control.snapshot(profile_id, settings)
    except Exception:
        settings = {}
        runtime = {}
    error = str(runtime.get("last_error") or "").strip()
    result = {
        "profile_id": profile_id,
        "ok": bool(status) and not bool(error),
        "status": "error" if error else ("normal" if status else "unknown"),
        "version": str(status.get("version") or ""),
        "library_version": str(status.get("library_version") or ""),
        "base_paths": {},
        "write_permissions": {},
        "free_disk": {},
        "response_time_ms": runtime.get("last_tick_ms") or 0,
        "slow_threshold_ms": settings.get("slow_response_threshold_ms", poller_control.DEFAULTS["slow_response_threshold_ms"]),
        "source": "poller_snapshot",
    }
    if error:
        result["error"] = error
    return result

def scgi_diagnostics(profile: dict) -> dict:
    c = client_for(profile)
    started = time.perf_counter()
    payload = c._payload(encode_request("system.client_version", ()))
    metrics = {
        "url": profile.get("scgi_url"), "host": c.host, "port": c.port, "path": c.path,
        "timeout_seconds": c.timeout, "request_bytes": len(payload),
    }
    with c._connect():
        metrics["connect_ms"] = round((time.perf_counter() - started) * 1000, 2)
    sent = time.perf_counter()
    raw = c._transfer(payload, time.monotonic() + c.timeout * 2, c.timeout)
    metrics["first_byte_ms"] = metrics["total_ms"] = round((time.perf_counter() - sent) * 1000, 2)
    body = c._body(raw)
    metrics.update({
        "response_bytes": len(raw), "xml_bytes": len(body), "client_version": str(decode_response(body)),
        "transport": endpoint_health(str(profile.get("scgi_url") or "")), "ok": True,
    })
    return metrics


def profile_diagnostics(profile: dict) -> dict:
    """Lightweight per-profile diagnostics for save/test UI."""
    started = time.perf_counter()
    profile_id = profile.get("id")
    try:
        slow_threshold_ms = float(poller_control.get_settings(int(profile_id)).get("slow_response_threshold_ms") or poller_control.DEFAULTS["slow_response_threshold_ms"])
    except Exception:
        slow_threshold_ms = float(poller_control.DEFAULTS["slow_response_threshold_ms"])
    result = {"profile_id": profile_id, "ok": False, "checks": {}, "slow_threshold_ms": slow_threshold_ms}
    try:
        c = client_for(profile)
        version = str(c.call("system.client_version") or "")
        library = ""
        try:
            library = str(c.call("system.library_version") or "")
        except Exception:
            library = ""
        paths = {}
        for key, method in (("default_directory", "directory.default"), ("cwd", "system.cwd")):
            try:
                paths[key] = str(c.call(method) or "")
            except Exception as exc:
                paths[key] = {"error": str(exc)}
        write_permissions = {}
        free_disk = {}
        base = paths.get("default_directory") if isinstance(paths.get("default_directory"), str) else ""
        if base:
            try:
                out = _rt_execute(c, "execute.capture", "sh", "-c", 'if test -w "$1"; then printf writable; else printf readonly; fi', "pytorrent-diagnostics-write", base)
                write_permissions[base] = str(out or "").strip() or "unknown"
            except Exception as exc:
                write_permissions[base] = f"error: {exc}"
            try:
                out = _rt_execute(c, "execute.capture", "sh", "-c", "df -Pk \"$1\" 2>/dev/null | awk 'END {print $4}'", "pytorrent-diagnostics-df", base)
                kb = int(str(out or "0").strip() or 0)
                free_disk[base] = {"free_bytes": kb * 1024, "free_h": human_size(kb * 1024)}
            except Exception as exc:
                free_disk[base] = {"error": str(exc)}
        result.update({
            "ok": True,
            "status": "normal",
            "version": version,
            "library_version": library,
            "base_paths": paths,
            "write_permissions": write_permissions,
            "free_disk": free_disk,
            "response_time_ms": round((time.perf_counter() - started) * 1000, 2),
        })
    except Exception as exc:
        result.update({"ok": False, "status": "error", "error": str(exc), "response_time_ms": round((time.perf_counter() - started) * 1000, 2)})
    # Note: Profile diagnostics uses the same slow-response threshold as Tools -> Poller for this profile.
    if result.get("ok") and result.get("response_time_ms", 0) > slow_threshold_ms:
        result["status"] = "slow"
    # Note: Manual profile diagnostics is intentionally uncached so every click measures the current SCGI, filesystem and permission state.
    return result


__all__ = [
    name for name in globals()
    if not name.startswith("__") and name not in {"annotations"}
]
