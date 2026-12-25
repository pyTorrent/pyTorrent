"""Where on the rTorrent host a user may store data.

rTorrent reads and writes everything its system user can, often also the files of
pyTorrent itself. Users with write access therefore stay inside the download locations
of the profile. Administrators choose these locations and may use any other path.
"""
from __future__ import annotations

import json
import posixpath

from . import auth, rtorrent
from .preferences import get_profile_disk_monitor_preferences, get_profile_for_system, get_profile_storage_roots

# These settings move the locations themselves.
ADMIN_CONFIG_KEYS = frozenset({"directory.default", "session.path"})
# The path of a saved rule was checked when somebody saved the rule. Requests cannot set this source.
RULE_SOURCES = {"automation", "ratio", "rss"}


def unrestricted(user_id: int | None) -> bool:
    return auth.user_is_admin(user_id)


def _inside(path: str, root: str) -> bool:
    if path.strip() == root.strip():
        return True
    clean, base = posixpath.normpath(path.strip()), posixpath.normpath(root.strip())
    # A relative default such as "./" only stands for itself.
    return base[0] in "/~" and (clean == base or clean.startswith(base.rstrip("/") + "/"))


def require_allowed(profile: dict, paths: list[str], user_id: int | None) -> None:
    """Raise PermissionError when the user must not use one of the paths. An empty path means the default one."""
    wanted = [str(path) for path in paths if str(path or "").strip()]
    if not wanted or unrestricted(user_id):
        return
    try:
        saved = json.loads(str(get_profile_disk_monitor_preferences(int(profile["id"])).get("storage_roots_json") or "[]"))
    except ValueError:
        saved = []
    roots = [str(root) for root in saved if str(root or "").strip()]
    outside = [path for path in wanted if not any(_inside(path, root) for root in roots)]
    if outside:
        default = str(rtorrent.default_download_path(profile) or "")
        outside = [path for path in outside if not default or not _inside(path, default)]
    if outside:
        # The folder browser returns physical paths, which differ from the settings when these are relative or symlinks.
        physical = get_profile_storage_roots(profile)
        outside = [path for path in outside if not any(_inside(path, root) for root in physical)]
    if outside:
        raise PermissionError(f"{outside[0]} is outside the download locations of this profile. An administrator can add it in Preferences, Downloads")


def require_allowed_for_job(profile_id: int, action: str, payload: dict, user_id: int | None, checked: set | None = None) -> None:
    """Check the path of a job. ``checked`` saves asking rTorrent again for every job of one request."""
    if action in {"add_magnet", "add_torrent_raw"}:
        path = payload.get("directory")
    elif action == "move":
        path = payload.get("path")
    elif action == "profile_transfer" and payload.get("move_data"):
        profile_id, path = int(payload.get("target_profile_id") or 0), payload.get("target_path")
    else:
        return
    key = (profile_id, path, user_id)
    if key in (checked or ()) or str((payload.get("job_context") or {}).get("source") or "") in RULE_SOURCES or unrestricted(user_id):
        return
    profile = get_profile_for_system(profile_id)
    if profile:
        require_allowed(profile, [path], user_id)
    if checked is not None:
        checked.add(key)


def require_config_allowed(keys, user_id: int | None) -> None:
    if ADMIN_CONFIG_KEYS.intersection(keys or ()) and not unrestricted(user_id):
        raise PermissionError("Only an administrator can change the directories of rTorrent")
