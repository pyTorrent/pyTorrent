from __future__ import annotations
from ._shared import *


def _alert_profile():
    # Targets hold addresses and tokens, so even reading them needs write access to the profile.
    return request_profile(require_write=True)


@bp.get('/alerts')
def alerts_get():
    from ..services import alerts
    profile = _alert_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    # Pairs keep their order; an object would be sorted by its keys.
    return ok({'targets': alerts.list_targets(int(profile['id'])), 'kinds': list(alerts.KINDS.items()), 'events': list(alerts.EVENTS.items())})


def _change(change):
    profile = _alert_profile()
    if not profile:
        return jsonify({'ok': False, 'error': 'No profile'}), 400
    try:
        return ok({'target': change(int(profile['id']), request.get_json(silent=True) or {})})
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 502


@bp.post('/alerts')
def alerts_create():
    from ..services import alerts
    return _change(lambda profile_id, data: alerts.save_target(profile_id, data, default_user_id()))


@bp.put('/alerts/<int:target_id>')
def alerts_update(target_id: int):
    from ..services import alerts
    return _change(lambda profile_id, data: alerts.save_target(profile_id, data, default_user_id(), target_id))


@bp.delete('/alerts/<int:target_id>')
def alerts_delete(target_id: int):
    from ..services import alerts
    return _change(lambda profile_id, _data: alerts.delete_target(profile_id, target_id))


@bp.post('/alerts/<int:target_id>/test')
def alerts_test(target_id: int):
    from ..services import alerts
    return _change(lambda profile_id, _data: alerts.send_test(profile_id, target_id))
