import hashlib
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_ai_providers import (
    KEY, MODEL, NAME, WAIT, api, create_session, local_target, providers, revoke_read,
    startup, target_config,
)
from test_ai_sessions import ADMIN, SETTINGS


TOKEN = "synthetic-worker-bearer-" + "a" * 24
OTHER_TOKEN = "independent-worker-bearer-" + "b" * 24
ENVELOPE = {"version": 1, "model": MODEL}
PROBE = [{"role": "user", "content": "Reply with OK."}]


def pull_target(token=TOKEN):
    return {
        "provider": "pull", "model": MODEL, "activation": {"kind": "always"},
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "start_timeout": 10, "request_timeout": 5,
    }


@pytest.fixture
def pull(api, target_config, startup, monkeypatch):
    import ai_pull
    import ai_runtime
    import ai_sessions

    target_config.configure(pull_target(), **{"separate-target": pull_target(OTHER_TOKEN)})
    broker = startup.runtime.broker
    queued = Event()
    authorize = broker._authorize

    def track(job):
        queued.set()
        authorize(job)

    clock = SimpleNamespace(offset=0)

    def advance(seconds):
        with broker._changed:
            clock.offset += seconds
            broker._changed.notify_all()

    for module in (ai_pull, ai_runtime, ai_sessions):
        monkeypatch.setattr(module, "time",
                            SimpleNamespace(monotonic=lambda: monotonic() + clock.offset, sleep=advance))
    monkeypatch.setattr(broker, "_authorize", track)

    def worker(action, payload=ENVELOPE, *, token=TOKEN, headers=None, status=200, name=NAME):
        auth = {"Authorization": f"Bearer {token}"} if token else {}
        return api("POST", f"/worker/ai/{name}/{action}", who=None, status=status,
                   headers={**auth, **(headers or {})}, json=payload).json

    def start():
        session = create_session(api)
        assert worker("heartbeat") == ENVELOPE
        assert api("POST", session + "/start").json["state"] == "checking"
        assert queued.wait(WAIT)
        return session

    return SimpleNamespace(
        worker=worker, start=start, queued=queued, advance=advance, completed=startup.completed,
    )


def test_worker_bearer_is_independent_and_requires_valid_protocol(
    backend_module, pull, tmp_path, monkeypatch
):
    index_workers = backend_module.RemoteWorkerStore(
        str(tmp_path / "synthetic-index-workers.json"), str(tmp_path / "synthetic-jobs")
    )
    index_worker, index_token = index_workers.create_worker("Synthetic index worker")
    monkeypatch.setattr(backend_module, "remote_worker_store", index_workers)
    assert index_workers.authenticate(index_token)["id"] == index_worker["id"]
    assert index_workers.authenticate(TOKEN) is None
    worker = pull.worker
    worker("heartbeat", token=index_token, status=401)
    worker("heartbeat", token=None, headers={"Tailscale-User-Login": ADMIN}, status=401)
    worker("heartbeat", token=OTHER_TOKEN, status=401)
    worker("heartbeat", token=KEY, status=401)
    worker("heartbeat", headers={"Origin": "http://localhost:5050"}, status=401)
    worker("heartbeat", headers={"Sec-Fetch-Site": "same-origin"}, status=403)
    worker("heartbeat", name="separate-target", status=401)
    worker("heartbeat", name="separate-target", token=OTHER_TOKEN, status=403)
    for action in ("heartbeat", "claim"):
        for changes in ({"version": 2}, {"version": True}, {"model": "other-model"}, {"extra": 0}):
            worker(action, {**ENVELOPE, **changes}, status=400)
    assert worker("heartbeat") == ENVELOPE
    assert worker("claim") == {**ENVELOPE, "job": None}


@pytest.mark.parametrize("change", ["expired", "revoked", "rotated", "cancelled"])
def test_worker_result_cannot_publish_after_lease_or_authority_loss(
    api, backend_module, pull, target_config, change
):
    session = pull.start()
    original_policy = backend_module.read_access_config()
    job = pull.worker("claim")["job"]
    assert job["messages"] == PROBE
    assert pull.worker("claim")["job"] is None
    result = {**ENVELOPE, "job_id": job["job_id"], "lease": job["lease"], "output": "OK"}
    try:
        pull.worker("result", {**result, "model": "wrong-model"}, status=400)
        pull.worker("result", {**result, "version": 0}, status=400)
        pull.worker("result", {**result, "output": ""}, status=400)
        incorrect_lease = ("a" if job["lease"][0] != "a" else "b") * 43
        pull.worker("result", {**result, "lease": incorrect_lease}, status=409)
        token = TOKEN
        if change == "expired":
            pull.advance(pull_target()["request_timeout"])
        elif change == "revoked":
            revoke_read(backend_module)
            api("GET", session, status=403)
        elif change == "rotated":
            target_config.write(pull_target(OTHER_TOKEN))
            pull.worker("result", result, status=401)
            token = OTHER_TOKEN
            assert pull.worker("heartbeat", token=token) == ENVELOPE
            assert NAME not in backend_module.ai_sessions.runtime.broker._leases
        else:
            assert api("POST", session + "/cancel").json["state"] == "stopped"
        pull.worker("result", result, token=token, status=409)
        if change == "rotated":
            # Rotation rejects the old lease before the broker can recheck it.
            pull.advance(1)
        elif change == "expired":
            # The request lease is shorter than the entire startup attempt.
            pull.advance(5)
        assert pull.completed.wait(WAIT)
    finally:
        if not pull.completed.is_set():
            pull.advance(10)
            assert pull.completed.wait(WAIT)
    if change == "revoked":
        backend_module.save_access_config(original_policy)
    if change == "rotated":
        api("GET", session, status=409)
        target_config.write(pull_target())
    expected = "stopped" if change == "cancelled" else "failed"
    assert api("GET", session).json["state"] == expected


def test_cli_worker_completes_flask_startup_and_replay_is_rejected(
    api, providers, pull, monkeypatch, tmp_path
):
    import ai_worker

    local = local_target()
    target_file = tmp_path / "synthetic-worker-targets.json"
    target_file.write_text(json.dumps({"targets": {NAME: local}}), encoding="utf-8")
    token_file = tmp_path / "synthetic-worker-token"
    token_file.write_text(TOKEN + "\n", encoding="ascii")
    session = create_session(api)
    heartbeat = Event()
    submitted = {}
    loop = ai_worker._run

    def capture_stop(server, target, stop):
        submitted["stop"] = stop
        loop(server, target, stop)

    def transport(server, action, payload):
        assert server._path == f"/worker/ai/{NAME}"
        assert server._authority == "127.0.0.1:8080"
        if action == "claim":
            assert "claim" not in submitted
            submitted["claim"] = payload
            assert heartbeat.wait(WAIT)
            assert pull.queued.wait(WAIT)
        reply = pull.worker(action, payload, token=server._token)
        if action == "heartbeat":
            heartbeat.set()
        elif action == "result":
            submitted["result"] = payload
            submitted["stop"].set()
        return reply

    # Post the CLI's actual protocol directly to Flask without opening a socket.
    inference = Mock(return_value="OK")
    monkeypatch.setattr(providers, "complete", inference)
    monkeypatch.setattr(ai_worker, "_run", capture_stop)
    monkeypatch.setattr(ai_worker._Server, "post", transport)
    assert pull.worker("heartbeat") == ENVELOPE
    assert pull.worker("claim")["job"] is None
    inference.assert_not_called()
    assert api("POST", session + "/start").json["state"] == "checking"
    try:
        assert ai_worker.main([
            "--server", "http://127.0.0.1:8080", "--token-file", str(token_file),
            "--targets-file", str(target_file), "--target", NAME,
        ]) == 0
    finally:
        if "result" not in submitted:
            pull.advance(10)
        assert pull.completed.wait(WAIT)

    assert api("GET", session).json["state"] == "ready"
    inference.assert_called_once()
    assert inference.call_args.args == (local, PROBE)
    assert inference.call_args.kwargs["max_tokens"] == 16
    assert 0 < inference.call_args.kwargs["timeout"] <= 5
    assert submitted["result"]["output"] == "OK"
    pull.worker("result", submitted["result"], status=409)
    assert pull.worker("claim")["job"] is None

    listed = api("GET", SETTINGS + "/targets", who=ADMIN).json["targets"]
    assert listed[0] == {"id": NAME, "provider": "pull", "model": MODEL, "activation": "always"}


def test_delayed_heartbeat_cannot_replace_current_worker(pull, target_config, startup, api):
    from ai_common import AIError

    old = pull_target()
    target_config.write(pull_target(OTHER_TOKEN))
    session = create_session(api)
    pull.worker("heartbeat", token=OTHER_TOKEN)
    api("POST", session + "/start")
    assert pull.queued.wait(WAIT)
    job = pull.worker("claim", token=OTHER_TOKEN)["job"]
    # Model the old request resuming between route authorization and publication.
    with pytest.raises(AIError) as error:
        startup.runtime.broker.heartbeat(NAME, old, ENVELOPE)
    assert error.value.status == 401
    pull.worker("result", {**ENVELOPE, "job_id": job["job_id"], "lease": job["lease"], "output": "OK"},
                token=OTHER_TOKEN)
    assert pull.completed.wait(WAIT)
    assert api("GET", session).json["state"] == "ready"


def test_worker_uses_remaining_budget_from_claim_response(providers, monkeypatch):
    import ai_worker

    stop = Event()
    now = SimpleNamespace(value=100)
    monkeypatch.setattr(ai_worker, "time", SimpleNamespace(monotonic=lambda: now.value))
    monkeypatch.setattr(ai_worker, "_heartbeat", lambda *_: None)
    infer = Mock(return_value="OK")
    monkeypatch.setattr(providers, "complete", infer)

    def post(action, payload):
        if action == "claim":
            now.value += 2.7
            return {**ENVELOPE, "job": {
                "job_id": "j" * 43, "lease": "k" * 43, "messages": PROBE, "max_tokens": 16,
                "timeout_ms": 2300,
            }}
        stop.set()
        assert action == "result" and payload["output"] == "OK"
        return ENVELOPE

    ai_worker._run(SimpleNamespace(post=post), local_target(), stop)
    assert infer.call_args.kwargs["timeout"] == pytest.approx(2.07)
