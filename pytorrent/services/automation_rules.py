from __future__ import annotations
from datetime import datetime, timezone
from typing import Any
import json
import random
import threading
import uuid
from ..config import SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL
from ..db import connect, default_user_id, utcnow
from . import rtorrent, auth, user_paths
from .preferences import active_profile, get_profile, get_profile_for_system, get_disk_monitor_preferences, get_profile_disk_monitor_preferences, get_profile_runtime_stats, get_profile_storage_root_candidates
from .profile_status_cache import get_status as get_profile_status
from .torrent_cache import torrent_cache
from .workers import enqueue_many

AUTOMATION_JOB_CHUNK_SIZE = 100
AUTOMATION_LIGHT_ACTIONS = {'start', 'stop', 'pause', 'resume', 'edit_labels'}
AUTOMATION_PROFILE_TARGET_MODES = {'fixed', 'least_active', 'least_speed', 'least_data', 'least_torrents', 'balanced'}
_CHECK_LOCKS: dict[tuple[int, int | None], threading.Lock] = {}
_CHECK_LOCKS_GUARD = threading.Lock()


def _check_lock(profile_id: int, rule_id: int | None = None) -> threading.Lock:
    """Prevent overlapping automation runs for the same profile or rule."""
    key = (int(profile_id), int(rule_id) if rule_id is not None else None)
    with _CHECK_LOCKS_GUARD:
        if key not in _CHECK_LOCKS:
            _CHECK_LOCKS[key] = threading.Lock()
        return _CHECK_LOCKS[key]


def _resolve_user_id(profile: dict[str, Any] | None = None, user_id: int | None = None) -> int:
    """Return the user acting now; background execution falls back to the profile owner."""
    if user_id:
        return int(user_id)
    request_user_id = auth.current_user_id()
    if request_user_id:
        return int(request_user_id)
    if profile and profile.get('user_id'):
        return int(profile.get('user_id') or 0)
    return int(default_user_id())


def _loads(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value or '')
    except Exception:
        return default


def _ts(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except Exception:
        return 0.0


def _now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def _label_names(value: str | None) -> list[str]:
    seen = []
    for part in str(value or '').replace(';', ',').replace('|', ',').split(','):
        item = part.strip()
        if item and item not in seen:
            seen.append(item)
    return seen


def _label_value(labels: list[str]) -> str:
    out = []
    for label in labels:
        label = str(label or '').strip()
        if label and label not in out:
            out.append(label)
    return ', '.join(out)


def _rule_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item['conditions'] = _loads(item.pop('conditions_json', '[]'), [])
    item['effects'] = _loads(item.pop('effects_json', '[]'), [])
    item['created_by_user_id'] = int(item.get('created_by_user_id') or 0)
    item['created_by_username'] = str(item.get('created_by_username') or '').strip()
    item['created_by_display_name'] = str(item.get('created_by_display_name') or '').strip()
    item['created_by_label'] = item['created_by_display_name'] or item['created_by_username'] or (f"user #{item['created_by_user_id']}" if item['created_by_user_id'] else '')
    # Backward-compatible aliases. These identify the creator, not an owner/authorization principal.
    item['owner_user_id'] = item['created_by_user_id']
    item['owner_username'] = item['created_by_username']
    item['owner_display_name'] = item['created_by_display_name']
    item['owner_label'] = item['created_by_label']
    return item


def _require_profile_read(profile_id: int, user_id: int | None = None) -> int:
    viewer_id = _resolve_user_id(user_id=user_id)
    if not auth.can_access_profile(profile_id, viewer_id):
        raise PermissionError('No access to profile')
    return viewer_id


def _require_profile_write(profile_id: int, user_id: int | None = None) -> int:
    viewer_id = _resolve_user_id(user_id=user_id)
    if not auth.can_write_profile(profile_id, viewer_id):
        raise PermissionError('No write access to profile')
    return viewer_id


def _select_rules_sql(where_sql: str) -> str:
    return f'''
        SELECT
            r.*,
            u.username AS created_by_username,
            COALESCE(u.display_name, '') AS created_by_display_name
        FROM automation_rules r
        LEFT JOIN users u ON u.id = r.created_by_user_id
        WHERE {where_sql}
        ORDER BY r.enabled DESC, r.name COLLATE NOCASE
    '''


def _writable_automation_target_profiles(source_profile_id: int, actor_id: int) -> list[dict[str, Any]]:
    """Return profiles that may receive an automatically selected transfer for one user."""
    # Note: Dynamic profile selection is always constrained by the user's current RW profile permissions, including background runs.
    writable_ids = auth.writable_profile_ids(actor_id)
    with connect() as conn:
        rows = [dict(row) for row in conn.execute('SELECT * FROM rtorrent_profiles ORDER BY id').fetchall()]
    return [
        profile
        for profile in rows
        if int(profile.get('id') or 0) != int(source_profile_id)
        and (writable_ids is None or int(profile.get('id') or 0) in writable_ids)
    ]


def _automation_target_metrics(profile_id: int) -> dict[str, float]:
    """Build cached load metrics used by dynamic automation profile selection."""
    # Note: Prefer the shared torrent cache so selection adds no extra SCGI traffic; persisted snapshots are only fallbacks before a cache exists.
    profile_id = int(profile_id)
    cache_age = torrent_cache.age_seconds(profile_id)
    if cache_age is not None:
        rows = torrent_cache.snapshot(profile_id)
        return {
            'active': float(sum(1 for row in rows if int(row.get('state') or 0))),
            'speed': float(sum(max(0, int(row.get('down_rate') or 0)) + max(0, int(row.get('up_rate') or 0)) for row in rows)),
            'data': float(sum(max(0, int(row.get('size') or 0)) for row in rows)),
            'torrents': float(len(rows)),
        }

    status = get_profile_status(profile_id) or {}
    runtime = get_profile_runtime_stats(profile_id) or {}
    infinity = float('inf')
    active = status.get('active', runtime.get('active_count'))
    torrents = status.get('total', runtime.get('torrent_count'))
    speed = None
    if status.get('down_rate') is not None or status.get('up_rate') is not None:
        speed = max(0, int(status.get('down_rate') or 0)) + max(0, int(status.get('up_rate') or 0))
    data = runtime.get('total_size_bytes')
    return {
        'active': float(active) if active is not None else infinity,
        'speed': float(speed) if speed is not None else infinity,
        'data': float(data) if data is not None else infinity,
        'torrents': float(torrents) if torrents is not None else infinity,
    }


def _automation_target_score(metrics: dict[str, float], mode: str) -> tuple[float, ...]:
    """Return the comparison tuple for one automatic destination strategy."""
    # Note: Single-metric modes intentionally randomize exact ties; balanced mode uses active load, speed, data and count in that order.
    if mode == 'least_active':
        return (metrics['active'],)
    if mode == 'least_speed':
        return (metrics['speed'],)
    if mode == 'least_data':
        return (metrics['data'],)
    if mode == 'least_torrents':
        return (metrics['torrents'],)
    return (metrics['active'], metrics['speed'], metrics['data'], metrics['torrents'])


def _select_automation_target_profile(source_profile_id: int, actor_id: int, mode: str) -> tuple[dict[str, Any], dict[str, float]]:
    """Choose a writable destination profile by load and randomize equally suitable candidates."""
    # Note: Only best-scoring writable profiles enter the random draw, so load rules remain deterministic except for true ties.
    candidates = _writable_automation_target_profiles(source_profile_id, actor_id)
    if not candidates:
        raise PermissionError('No writable automation target profile is available')
    scored: list[tuple[tuple[float, ...], dict[str, Any], dict[str, float]]] = []
    for candidate in candidates:
        metrics = _automation_target_metrics(int(candidate.get('id') or 0))
        scored.append((_automation_target_score(metrics, mode), candidate, metrics))
    best_score = min(item[0] for item in scored)
    best = [(candidate, metrics) for score, candidate, metrics in scored if score == best_score]
    return random.choice(best)


def _decorate_rule_state(rules: list[dict[str, Any]], profile_id: int | None) -> None:
    if profile_id is None:
        return
    with connect() as conn:
        for rule in rules:
            row = conn.execute(
                'SELECT last_applied_at FROM automation_rule_state WHERE rule_id=? AND profile_id=? AND torrent_hash=?',
                (rule['id'], profile_id, '__rule__'),
            ).fetchone()
            last = row.get('last_applied_at') if row else None
            cooldown = int(rule.get('cooldown_minutes') or 0)
            remaining = max(0, int((_ts(last) + cooldown * 60) - _now_ts())) if last and cooldown > 0 else 0
            rule['last_applied_at'] = last
            rule['cooldown_remaining_seconds'] = remaining


def list_rules(profile_id: int | None = None, user_id: int | None = None) -> list[dict[str, Any]]:
    if profile_id is None:
        profile = active_profile(user_id=user_id)
        profile_id = int(profile['id']) if profile else None
    if profile_id is None:
        return []
    _require_profile_read(profile_id, user_id)
    with connect() as conn:
        rows = conn.execute(_select_rules_sql('r.profile_id=?'), (profile_id,)).fetchall()
    rules = [_rule_row(r) for r in rows]
    _decorate_rule_state(rules, profile_id)
    return rules


def _list_enabled_rules_for_profile(profile_id: int, rule_id: int | None = None, force: bool = False) -> list[dict[str, Any]]:
    params: list[Any] = [profile_id]
    clauses = ['r.profile_id=?']
    if rule_id is not None:
        clauses.append('r.id=?')
        params.append(int(rule_id))
    if not force:
        clauses.append('r.enabled=1')
    with connect() as conn:
        rows = conn.execute(_select_rules_sql(' AND '.join(clauses)), tuple(params)).fetchall()
    rules = [_rule_row(r) for r in rows]
    _decorate_rule_state(rules, profile_id)
    return rules


def get_rule(rule_id: int, profile_id: int, user_id: int | None = None) -> dict[str, Any]:
    _require_profile_read(profile_id, user_id)
    with connect() as conn:
        row = conn.execute(_select_rules_sql('r.id=? AND r.profile_id=?'), (rule_id, profile_id)).fetchone()
    if not row:
        raise ValueError('Rule not found')
    rule = _rule_row(row)
    _decorate_rule_state([rule], profile_id)
    return rule


def _portable_rule(rule: dict[str, Any]) -> dict[str, Any]:
    conditions = rule.get('conditions') or []
    effects = rule.get('effects') or []
    return {
        'name': str(rule.get('name') or 'Automation rule'),
        'enabled': bool(rule.get('enabled', True)),
        'cooldown_minutes': max(0, int(rule.get('cooldown_minutes') or 0)),
        'conditions': list(conditions) if isinstance(conditions, list) else [],
        'effects': list(effects) if isinstance(effects, list) else [],
    }


def _validate_management_effects(profile_id: int, effects: list[dict[str, Any]], actor_id: int, *, enabled: bool = True) -> None:
    """Validate cross-profile effects while an authorized user creates or changes a rule."""
    # Note: Disabled rules may always be saved so access loss cannot prevent emergency disable; target RW is rechecked before enabling.
    for effect in effects:
        if enabled and isinstance(effect, dict) and str(effect.get('type') or '') == 'move':
            user_paths.require_allowed(get_profile_for_system(profile_id), [effect.get('path')], actor_id)
        if not isinstance(effect, dict) or str(effect.get('type') or '') != 'profile_transfer':
            continue
        target_mode = str(effect.get('target_mode') or 'fixed').strip().lower()
        if target_mode not in AUTOMATION_PROFILE_TARGET_MODES:
            raise ValueError('Automation target profile selection mode is invalid')
        if target_mode != 'fixed':
            if enabled and not _writable_automation_target_profiles(profile_id, actor_id):
                raise PermissionError('Write access to at least one automation target profile is required')
            continue
        target_id = int(effect.get('target_profile_id') or 0)
        if not target_id or target_id == int(profile_id):
            raise ValueError('Automation target profile is invalid')
        if enabled and (not auth.can_write_profile(target_id, actor_id) or not get_profile(target_id, actor_id)):
            raise PermissionError('Write access to automation target profile is required')
        if enabled and effect.get('move_data'):
            user_paths.require_allowed(get_profile_for_system(target_id), [effect.get('target_path') or effect.get('path')], actor_id)


def export_rules(profile_id: int, user_id: int | None = None) -> dict[str, Any]:
    rules = [_portable_rule(rule) for rule in list_rules(profile_id, user_id)]
    return {'version': 1, 'app': 'pyTorrent', 'exported_at': utcnow(), 'scope': 'profile', 'rules': rules}


def import_rules(profile_id: int, payload: dict[str, Any] | list[Any], user_id: int | None = None, replace: bool = False) -> list[dict[str, Any]]:
    actor_id = _require_profile_write(profile_id, user_id)
    raw_rules = payload if isinstance(payload, list) else payload.get('rules', []) if isinstance(payload, dict) else []
    if not isinstance(raw_rules, list) or not raw_rules:
        raise ValueError('Import file does not contain automation rules')

    # Normalize and validate every rule before the first DELETE/INSERT. This keeps replace imports all-or-nothing.
    normalized: list[dict[str, Any]] = []
    for raw in raw_rules:
        if not isinstance(raw, dict):
            continue
        rule = _portable_rule(raw)
        _validate_rule_content(rule.get('conditions'), rule.get('effects'))
        _validate_management_effects(profile_id, rule['effects'], actor_id, enabled=bool(rule.get('enabled', True)))
        normalized.append(rule)
    if not normalized:
        raise ValueError('No valid automation rules found')

    now = utcnow()
    imported_ids: list[int] = []
    with connect() as conn:
        if replace:
            conn.execute('DELETE FROM automation_rule_state WHERE profile_id=?', (profile_id,))
            conn.execute('DELETE FROM automation_rules WHERE profile_id=?', (profile_id,))
        for rule in normalized:
            cur = conn.execute(
                'INSERT INTO automation_rules(created_by_user_id,updated_by_user_id,profile_id,name,enabled,conditions_json,effects_json,cooldown_minutes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (
                    actor_id, actor_id, profile_id, str(rule.get('name') or 'Automation rule').strip() or 'Automation rule',
                    1 if rule.get('enabled', True) else 0, json.dumps(rule.get('conditions') or []),
                    json.dumps(rule.get('effects') or []), max(0, int(rule.get('cooldown_minutes') or 0)), now, now,
                ),
            )
            imported_ids.append(int(cur.lastrowid))

    return [get_rule(rule_id, profile_id, actor_id) for rule_id in imported_ids]


def normalize_rules_for_restore(profile_id: int, raw_rules: list[dict[str, Any]], user_id: int) -> list[dict[str, Any]]:
    """Normalize profile-backup automation rows through current management authorization rules."""
    # Note: Backup restore never writes raw profile_transfer rules; enabled cross-profile rules must pass target RW again.
    normalized: list[dict[str, Any]] = []
    for raw in raw_rules or []:
        if not isinstance(raw, dict):
            continue
        source = dict(raw)
        if 'conditions' not in source:
            try: source['conditions'] = json.loads(source.get('conditions_json') or '[]')
            except Exception: source['conditions'] = []
        if 'effects' not in source:
            try: source['effects'] = json.loads(source.get('effects_json') or '[]')
            except Exception: source['effects'] = []
        rule = _portable_rule(source)
        if not rule['conditions'] or not rule['effects']:
            continue
        _validate_management_effects(profile_id, rule['effects'], int(user_id), enabled=bool(rule.get('enabled', True)))
        normalized.append(rule)
    return normalized


def save_rule(profile_id: int, data: dict[str, Any], user_id: int | None = None) -> dict[str, Any]:
    actor_id = _require_profile_write(profile_id, user_id)
    name = str(data.get('name') or 'Automation rule').strip() or 'Automation rule'
    conditions = data.get('conditions') or []
    effects = data.get('effects') or []
    _validate_rule_content(conditions, effects)
    enabled = 1 if data.get('enabled', True) else 0
    if data.get('id'):
        _forget_failures(int(data['id']), int(profile_id))
    _validate_management_effects(profile_id, effects, actor_id, enabled=bool(enabled))
    cooldown = max(0, int(data.get('cooldown_minutes') or 0))
    now = utcnow()
    rule_id = int(data.get('id') or 0)
    with connect() as conn:
        if rule_id:
            cur = conn.execute(
                'UPDATE automation_rules SET name=?, enabled=?, conditions_json=?, effects_json=?, cooldown_minutes=?, updated_by_user_id=?, updated_at=? WHERE id=? AND profile_id=?',
                (name, enabled, json.dumps(conditions), json.dumps(effects), cooldown, actor_id, now, rule_id, profile_id),
            )
            if not cur.rowcount:
                raise ValueError('Rule not found')
        else:
            cur = conn.execute(
                'INSERT INTO automation_rules(created_by_user_id,updated_by_user_id,profile_id,name,enabled,conditions_json,effects_json,cooldown_minutes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (actor_id, actor_id, profile_id, name, enabled, json.dumps(conditions), json.dumps(effects), cooldown, now, now),
            )
            rule_id = int(cur.lastrowid)
    return get_rule(rule_id, profile_id, actor_id)


def delete_rule(rule_id: int, profile_id: int, user_id: int | None = None) -> None:
    _require_profile_write(profile_id, user_id)
    with connect() as conn:
        existing = conn.execute('SELECT id FROM automation_rules WHERE id=? AND profile_id=?', (rule_id, profile_id)).fetchone()
        if not existing:
            raise ValueError('Rule not found')
        # Child/runtime state is removed first; audit history keeps the rule name but not a dangling id.
        conn.execute('DELETE FROM automation_rule_state WHERE rule_id=? AND profile_id=?', (rule_id, profile_id))
        conn.execute('UPDATE automation_history SET rule_id=NULL WHERE rule_id=? AND profile_id=?', (rule_id, profile_id))
        conn.execute('DELETE FROM automation_rules WHERE id=? AND profile_id=?', (rule_id, profile_id))


def list_history(profile_id: int, user_id: int | None = None, limit: int = 30) -> list[dict[str, Any]]:
    """Return automation history with an explicit human/system execution identity."""
    # Note: Scheduler rows remain attributable to System even when a legacy FK stores a profile-owner user id.
    _require_profile_read(profile_id, user_id)
    with connect() as conn:
        rows = conn.execute('''
            SELECT
                h.*,
                u.username AS owner_username,
                COALESCE(u.display_name, '') AS owner_display_name
            FROM automation_history h
            LEFT JOIN users u ON u.id = h.user_id
            WHERE h.profile_id=?
            ORDER BY h.created_at DESC
            LIMIT ?
        ''', (profile_id, max(1, min(int(limit or 30), 100)))).fetchall()
    public_rows = []
    for raw in rows:
        row = dict(raw)
        if str(row.get('actor_type') or 'user') == 'system':
            row['executed_by_user_id'] = None
            row['owner_username'] = 'system'
            row['owner_display_name'] = 'System'
        else:
            row['executed_by_user_id'] = int(row.get('user_id') or 0) or None
        public_rows.append(row)
    return public_rows


def clear_history(profile_id: int, user_id: int | None = None) -> int:
    _require_profile_write(profile_id, user_id)
    with connect() as conn:
        cur = conn.execute('DELETE FROM automation_history WHERE profile_id=?', (profile_id,))
        return int(cur.rowcount or 0)


CONDITION_TYPES = {'completed', 'no_seeds', 'ratio_gte', 'progress_gte', 'progress_lte', 'label_missing', 'label_has', 'status', 'path_contains'}
EFFECT_TYPES = {'move', 'profile_transfer', 'add_label', 'remove_label', 'set_labels', 'pause', 'stop', 'start', 'resume', 'recheck', 'reannounce', 'remove'}


def _validate_rule_content(conditions: Any, effects: Any) -> None:
    """Reject rules that would match everything, or nothing, because a field was left empty."""
    if not isinstance(conditions, list) or not conditions:
        raise ValueError('Rule needs at least one condition')
    if not isinstance(effects, list) or not effects:
        raise ValueError('Rule needs at least one effect')
    for cond in conditions:
        typ = str(cond.get('type') or '') if isinstance(cond, dict) else ''
        if typ not in CONDITION_TYPES:
            raise ValueError(f'Unknown condition: {typ or "empty"}')
        if typ in {'label_has', 'label_missing'} and not str(cond.get('label') or '').strip():
            raise ValueError('Enter a label for the label condition')
        if typ == 'path_contains' and not str(cond.get('text') or '').strip():
            raise ValueError('Enter a text for the path condition')
        for key in {'no_seeds': ('seeds', 'minutes'), 'ratio_gte': ('ratio',), 'progress_gte': ('progress',), 'progress_lte': ('progress',)}.get(typ, ()):
            try:
                float(cond.get(key) or 0)
            except (TypeError, ValueError):
                raise ValueError(f'The value of "{key}" must be a number') from None
    for eff in effects:
        typ = str(eff.get('type') or '') if isinstance(eff, dict) else ''
        if typ not in EFFECT_TYPES:
            raise ValueError(f'Unknown action: {typ or "empty"}')
        if typ in {'add_label', 'remove_label'} and not str(eff.get('label') or '').strip():
            raise ValueError('Enter a label for the label action')


def _condition_true(t: dict[str, Any], cond: dict[str, Any]) -> bool | None:
    """Evaluate one condition. None means that the torrent cannot tell, so the rule must not match."""
    typ = str(cond.get('type') or '')
    if typ == 'completed': return bool(int(t.get('complete') or 0))
    if typ == 'no_seeds':
        # A torrent that is not running has no peers at all. That says nothing about its seeds.
        if str(t.get('status') or '') not in {'Downloading', 'Seeding'}: return None
        return int(t.get('seeds') or 0) <= int(float(cond.get('seeds') or 0))
    if typ == 'ratio_gte': return float(t.get('ratio') or 0) >= float(cond.get('ratio') or 0)
    if typ == 'progress_gte': return float(t.get('progress') or 0) >= float(cond.get('progress') or 0)
    if typ == 'progress_lte': return float(t.get('progress') or 0) <= float(cond.get('progress') or 0)
    label, text = str(cond.get('label') or '').strip(), str(cond.get('text') or '').strip().lower()
    if typ == 'label_missing': return label not in _label_names(t.get('label')) if label else None
    if typ == 'label_has': return label in _label_names(t.get('label')) if label else None
    if typ == 'status':
        wanted = str(cond.get('status') or '').lower()
        # Rules saved by older versions use the old name.
        return str(t.get('status') or '').lower() == ('missing data' if wanted == 'post-check' else wanted)
    if typ == 'path_contains': return text in str(t.get('path') or '').lower() if text else None
    return None


def _timed_minutes(cond: dict[str, Any]) -> int:
    """Minutes for which a condition has to hold, or 0 when it applies at once."""
    return int(float(cond.get('minutes') or 0)) if cond.get('type') == 'no_seeds' and not cond.get('negate') else 0


def _conditions_match(rule: dict[str, Any], t: dict[str, Any], since: dict[str, str | None], changes: dict[str, str | None]) -> bool:
    """Evaluate all conditions. since holds the start of timed conditions, changes collects what has to be stored."""
    h = str(t.get('hash') or '')
    if not h: return False
    matched = True
    for cond in rule.get('conditions') or []:
        raw_ok = _condition_true(t, cond)
        minutes = _timed_minutes(cond)
        if minutes <= 0:
            matched = matched and raw_ok is not None and (not raw_ok if cond.get('negate') else raw_ok)
            continue
        started = since.get(h)
        if not raw_ok:
            if started:
                since[h] = changes[h] = None
            matched = False
            continue
        if not started:
            started = since[h] = changes[h] = utcnow()
        matched = matched and _ts(started) + minutes * 60 <= _now_ts()
    return matched


def _cooldown_ok(conn, rule: dict[str, Any], profile_id: int) -> bool:
    cooldown = int(rule.get('cooldown_minutes') or 0)
    if cooldown <= 0: return True
    row = conn.execute('SELECT last_applied_at FROM automation_rule_state WHERE rule_id=? AND profile_id=? AND torrent_hash=?', (rule['id'], profile_id, '__rule__')).fetchone()
    last = row.get('last_applied_at') if row else None
    return not last or (_ts(last) + cooldown * 60 <= _now_ts())


def _mark_rule_cooldown(conn, rule: dict[str, Any], profile_id: int, now: str) -> None:
    conn.execute('INSERT INTO automation_rule_state(rule_id,profile_id,torrent_hash,last_applied_at,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(rule_id,profile_id,torrent_hash) DO UPDATE SET last_applied_at=excluded.last_applied_at, updated_at=excluded.updated_at', (rule['id'], profile_id, '__rule__', now, now))


def _chunk_hashes(hashes: list[str], size: int = AUTOMATION_JOB_CHUNK_SIZE) -> list[list[str]]:
    safe_size = max(1, int(size or AUTOMATION_JOB_CHUNK_SIZE))
    return [hashes[index:index + safe_size] for index in range(0, len(hashes), safe_size)]


def _job_context(rule: dict[str, Any], eff_type: str, hashes: list[str], torrents_by_hash: dict[str, dict[str, Any]], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = {
        'source': 'automation',
        'rule_id': rule.get('id'),
        'rule_name': str(rule.get('name') or ''),
        'rule_created_by_user_id': int(rule.get('created_by_user_id') or rule.get('owner_user_id') or 0),
        'rule_created_by': str(rule.get('created_by_label') or rule.get('owner_label') or ''),
        'effect': eff_type,
        'bulk': len(hashes) > 1,
        'hash_count': len(hashes),
        'requested_at': utcnow(),
        'items': [
            {
                'hash': h,
                'name': str((torrents_by_hash.get(h) or {}).get('name') or ''),
                'path': str((torrents_by_hash.get(h) or {}).get('path') or ''),
            }
            for h in hashes
        ],
    }
    if extra:
        ctx.update(extra)
    return ctx


def _automation_job_specs(profile: dict[str, Any], rule: dict[str, Any], action_name: str, hashes: list[str], payload: dict[str, Any], torrents_by_hash: dict[str, dict[str, Any]], user_id: int | None = None, context_extra: dict[str, Any] | None = None, system_execution: bool = False, execution_id: str = '') -> list[dict[str, Any]]:
    """Build automation jobs without writing them so one rule execution can be committed atomically."""
    # Note: All effects are validated and normalized before enqueue_many performs the first database insert, preventing partially queued multi-effect runs.
    specs: list[dict[str, Any]] = []
    chunks = [hashes] if action_name in AUTOMATION_LIGHT_ACTIONS else _chunk_hashes(hashes)
    for index, chunk in enumerate(chunks, start=1):
        part_payload = dict(payload or {})
        part_payload['hashes'] = chunk
        part_payload['source'] = 'automation'
        if action_name not in AUTOMATION_LIGHT_ACTIONS:
            part_payload['requires_order'] = True
        extra = dict(context_extra or {})
        if execution_id:
            extra['automation_execution_id'] = str(execution_id)
        if len(chunks) > 1:
            extra.update({'bulk_label': f'automation-{index}', 'bulk_part': index, 'bulk_parts': len(chunks), 'parent_hash_count': len(hashes)})
        if action_name == 'move':
            extra.update({'target_path': str(part_payload.get('path') or ''), 'move_data': bool(part_payload.get('move_data'))})
        if action_name == 'profile_transfer':
            extra.update({'target_profile_id': int(part_payload.get('target_profile_id') or 0), 'target_mode': str(part_payload.get('target_mode') or 'fixed'), 'target_path': str(part_payload.get('target_path') or ''), 'move_data': bool(part_payload.get('move_data')), 'post_action': str(part_payload.get('post_action') or 'current')})
        if action_name == 'remove':
            extra.update({'remove_data': bool(part_payload.get('remove_data'))})
        effect_type = str(context_extra.get('effect_type') if context_extra else action_name)
        part_payload['job_context'] = _job_context(rule, effect_type, chunk, torrents_by_hash, extra)
        specs.append({
            'action_name': action_name,
            'profile_id': int(profile['id']),
            'payload': part_payload,
            'user_id': user_id,
            'system_managed': bool(system_execution),
        })
    return specs


def _safe_remote_path(value: str) -> str:
    path = str(value or '').strip().replace('\\', '/')
    while '//' in path:
        path = path.replace('//', '/')
    if path.endswith('/') and path != '/':
        path = path.rstrip('/')
    return path

def _path_inside_root(path: str, root: str) -> bool:
    path = _safe_remote_path(path)
    root = _safe_remote_path(root)
    return bool(path and root and (path == root or path.startswith(root.rstrip('/') + '/')))

def _rule_author(rule: dict[str, Any]) -> int:
    """Return who answers for the present content of a rule: the last person who saved it."""
    return int(rule.get('updated_by_user_id') or rule.get('created_by_user_id') or 0)


def _automation_profile_transfer_payload(profile: dict[str, Any], eff: dict[str, Any], user_id: int, system_execution: bool = False, author_id: int = 0) -> dict[str, Any]:
    """Validate automation profile-transfer settings with the same path semantics as the interactive transfer."""
    # A scheduled rule may write to another profile only as long as the person who saved it may do so.
    source_id = int(profile.get('id') or 0)
    if not system_execution and not auth.can_write_profile(source_id, user_id):
        raise PermissionError('Automation executor has no write access to source profile')
    target_mode = str(eff.get('target_mode') or 'fixed').strip().lower()
    if target_mode not in AUTOMATION_PROFILE_TARGET_MODES:
        raise ValueError('Automation target profile selection mode is invalid')
    if target_mode == 'fixed':
        target_id = int(eff.get('target_profile_id') or 0)
        if not target_id or target_id == source_id:
            raise ValueError('Automation target profile is invalid')
        if not system_execution and not auth.can_write_profile(target_id, user_id):
            raise PermissionError('Automation executor has no write access to target profile')
        if system_execution and not auth.can_write_profile(target_id, author_id or -1):
            raise PermissionError('The person who saved this rule has no write access to the target profile. Somebody with access has to save the rule again')
        target_profile = get_profile_for_system(target_id) if system_execution else get_profile(target_id, user_id)
    else:
        selector_id = int((author_id if system_execution else user_id) or 0)
        if not selector_id:
            raise PermissionError('Automation target profile selector has no user context')
        target_profile, _ = _select_automation_target_profile(source_id, selector_id, target_mode)
        target_id = int(target_profile.get('id') or 0)
    if not target_profile:
        raise ValueError('Automation target profile does not exist')

    requested_move_data = bool(eff.get('move_data'))
    requested_target_path = _safe_remote_path(str(eff.get('target_path') or eff.get('path') or ''))
    default_path = _safe_remote_path(rtorrent.default_download_path(target_profile)) if requested_move_data else ''
    target_path = (requested_target_path or default_path) if requested_move_data else ''
    roots = [default_path] if default_path else []
    if requested_move_data:
        # Note: Automation profile transfers accept explicitly configured download locations while preserving legacy Disk Monitor roots.
        for item in get_profile_storage_root_candidates(target_profile):
            clean = _safe_remote_path(str(item or ''))
            if clean and clean not in roots:
                roots.append(clean)
        try:
            if not user_paths.unrestricted(author_id):
                raise PermissionError('Only an administrator may use the directories of the disk monitor')
            prefs = get_profile_disk_monitor_preferences(target_id) if system_execution else get_disk_monitor_preferences(target_id, user_id=user_id)
            for item in json.loads((prefs or {}).get('disk_monitor_paths_json') or '[]'):
                clean = _safe_remote_path(str(item or ''))
                if clean and clean not in roots:
                    roots.append(clean)
            selected = _safe_remote_path(str((prefs or {}).get('disk_monitor_selected_path') or ''))
            if selected and selected not in roots:
                roots.append(selected)
        except Exception:
            pass
        target_roots = [r for r in roots if r]
        if not any(_path_inside_root(target_path, root) for root in target_roots):
            if requested_target_path:
                raise ValueError('Automation target path is outside the target profile download roots')
            target_path = default_path

    move_data = False
    downgrade_reason = ''
    if requested_move_data:
        check = rtorrent.remote_can_write_directory(profile, target_path)
        move_data = bool(check.get('ok'))
        if not move_data:
            downgrade_reason = str(check.get('message') or check.get('error') or 'target path is not writable by source rTorrent user')
    post_action = str(eff.get('post_action') or 'current').strip().lower()
    if post_action not in {'none', 'current', 'start', 'stop', 'pause', 'check', 'recheck'}:
        post_action = 'current'
    label_mode = str(eff.get('label_mode') or 'none').strip().lower()
    if label_mode not in {'none', 'custom', 'moved_from', 'moved_to'}:
        label_mode = 'none'
    return {
        'target_profile_id': target_id,
        'target_mode': target_mode,
        'target_path': target_path,
        'path': target_path,
        'move_data': move_data,
        'move_data_requested': requested_move_data,
        'move_data_downgraded': bool(requested_move_data and not move_data),
        'move_data_downgrade_reason': downgrade_reason,
        'preserve_source_path': not move_data,
        'post_action': post_action,
        'label_mode': label_mode,
        'label_value': str(eff.get('label_value') or '').strip(),
    }

INTERNAL_LABELS = {SMART_QUEUE_LABEL, SMART_QUEUE_STALLED_LABEL, rtorrent.POST_CHECK_DOWNLOAD_LABEL}


def _effect_done(t: dict[str, Any], typ: str, eff: dict[str, Any]) -> bool:
    """Return True when the torrent already is as the effect wants it.

    Rules run every few seconds. Without this a rule with no cooldown would queue
    the same job again for as long as its conditions hold.
    """
    status = str(t.get('status') or '')
    if typ == 'stop': return not int(t.get('state') or 0) and status != 'Checking'
    if typ == 'pause': return bool(t.get('paused'))
    if typ in {'start', 'resume'}: return status in {'Downloading', 'Seeding'}
    if typ == 'move': return _safe_remote_path(t.get('path')) == _safe_remote_path(eff.get('path'))
    return False


def _apply_effects_bulk(c: Any, profile: dict[str, Any], torrents: list[dict[str, Any]], effects: list[dict[str, Any]], rule: dict[str, Any], user_id: int | None = None, system_execution: bool = False, execution_id: str = '') -> list[dict[str, Any]]:
    """Translate matching rule effects into durable user or scheduler jobs."""
    # Note: Every effect from one check shares one execution id so cooldown is committed only after the whole rule execution succeeds.
    hashes = [str(t.get('hash') or '') for t in torrents if str(t.get('hash') or '')]
    torrents_by_hash = {str(t.get('hash') or ''): t for t in torrents if str(t.get('hash') or '')}
    labels_by_hash = {str(t.get('hash') or ''): _label_names(t.get('label')) for t in torrents}
    applied: list[dict[str, Any]] = []
    pending_specs: list[dict[str, Any]] = []
    if not hashes: return applied
    # An earlier effect of this rule changes the torrent, so its present state says nothing about the later ones.
    state_known = True

    def outstanding(typ: str, eff: dict[str, Any]) -> list[str]:
        return [h for h in hashes if not (state_known and _effect_done(torrents_by_hash[h], typ, eff))]

    def plan_jobs(action_name: str, target_hashes: list[str], payload: dict[str, Any], context_extra: dict[str, Any] | None = None, actor_id: int | None = user_id) -> list[int]:
        # Note: Job ids are resolved only after every rule effect has been translated successfully.
        specs = _automation_job_specs(profile, rule, action_name, target_hashes, payload, torrents_by_hash, actor_id, context_extra, system_execution, execution_id)
        start_index = len(pending_specs)
        pending_specs.extend(specs)
        return list(range(start_index, start_index + len(specs)))

    for eff in effects:
        typ = str(eff.get('type') or '')
        if typ == 'move':
            path = str(eff.get('path') or '').strip() or rtorrent.default_download_path(profile)
            payload = {
                'path': path,
                'move_data': bool(eff.get('move_data')),
                'recheck': bool(eff.get('recheck', eff.get('move_data'))),
                'keep_seeding': bool(eff.get('keep_seeding')),
            }
            target_hashes = outstanding('move', {'path': path})
            if not target_hashes:
                continue
            if _rule_author(rule):
                user_paths.require_allowed(profile, [path], _rule_author(rule))
            state_known = False
            job_ids = plan_jobs('move', target_hashes, payload, {'effect_type': 'move'}, user_id)
            applied.append({'type': 'move', 'path': path, 'count': len(target_hashes), 'target_hashes': target_hashes, 'move_data': payload['move_data'], 'recheck': payload['recheck'], 'keep_seeding': payload['keep_seeding'], 'job_ids': job_ids})
        elif typ == 'profile_transfer':
            executor_id = int(user_id or _resolve_user_id(profile))
            payload = _automation_profile_transfer_payload(profile, eff, executor_id, system_execution, _rule_author(rule))
            job_ids = plan_jobs('profile_transfer', hashes, payload, {'effect_type': 'profile_transfer'}, executor_id)
            applied.append({'type': 'profile_transfer', 'target_profile_id': payload['target_profile_id'], 'target_mode': payload['target_mode'], 'target_path': payload['target_path'], 'count': len(hashes), 'target_hashes': hashes, 'move_data': payload['move_data'], 'move_data_requested': payload['move_data_requested'], 'move_data_downgraded': payload['move_data_downgraded'], 'post_action': payload['post_action'], 'label_mode': payload['label_mode'], 'label': payload['label_value'], 'job_ids': job_ids})
        elif typ in {'add_label', 'remove_label', 'set_labels'}:
            # The job reads the labels again before it changes them, because Smart Queue may have marked the torrent since.
            if typ == 'set_labels':
                value = _label_value(_label_names(eff.get('labels')))
                names = _label_names(value)
                change, described = {'replace': names, 'keep': sorted(INTERNAL_LABELS)}, {'labels': value}
            else:
                value = str(eff.get('label') or '').strip()
                names = _label_names(value)
                change, described = {'add' if typ == 'add_label' else 'remove': names}, {'label': value}
                if not names:
                    continue
            target_hashes = []
            for h in hashes:
                labels = labels_by_hash.get(h, [])
                if typ == 'add_label':
                    wanted = labels + [name for name in names if name not in labels]
                elif typ == 'remove_label':
                    wanted = [name for name in labels if name not in names]
                else:
                    # Labels that pyTorrent uses to hold a torrent are not the user's and must survive.
                    wanted = names + [name for name in labels if name in INTERNAL_LABELS and name not in names]
                if wanted != labels:
                    labels_by_hash[h] = wanted
                    target_hashes.append(h)
            if target_hashes:
                job_ids = plan_jobs('edit_labels', target_hashes, change, {'effect_type': typ, **described}, user_id)
                applied.append({'type': typ, **described, 'count': len(target_hashes), 'target_hashes': target_hashes, 'job_ids': job_ids})
        elif typ in {'pause', 'stop', 'start', 'resume', 'recheck', 'reannounce'}:
            target_hashes = outstanding(typ, eff)
            if not target_hashes:
                continue
            if typ != 'reannounce':
                state_known = False
            job_ids = plan_jobs(typ, target_hashes, {}, {'effect_type': typ}, user_id)
            applied.append({'type': typ, 'count': len(target_hashes), 'target_hashes': target_hashes, 'job_ids': job_ids})
        elif typ == 'remove':
            payload = {'remove_data': bool(eff.get('remove_data'))}
            job_ids = plan_jobs('remove', hashes, payload, {'effect_type': 'remove'}, user_id)
            applied.append({'type': 'remove', 'count': len(hashes), 'target_hashes': hashes, 'remove_data': payload['remove_data'], 'job_ids': job_ids})
    if pending_specs:
        committed_ids = enqueue_many(pending_specs)
        for action in applied:
            indexes = [int(value) for value in action.get('job_ids') or []]
            action['job_ids'] = [committed_ids[index] for index in indexes]
    return applied


def _pending_rule_hashes(profile_id: int) -> set[tuple[int, str]]:
    """Return automation rule/hash pairs already owned by pending or running jobs."""
    # Note: Queue state prevents duplicate scheduling while last_applied_at waits for real worker success.
    pending: set[tuple[int, str]] = set()
    with connect() as conn:
        rows = conn.execute("SELECT payload_json FROM jobs WHERE profile_id=? AND status IN ('pending','running')", (int(profile_id),)).fetchall()
    for row in rows:
        try:
            payload = json.loads(row.get('payload_json') or '{}')
            ctx = payload.get('job_context') or {}
            if str(ctx.get('source') or '') != 'automation':
                continue
            rid = int(ctx.get('rule_id') or 0)
            for h in payload.get('hashes') or []:
                if rid and str(h or ''):
                    pending.add((rid, str(h)))
        except Exception:
            continue
    return pending


def _automation_execution_jobs(profile_id: int, execution_id: str) -> list[dict[str, Any]]:
    """Load jobs belonging to one exact automation execution id."""
    # Note: Exact JSON verification avoids treating an unrelated payload containing the id text as part of the execution.
    if not execution_id:
        return []
    with connect() as conn:
        rows = conn.execute(
            'SELECT id,status,payload_json FROM jobs WHERE profile_id=? AND payload_json LIKE ?',
            (int(profile_id), f'%{execution_id}%'),
        ).fetchall()
    matched: list[dict[str, Any]] = []
    for raw in rows:
        row = dict(raw)
        try:
            job_payload = json.loads(row.get('payload_json') or '{}')
            ctx = job_payload.get('job_context') or {}
            if str(ctx.get('source') or '') != 'automation' or str(ctx.get('automation_execution_id') or '') != execution_id:
                continue
            row['payload'] = job_payload
            matched.append(row)
        except Exception:
            continue
    return matched


# Repeating these changes nothing that could be read back, so they run once until the torrent stops matching.
ONE_SHOT_EFFECTS = {'recheck', 'reannounce'}
FAILURE_DELAYS = (60, 300, 1800, 7200, 21600)
_failures: dict[tuple[int, int, str], tuple[int, float]] = {}
_failures_lock = threading.Lock()


def _remember_failure(rule_id: int, profile_id: int, hashes: set[str] | list[str]) -> None:
    """Delay the next automatic attempt, so a rule that cannot work does not fill the queue."""
    now = _now_ts()
    with _failures_lock:
        for h in hashes:
            count = _failures.get((rule_id, profile_id, h), (0, 0.0))[0] + 1
            _failures[(rule_id, profile_id, h)] = (count, now + FAILURE_DELAYS[min(count, len(FAILURE_DELAYS)) - 1])


def _forget_failures(rule_id: int, profile_id: int, hashes: set[str] | list[str] | None = None) -> None:
    with _failures_lock:
        for key in [key for key in _failures if key[:2] == (rule_id, profile_id) and (hashes is None or key[2] in hashes)]:
            _failures.pop(key, None)


def _failure_waiting(rule_id: int, profile_id: int, h: str) -> bool:
    with _failures_lock:
        return _failures.get((rule_id, profile_id, h), (0, 0.0))[1] > _now_ts()


def _select_matching(conn, rule: dict[str, Any], profile_id: int, torrents: list[dict[str, Any]], pending: set[tuple[int, str]], force: bool) -> list[dict[str, Any]]:
    """Return the torrents to which one rule has to be applied now."""
    rule_id = int(rule['id'])
    # Progress and completion drop to zero while data is checked, so only a rule about the status may look at it.
    during_check = any(str(cond.get('type') or '') == 'status' for cond in rule.get('conditions') or [])
    once = not int(rule.get('cooldown_minutes') or 0) and any(str(eff.get('type') or '') in ONE_SHOT_EFFECTS for eff in rule.get('effects') or [])
    applied = {
        str(row['torrent_hash']) for row in conn.execute(
            "SELECT torrent_hash FROM automation_rule_state WHERE rule_id=? AND profile_id=? AND last_applied_at IS NOT NULL AND torrent_hash!='__rule__'", (rule_id, profile_id)
        ).fetchall()
    } if once else set()
    timed = any(_timed_minutes(cond) > 0 for cond in rule.get('conditions') or [])
    since: dict[str, str | None] = {
        str(row['torrent_hash']): row['condition_since_at'] for row in conn.execute(
            'SELECT torrent_hash, condition_since_at FROM automation_rule_state WHERE rule_id=? AND profile_id=? AND condition_since_at IS NOT NULL', (rule_id, profile_id)
        ).fetchall()
    } if timed else {}
    since_changes: dict[str, str | None] = {}
    matched, ended = [], []
    for t in torrents:
        h = str(t.get('hash') or '')
        if not h or (int(t.get('hashing') or 0) and not during_check):
            continue
        if not _conditions_match(rule, t, since, since_changes):
            if h in applied:
                ended.append(h)
            continue
        if (rule_id, h) in pending or (not force and (h in applied or _failure_waiting(rule_id, profile_id, h))):
            continue
        matched.append(t)
    if since_changes:
        now = utcnow()
        conn.executemany(
            'INSERT INTO automation_rule_state(rule_id,profile_id,torrent_hash,condition_since_at,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(rule_id,profile_id,torrent_hash) DO UPDATE SET condition_since_at=excluded.condition_since_at, updated_at=excluded.updated_at',
            [(rule_id, profile_id, h, value, now) for h, value in since_changes.items()],
        )
    conn.executemany('UPDATE automation_rule_state SET last_applied_at=NULL, updated_at=? WHERE rule_id=? AND profile_id=? AND torrent_hash=?', [(utcnow(), rule_id, profile_id, h) for h in ended])
    return matched


def _commit_automation_terminal_state(job: dict, payload: dict, succeeded: bool) -> None:
    """Finalize automation state when a legacy job or complete multi-effect execution reaches terminal state."""
    # Note: A rule-level cooldown is written only after every job generated by the same evaluation succeeds.
    ctx = (payload or {}).get('job_context') or {}
    if str(ctx.get('source') or '') != 'automation':
        return
    rule_id = int(ctx.get('rule_id') or 0)
    profile_id = int((job or {}).get('profile_id') or 0)
    hashes = {str(h) for h in (payload or {}).get('hashes') or [] if str(h or '')}
    execution_id = str(ctx.get('automation_execution_id') or '')
    if not rule_id or not profile_id:
        return

    if execution_id:
        execution_jobs = _automation_execution_jobs(profile_id, execution_id)
        if not execution_jobs:
            return
        # Note: All jobs of one execution are inserted in one transaction, so none of them can be missing here.
        statuses = {str(item.get('status') or '') for item in execution_jobs}
        if statuses & {'pending', 'running'}:
            return
        succeeded = bool(execution_jobs) and all(str(item.get('status') or '') == 'done' for item in execution_jobs)
        hashes = {
            str(h)
            for item in execution_jobs
            for h in ((item.get('payload') or {}).get('hashes') or [])
            if str(h or '')
        }

    if not hashes:
        return
    now = utcnow()
    with connect() as conn:
        rule = conn.execute('SELECT id,cooldown_minutes FROM automation_rules WHERE id=? AND profile_id=?', (rule_id, profile_id)).fetchone()
        if not rule:
            return
        if succeeded:
            for h in hashes:
                conn.execute(
                    'INSERT INTO automation_rule_state(rule_id,profile_id,torrent_hash,last_matched_at,last_applied_at,updated_at) VALUES(?,?,?,?,?,?) '
                    'ON CONFLICT(rule_id,profile_id,torrent_hash) DO UPDATE SET last_matched_at=excluded.last_matched_at,last_applied_at=excluded.last_applied_at,updated_at=excluded.updated_at',
                    (rule_id, profile_id, h, now, now, now),
                )
            _mark_rule_cooldown(conn, rule, profile_id, now)
            _forget_failures(rule_id, profile_id, hashes)
            return
        _remember_failure(rule_id, profile_id, hashes)
        conn.execute("DELETE FROM automation_rule_state WHERE rule_id=? AND profile_id=? AND torrent_hash='__rule__'", (rule_id, profile_id))
        for h in hashes:
            conn.execute(
                'UPDATE automation_rule_state SET last_applied_at=NULL, updated_at=? WHERE rule_id=? AND profile_id=? AND torrent_hash=?',
                (now, rule_id, profile_id, h),
            )


def record_job_success(job: dict, payload: dict) -> None:
    """Advance automation cooldown/state only after a queued mutation succeeds."""
    # Note: Multi-effect executions remain pending until their final sibling job reaches a terminal state.
    _commit_automation_terminal_state(job, payload, True)


def record_job_failure(job: dict, payload: dict) -> None:
    """Keep failed automation effects immediately eligible for a later retry."""
    # Note: Any failed or cancelled sibling keeps the full rule execution eligible for a later retry.
    _commit_automation_terminal_state(job, payload, False)


def check(profile: dict | None = None, user_id: int | None = None, force: bool = False, rule_id: int | None = None, system_execution: bool = False) -> dict[str, Any]:
    """Evaluate profile-bound rules as an authorized user or trusted scheduler."""
    # Note: User-triggered runs require current RW access; background runs rely on persisted rule authority, not a creator account.
    profile = profile or active_profile(user_id=user_id)
    if not profile:
        return {'ok': False, 'error': 'No active rTorrent profile'}
    profile_id = int(profile['id'])
    executor_id = _resolve_user_id(profile, user_id)
    if not system_execution:
        _require_profile_write(profile_id, executor_id)
    lock = _check_lock(profile_id, rule_id)
    if not lock.acquire(blocking=False):
        return {'ok': True, 'checked': 0, 'applied': [], 'batches': [], 'rules': 0, 'skipped': True, 'reason': 'Automation check already running'}
    try:
        rules = _list_enabled_rules_for_profile(profile_id, rule_id=rule_id, force=force)
        if not rules:
            return {'ok': True, 'checked': 0, 'applied': [], 'batches': [], 'rules': 0}
        torrents = rtorrent.list_torrents(profile) if force else torrent_cache.current(profile)
        applied = []
        batches = []
        now = utcnow()
        planned: list[dict[str, Any]] = []
        pending_hashes = _pending_rule_hashes(profile_id)
        with connect() as conn:
            for rule in rules:
                if not force and not _cooldown_ok(conn, rule, profile_id):
                    continue
                matched = _select_matching(conn, rule, profile_id, torrents, pending_hashes, force)
                if not matched:
                    continue
                hashes = [str(t.get('hash') or '') for t in matched if str(t.get('hash') or '')]
                if hashes:
                    planned.append({'rule': rule, 'matched': matched, 'hashes': hashes})
        for item in planned:
            rule = item['rule']
            matched = item['matched']
            hashes = item['hashes']
            try:
                # Note: One id binds all jobs from this rule evaluation into a single success/failure boundary.
                execution_id = uuid.uuid4().hex
                actions = _apply_effects_bulk(None, profile, matched, rule.get('effects') or [], rule, executor_id, system_execution, execution_id)
            except Exception as exc:
                _remember_failure(int(rule['id']), profile_id, hashes)
                actions = [{'error': str(exc), 'count': len(hashes), 'target_hashes': hashes}]
            changed_hashes = sorted({h for a in actions for h in (a.get('target_hashes') or [])})
            if not actions or not changed_hashes:
                continue
            history_actions = [{k: v for k, v in a.items() if k != 'target_hashes'} for a in actions]
            matched_by_hash = {str(t.get('hash') or ''): t for t in matched}
            creator_id = int(rule.get('created_by_user_id') or 0)
            creator_label = str(rule.get('created_by_label') or '')
            with connect() as conn:
                for h in changed_hashes:
                    t = matched_by_hash.get(h, {})
                    conn.execute('INSERT INTO automation_rule_state(rule_id,profile_id,torrent_hash,last_matched_at,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(rule_id,profile_id,torrent_hash) DO UPDATE SET last_matched_at=excluded.last_matched_at, updated_at=excluded.updated_at', (rule['id'], profile_id, h, now, now))
                    applied.append({'rule_id': rule['id'], 'rule_name': rule.get('name'), 'created_by_user_id': creator_id, 'created_by_label': creator_label, 'executed_by_user_id': None if system_execution else executor_id, 'executed_by': 'system' if system_execution else 'user', 'hash': h, 'name': t.get('name'), 'actions': [{'type': a.get('type', 'error'), 'count': a.get('count', len(changed_hashes))} for a in actions]})
                torrent_name = str(matched_by_hash.get(changed_hashes[0], {}).get('name') or '') if len(changed_hashes) == 1 else f'{len(changed_hashes)} torrents'
                torrent_hash = changed_hashes[0] if len(changed_hashes) == 1 else f'batch:{rule["id"]}:{now}'
                conn.execute('INSERT INTO automation_history(user_id,profile_id,rule_id,torrent_hash,torrent_name,rule_name,actions_json,actor_type,created_at) VALUES(?,?,?,?,?,?,?,?,?)', (executor_id, profile_id, rule['id'], torrent_hash, torrent_name, str(rule.get('name') or ''), json.dumps(history_actions), 'system' if system_execution else 'user', now))
            batches.append({'rule_id': rule['id'], 'rule_name': rule.get('name'), 'created_by_user_id': creator_id, 'created_by_label': creator_label, 'executed_by_user_id': None if system_execution else executor_id, 'executed_by': 'system' if system_execution else 'user', 'count': len(changed_hashes), 'actions': history_actions})
        return {'ok': True, 'checked': len(torrents), 'rules': len(rules), 'applied': applied, 'batches': batches}
    finally:
        lock.release()
