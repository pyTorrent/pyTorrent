"""Suggested rTorrent settings and a check of the machine that rTorrent runs on.

The numbers are starting points. They depend on the machine: a file descriptor limit, memory or kernel
buffers that are too small make a "fast" configuration slower or stop rTorrent, so a value is suggested
only when the machine allows it, and everything else is reported as something to fix first.
"""
from __future__ import annotations

from .client import *
from .config import RTORRENT_CONFIG_FIELDS, SESSION_SAVE_KEY, _read_config_values, _normalize_config_value

MIB = 1024 ** 2
GIB = 1024 ** 3
# Below this limit the split that rTorrent chooses by itself is better than any other.
MIN_FILE_LIMIT = 4096
MANY_TORRENTS = 3000
SLOW_SAVE_TORRENTS = 1000
FAST_LINE_BUFFER = 16 * MIB

# Runs inside the rTorrent process environment, so it also works when rTorrent is on another machine.
# The script is constant; the only arguments are the session path, the download path and the SCGI port.
_FACTS_SCRIPT = r'''
echo "files=$(ulimit -n)"
echo "uid=$(id -u)"
echo "cpus=$(nproc 2>/dev/null)"
echo "memory_kb=$(sed -n 's/^MemTotal: *\([0-9]*\).*/\1/p' /proc/meminfo 2>/dev/null)"
echo "cgroup_memory=$(cat /sys/fs/cgroup/memory.max 2>/dev/null)"
for n in tcp_rmem tcp_wmem; do echo "$n=$(cat /proc/sys/net/ipv4/$n 2>/dev/null | tr '\t' ' ')"; done
for n in rmem_max wmem_max; do echo "$n=$(cat /proc/sys/net/core/$n 2>/dev/null)"; done
disk() {
  d=$(stat -c %d "$2" 2>/dev/null) || return 0
  p=/sys/dev/block/$(( (d >> 8) & 4095 )):$(( (d & 255) | ((d >> 12) & 1048320) ))
  for q in "$p/queue/rotational" "$p/../queue/rotational"; do
    [ -r "$q" ] && { echo "$1_rotational=$(cat "$q")"; break; }
  done
  echo "$1_space=$(df -Pk "$2" 2>/dev/null | tail -n 1 | tr -s ' ' | cut -d ' ' -f 2,4)"
}
[ -n "$1" ] && disk session "$1"
[ -n "$2" ] && disk download "$2"
[ -n "$3" ] && grep -qi "^ *[0-9]*: 0*:$3 0*:0000 0A " /proc/net/tcp /proc/net/tcp6 2>/dev/null && echo "scgi_public=1"
true
'''


def _number(value) -> int:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else 0


def read_facts(profile: dict, client=None) -> dict:
    """Ask the shell of rTorrent about its machine. Unknown values are 0 or None."""
    c = client or client_for(profile)
    session, download = (("" if isinstance(value, Fault) else str(value or "")) for value in c.multicall([("session.path",), ("directory.default",)]))
    try:
        port = int(parse_scgi_url(str(profile.get("scgi_url") or ""))[1] or 0)
    except ValueError:
        port = 0
    try:
        output = str(c.call("execute.capture", "", "sh", "-c", _FACTS_SCRIPT, "sh", session, download, f"{port:04X}" if port else ""))
    except Fault:
        # Some builds do not let a remote client run commands.
        output = ""
    raw = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    memory = _number(raw.get("memory_kb")) * 1024
    limit = _number(raw.get("cgroup_memory"))
    facts = {
        "known": bool(raw), "session_path": session, "download_path": download,
        "file_limit": 1048576 if raw.get("files") == "unlimited" else _number(raw.get("files")),
        "root": raw.get("uid") == "0", "cpus": _number(raw.get("cpus")),
        "memory": min(memory, limit) if memory and limit else memory,
        "scgi_public": raw.get("scgi_public") == "1",
    }
    for name in ("rmem", "wmem"):
        facts[f"{name}_max"] = _number(raw.get(f"{name}_max"))
        parts = str(raw.get(f"tcp_{name}") or "").split()
        facts[f"tcp_{name}_max"] = _number(parts[-1]) if parts else 0
    for name in ("session", "download"):
        rotational = raw.get(f"{name}_rotational")
        facts[f"{name}_rotational"] = None if rotational is None else rotational == "1"
        space = str(raw.get(f"{name}_space") or "").split()
        facts[f"{name}_size"], facts[f"{name}_free"] = (_number(part) * 1024 for part in space) if len(space) == 2 else (0, 0)
    return facts


# --- Suggested configurations ------------------------------------------------

PRESETS = {
    "balanced": {
        "name": "Balanced", "icon": "fa-scale-balanced",
        "description": "Good speed for a home server that also does other things.",
        "values": {
            "throttle.min_peers.normal": (40, "Enough peers for a good speed on a typical line."),
            "throttle.max_peers.normal": (100, "More peers seldom add speed, but cost sockets and CPU."),
            "throttle.min_peers.seed": (10, "Seeding does not need to look for many peers."),
            "throttle.max_peers.seed": (50, "Keeps sockets free for torrents that need them."),
            "trackers.numwant": (80, "What most trackers return at most in one answer."),
            "throttle.max_uploads": (20, "Fewer slots give every peer a usable speed."),
            SESSION_SAVE_KEY: (3600, "A single changed torrent is saved at once anyway."),
        },
        "files": 0.25, "sockets": 0.35, "memory": 0.25,
    },
    "high_speed": {
        "name": "High transfer speed", "icon": "fa-gauge-high",
        "description": "For lines of 1 Gbit/s and more with fast disks and a moderate number of torrents.",
        "values": {
            "throttle.min_peers.normal": (100, "A fast line needs many sources at once."),
            "throttle.max_peers.normal": (300, "Lets a large swarm fill the line."),
            "throttle.min_peers.seed": (50, "Looks for more peers to upload to."),
            "throttle.max_peers.seed": (200, "Many peers are needed to use a fast upload."),
            "trackers.numwant": (200, "Asks for more peers in every announce."),
            "throttle.max_downloads": (100, "Does not limit how many peers send at the same time."),
            "throttle.max_uploads": (60, "More upload slots per torrent for a wide line."),
            "throttle.max_downloads.global": (0, "No common limit of download slots."),
            "throttle.max_uploads.global": (0, "No common limit of upload slots."),
            SESSION_SAVE_KEY: (3600, "Transfers stop while rTorrent saves the session, so it should be rare."),
        },
        "files": 0.3, "sockets": 0.45, "memory": 0.5,
    },
    "many_torrents": {
        "name": "Thousands of torrents", "icon": "fa-layer-group",
        "description": "For large collections, also on slow disks. Limits what every single torrent may use.",
        "values": {
            "throttle.min_peers.normal": (20, "Multiplied by thousands of torrents, small numbers matter."),
            "throttle.max_peers.normal": (60, "Keeps one torrent from taking the sockets of the others."),
            "throttle.min_peers.seed": (5, "Avoids needless announces of thousands of seeds."),
            "throttle.max_peers.seed": (30, "Leaves sockets for all seeding torrents."),
            "trackers.numwant": (40, "Smaller answers from trackers, less work for rTorrent."),
            "throttle.max_uploads": (8, "Fewer reads from different places of the disk."),
            "throttle.max_uploads.global": (300, "Limits how many files the disk reads at the same time."),
            "throttle.max_downloads.global": (300, "Limits how many files the disk writes at the same time."),
            SESSION_SAVE_KEY: (14400, "rTorrent answers nothing while it saves every torrent; on a slow disk that takes minutes."),
        },
        "files": 0.4, "sockets": 0.35, "memory": 0.25,
    },
    "low_memory": {
        "name": "Small machine", "icon": "fa-feather",
        "description": "For a NAS, a Raspberry Pi or a small VPS with little memory or a weak CPU.",
        "values": {
            "throttle.min_peers.normal": (10, "Every connection costs memory and CPU."),
            "throttle.max_peers.normal": (40, "Enough for tens of megabits per second."),
            "throttle.min_peers.seed": (5, "Seeding stays in the background."),
            "throttle.max_peers.seed": (20, "Every connection costs memory and CPU."),
            "trackers.numwant": (30, "More peers would not be used."),
            "throttle.max_uploads": (6, "Fewer parallel reads from a slow disk."),
            "throttle.max_uploads.global": (50, "Limits the load of the disk."),
            "throttle.max_downloads.global": (50, "Limits the load of the disk."),
            SESSION_SAVE_KEY: (3600, "Spares a memory card and a slow disk."),
        },
        "files": 0.25, "sockets": 0.25, "memory": 0.25,
    },
}


def _machine_values(preset: dict, facts: dict, own_socket_split: bool) -> dict[str, tuple[int, str]]:
    """Return the values that depend on the machine."""
    values: dict[str, tuple[int, str]] = {}
    limit = facts.get("file_limit") or 0
    if limit >= MIN_FILE_LIMIT and not own_socket_split:
        usable = limit - 512
        why = f"The process may open {limit} files and connections together."
        values["network.max_open_files"] = (min(16384, int(usable * preset["files"])), why)
        values["network.max_open_sockets"] = (min(16384, int(usable * preset["sockets"])), why)
    if facts.get("memory"):
        share = int(facts["memory"] * preset["memory"])
        amount = max(256 * MIB, min(32 * GIB, share)) // (64 * MIB) * (64 * MIB)
        values["pieces.memory.max"] = (amount, f"{amount // MIB} MB of address space for files in use, for a machine with {round(facts['memory'] / GIB, 1)} GB of memory.")
    return values


def _changes(preset: dict, facts: dict, current: dict, own_socket_split: bool) -> list[dict]:
    fields = {field["key"]: field for field in RTORRENT_CONFIG_FIELDS}
    changes = []
    for key, (value, reason) in {**_machine_values(preset, facts, own_socket_split), **preset["values"]}.items():
        read = current.get(key) or {}
        # A setting that this version cannot report cannot be checked after the change either.
        if key not in fields or "value" not in read:
            continue
        suggested = _normalize_config_value(fields[key], value)
        if suggested != read["value"]:
            changes.append({"key": key, "label": fields[key]["label"], "current": read["value"], "suggested": suggested, "reason": reason})
    return changes


def recommended_preset(facts: dict, torrents: int) -> tuple[str, str]:
    memory = facts.get("memory") or 0
    if memory and memory < 2 * GIB:
        return "low_memory", f"The machine has {round(memory / GIB, 1)} GB of memory."
    if torrents >= MANY_TORRENTS:
        return "many_torrents", f"There are {torrents} torrents."
    return "balanced", "Nothing here calls for special settings. Choose the high speed variant for a fast line."


# --- Check of the machine ----------------------------------------------------

def _check(level: str, title: str, detail: str, fix: str = "") -> dict:
    return {"level": level, "title": title, "detail": detail, "fix": fix}


def server_checks(facts: dict, current: dict, torrents: int) -> list[dict]:
    """Return what on the machine limits rTorrent, the most serious first."""
    def value(key: str) -> int:
        return _number((current.get(key) or {}).get("value"))

    checks = []
    if not facts.get("known"):
        return [_check("info", "The machine could not be checked", "This rTorrent does not let pyTorrent run a command, so values that depend on memory and limits are not suggested.")]
    if facts["scgi_public"]:
        checks.append(_check("danger", "SCGI is open on all network addresses",
                             "SCGI has no password, and whoever reaches this port can run commands as the user of rTorrent. Between containers this is normal, as long as the port is not published.",
                             "network.scgi.open_port = 127.0.0.1:PORT"))
    if facts["root"]:
        checks.append(_check("warning", "rTorrent runs as root", "A bug in rTorrent or an open SCGI port would give control over the whole machine. Run it as its own user."))
    limit = facts["file_limit"]
    if limit and limit < MIN_FILE_LIMIT:
        checks.append(_check("warning", f"rTorrent may open only {limit} files and connections",
                             "Files and peers share this number. When it runs out, torrents stop with errors and new peers are refused.",
                             "[Service]\nLimitNOFILE=65536"))
    if torrents >= SLOW_SAVE_TORRENTS and not value(SESSION_SAVE_KEY):
        checks.append(_check("warning", "The session may be saved too often",
                             f"rTorrent saves all {torrents} torrents every 20 minutes unless its configuration says otherwise, and answers nothing meanwhile. Set the session save interval below."))
    if facts["session_rotational"] and torrents >= SLOW_SAVE_TORRENTS:
        checks.append(_check("warning", "The session is on a hard disk", f"Starting and saving {torrents} torrents means thousands of small files. On an SSD this takes seconds instead of minutes."))
    if facts["session_size"] and facts["session_free"] < 512 * MIB:
        checks.append(_check("danger", "Little space for the session", f"Only {facts['session_free'] // MIB} MB are free. rTorrent loses the state of torrents when it cannot save it."))
    if facts["download_size"] and facts["download_free"] < facts["download_size"] * 0.05:
        checks.append(_check("warning", "The download disk is almost full", f"{round(facts['download_free'] / GIB, 1)} GB are free. A full disk stops torrents and slows most file systems down."))
    for name, key in (("rmem", "network.receive_buffer.size"), ("wmem", "network.send_buffer.size")):
        size, cap = value(key), facts[f"{name}_max"]
        if size and cap and size > cap:
            checks.append(_check("warning", f"{'Receive' if name == 'rmem' else 'Send'} buffer is limited by the kernel",
                                 f"rTorrent asks for {size // 1024} KB and gets {cap // 1024} KB. A fixed buffer also switches off the automatic size, so 0 would be faster here.",
                                 f"sysctl -w net.core.{name}_max={size}"))
    smallest = min(facts["tcp_rmem_max"] or FAST_LINE_BUFFER, facts["tcp_wmem_max"] or FAST_LINE_BUFFER)
    if smallest < FAST_LINE_BUFFER:
        checks.append(_check("info", "Kernel buffers are sized for ordinary lines",
                             f"One connection can use up to {smallest // MIB} MB. This matters only for lines of 1 Gbit/s and more with distant peers.",
                             "net.ipv4.tcp_rmem = 4096 131072 16777216\nnet.ipv4.tcp_wmem = 4096 65536 16777216"))
    order = {"danger": 0, "warning": 1, "info": 2}
    return sorted(checks, key=lambda item: order[item["level"]])


def suggestions(profile: dict, torrents: int) -> dict:
    """Return the check of the machine and the suggested configurations compared with the live values."""
    c = client_for(profile)
    current = _read_config_values(c, RTORRENT_CONFIG_FIELDS)
    # Since 0.16.18 or so rTorrent divides the limit of the process by itself and ignores the old commands.
    own_split = not isinstance(c.multicall([("system.sockets.files.min_alloc",)])[0], Fault)
    facts = read_facts(profile, c)
    recommended, why = recommended_preset(facts, torrents)
    presets = [
        {"id": key, "name": preset["name"], "icon": preset["icon"], "description": preset["description"], "recommended": key == recommended,
         "changes": _changes(preset, facts, current, own_split)}
        for key, preset in PRESETS.items()
    ]
    machine = {key: facts[key] for key in ("known", "cpus", "memory", "file_limit", "session_rotational", "download_rotational")}
    return {"machine": machine, "torrents": torrents, "checks": server_checks(facts, current, torrents), "presets": presets, "recommended": recommended, "reason": why}


__all__ = ["PRESETS", "read_facts", "recommended_preset", "server_checks", "suggestions"]
