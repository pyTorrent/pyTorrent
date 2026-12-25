from __future__ import annotations
from threading import RLock, Lock
from time import time
from . import rtorrent, operation_logs

# Note: Queued is a live filter state, so it must be patched together with the other volatile torrent fields.
_LIVE_KEYS = {"state", "active", "paused", "queued", "complete", "completed_bytes", "progress", "ratio", "up_rate", "up_rate_h", "down_rate", "down_rate_h", "eta_seconds", "eta_h", "up_total", "up_total_h", "down_total", "down_total_h", "to_download", "to_download_h", "peers", "seeds", "message", "status", "missing_data", "missing_marker", "check_failed", "hashing", "open", "label", "pause_marker", "after_check", "last_activity"}


def _keep_last_activity(row: dict, previous: dict | None) -> None:
    """rTorrent only reports current speeds, so the time of the last transfer has to survive between polls."""
    if previous and not row.get("last_activity"):
        row["last_activity"] = previous.get("last_activity") or 0


class TorrentCache:
    def __init__(self):
        self._lock = RLock()
        self._data: dict[int, dict[str, dict]] = {}
        self._errors: dict[int, str] = {}
        self._updated_at: dict[int, float] = {}
        self._refresh_locks: dict[int, Lock] = {}
        self._generation: dict[int, int] = {}

    def _refresh_lock(self, profile_id: int) -> Lock:
        # Note: One full refresh lane per profile prevents duplicate d.multicall2 calls while preserving explicit refresh semantics.
        with self._lock:
            lock = self._refresh_locks.get(profile_id)
            if lock is None:
                lock = Lock()
                self._refresh_locks[profile_id] = lock
            return lock

    def snapshot(self, profile_id: int) -> list[dict]:
        with self._lock:
            return list(self._data.get(profile_id, {}).values())

    def error(self, profile_id: int) -> str:
        with self._lock:
            return self._errors.get(profile_id, "")

    def age_seconds(self, profile_id: int) -> float | None:
        with self._lock:
            updated = self._updated_at.get(int(profile_id))
        return None if not updated else max(0.0, time() - updated)

    def is_stale(self, profile_id: int, max_age_seconds: float) -> bool:
        age = self.age_seconds(profile_id)
        return age is None or age >= max(0.0, float(max_age_seconds or 0))

    def refresh_if_stale(self, profile: dict, max_age_seconds: float, wait: bool = False) -> dict:
        """Read the list unless it is recent. ``wait`` is for callers that cannot work with the present one."""
        profile_id = int(profile["id"])
        if not self.is_stale(profile_id, max_age_seconds):
            return {"ok": True, "profile_id": profile_id, "skipped": True, "age_seconds": self.age_seconds(profile_id)}
        lock = self._refresh_lock(profile_id)
        if not lock.acquire(blocking=wait):
            # Note: A concurrent full refresh already owns the expensive RPC; stale callers reuse the current snapshot instead of queueing another identical call.
            return {"ok": True, "profile_id": profile_id, "skipped": True, "refresh_inflight": True, "age_seconds": self.age_seconds(profile_id)}
        try:
            if not self.is_stale(profile_id, max_age_seconds):
                return {"ok": True, "profile_id": profile_id, "skipped": True, "age_seconds": self.age_seconds(profile_id)}
            return self._refresh_unlocked(profile)
        finally:
            lock.release()

    def current(self, profile: dict, max_age_seconds: float = 20.0) -> list[dict]:
        """Return the list the poller has just read. Reading a large rTorrent again takes seconds."""
        result = self.refresh_if_stale(profile, max_age_seconds)
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "rTorrent did not return the torrent list"))
        return self.snapshot(int(profile["id"]))

    def clear_profile(self, profile_id: int) -> int:
        """Clear cached torrent rows for one profile and return removed row count."""
        # Note: Cleanup clears only in-memory rows for the selected profile; rTorrent data is untouched.
        profile_id = int(profile_id or 0)
        with self._lock:
            removed = len(self._data.get(profile_id, {}))
            self._data.pop(profile_id, None)
            self._errors.pop(profile_id, None)
            self._updated_at.pop(profile_id, None)
            return removed


    def refresh_live(self, profile: dict) -> dict:
        """Refresh only volatile live fields without replacing the full cached torrent rows."""
        # Note: The fast poller uses this lightweight path so speeds/statuses can update often while the full list poller stays slower.
        profile_id = int(profile["id"])
        try:
            with self._lock:
                generation = self._generation.get(profile_id, 0)
            rows = rtorrent.list_torrent_live_stats(profile)
            live = {t["hash"]: t for t in rows if t.get("hash")}
            with self._lock:
                if self._generation.get(profile_id, 0) != generation:
                    # A full refresh finished in the meantime; these older values must not replace its rows.
                    return {"ok": True, "profile_id": profile_id, "updated": [], "missing": [], "unknown": [], "requires_full_refresh": False}
                old = self._data.get(profile_id, {})
                fresh = dict(old)
                if not old:
                    self._errors[profile_id] = ""
                    return {"ok": True, "profile_id": profile_id, "updated": [], "missing": [], "unknown": list(live.keys()), "requires_full_refresh": bool(live)}
                updated = []
                for h, live_row in live.items():
                    current = old.get(h)
                    if not current:
                        continue
                    _keep_last_activity(live_row, current)
                    patch = {"hash": h}
                    for key in _LIVE_KEYS:
                        if key in live_row and current.get(key) != live_row.get(key):
                            patch[key] = live_row.get(key)
                    if len(patch) > 1:
                        # Rows are replaced, never edited: other threads may still be reading the old one.
                        fresh[h] = {**current, **patch}
                        updated.append(patch)
                missing = [h for h in old.keys() if h not in live]
                unknown = [h for h in live.keys() if h not in old]
                # The check of these torrents has ended and their previous state still has to be restored.
                checked = any(row.get("after_check") and not row.get("hashing") and not row.get("check_failed") for row in live.values())
                self._data[profile_id] = fresh
                self._errors[profile_id] = ""
                self._updated_at[profile_id] = time()
            if updated:
                # Note: Low CPU mode can postpone full-list polling, so live completion transitions must still reach operation logs.
                operation_logs.record_cache_diff(profile_id, [], [], updated, old)
            return {"ok": True, "profile_id": profile_id, "updated": updated, "missing": missing, "unknown": unknown, "requires_full_refresh": bool(missing or unknown or checked)}
        except Exception as exc:
            error = rtorrent.rtorrent_error_message(exc)
            with self._lock:
                self._errors[profile_id] = error
            return {"ok": False, "profile_id": profile_id, "error": error, "updated": [], "missing": [], "unknown": [], "requires_full_refresh": False}

    def refresh(self, profile: dict) -> dict:
        profile_id = int(profile["id"])
        # Note: Explicit refreshes keep their existing fresh-data guarantee but share one full-refresh lane per profile.
        with self._refresh_lock(profile_id):
            return self._refresh_unlocked(profile)

    def _refresh_unlocked(self, profile: dict) -> dict:
        profile_id = int(profile["id"])
        try:
            rows = rtorrent.list_torrents(profile)
            with self._lock:
                old = dict(self._data.get(profile_id, {}))
            post_check_changes = rtorrent.apply_post_check_policy(profile, rows, old)
            fresh = {t["hash"]: t for t in rows}
            for h, row in fresh.items():
                _keep_last_activity(row, old.get(h))
            with self._lock:
                added = [v for h, v in fresh.items() if h not in old]
                removed = [h for h in old.keys() if h not in fresh]
                updated = []
                for h, new in fresh.items():
                    prev = old.get(h)
                    if not prev:
                        continue
                    patch = {"hash": h}
                    for key, value in new.items():
                        if prev.get(key) != value:
                            patch[key] = value
                    if len(patch) > 1:
                        updated.append(patch)
                self._data[profile_id] = fresh
                self._generation[profile_id] = self._generation.get(profile_id, 0) + 1
                self._errors[profile_id] = ""
                self._updated_at[profile_id] = time()
            if old:
                operation_logs.record_cache_diff(profile_id, added, removed, updated, old)
            return {"ok": True, "profile_id": profile_id, "added": added, "updated": updated, "removed": removed, "post_check_changes": post_check_changes}
        except Exception as exc:
            error = rtorrent.rtorrent_error_message(exc)
            with self._lock:
                self._errors[profile_id] = error
            return {"ok": False, "profile_id": profile_id, "error": error, "added": [], "updated": [], "removed": []}


torrent_cache = TorrentCache()
