"""Private assistant routes, separate from the index-wide task API."""
import hashlib
import hmac
import json
from contextlib import contextmanager

from flask import Blueprint, jsonify, request

from ai_common import AIError, _json_object
from ai_pull import WORKER_TOKEN, WORKER_BODY_LIMIT


def body(fields, optional=()):
    if request.content_length is None or request.content_length > WORKER_BODY_LIMIT:
        raise AIError(413, "Request size required and limited to 64 KiB.")
    if not request.is_json:
        raise AIError(400, "Expected JSON.")
    try:
        data = json.loads(request.get_data(), object_pairs_hook=_json_object)
    except (ValueError, RecursionError):
        raise AIError(400, "Invalid JSON.") from None
    if not isinstance(data, dict) or (fields is not None and not (
        set(fields) <= data.keys() <= set(fields).union(optional)
    )):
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

    @api.get("/admin/ai/targets")
    def targets():
        with actor(admin=True):
            return jsonify(targets=[
                dict(id=name, provider=t["provider"], model=t["model"], activation=t["activation"]["kind"])
                for name, t in sessions.targets().items()
            ])

    @api.post("/worker/ai/<name>/<action>")
    def worker(name, action):
        # No browser or index-worker credentials are accepted. Read the
        # operator's current token digest after receiving the bounded body.
        auth = request.headers.get("Authorization", "")
        if ("Origin" in request.headers or "Sec-Fetch-Site" in request.headers
                or not auth.startswith("Bearer ") or not WORKER_TOKEN.fullmatch(auth[7:])):
            raise AIError(401, "Worker authentication required.")
        payload = body(None)
        digest = hashlib.sha256(auth[7:].encode("ascii")).hexdigest()
        target = sessions.targets().get(name)
        if (not target or target["provider"] != "pull"
                or not hmac.compare_digest(digest, target["token_sha256"])):
            raise AIError(401, "Worker authentication required.")
        config = sessions.config()
        if not config["enabled"] or not any(
            p.get("target") == name and p["provider"] == "pull" for p in config["profiles"]
        ):
            raise AIError(403, "Worker is disabled.")
        broker = sessions.runtime.broker
        handler = {"heartbeat": broker.heartbeat, "claim": broker.claim, "result": broker.result}.get(action)
        if handler is None:
            raise AIError(404, "Unknown worker action.")
        return jsonify(handler(name, target, payload))

    @api.get("/ai/profiles")
    def profiles():
        with actor() as (_, indices):
            cfg = sessions.config()
            allowed = set(indices)
        visible = []
        targets = None
        if cfg["enabled"]:
            for profile in cfg["profiles"]:
                indices = [name for name in profile["indices"] if name in allowed]
                if not indices:
                    continue
                item = dict(id=profile["id"], label=profile["label"],
                            provider=profile["provider"], indices=indices)
                if profile["provider"] != "mock":
                    if targets is None:
                        targets = sessions.targets()
                    target = targets.get(profile["target"])
                    if not target or target["provider"] != profile["provider"]:
                        continue
                    item["revision"] = sessions.revision(profile, target)
                visible.append(item)
        return jsonify(profiles=visible)

    @api.post("/ai/sessions")
    def create():
        data = body(("profile_id", "indices"), optional=("revision",))
        with actor() as (owner, allowed):
            session = sessions.create(owner, data["profile_id"], data["indices"], allowed, data.get("revision"))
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
