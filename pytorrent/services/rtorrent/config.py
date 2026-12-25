from __future__ import annotations
from .client import *

# rTorrent cannot report its schedules, so pyTorrent keeps the interval it has set in a value of its own.
SESSION_SAVE_KEY = "pytorrent.session_save"
_DEFAULT_SESSION_SAVE = 1200
_MIN_SESSION_SAVE = 300

RTORRENT_CONFIG_FIELDS = [
    {
        "group": "Directories",
        "key": "directory.default",
        "label": "Default download directory",
        "type": "text",
        "description": "Main destination for new downloads added without an explicit directory.",
        "recommendation": "Use a stable absolute path on storage with enough free space; avoid changing it while active torrents use relative paths.",
    },
    {
        "group": "Directories",
        "key": "session.path",
        "label": "Session path",
        "type": "text",
        "description": "Directory where rTorrent stores session state, resume data and internal torrent metadata.",
        "recommendation": "Keep it on reliable local storage and include it in backups before maintenance.",
    },
    {
        "group": "Directories",
        "key": "system.cwd",
        "label": "Working directory",
        "type": "text",
        "readonly": True,
        "description": "Current rTorrent process working directory reported by rTorrent.",
        "recommendation": "Read-only diagnostic value; change it in the service or startup configuration if needed.",
    },
    {
        "group": "Network",
        "key": "network.port_range",
        "label": "Incoming port range",
        "type": "text",
        "placeholder": "49164-49164",
        "description": "TCP port or range used for incoming peer connections.",
        "recommendation": "Use a fixed forwarded port, for example 49164-49164, for stable connectivity.",
    },
    {
        "group": "Network",
        "key": "network.port_random",
        "label": "Random incoming port",
        "type": "bool",
        "description": "Lets rTorrent select a random incoming port on startup.",
        "recommendation": "Disable it when using router/NAT forwarding; fixed ports are easier to monitor.",
    },
    {
        "group": "Network",
        "key": "network.bind_address",
        "label": "Bind address",
        "type": "text",
        "placeholder": "0.0.0.0",
        "description": "Local interface address used for peer traffic binding.",
        "recommendation": "Leave empty unless the host has multiple interfaces or policy routing.",
    },
    {
        "group": "Network",
        "key": "network.local_address",
        "label": "Announced local address",
        "type": "text",
        "description": "Address rTorrent may announce as its local network address.",
        "recommendation": "Usually leave empty; set only when a specific advertised address is required.",
    },
    {
        "group": "Network",
        "key": "network.max_open_files",
        "label": "Max open files",
        "type": "number",
        "description": "Maximum number of files rTorrent can keep open at once.",
        "recommendation": "Raise together with the OS file descriptor limit on large seeds.",
    },
    {
        "group": "Network",
        "key": "network.max_open_sockets",
        "label": "Max open sockets",
        "type": "number",
        "description": "Upper bound for peer and tracker sockets opened by rTorrent.",
        "recommendation": "Keep below OS limits; increase gradually when many torrents are active.",
    },
    {
        "group": "Network",
        "key": "network.http.max_open",
        "label": "Max HTTP connections",
        "type": "number",
        "description": "Maximum simultaneous HTTP connections for tracker and metadata requests.",
        "recommendation": "Moderate values reduce tracker pressure; increase only if tracker requests queue up.",
    },
    {
        "group": "Network",
        "key": "network.http.dns_cache_timeout",
        "label": "HTTP DNS cache timeout",
        "type": "number",
        "description": "Seconds rTorrent keeps DNS results for tracker and HTTP requests.",
        "recommendation": "Use a small positive value, for example 25, when many tracker hostnames are queried repeatedly.",
        "runtime_note": "Applied through SCGI immediately; new HTTP lookups use the updated timeout.",
    },
    {
        "group": "Network",
        "key": "network.http.ssl_verify_peer",
        "label": "Verify SSL peers",
        "type": "bool",
        "description": "Controls certificate verification for HTTPS tracker connections.",
        "recommendation": "Keep enabled unless a private tracker has a known certificate problem.",
    },
    {
        "group": "Network",
        "key": "network.xmlrpc.size_limit",
        "label": "XML-RPC upload size limit",
        "type": "text",
        "placeholder": "16M",
        "description": "Maximum XML-RPC payload size accepted by rTorrent.",
        "recommendation": "Keep enough headroom for large UI responses; avoid very high values on public endpoints.",
    },
    {
        "group": "Network",
        "key": "network.send_buffer.size",
        "label": "Send buffer per connection (bytes)",
        "type": "number",
        "description": "Fixed size of the kernel send buffer of every connection; 0 lets the kernel size it automatically.",
        "recommendation": "Keep 0 on Linux. A fixed value is limited by net.core.wmem_max and switches the automatic size off.",
    },
    {
        "group": "Network",
        "key": "network.receive_buffer.size",
        "label": "Receive buffer per connection (bytes)",
        "type": "number",
        "description": "Fixed size of the kernel receive buffer of every connection; 0 lets the kernel size it automatically.",
        "recommendation": "Keep 0 on Linux. A fixed value is limited by net.core.rmem_max and switches the automatic size off.",
    },
    {
        "group": "Peers",
        "key": "throttle.min_peers.normal",
        "label": "Min peers while downloading",
        "type": "number",
        "description": "Minimum peer target for incomplete torrents.",
        "recommendation": "Use a conservative floor; too high values can waste sockets on weak swarms.",
    },
    {
        "group": "Peers",
        "key": "throttle.max_peers.normal",
        "label": "Max peers while downloading",
        "type": "number",
        "description": "Maximum peer target for incomplete torrents.",
        "recommendation": "Increase for fast lines, but keep total sockets and CPU usage under control.",
    },
    {
        "group": "Peers",
        "key": "throttle.min_peers.seed",
        "label": "Min peers while seeding",
        "type": "number",
        "description": "Minimum peer target for complete torrents.",
        "recommendation": "Lower than download min peers is usually enough for long-term seeding.",
    },
    {
        "group": "Peers",
        "key": "throttle.max_peers.seed",
        "label": "Max peers while seeding",
        "type": "number",
        "description": "Maximum peer target for complete torrents.",
        "recommendation": "Avoid excessive values on many seeding torrents because sockets multiply quickly.",
    },
    {
        "group": "Peers",
        "key": "trackers.numwant",
        "label": "Tracker numwant",
        "type": "number",
        "description": "Number of peers requested from trackers per announce where supported.",
        "recommendation": "Use moderate values; many trackers cap this server-side anyway.",
    },
    {
        "group": "Throttle",
        "key": "throttle.global_down.max_rate",
        "label": "Global download limit B/s",
        "type": "number",
        "description": "Global download speed cap in bytes per second. Zero usually means unlimited.",
        "recommendation": "Leave unlimited or cap below line speed if other services share the connection.",
    },
    {
        "group": "Throttle",
        "key": "throttle.global_up.max_rate",
        "label": "Global upload limit B/s",
        "type": "number",
        "description": "Global upload speed cap in bytes per second. Zero usually means unlimited.",
        "recommendation": "Keep below real upstream capacity to avoid bufferbloat and slow downloads.",
    },
    {
        "group": "Throttle",
        "key": "throttle.max_downloads.global",
        "label": "Global download slots",
        "type": "number",
        "description": "Global number of peer download slots across all torrents; this is not the active torrent count.",
        "recommendation": "Raise this on large instances so a few busy torrents do not starve the rest.",
        "runtime_note": "Applied through SCGI immediately; existing peer scheduling catches up gradually.",
    },
    {
        "group": "Throttle",
        "key": "throttle.max_uploads.global",
        "label": "Global upload slots",
        "type": "number",
        "description": "Global number of peer upload slots across all torrents; this is not the active torrent count.",
        "recommendation": "Keep enough slots for many seeds, but stay below socket and file descriptor limits.",
        "runtime_note": "Applied through SCGI immediately; current peer connections may rebalance over time.",
    },
    {
        "group": "Throttle",
        "key": "throttle.max_downloads",
        "label": "Per-torrent download slots",
        "type": "number",
        "description": "Maximum peer download slots allowed for a single torrent in the default throttle group.",
        "recommendation": "Use values like 5-20 to prevent one torrent from consuming all global download slots.",
        "runtime_note": "Applied through SCGI immediately; it affects new and rebalanced peer slot allocation.",
    },
    {
        "group": "Throttle",
        "key": "throttle.max_uploads",
        "label": "Per-torrent upload slots",
        "type": "number",
        "description": "Maximum peer upload slots allowed for a single torrent in the default throttle group.",
        "recommendation": "Use conservative values on very large seedboxes so many seeds can stay reachable.",
        "runtime_note": "Applied through SCGI immediately; it affects new and rebalanced peer slot allocation.",
    },
    {
        "group": "Throttle",
        "key": "throttle.max_downloads.div",
        "label": "Download slot divisor",
        "type": "number",
        "description": "Per-throttle download slot divisor used by rTorrent throttling logic.",
        "recommendation": "Keep at 1 unless you intentionally use advanced throttle groups.",
        "runtime_note": "Applied through SCGI immediately for the default throttle scheduler.",
    },
    {
        "group": "Throttle",
        "key": "throttle.max_uploads.div",
        "label": "Upload slot divisor",
        "type": "number",
        "description": "Per-throttle upload slot divisor used by rTorrent throttling logic.",
        "recommendation": "Keep at 1 unless you intentionally use advanced throttle groups.",
        "runtime_note": "Applied through SCGI immediately for the default throttle scheduler.",
    },
    {
        "group": "Ratio",
        "key": "ratio.max",
        "label": "Global ratio max",
        "type": "number",
        "description": "Global maximum ratio value used by rTorrent ratio logic where enabled.",
        "recommendation": "Use -1 for no global cap, or manage per-profile ratio policies from pyTorrent when possible.",
        "runtime_note": "Applied through SCGI immediately when the rTorrent ratio method is available.",
    },
    {
        "group": "DHT / PEX",
        "key": "dht.mode",
        "label": "DHT mode",
        "type": "text",
        "placeholder": "disable/off/auto/on",
        "description": "Controls Distributed Hash Table usage for peer discovery.",
        "recommendation": "Private-tracker setups often disable DHT; public torrents usually benefit from auto/on.",
    },
    {
        "group": "DHT / PEX",
        "key": "dht.port",
        "label": "DHT port",
        "type": "number",
        "description": "UDP port used by DHT traffic.",
        "recommendation": "Use the same forwarded port strategy as incoming TCP when DHT is enabled.",
    },
    {
        "group": "DHT / PEX",
        "key": "protocol.pex",
        "label": "Peer exchange",
        "type": "bool",
        "description": "Enables Peer Exchange peer discovery between connected peers.",
        "recommendation": "Disable for strict private-tracker policies; enable for public swarms if allowed.",
    },
    {
        "group": "DHT / PEX",
        "key": "trackers.use_udp",
        "label": "UDP trackers",
        "type": "bool",
        "description": "Allows rTorrent to use UDP trackers where supported.",
        "recommendation": "Keep enabled for public torrents unless the network blocks UDP tracker traffic.",
    },
    {
        "group": "Protocol",
        "key": "protocol.encryption.set",
        "label": "Encryption flags",
        "type": "text",
        "placeholder": "allow_incoming,try_outgoing,enable_retry",
        "description": "Encryption policy flags for peer connections.",
        "recommendation": "Prefer permissive settings unless a tracker or network requires strict encryption.",
    },
    {
        "group": "Protocol",
        "key": "protocol.connection.leech",
        "label": "Leech connection type",
        "type": "text",
        "placeholder": "leech",
        "description": "Connection behavior profile used by incomplete torrents.",
        "recommendation": "Leave default unless tuning advanced libTorrent behavior.",
    },
    {
        "group": "Protocol",
        "key": "protocol.connection.seed",
        "label": "Seed connection type",
        "type": "text",
        "placeholder": "seed",
        "description": "Connection behavior profile used by complete torrents.",
        "recommendation": "Leave default unless tuning advanced libTorrent behavior.",
    },
    {
        "group": "Files",
        "key": "pieces.hash.on_completion",
        "label": "Hash check on completion",
        "type": "bool",
        "description": "Runs a hash verification after a torrent completes.",
        "recommendation": "Enable for data integrity when storage is unreliable; disable if completion checks are too expensive.",
    },
    {
        "group": "Files",
        "key": "pieces.preload.type",
        "label": "Pieces preload type",
        "type": "number",
        "description": "Controls how rTorrent preloads torrent pieces from disk.",
        "recommendation": "Keep default unless you are tuning disk cache behavior for a known workload.",
    },
    {
        "group": "Files",
        "key": "pieces.preload.min_size",
        "label": "Pieces preload min size",
        "type": "number",
        "description": "Minimum piece size threshold for preload behavior.",
        "recommendation": "Keep default unless large-piece torrents show disk latency issues.",
    },
    {
        "group": "Files",
        "key": "pieces.preload.min_rate",
        "label": "Pieces preload min rate",
        "type": "number",
        "description": "Minimum transfer rate threshold for preloading pieces.",
        "recommendation": "Tune only after measuring disk read pressure.",
    },
    {
        "group": "Files",
        "key": "pieces.memory.max",
        "label": "Pieces memory max",
        "type": "text",
        "placeholder": "512M",
        "description": "Maximum memory rTorrent may use for piece handling where supported.",
        "recommendation": "Avoid values that compete with OS page cache; increase only on hosts with spare RAM.",
    },
    {
        "group": "Files",
        "key": "system.file.allocate",
        "label": "File allocation",
        "type": "number",
        "description": "Controls preallocation behavior for downloaded files.",
        "recommendation": "Preallocation can reduce fragmentation but may slow adding very large torrents.",
    },
    {
        "group": "Files",
        "key": "system.file.max_size",
        "label": "Max file size",
        "type": "number",
        "description": "Maximum single file size rTorrent accepts where supported.",
        "recommendation": "Leave default unless you intentionally need to block oversized files.",
    },
    {
        "group": "System",
        "key": SESSION_SAVE_KEY,
        "label": "Session save interval (seconds)",
        "type": "number",
        "description": "How often rTorrent saves the state of all torrents. It answers nothing meanwhile, which takes minutes with thousands of torrents on a slow disk. 0 means that pyTorrent has not changed the interval.",
        "recommendation": "3600 or more for large collections. A torrent that is added, started or stopped is saved at once anyway. Save the setting with 'apply after start', because rTorrent forgets it when it restarts.",
    },
    {
        "group": "System",
        "key": "system.umask",
        "label": "File umask",
        "type": "text",
        "placeholder": "0002",
        "description": "Permission mask applied to files created by rTorrent.",
        "recommendation": "Use 0002 for shared media groups, 0022 for private single-user setups.",
    },
    {
        "group": "System",
        "key": "system.hostname",
        "label": "Hostname",
        "type": "text",
        "readonly": True,
        "description": "Hostname reported by the rTorrent runtime.",
        "recommendation": "Read-only diagnostic value.",
    },
    {
        "group": "System",
        "key": "system.client_version",
        "label": "Client version",
        "type": "text",
        "readonly": True,
        "description": "rTorrent client version reported through XML-RPC.",
        "recommendation": "Read-only diagnostic value useful when checking compatibility.",
    },
    {
        "group": "System",
        "key": "system.library_version",
        "label": "Library version",
        "type": "text",
        "readonly": True,
        "description": "libTorrent library version used by rTorrent.",
        "recommendation": "Read-only diagnostic value useful when checking compatibility.",
    },
]


# Newer versions renamed some commands. The first name rTorrent knows is used for reading and writing.
CONFIG_ALIASES = {
    "network.port_range": ("network.listen.port.range",),
    "network.port_random": ("network.listen.port.random",),
    "network.http.max_open": ("network.http.max_total_connections",),
    "protocol.encryption.set": ("protocol.encryption",),
}
_SIZE_UNITS = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}


def _normalize_config_value(meta: dict, value):
    text = str(value if value is not None else "").strip()
    if meta.get("type") == "bool":
        return "1" if text.lower() in {"1", "true", "yes", "on"} else "0"
    if meta.get("type") == "number":
        if text and text[-1].lower() in _SIZE_UNITS and text[:-1].strip().isdigit():
            return str(int(text[:-1]) * _SIZE_UNITS[text[-1].lower()])
        try:
            return str(int(text or 0))
        except ValueError:
            raise ValueError(f"{meta.get('label') or meta.get('key')} must be a whole number") from None
    if any(ord(ch) < 32 for ch in text):
        # A line break would start a new command in the generated configuration file.
        raise ValueError(f"{meta.get('label') or meta.get('key')} contains characters that are not allowed")
    return text


def _getter_names(key: str) -> tuple[str, ...]:
    # A ".set" command must never be used for reading: without arguments it resets the value.
    names = (key, *CONFIG_ALIASES.get(key, ()))
    return tuple(name for name in names if not name.endswith(".set"))


def _read_config_values(c, metas: list[dict]) -> dict[str, dict]:
    """Read many settings in one round trip. Each result has ``value`` or ``error``, and the ``name`` rTorrent knows."""
    calls = []
    for meta in metas:
        if meta["key"] == "dht.mode":
            calls.append((meta, "dht.mode", ("dht.statistics", "")))
        elif meta["key"] == "system.umask":
            calls.append((meta, "system.umask", ("execute.capture", "", "sh", "-c", "umask")))
        else:
            calls.extend((meta, name, (name,)) for name in _getter_names(meta["key"]))
    output: dict[str, dict] = {}
    for (meta, name, _call), value in zip(calls, c.multicall([call for _meta, _name, call in calls])):
        if "value" in output.get(meta["key"], {}):
            continue
        if isinstance(value, Fault) and name == SESSION_SAVE_KEY:
            value = 0
        if isinstance(value, Fault):
            output.setdefault(meta["key"], {"error": "This rTorrent version does not report the value"})
            continue
        if meta["key"] == "dht.mode":
            value = value.get("dht") if isinstance(value, dict) else ""
        try:
            output[meta["key"]] = {"value": _normalize_config_value(meta, value), "name": name}
        except ValueError as exc:
            output[meta["key"]] = {"error": str(exc)}
    return output


def saved_config_overrides(profile_id: int, user_id: int | None = None) -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT key,value,baseline_value,apply_on_start,updated_at FROM rtorrent_config_overrides WHERE profile_id=?",
            (int(profile_id),),
        ).fetchall()
    return {r["key"]: r for r in rows}


def get_config(profile: dict) -> dict:
    c = client_for(profile)
    saved = saved_config_overrides(int(profile["id"]))
    current = _read_config_values(c, RTORRENT_CONFIG_FIELDS)
    fields = []
    for meta in RTORRENT_CONFIG_FIELDS:
        item = dict(meta)
        saved_item = saved.get(meta["key"])
        read = current.get(meta["key"]) or {}
        item["value"] = item["current_value"] = read.get("value", "")
        item["ok"] = "value" in read
        if not item["ok"]:
            item["error"] = read.get("error") or "This rTorrent version does not report the value"
        if saved_item:
            saved_value = _normalize_config_value(meta, saved_item.get("value"))
            baseline_raw = saved_item.get("baseline_value")
            if baseline_raw not in (None, ""):
                baseline_value = _normalize_config_value(meta, baseline_raw)
            else:
                baseline_value = _normalize_config_value(meta, item.get("current_value"))
            item["saved"] = True
            item["saved_value"] = saved_value
            item["baseline_value"] = baseline_value
            item["apply_on_start"] = bool(saved_item.get("apply_on_start"))
            item["changed"] = saved_value != baseline_value
        fields.append(item)
    return {"fields": fields, "apply_on_start": any(bool(v.get("apply_on_start")) for v in saved.values())}



def default_download_path(profile: dict) -> str:
    """Return rTorrent default download directory for the active profile."""
    values = client_for(profile).multicall([("directory.default",), ("system.cwd",)])
    for value in values:
        if not isinstance(value, Fault) and str(value or "").strip():
            return str(value).strip()
    raise RuntimeError("rTorrent does not report its default download directory")


def _set_method(key: str, name: str = "") -> str:
    """Return the setter of a setting, using the name that the connected rTorrent knows."""
    return key if key.endswith(".set") else f"{name or key}.set"


def generate_config_text(values: dict, profile: dict | None = None) -> str:
    known = {f["key"]: f for f in RTORRENT_CONFIG_FIELDS}
    metas = [known[key] for key in values or {} if key in known and not known[key].get("readonly")]
    names: dict[str, dict] = {}
    if profile:
        try:
            names = _read_config_values(client_for(profile), metas)
        except RtorrentUnavailableError:
            # The text can be generated without rTorrent, only with the names of older versions.
            pass
    lines = []
    for meta in metas:
        key = meta["key"]
        normalized = _normalize_config_value(meta, values[key])
        if key == SESSION_SAVE_KEY:
            # Every version accepts "schedule" in the configuration file, only some know "schedule2".
            seconds = _session_save_seconds(normalized)
            lines.append(f"schedule = session_save,{seconds},{seconds},((session.save))")
            continue
        if meta.get("type") == "text" and any(ch.isspace() for ch in normalized):
            normalized = '"' + normalized.replace('\\', '\\\\').replace('"', '\\"') + '"'
        lines.append(f"{_set_method(key, (names.get(key) or {}).get('name', ''))} = {normalized}")
    return "\n".join(lines) + ("\n" if lines else "")


def store_config_overrides(profile: dict, values: dict, apply_on_start: bool, baseline_values: dict | None = None, clear_keys: list[str] | None = None) -> list[str]:
    known = {f["key"]: f for f in RTORRENT_CONFIG_FIELDS}
    now = utcnow()
    profile_id = int(profile["id"])
    baseline_values = baseline_values or {}
    clear_set = set(clear_keys or [])
    stored = []
    with connect() as conn:
        for key in clear_set:
            if key in known:
                conn.execute(
                    "DELETE FROM rtorrent_config_overrides WHERE profile_id=? AND key=?",
                    (profile_id, key),
                )
        for key, value in (values or {}).items():
            if key in clear_set:
                continue
            meta = known.get(key)
            if not meta or meta.get("readonly"):
                continue
            normalized = _normalize_config_value(meta, value)
            existing = conn.execute(
                "SELECT baseline_value FROM rtorrent_config_overrides WHERE profile_id=? AND key=?",
                (profile_id, key),
            ).fetchone()
            existing_baseline = existing.get("baseline_value") if existing else None

            # Keep the first reference value forever until the override is cleared.
            # Without this, a second save could treat already-overridden rTorrent
            # values as the new baseline and the UI would stop marking them as changed.
            if existing_baseline not in (None, ""):
                baseline = _normalize_config_value(meta, existing_baseline)
            else:
                baseline = _normalize_config_value(meta, baseline_values.get(key)) if key in baseline_values else None

            if baseline not in (None, "") and normalized == baseline:
                conn.execute(
                    "DELETE FROM rtorrent_config_overrides WHERE profile_id=? AND key=?",
                    (profile_id, key),
                )
                continue
            conn.execute(
                "INSERT OR REPLACE INTO rtorrent_config_overrides(profile_id,key,value,baseline_value,apply_on_start,updated_at) VALUES(?,?,?,?,?,?)",
                (profile_id, key, normalized, baseline, 1 if apply_on_start else 0, now),
            )
            stored.append(key)
        conn.execute(
            "UPDATE rtorrent_config_overrides SET apply_on_start=?, updated_at=? WHERE profile_id=?",
            (1 if apply_on_start else 0, now, profile_id),
        )
    return stored


def _session_save_seconds(value) -> int:
    """0 goes back to the interval that rTorrent has by default."""
    return int(value or 0) or _DEFAULT_SESSION_SAVE


def _set_session_save(c, value: str):
    """Replace the schedule that saves the session. Returns a Fault when rTorrent refuses it."""
    seconds = str(_session_save_seconds(value))
    # Creating the value fails when it exists already, which is fine.
    _created, stored = c.multicall([("method.insert", "", SESSION_SAVE_KEY, "value", 0), (f"{SESSION_SAVE_KEY}.set", "", int(value))])
    if isinstance(stored, Fault):
        return stored
    answer = None
    for name in ("schedule2", "schedule"):
        answer = c.multicall([(name, "", "session_save", seconds, seconds, "session.save=")])[0]
        if not isinstance(answer, Fault):
            return answer
    c.multicall([(f"{SESSION_SAVE_KEY}.set", "", 0)])
    return answer


def _set_call(meta: dict, value: str, name: str = "") -> tuple:
    method = _set_method(meta["key"], name)
    if meta["key"] == "protocol.encryption.set":
        return (method, "", *[flag.strip() for flag in value.split(",") if flag.strip()])
    return (method, "", int(value) if meta.get("type") in {"bool", "number"} else value)


def set_config(profile: dict, values: dict, apply_now: bool = True, apply_on_start: bool = False, clear_keys: list[str] | None = None) -> dict:
    updated, errors = [], []
    known = {f["key"]: f for f in RTORRENT_CONFIG_FIELDS}

    # Validate every writable value before touching either rTorrent or the database.
    # This prevents a malformed value near the end of the payload from leaving an
    # earlier subset already applied.
    normalized_values = {}
    for key, raw_value in (values or {}).items():
        meta = known.get(key)
        if not meta or meta.get("readonly"):
            continue
        normalized_values[key] = _normalize_config_value(meta, raw_value)
        if key == SESSION_SAVE_KEY and int(normalized_values[key]) and not _MIN_SESSION_SAVE <= int(normalized_values[key]) <= 604800:
            raise ValueError(f"Session save interval must be 0 or between {_MIN_SESSION_SAVE} and 604800 seconds")

    metas = [known[key] for key in normalized_values]
    c = client_for(profile)
    if not apply_now:
        # Saving only to the database works without rTorrent, just without reference values.
        try:
            current = _read_config_values(c, metas)
        except RtorrentUnavailableError:
            current = {}
        baseline_values = {key: item["value"] for key, item in current.items() if "value" in item}
        stored = store_config_overrides(profile, normalized_values, apply_on_start, baseline_values, clear_keys)
        return {"ok": True, "updated": [], "stored": stored, "errors": []}

    current = _read_config_values(c, metas)
    baseline_values = {key: item["value"] for key, item in current.items() if "value" in item}
    names = {key: item["name"] for key, item in current.items() if "name" in item}
    successful_values = {}
    direct = {key: value for key, value in normalized_values.items() if key != SESSION_SAVE_KEY}
    answers = c.multicall([_set_call(known[key], value, names.get(key, "")) for key, value in direct.items()]) if direct else []
    results = list(zip(direct.items(), answers))
    if SESSION_SAVE_KEY in normalized_values:
        results.append(((SESSION_SAVE_KEY, normalized_values[SESSION_SAVE_KEY]), _set_session_save(c, normalized_values[SESSION_SAVE_KEY])))
    for (key, value), answer in results:
        if isinstance(answer, Fault):
            errors.append({"key": key, "error": answer.faultString})
        else:
            successful_values[key] = value
            updated.append(key)

    # rTorrent 0.16 confirms some changes without making them, for example the limit of HTTP connections.
    numbers = [known[key] for key in updated if known[key].get("type") == "number" and baseline_values.get(key, "") != successful_values[key]]
    for key, item in _read_config_values(c, numbers).items() if numbers else ():
        if key in baseline_values and item.get("value") == baseline_values[key]:
            errors.append({"key": key, "error": f"This rTorrent version does not change this setting at runtime; the value stays {item['value']}"})
            updated.remove(key)
            successful_values.pop(key)

    try:
        # Persist only values that rTorrent actually accepted. Failed runtime
        # changes keep their previous saved override instead of creating a DB/runtime split.
        stored = store_config_overrides(profile, successful_values, apply_on_start, baseline_values, clear_keys)
    except Exception:
        # If the database write itself fails after runtime changes, restore every
        # value for which a baseline was available. This is best-effort because
        # some rTorrent builds expose setters without matching getters.
        for key in reversed(updated):
            if key not in baseline_values:
                continue
            try:
                if key == SESSION_SAVE_KEY:
                    _set_session_save(c, baseline_values[key])
                    continue
                c.call(*_set_call(known[key], baseline_values[key], names.get(key, "")))
            except Exception:
                pass
        raise

    if updated:
        # Note: Applied runtime config may change footer metrics such as limits/slots; invalidate only that metadata cache after successful setters.
        try:
            from .system import clear_status_meta_cache
            clear_status_meta_cache(int(profile.get("id") or 0))
        except Exception:
            pass
    return {"ok": not errors, "updated": updated, "stored": stored, "errors": errors}



def reset_config_overrides(profile: dict, user_id: int | None = None) -> dict:
    """Remove saved UI overrides and return the freshly read rTorrent config."""
    # Note: Reset means "forget pyTorrent UI overrides"; it does not write defaults back to rTorrent.
    profile_id = int(profile["id"])
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS count FROM rtorrent_config_overrides WHERE profile_id=?",
            (profile_id,),
        ).fetchone()
        removed = int((row or {}).get("count") or 0)
        conn.execute(
            "DELETE FROM rtorrent_config_overrides WHERE profile_id=?",
            (profile_id,),
        )
    config = get_config(profile)
    config["reset_removed"] = removed
    return config


def apply_startup_overrides(profile: dict) -> dict:
    rows = saved_config_overrides(int(profile["id"]))
    values = {k: v.get("value") for k, v in rows.items() if v.get("apply_on_start")}
    if not values:
        return {"ok": True, "updated": [], "errors": [], "skipped": True}
    return set_config(profile, values, apply_now=True, apply_on_start=True)


__all__ = [
    name for name in globals()
    if not name.startswith("__") and name not in {"annotations"}
]
