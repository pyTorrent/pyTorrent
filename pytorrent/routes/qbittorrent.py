"""qBittorrent compatible Web API (/api/v2), so Sonarr, Radarr and similar programs can use pyTorrent.

``/api/v2`` works on the default profile. ``/qbt/<profile id>/api/v2`` selects another
one; programs take the first part as their "URL base".
"""
from __future__ import annotations

import base64
import hmac
import posixpath
import time

from flask import Blueprint, Response, g, jsonify, request
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException

from ..config import MAX_UPLOAD_MB
from ..db import connect
from ..services import auth, preferences, qbittorrent as qbt, rtorrent, smart_queue
from ..services.torrent_meta import parse_torrent
from ..services.workers import cancel_job, enqueue, enqueue_many
from ._shared import enqueue_bulk_parts, enrich_bulk_payload
from .torrents import _should_check_free_space, _space_check_payload

bp = Blueprint("qbittorrent", __name__)
COOKIE = "SID"
COOKIE_SECONDS = 7 * 86400
_PREFIXES = ("/api/v2", "/qbt/<int:profile_id>/api/v2")


def _route(path: str, *methods: str, write: bool = False, public: bool = False):
    """Register one method below both prefixes. The view gets the selected profile."""
    def decorate(view):
        def handler(profile_id: int | None = None, _rest: str = ""):
            refused = None if public else _refuse(write)
            if refused:
                return refused
            if public:
                return view()
            user_id = auth.current_user_id()
            profile = preferences.get_profile(profile_id, user_id) if profile_id else next(iter(preferences.list_profiles(user_id)), None)
            if not profile:
                return _text("No rTorrent profile", 404)
            if write and not auth.can_write_profile(int(profile["id"]), user_id):
                return _text("Read-only profile access", 403)
            return view(profile)
        handler.__name__ = view.__name__
        for number, prefix in enumerate(_PREFIXES):
            bp.add_url_rule(f"{prefix}{path}", f"{view.__name__}_{number}", handler, methods=list(methods or ("GET", "POST")))
        return view
    return decorate


def _text(message: str = "", status: int = 200) -> Response:
    return Response(message, status=status, mimetype="text/plain")


# --- Login ---

def _serializer() -> URLSafeTimedSerializer:
    from flask import current_app
    return URLSafeTimedSerializer(current_app.secret_key, salt="qbittorrent-api")


def _cookie_user() -> int:
    """Return the user of the login cookie. It ends with a new password, a revoked token or a blocked account."""
    try:
        data = _serializer().loads(request.cookies.get(COOKIE) or "", max_age=COOKIE_SECONDS)
        user_id, token_id, stamp = int(data["u"]), int(data.get("t") or 0), str(data.get("s") or "")
    except (BadSignature, KeyError, TypeError, ValueError, AttributeError):
        return 0
    with connect() as conn:
        user = conn.execute("SELECT password_hash,is_active FROM users WHERE id=?", (user_id,)).fetchone()
        token = conn.execute("SELECT id FROM api_tokens WHERE id=? AND user_id=? AND revoked_at IS NULL", (token_id, user_id)).fetchone() if token_id else None
    if not user or not int(user.get("is_active") or 0):
        return 0
    if token_id:
        return user_id if token else 0
    return user_id if user.get("password_hash") and not auth.uses_external_provider() and hmac.compare_digest(stamp, auth._session_stamp(user["password_hash"])) else 0


def _refuse(write: bool) -> Response | None:
    """Identify the user, and answer like qBittorrent when that is not possible."""
    unsafe = write or request.method not in {"GET", "HEAD"}
    if not auth.enabled() or auth.auth_bypassed_request():
        return _text("Forbidden", 403) if unsafe and not auth.same_origin_request() else None
    token_user = auth.authenticate_api_token(auth._request_api_token())
    if token_user:
        g.api_user_id = int(token_user["id"])
        return None
    if unsafe and not auth.same_origin_request():
        return _text("Forbidden", 403)
    user_id = _cookie_user()
    if user_id:
        g.api_user_id = user_id
        return None
    return _text("Forbidden", 403)


@_route("/auth/login", "POST", public=True)
def login():
    if not auth.same_origin_request():
        return _text("Forbidden", 403)
    if not auth.enabled() or auth.auth_bypassed_request():
        return _text("Ok.")
    username, password = str(request.form.get("username") or ""), str(request.form.get("password") or "")
    token_user = auth.authenticate_api_token(password)
    if token_user:
        data = {"u": token_user["id"], "t": token_user["token_id"]}
    else:
        user = auth.check_password(username, password)
        if not user:
            return _text("Fails.")
        data = {"u": int(user["id"]), "s": auth._session_stamp(user["password_hash"])}
    response = _text("Ok.")
    response.set_cookie(COOKIE, _serializer().dumps(data), httponly=True, samesite="Strict", secure=request.is_secure, path="/")
    return response


@_route("/auth/logout", "POST", public=True)
def logout():
    response = _text()
    response.delete_cookie(COOKIE, path="/")
    return response


# --- Errors ---

@bp.errorhandler(rtorrent.RtorrentUnavailableError)
@bp.errorhandler(qbt.ListUnavailable)
def _unavailable(error):
    return _text(f"rTorrent does not answer: {error}", 503)


@bp.errorhandler(PermissionError)
def _forbidden(error):
    return _text(str(error), 403)


@bp.errorhandler(ValueError)
def _bad_request(error):
    return _text(str(error), 400)


@bp.errorhandler(HTTPException)
def _http_error(error):
    return _text(f"The upload is larger than {MAX_UPLOAD_MB} MB" if error.code == 413 else str(error.description or error.name), error.code or 500)


# --- Application ---

@_route("/app/version", "GET")
def app_version(profile):
    return _text(qbt.APP_VERSION)


@_route("/app/webapiVersion", "GET")
def app_webapi_version(profile):
    return _text(qbt.API_VERSION)


@_route("/app/buildInfo", "GET")
def app_build_info(profile):
    return jsonify({"bitness": 64, "boost": "", "libtorrent": "", "openssl": "", "qt": "", "zlib": ""})


@_route("/app/defaultSavePath", "GET")
def app_default_save_path(profile):
    return _text(qbt.default_save_path(profile))


@_route("/app/preferences", "GET")
def app_preferences(profile):
    return jsonify({
        "save_path": qbt.default_save_path(profile), "dht": qbt.settings(profile)["dht"], "queueing_enabled": True,
        # Finished torrents are never removed here; the program that added them does it.
        "max_ratio_enabled": False, "max_ratio": -1, "max_ratio_act": 0,
        "max_seeding_time_enabled": False, "max_seeding_time": -1,
        "max_inactive_seeding_time_enabled": False, "max_inactive_seeding_time": -1,
        "auto_tmm_enabled": False, "create_subfolder_enabled": True, "torrent_content_layout": "Original",
        "start_paused_enabled": False, "temp_path_enabled": False, "temp_path": "", "preallocate_all": False, "incomplete_files_ext": False,
    })


# --- Reading ---

def _hashes(profile, value: str | None = None, *, allow_all: bool = True) -> list[str]:
    text = str(request.values.get("hashes") if value is None else value or "").strip()
    if text.lower() == "all":
        if not allow_all:
            raise ValueError("Name the torrents. 'all' is not accepted here")
        return list(qbt.cached_rows(profile))
    return list(dict.fromkeys(part.strip().upper() for part in text.split("|") if part.strip()))


def _flag(name: str, default: bool = False) -> bool:
    value = request.values.get(name)
    return default if value is None or value == "" else value.lower() in {"true", "1", "yes", "on"}


def _number(name: str, default, kind=int):
    value = str(request.values.get(name) or "").strip()
    try:
        # NaN would never compare as reached and is not valid JSON either.
        number = float(value) if value else default
        return kind(number) if number == number and abs(number) < 1e12 else default
    except ValueError:
        raise ValueError(f"{name} is not a number") from None


_ACTIVE = {"downloading", "forcedDL", "uploading", "forcedUP", "metaDL"}
_FILTERS = {
    "downloading": lambda t: t["progress"] < 1, "completed": lambda t: t["progress"] == 1,
    "seeding": lambda t: t["state"] in {"uploading", "stalledUP", "forcedUP"},
    "paused": lambda t: t["state"] in {"pausedDL", "pausedUP"}, "stopped": lambda t: t["state"] in {"pausedDL", "pausedUP"},
    "resumed": lambda t: t["state"] not in {"pausedDL", "pausedUP"}, "running": lambda t: t["state"] not in {"pausedDL", "pausedUP"},
    "active": lambda t: t["state"] in _ACTIVE or t["dlspeed"] or t["upspeed"],
    "inactive": lambda t: not (t["state"] in _ACTIVE or t["dlspeed"] or t["upspeed"]),
    "stalled": lambda t: t["state"] in {"stalledDL", "stalledUP"}, "stalled_uploading": lambda t: t["state"] == "stalledUP",
    "stalled_downloading": lambda t: t["state"] == "stalledDL", "checking": lambda t: t["state"].startswith("checking"),
    "moving": lambda t: t["state"] == "moving", "errored": lambda t: t["state"] in {"error", "missingFiles"},
}


@_route("/torrents/info")
def torrents_info(profile):
    args = request.values
    items = qbt.torrents(profile, set(_hashes(profile)) if args.get("hashes") else None)
    if args.get("category") is not None:
        items = [item for item in items if item["category"] == args["category"]]
    if args.get("tag") is not None:
        items = [item for item in items if (args["tag"] in item["tags"].split(", ") if args["tag"] else not item["tags"])]
    if args.get("filter") in _FILTERS:
        items = [item for item in items if _FILTERS[args["filter"]](item)]
    sort = args.get("sort")
    if sort and items and sort in items[0]:
        items.sort(key=lambda item: item[sort].lower() if isinstance(item[sort], str) else item[sort], reverse=_flag("reverse"))
    offset, limit = _number("offset", 0), _number("limit", 0)
    items = items[offset:]
    return jsonify(items[:limit] if limit > 0 else items)


def _one(profile) -> dict | None:
    hashes = _hashes(profile, request.values.get("hash") or "", allow_all=False)
    return next(iter(qbt.torrents(profile, set(hashes[:1]))), None) if hashes else None


@_route("/torrents/properties")
def torrents_properties(profile):
    item = _one(profile)
    if not item:
        return _text("Torrent hash was not found", 404)
    return jsonify({
        "addition_date": item["added_on"], "comment": "", "completion_date": item["completion_on"], "created_by": "", "creation_date": -1,
        "dl_limit": -1, "dl_speed": item["dlspeed"], "dl_speed_avg": 0, "download_path": "", "eta": item["eta"], "hash": item["hash"],
        "infohash_v1": item["infohash_v1"], "infohash_v2": "", "is_private": False, "last_seen": -1, "name": item["name"],
        "nb_connections": item["num_seeds"] + item["num_leechs"], "nb_connections_limit": -1, "peers": item["num_leechs"], "peers_total": item["num_incomplete"],
        "piece_size": -1, "pieces_have": -1, "pieces_num": -1, "reannounce": 0, "save_path": item["save_path"], "seeding_time": item["seeding_time"],
        "seeds": item["num_seeds"], "seeds_total": item["num_complete"], "share_ratio": item["ratio"], "time_elapsed": item["time_active"],
        "total_downloaded": item["downloaded"], "total_downloaded_session": item["downloaded_session"], "total_size": item["total_size"],
        "total_uploaded": item["uploaded"], "total_uploaded_session": item["uploaded_session"], "total_wasted": 0, "up_limit": -1,
        "up_speed": item["upspeed"], "up_speed_avg": 0,
    })


@_route("/torrents/files")
def torrents_files(profile):
    item = _one(profile)
    if not item:
        return _text("Torrent hash was not found", 404)
    row = qbt.cached_rows(profile).get(item["hash"].upper())
    if not row or qbt.is_metadata(row):
        return jsonify([])
    files = rtorrent.torrent_files(profile, row["hash"])
    multi = bool(rtorrent.client_for(profile).call("d.is_multi_file", row["hash"]))
    root = posixpath.basename(item["content_path"]) if multi else ""
    return jsonify([{
        "index": file["index"], "name": posixpath.join(root, file["path"]) if multi else posixpath.basename(item["content_path"]), "size": file["size"],
        "progress": file["progress"] / 100, "priority": {0: 0, 1: 1}.get(file["priority"], 6), "is_seed": item["progress"] == 1,
        "piece_range": [0, 0], "availability": file["progress"] / 100,
    } for file in files])


@_route("/torrents/trackers")
def torrents_trackers(profile):
    item = _one(profile)
    if not item:
        return _text("Torrent hash was not found", 404)
    row = qbt.cached_rows(profile).get(item["hash"].upper())
    rows = rtorrent.client_for(profile).call("t.multicall", row["hash"], "", "t.url=", "t.group=", "t.is_enabled=", "t.scrape_complete=", "t.scrape_incomplete=") if row else []
    return jsonify([{
        "url": url, "tier": int(group), "status": 2 if enabled else 0, "msg": "",
        "num_peers": int(seeds) + int(leeches), "num_seeds": int(seeds), "num_leeches": int(leeches), "num_downloaded": -1,
    } for url, group, enabled, seeds, leeches in rows])


def _transfer(items: list[dict], profile) -> dict:
    return {
        "connection_status": "disconnected" if qbt.torrent_cache.error(int(profile["id"])) else "connected", "dht_nodes": 0,
        "dl_info_data": sum(item["downloaded"] for item in items), "dl_info_speed": sum(item["dlspeed"] for item in items), "dl_rate_limit": 0,
        "up_info_data": sum(item["uploaded"] for item in items), "up_info_speed": sum(item["upspeed"] for item in items), "up_rate_limit": 0,
    }


@_route("/transfer/info", "GET")
def transfer_info(profile):
    return jsonify(_transfer(qbt.torrents(profile), profile))


@_route("/transfer/speedLimitsMode", "GET")
def transfer_speed_limits_mode(profile):
    return _text("0")


@_route("/sync/maindata", "GET")
def sync_maindata(profile):
    # Always a full answer, which every client has to accept.
    items = qbt.torrents(profile)
    return jsonify({
        "rid": _number("rid", 0) % 1000000 + 1, "full_update": True, "torrents": {item["hash"]: item for item in items},
        "categories": qbt.categories(int(profile["id"])), "tags": _tags(items), "server_state": {**_transfer(items, profile), "queueing": True},
    })


# --- Adding ---

def _limits() -> dict:
    return {
        "ratio_limit": _number("ratioLimit", qbt.USE_GLOBAL, float),
        "seeding_time_limit": _number("seedingTimeLimit", qbt.USE_GLOBAL),
        "inactive_seeding_time_limit": _number("inactiveSeedingTimeLimit", qbt.USE_GLOBAL),
    }


@_route("/torrents/add", "POST", write=True)
def torrents_add(profile):
    form, profile_id, limits = request.form, int(profile["id"]), _limits()
    category = str(form.get("category") or "").strip()
    tags = [qbt.valid_label(tag) for tag in str(form.get("tags") or "").split(",") if tag.strip()]
    if category:
        qbt.save_category(profile_id, category, None, auth.current_user_id())
    directory = str(form.get("savepath") or "").strip() or qbt.category_path(profile, category)
    if not directory.startswith("/"):
        directory = posixpath.join(qbt.default_save_path(profile), directory)
    label = rtorrent.label_value(list(dict.fromkeys(([category] if category else []) + tags)))
    start = not (_flag("paused") or _flag("stopped"))
    additions, uploads = [], [item for name in request.files for item in request.files.getlist(name)]
    for upload in uploads:
        raw = upload.read()
        try:
            meta = parse_torrent(raw)
        except Exception:
            return _text(f"{upload.filename or 'The file'} is not a valid torrent file", 415)
        target = directory
        if form.get("contentLayout") == "Subfolder" and meta.get("name") and len(meta.get("files") or []) == 1 and "/" not in str(meta["files"][0].get("path") or meta["name"]):
            target = posixpath.join(directory, posixpath.splitext(str(meta["name"]))[0])
        size_check = rtorrent.validate_torrent_upload_size(profile, raw, start, target, label)
        # Without an answer from rTorrent the limit is unknown and the job finds out later.
        if not size_check.get("ok") and not size_check.get("limit_error"):
            return _text(f"The torrent file is too large for the XML-RPC limit of rTorrent ({size_check['limit_h']}). Raise {size_check['setting']}.set to {size_check['suggested_value']}.", 413)
        additions.append((str(meta["info_hash"]).upper(), str(meta.get("name") or ""), int(meta.get("size") or 0), target, "add_torrent_raw", {
            "filename": upload.filename or meta.get("name"), "data_b64": base64.b64encode(raw).decode("ascii"), "first_last": _flag("firstLastPiecePrio"),
        }))
    for uri in filter(None, (line.strip() for line in str(form.get("urls") or "").splitlines())):
        uri = rtorrent.validate_torrent_uri(uri)
        info_hash, name = qbt.magnet_info(uri) if uri[:7].lower() == "magnet:" else ("", "")
        additions.append((info_hash, name or info_hash, 0, directory, "add_magnet", {"uri": uri}))
    if not additions:
        return _text("Fails.")
    if uploads and _should_check_free_space(profile):
        try:
            space = _space_check_payload(profile, directory, [{"required_bytes": size} for _hash, _name, size, *_rest in additions])
        except rtorrent.RtorrentUnavailableError:
            space = {"unknown": True}
        # A disk that cannot be read now, for example while rTorrent is silent, is checked again when the torrent starts.
        if not space.get("ok") and not space.get("unknown"):
            return _text(str(space.get("message") or "Not enough free space"), 409)
    loaded = {str(row["hash"]).upper(): row for row in qbt.torrent_cache.snapshot(profile_id)}
    unfinished = qbt.waiting_jobs(profile_id, [item[0] for item in additions])
    jobs = []
    for info_hash, name, size, target, action, payload in additions:
        if info_hash and info_hash in unfinished:
            continue
        if info_hash and info_hash in loaded:
            # Two programs may want the same torrent; the category of the first one stays.
            if category and not rtorrent.label_category(rtorrent.label_names(loaded[info_hash].get("label"))):
                jobs.append(_edit_labels(profile, [loaded[info_hash]["hash"]], category=category))
            if any(value != qbt.USE_GLOBAL for value in limits.values()):
                qbt.set_limits(profile_id, [info_hash], limits)
            continue
        job_id = enqueue_many([{"action_name": action, "profile_id": profile_id, "payload": {**payload, "start": start, "directory": target, "label": label}}])[0]
        jobs.append(job_id)
        if info_hash:
            qbt.remember_addition(profile_id, info_hash, name=name, category=label, save_path=target, size=size, magnet=action == "add_magnet", job_id=job_id, limits=limits)
    # Usually done at once. A slow rTorrent gets the torrent later; until then the list shows it as queued.
    deadline = time.monotonic() + 5
    failed = [job_id for job_id in jobs if qbt.wait_for_job(job_id, max(0, deadline - time.monotonic())) == "failed"]
    if jobs and len(failed) == len(jobs):
        qbt.forget(profile_id, [item[0] for item in additions if item[0] not in loaded and item[0] not in unfinished])
        return _text("Fails.")
    return _text("Ok.")


# --- Changing ---

def _loaded(profile, *, allow_all: bool = True) -> list[str]:
    """Return the requested hashes that rTorrent has. A torrent that is just being added gets a moment."""
    hashes = _hashes(profile, allow_all=allow_all)
    deadline = time.monotonic() + 10
    for job_id in qbt.waiting_jobs(int(profile["id"]), hashes).values():
        if qbt.wait_for_job(job_id, max(0, deadline - time.monotonic())) in {"pending", "running"}:
            raise rtorrent.RtorrentBusyError("the torrent is still waiting to be added")
    return hashes


def _run(profile, action: str, hashes: list[str], data: dict | None = None, wait: float = 3) -> Response:
    if hashes:
        job_id = enqueue(action, int(profile["id"]), enrich_bulk_payload(profile, action, {**(data or {}), "hashes": hashes}))
        qbt.wait_for_job(job_id, wait)
    return _text()


def _edit_labels(profile, hashes: list[str], **changes) -> str:
    payload = {**changes, "hashes": hashes, "categories": list(qbt.categories(int(profile["id"])))}
    return enqueue("edit_labels", int(profile["id"]), enrich_bulk_payload(profile, "edit_labels", payload))


@_route("/torrents/delete", "POST", write=True)
def torrents_delete(profile):
    profile_id, hashes = int(profile["id"]), _hashes(profile, allow_all=False)
    for info_hash, job_id in qbt.waiting_jobs(profile_id, hashes).items():
        if cancel_job(job_id, auth.current_user_id()):
            hashes.remove(info_hash)
            qbt.forget(profile_id, [info_hash])
        else:
            qbt.wait_for_job(job_id, 10)
    qbt.end_additions(profile_id, hashes)
    if hashes:
        jobs = enqueue_bulk_parts(profile, "remove", {"hashes": hashes, "remove_data": _flag("deleteFiles")})
        qbt.wait_for_job(jobs[-1]["job_id"], 3)
    return _text()


@_route("/torrents/pause", "POST", write=True)
def torrents_pause(profile):
    return _run(profile, "stop", _loaded(profile))


@_route("/torrents/stop", "POST", write=True)
def torrents_stop(profile):
    return _run(profile, "stop", _loaded(profile))


@_route("/torrents/resume", "POST", write=True)
def torrents_resume(profile):
    return _run(profile, "start", _loaded(profile))


@_route("/torrents/start", "POST", write=True)
def torrents_start(profile):
    return _run(profile, "start", _loaded(profile))


@_route("/torrents/recheck", "POST", write=True)
def torrents_recheck(profile):
    return _run(profile, "recheck", _loaded(profile), wait=0)


@_route("/torrents/reannounce", "POST", write=True)
def torrents_reannounce(profile):
    return _run(profile, "reannounce", _loaded(profile))


@_route("/torrents/setForceStart", "POST", write=True)
def torrents_set_force_start(profile):
    hashes, force = _loaded(profile), _flag("value")
    for info_hash in hashes:
        smart_queue.set_exclusion(int(profile["id"]), info_hash, force, qbt.FORCE_START)
    return _run(profile, "start", hashes) if force else _text()


@_route("/torrents/setShareLimits", "POST", write=True)
def torrents_set_share_limits(profile):
    qbt.set_limits(int(profile["id"]), _hashes(profile), _limits())
    return _text()


@_route("/torrents/setLocation", "POST", write=True)
def torrents_set_location(profile):
    location = str(request.form.get("location") or "").strip()
    if not location.startswith("/"):
        return _text("Save path is empty or not absolute", 400)
    hashes = _loaded(profile)
    if hashes:
        enqueue_bulk_parts(profile, "move", {"hashes": hashes, "path": location, "move_data": True, "keep_seeding": True})
    return _text()


def _priority(profile, change) -> Response:
    client = rtorrent.client_for(profile)
    # rTorrent knows only three levels, and Smart Queue starts the highest first.
    hashes = _loaded(profile, allow_all=False)
    current = client.multicall([("d.priority", h) for h in hashes]) if hashes else []
    calls = [("d.priority.set", h, min(3, max(1, change(value)))) for h, value in zip(hashes, current) if isinstance(value, int)]
    if calls:
        client.multicall(calls)
    return _text()


@_route("/torrents/topPrio", "POST", write=True)
def torrents_top_prio(profile):
    return _priority(profile, lambda value: 3)


@_route("/torrents/bottomPrio", "POST", write=True)
def torrents_bottom_prio(profile):
    return _priority(profile, lambda value: 1)


@_route("/torrents/increasePrio", "POST", write=True)
def torrents_increase_prio(profile):
    return _priority(profile, lambda value: value + 1)


@_route("/torrents/decreasePrio", "POST", write=True)
def torrents_decrease_prio(profile):
    return _priority(profile, lambda value: value - 1)


# --- Categories and tags ---

@_route("/torrents/categories", "GET")
def torrents_categories(profile):
    return jsonify(qbt.categories(int(profile["id"])))


@_route("/torrents/createCategory", "POST", write=True)
def torrents_create_category(profile):
    name = qbt.valid_label(request.form.get("category") or "")
    if name in qbt.categories(int(profile["id"])):
        return _text("The category exists already", 409)
    qbt.save_category(int(profile["id"]), name, request.form.get("savePath") or "", auth.current_user_id())
    return _text()


@_route("/torrents/editCategory", "POST", write=True)
def torrents_edit_category(profile):
    name = qbt.valid_label(request.form.get("category") or "")
    if name not in qbt.categories(int(profile["id"])):
        return _text("The category does not exist", 409)
    qbt.save_category(int(profile["id"]), name, request.form.get("savePath") or "", auth.current_user_id())
    return _text()


@_route("/torrents/removeCategories", "POST", write=True)
def torrents_remove_categories(profile):
    qbt.remove_categories(int(profile["id"]), [line.strip() for line in str(request.form.get("categories") or "").splitlines() if line.strip()])
    return _text()


@_route("/torrents/setCategory", "POST", write=True)
def torrents_set_category(profile):
    name = str(request.form.get("category") or "").strip()
    if name and qbt.valid_label(name) not in qbt.categories(int(profile["id"])):
        return _text("The category does not exist", 409)
    hashes = _loaded(profile)
    if hashes:
        qbt.wait_for_job(_edit_labels(profile, hashes, category=name), 3)
    return _text()


def _tags(items: list[dict]) -> list[str]:
    return sorted({tag for item in items for tag in item["tags"].split(", ") if tag})


@_route("/torrents/tags", "GET")
def torrents_tags(profile):
    return jsonify(_tags(qbt.torrents(profile)))


def _change_tags(profile, key: str) -> Response:
    tags = [qbt.valid_label(tag) for tag in str(request.form.get("tags") or "").split(",") if tag.strip()]
    hashes = _loaded(profile)
    if hashes and tags:
        qbt.wait_for_job(_edit_labels(profile, hashes, **{key: tags}), 3)
    return _text()


@_route("/torrents/addTags", "POST", write=True)
def torrents_add_tags(profile):
    return _change_tags(profile, "add")


@_route("/torrents/removeTags", "POST", write=True)
def torrents_remove_tags(profile):
    return _change_tags(profile, "remove")


@_route("/torrents/createTags", "POST", write=True)
def torrents_create_tags(profile):
    # Tags exist as long as a torrent has them.
    return _text()


@_route("/<path:_rest>", "GET", "POST", public=True)
def unknown():
    return _text("Not Found", 404)
