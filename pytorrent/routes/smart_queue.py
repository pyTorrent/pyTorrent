from __future__ import annotations
from ._shared import *


@bp.get('/smart-queue')
def smart_queue_get():
    # Note: Smart Queue reads echo their source profile for stale-response rejection in the shared frontend.
    from ..services import smart_queue
    profile = request_profile()
    if not profile:
        return ok({'settings': {}, 'exclusions': [], 'error': 'No profile', 'profile_id': 0})
    try:
        history_limit = max(1, min(int(request.args.get('history_limit', 10) or 10), 100))
        settings = smart_queue.get_settings(profile['id'])
        exclusions = smart_queue.list_exclusions(profile['id'])
        history = smart_queue.list_history(profile['id'], limit=history_limit)
        history_total = smart_queue.count_history(profile['id'])
        return ok({'settings': settings, 'exclusions': exclusions, 'history': history, 'history_total': history_total, 'cooldown_remaining_seconds': smart_queue.cooldown_remaining(settings), 'refill_remaining_seconds': smart_queue.refill_remaining(settings), 'surge_refill_remaining_seconds': smart_queue.surge_refill_remaining(settings), 'profile_id': int(profile['id'])})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc), 'settings': {}, 'exclusions': []}), (403 if isinstance(exc, PermissionError) else 500)


@bp.get('/smart-queue/status')
def smart_queue_status():
    from ..services import smart_queue
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    return ok({**smart_queue.queue_status(int(profile['id'])), 'profile_id': int(profile['id'])})


@bp.post('/smart-queue/start-next')
def smart_queue_start_next():
    from ..services import smart_queue
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    data = request.get_json(silent=True) or {}
    hashes = data.get('hashes')
    if not isinstance(hashes, list) or not hashes or not all(isinstance(h, str) and h for h in hashes):
        return jsonify({'ok': False, 'error': 'Missing torrent hashes'}), 400
    return ok(smart_queue.start_next(int(profile['id']), hashes, bool(data.get('wanted', True))))


@bp.post('/smart-queue')
def smart_queue_save():
    # Note: Smart Queue saves keep an explicit profile identity in their response contract.
    from ..services import smart_queue
    profile = request_profile()
    if not profile:
        return ok({'settings': {}, 'error': 'No profile'})
    try:
        payload = request.get_json(silent=True) or {}
        settings = smart_queue.save_settings(profile['id'], payload)
        return ok({'settings': settings, 'cooldown_remaining_seconds': smart_queue.cooldown_remaining(settings), 'refill_remaining_seconds': smart_queue.refill_remaining(settings), 'surge_refill_remaining_seconds': smart_queue.surge_refill_remaining(settings), 'profile_id': int(profile['id'])})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), (403 if isinstance(exc, PermissionError) else 400)



@bp.post('/smart-queue/check')
def smart_queue_check():
    profile = request_profile()
    if not profile:
        return ok({'result': {'ok': False, 'error': 'No profile'}})
    if str(request.args.get('sync') or '').lower() in {'1', 'true', 'yes'}:
        from ..services import smart_queue
        try:
            result = smart_queue.check(profile, force=True)
            diff = torrent_cache.refresh(profile)
            rows = torrent_cache.snapshot(profile['id'])
            return ok({'result': result, 'torrent_patch': {**diff, 'summary': cached_summary(profile['id'], rows, force=True)}})
        except Exception as exc:
            return jsonify({'ok': False, 'error': str(exc)}), 500
    try:
        job_id = enqueue(
            'smart_queue_check',
            int(profile['id']),
            {'job_context': {'source': 'user', 'bulk_label': 'Smart Queue manual check'}},
            force=True,
            max_attempts=1,
        )
        return ok({'queued': True, 'job_id': job_id, 'result': {'ok': True, 'queued': True, 'job_id': job_id}})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500



@bp.post('/smart-queue/dry-run')
def smart_queue_dry_run():
    from ..services import smart_queue
    profile = request_profile()
    if not profile:
        return ok({'result': {'ok': False, 'error': 'No profile'}})
    try:
        payload = request.get_json(silent=True) or {}
        result = smart_queue.dry_run(profile, data=payload)
        return ok({'result': result})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500


@bp.post('/smart-queue/exclusion')
def smart_queue_exclusion():
    from ..services import smart_queue
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    data = request.get_json(silent=True) or {}
    raw = data.get('hashes') if isinstance(data.get('hashes'), list) else [data.get('hash')]
    hashes = list(dict.fromkeys(str(item or '').strip() for item in raw))
    hashes = [item for item in hashes if item]
    if not hashes:
        return jsonify({'ok': False, 'error': 'Missing torrent hash'}), 400
    smart_queue.set_exclusions(profile['id'], hashes, bool(data.get('excluded', True)), str(data.get('reason') or 'manual'))
    return ok({'exclusions': smart_queue.list_exclusions(profile['id'])})

@bp.delete('/smart-queue/history')
def smart_queue_history_clear():
    from ..services import smart_queue
    profile = request_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    try:
        removed = smart_queue.clear_history(profile['id'])
        return ok({'removed': removed, 'history': [], 'history_total': 0})
    except Exception as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 500

