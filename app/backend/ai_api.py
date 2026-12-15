"""Private assistant routes, separate from the index-wide task API."""
import json
from contextlib import contextmanager

from flask import Blueprint, jsonify, request

from ai_sessions import AIError, _json_object


def body(fields):
    if request.content_length is None or request.content_length > 65536:
        raise AIError(413, "Request size required and limited to 64 KiB.")
    if not request.is_json:
        raise AIError(400, "Expected JSON.")
    try:
        data = json.loads(request.get_data(), object_pairs_hook=_json_object)
    except (ValueError, RecursionError):
        raise AIError(400, "Invalid JSON.") from None
    if not isinstance(data, dict) or set(data) != set(fields):
        raise AIError(400, "Unexpected request fields.")
    return data


def assistant_api(sessions, current_access):
    api = Blueprint("assistant", __name__)

    @api.errorhandler(AIError)
    def failed(error):
        return jsonify(error=str(error)), error.status

    @api.errorhandler(OSError)
    def unavailable(error):
        return jsonify(error="Assistant storage unavailable."), 503

    @contextmanager
    def actor(admin=False):
        # Parse bodies before taking locks. Always lock sessions first so a
        # queued request observes policy changes made while it was waiting.
        with sessions.transaction(), current_access() as principal:
            if admin and not principal["is_admin"]:
                raise AIError(403, "Admin access required.")
            yield (principal["type"], principal["id"]), principal["read"]

    @api.route("/admin/ai", methods=["GET", "PUT"])
    def settings():
        data = body(("enabled", "profiles")) if request.method == "PUT" else None
        with actor(admin=True) as (_, allowed):
            return jsonify(sessions.configure(data, allowed) if data is not None else sessions.config())

    @api.get("/ai/profiles")
    def profiles():
        with actor() as (_, indices):
            cfg = sessions.config()
            allowed = set(indices)
        visible = []
        if cfg["enabled"]:
            for profile in cfg["profiles"]:
                indices = [name for name in profile["indices"] if name in allowed]
                if indices:
                    visible.append(dict(id=profile["id"], label=profile["label"],
                                        provider=profile["provider"], indices=indices))
        return jsonify(profiles=visible)

    @api.post("/ai/sessions")
    def create():
        data = body(("profile_id", "indices"))
        with actor() as (owner, allowed):
            session = sessions.create(owner, data["profile_id"], data["indices"], allowed)
        return jsonify(session.public()), 201

    @api.get("/ai/sessions/<sid>")
    def status(sid):
        with actor() as (owner, allowed):
            return jsonify(sessions.get(owner, sid, allowed).public())

    @api.post("/ai/sessions/<sid>/start")
    def start(sid):
        with actor() as (owner, allowed):
            return jsonify(sessions.start(owner, sid, allowed).public())

    @api.post("/ai/sessions/<sid>/cancel")
    def cancel(sid):
        with actor() as (owner, allowed):
            return jsonify(sessions.cancel(owner, sid, allowed).public())

    return api
