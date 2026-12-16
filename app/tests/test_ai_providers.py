import io
import ipaddress
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock

import pytest

from test_ai_sessions import ADMIN, PROFILES, READER, SELECTION, SESSIONS, SETTINGS, api, profile


MODEL = "synthetic-model"
NAME = "synthetic-target"
ENDPOINT = "http://127.0.0.1:8080/v1"
KEY = "synthetic-inference-key"
WAIT = 3


def local_target(**changes):
    return {
        "provider": "local", "model": MODEL, "endpoint": ENDPOINT, "api_key": KEY,
        "activation": {"kind": "always"}, "start_timeout": 10, "request_timeout": 5,
        **changes,
    }


@pytest.fixture
def providers(backend_module):
    import ai_providers

    return ai_providers


@pytest.fixture
def target_config(api, backend_module):
    path = Path(backend_module.ACCESS_CONFIG_PATH).with_name("ai_targets.json")

    def write(target, **other_targets):
        path.write_text(json.dumps({"targets": {NAME: target, **other_targets}}), encoding="utf-8")

    def configure(target, **other_targets):
        write(target, **other_targets)
        config = {"enabled": True, "profiles": [profile(provider=target["provider"], target=NAME)]}
        api("PUT", SETTINGS, who=ADMIN, json=config)

    return SimpleNamespace(path=path, write=write, configure=configure)


@pytest.fixture
def startup(backend_module, monkeypatch):
    completed = Event()
    runtime = backend_module.ai_sessions.runtime
    run = runtime._serve

    def track(job):
        try:
            run(job)
        finally:
            completed.set()

    monkeypatch.setattr(runtime, "_serve", track)
    return SimpleNamespace(runtime=runtime, completed=completed)


def create_session(api):
    revision = api("GET", PROFILES).json["profiles"][0]["revision"]
    session = api("POST", SESSIONS, status=201, json={**SELECTION, "revision": revision}).json
    assert session == {**SELECTION, "id": session["id"], "state": "idle"}
    return f"{SESSIONS}/{session['id']}"


def revoke_read(backend_module):
    policy = backend_module.read_access_config()
    policy["users"][READER]["read"] = []
    backend_module.save_access_config(policy)


@pytest.mark.parametrize("endpoint", [
    "http://localhost:8080/v1",
    "http://provider.invalid:8080/v1",
    f"http://{ipaddress.IPv4Address(0xcb007101)}:8080/v1",
    "http://0.0.0.0:8080/v1",
    "http://[::ffff:7f00:1]:8080/v1",
    "http://127.1:8080/v1",
    "http://127.0.0.1/v1",
    "http://127.0.0.1:65536/v1",
    "http://user@127.0.0.1:8080/v1",
    ENDPOINT + "/",
    ENDPOINT + "?extra=1",
    ENDPOINT + "#fragment",
])
def test_rejects_noncanonical_or_nonlocal_operator_endpoint(providers, target_config, endpoint):
    target_config.write(local_target(endpoint=endpoint))
    with pytest.raises(providers.AIError, match="AI target configuration unavailable") as error:
        providers.load_targets(target_config.path)
    assert error.value.status == 503


@pytest.mark.parametrize("host", [
    "127.0.0.1", "[::1]", str(ipaddress.IPv4Address((10 << 24) + 1)),
    f"[{ipaddress.IPv6Address((0xfd << 120) + 1)}]",
])
def test_accepts_numeric_loopback_and_private_operator_endpoints(providers, target_config, host):
    target = local_target(endpoint=f"https://{host}:8080/v1")
    target_config.write(target)
    assert providers.load_targets(target_config.path) == {NAME: target}


@pytest.mark.parametrize("changes", [
    {"model": " model"}, {"request_timeout": True}, {"start_timeout": 601},
    {"api_key": "key\r\nX-Injected: synthetic"}, {"extra": "value"},
    {"activation": {"kind": "local", "service": "other.service"}},
    {"activation": {"kind": "wol", "mac": "ff:ff:ff:ff:ff:ff", "broadcast": "127.0.0.1"}},
])
def test_rejects_invalid_operator_fields(providers, target_config, changes):
    target_config.write(local_target(**changes))
    with pytest.raises(providers.AIError) as error:
        providers.load_targets(target_config.path)
    assert error.value.status == 503


@pytest.mark.parametrize("data", [b'{"targets":{},"targets":{}}', b'\xff', b' ' * 65537])
def test_rejects_invalid_target_file(providers, target_config, data):
    target_config.path.write_bytes(data)
    with pytest.raises(providers.AIError) as error:
        providers.load_targets(target_config.path)
    assert error.value.status == 503


def test_browser_can_select_a_target_without_receiving_operator_credentials(api, target_config):
    target_config.configure(local_target())
    api("GET", SETTINGS + "/targets", status=403)
    assert api("GET", SETTINGS + "/targets", who=ADMIN).json == {
        "targets": [{"id": NAME, "provider": "local", "model": MODEL, "activation": "always"}]
    }
    visible = api("GET", PROFILES).json
    assert len(visible["profiles"][0].pop("revision")) == 64
    assert visible == {
        "profiles": [{"id": "shared", "label": "Synthetic profile", "provider": "local",
                      "indices": SELECTION["indices"]}]
    }
    create_session(api)
    injected = profile(provider="local", target=NAME, endpoint=ENDPOINT, api_key=KEY)
    response = api("PUT", SETTINGS, who=ADMIN, status=400,
                   json={"enabled": True, "profiles": [injected]})
    assert response.json == {"error": "Invalid AI profile fields"}
    target_config.write(local_target(endpoint="invalid"))
    assert api("GET", SETTINGS + "/targets", who=ADMIN, status=503).json == {
        "error": "AI target configuration unavailable."
    }


@pytest.mark.parametrize(("http_status", "model", "content", "ready"), [
    (200, MODEL, " OK\n", True),
    (200, "wrong-model", "OK", False),
    (200, MODEL, "unrelated answer", False),
    (200, MODEL, "", False),
    (307, MODEL, "OK", False),
])
def test_probe_sends_one_direct_completion_and_verifies_reply(
    providers, monkeypatch, http_status, model, content, ready
):
    proxy = "http://127.0.0.1:3128"
    for variable in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(variable, proxy)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    body = json.dumps({"model": model, "choices": [
        {"message": {"role": "assistant", "content": content}}
    ]}).encode()
    response = io.BytesIO(
        f"HTTP/1.1 {http_status} Synthetic\r\nContent-Length: {len(body)}\r\n"
        "Location: http://127.0.0.1:9090/v1/chat/completions\r\n\r\n".encode() + body
    )
    socket_factory = MagicMock()
    connection = socket_factory.return_value.__enter__.return_value

    def read(buffer, size):
        data = response.read(size)
        buffer[:len(data)] = data
        return len(data)

    connection.recv_into.side_effect = read
    monkeypatch.setattr(providers.socket, "socket", socket_factory)
    assert providers.probe(local_target(), timeout=2) is ready
    socket_factory.assert_called_once_with(providers.socket.AF_INET, providers.socket.SOCK_STREAM)
    connection.connect.assert_called_once_with(("127.0.0.1", 8080))
    connection.sendall.assert_called_once()
    headers, request = connection.sendall.call_args.args[0].split(b"\r\n\r\n")
    assert headers.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
    assert f"Authorization: Bearer {KEY}".encode() in headers.splitlines()
    assert json.loads(request) == {
        "model": MODEL, "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 16, "stream": False,
    }


def test_explicit_and_concurrent_starts_share_one_probe(
    api, providers, target_config, startup, monkeypatch
):
    entered, release = Event(), Event()

    def inference(*args, **kwargs):
        entered.set()
        return release.wait(WAIT)

    probe = Mock(side_effect=inference)
    activation = Mock()
    monkeypatch.setattr(providers, "probe", probe)
    monkeypatch.setattr(providers, "activate", activation)
    target_config.configure(local_target())
    first, second = create_session(api), create_session(api)
    api("GET", PROFILES)
    assert api("GET", first).json["state"] == "idle"
    probe.assert_not_called()
    activation.assert_not_called()

    barrier = Barrier(3, timeout=WAIT)

    def start(path):
        barrier.wait()
        return api("POST", path + "/start").json["state"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        requests = [pool.submit(start, path) for path in (first, first, second)]
        try:
            assert entered.wait(WAIT)
            assert [request.result(timeout=WAIT) for request in requests] == ["checking"] * 3
        finally:
            release.set()
            assert startup.completed.wait(WAIT)
    for path in (first, second):
        assert api("GET", path).json["state"] == "ready"
        assert api("POST", path + "/cancel").json["state"] == "stopped"
    probe.assert_called_once()
    activation.assert_not_called()


@pytest.mark.parametrize("kind", ["wol", "local"])
@pytest.mark.parametrize("already_running", [False, True])
def test_activation_is_explicit_and_never_stops_the_target(
    api, providers, target_config, startup, monkeypatch, kind, already_running
):
    mac = "02:00:00:00:00:01"
    broadcast = str(ipaddress.IPv4Address((10 << 24) + 255))
    activation = (
        {"kind": kind, "mac": mac, "broadcast": broadcast}
        if kind == "wol" else {"kind": kind, "service": "ai-synthetic.service"}
    )
    socket_factory, run = MagicMock(), Mock()
    monkeypatch.setattr(providers.socket, "socket", socket_factory)
    monkeypatch.setattr(providers.subprocess, "run", run)
    probe = Mock(side_effect=[already_running, True])
    monkeypatch.setattr(providers, "probe", probe)
    target_config.configure(local_target(activation=activation))
    session = create_session(api)
    probe.assert_not_called()
    socket_factory.assert_not_called()
    run.assert_not_called()
    api("POST", session + "/start")
    assert startup.completed.wait(WAIT)
    assert api("GET", session).json["state"] == "ready"
    assert api("POST", session + "/cancel").json["state"] == "stopped"
    assert probe.call_count == (1 if already_running else 2)
    if kind == "wol" and not already_running:
        socket_factory.assert_called_once_with(providers.socket.AF_INET, providers.socket.SOCK_DGRAM)
        sender = socket_factory.return_value.__enter__.return_value
        sender.setsockopt.assert_called_once_with(providers.socket.SOL_SOCKET, providers.socket.SO_BROADCAST, 1)
        sender.sendto.assert_called_once_with(
            b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16, (broadcast, 9)
        )
    else:
        socket_factory.assert_not_called()
    if kind == "local" and not already_running:
        run.assert_called_once_with(
            ["/usr/bin/systemctl", "--user", "start", activation["service"]],
            check=True, timeout=ANY, stdin=providers.subprocess.DEVNULL,
            stdout=providers.subprocess.DEVNULL, stderr=providers.subprocess.DEVNULL,
        )
        assert 0 < run.call_args.kwargs["timeout"] <= 10
    else:
        run.assert_not_called()


@pytest.mark.parametrize("change", ["cancel", "permission", "target", "startup-timeout", "idle"])
def test_startup_rechecks_state_before_publishing_readiness(
    api, backend_module, providers, target_config, startup, monkeypatch, change
):
    import ai_runtime
    import ai_sessions

    entered, release = Event(), Event()
    clock = SimpleNamespace(now=100)
    for module in (ai_runtime, ai_sessions):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def probe(*args, **kwargs):
        entered.set()
        return release.wait(WAIT)

    monkeypatch.setattr(providers, "probe", probe)
    target = local_target()
    target_config.configure(target)
    session = create_session(api)
    original_policy = backend_module.read_access_config()
    try:
        assert api("POST", session + "/start").json["state"] == "checking"
        assert entered.wait(WAIT)
        if change == "cancel":
            assert api("POST", session + "/cancel").json["state"] == "stopped"
        elif change == "permission":
            revoke_read(backend_module)
            api("GET", session, status=403)
        elif change == "target":
            target_config.write({**target, "model": "replacement-model"})
            api("GET", session, status=409)
        elif change == "startup-timeout":
            clock.now += target["start_timeout"]
            assert api("GET", session).json["state"] == "failed"
    finally:
        release.set()
        assert startup.completed.wait(WAIT)

    assert startup.runtime.starts == {}
    if change == "permission":
        backend_module.save_access_config(original_policy)
    elif change == "target":
        target_config.write(target)
    if change == "idle":
        clock.now += 59
        assert api("GET", session).json["state"] == "ready"
        clock.now += 1
        api("GET", session, status=404)
    else:
        expected = "stopped" if change == "cancel" else "failed"
        assert api("GET", session).json["state"] == expected


def test_stale_selection_cannot_start_a_different_target(api, target_config, providers, monkeypatch):
    activate = Mock()
    monkeypatch.setattr(providers, "activate", activate)
    api("PUT", SETTINGS, who=ADMIN, json={"enabled": True, "profiles": [profile()]})
    assert api("GET", PROFILES).json["profiles"][0]["provider"] == "mock"
    target_config.configure(local_target())
    api("POST", SESSIONS, json=SELECTION, status=409)
    revision = api("GET", PROFILES).json["profiles"][0]["revision"]
    target_config.write(local_target(model="changed"))
    api("POST", SESSIONS, json={**SELECTION, "revision": revision}, status=409)
    create_session(api)
    activate.assert_not_called()


@pytest.mark.parametrize("old_result", [True, False])
def test_restart_after_cancellation_gets_a_new_deadline(
    api, providers, target_config, startup, monkeypatch, old_result
):
    import ai_runtime
    import ai_sessions

    now = SimpleNamespace(value=100)
    for module in (ai_runtime, ai_sessions):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now.value))
    entered, finish, restarted = Event(), Event(), Event()
    budgets = []

    def probe(target, *, timeout):
        budgets.append(timeout)
        if len(budgets) == 1:
            entered.set()
            finish.wait(WAIT)
            return old_result
        restarted.set()
        now.value += 0.2
        return True

    monkeypatch.setattr(providers, "probe", probe)
    target_config.configure(local_target(start_timeout=5))
    first, second = create_session(api), create_session(api)
    try:
        api("POST", first + "/start")
        assert entered.wait(WAIT)
        previous = startup.runtime.starts[NAME]
        now.value += 4.9 if old_result else 0.1
        api("POST", first + "/cancel")
        api("POST", second + "/start")
        assert previous.superseded.is_set()
        now.value += 0.2 if old_result else 3.9
        finish.set()
        # The simulated monotonic clock cannot detect a real one-second
        # retry sleep. Observe the next probe with a separate real timer.
        assert restarted.wait(timeout=0.75)
    finally:
        finish.set()
        assert startup.completed.wait(WAIT)
    assert budgets == pytest.approx([5, 4.8 if old_result else 1.1])
    assert api("GET", second).json["state"] == "ready"


def test_activation_only_gets_remaining_startup_time(api, providers, target_config, startup, monkeypatch):
    import ai_runtime
    import ai_sessions

    now = SimpleNamespace(value=100)
    for module in (ai_runtime, ai_sessions):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now.value))

    def probe(target, *, timeout):
        now.value += 2
        return now.value > 102

    command = Mock()
    monkeypatch.setattr(providers, "probe", probe)
    monkeypatch.setattr(providers.subprocess, "run", command)
    target_config.configure(local_target(start_timeout=5, activation={"kind": "local", "service": "ai-test.service"}))
    session = create_session(api)
    api("POST", session + "/start")
    assert startup.completed.wait(WAIT)
    assert command.call_args.kwargs["timeout"] == 3
    assert api("GET", session).json["state"] == "ready"


def test_replaced_timeout_preserves_failure_for_full_idle_period(
    api, providers, target_config, startup, monkeypatch
):
    import ai_runtime
    import ai_sessions

    now = SimpleNamespace(value=100)
    for module in (ai_runtime, ai_sessions):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now.value))
    entered, finish = Event(), Event()

    def probe(target, *, timeout):
        entered.set()
        return finish.wait(WAIT)

    target_config.configure(local_target(start_timeout=60, request_timeout=60))
    monkeypatch.setattr(providers, "probe", probe)
    first = create_session(api)
    try:
        api("POST", first + "/start")
        assert entered.wait(WAIT)
        now.value += 60
        second = create_session(api)
        api("POST", second + "/start")
        assert api("GET", first).json["state"] == "failed"
    finally:
        finish.set()
        assert startup.completed.wait(WAIT)
    assert api("GET", second).json["state"] == "ready"
    now.value += 59
    assert api("GET", first).json["state"] == "failed"
    now.value += 1
    api("GET", first, status=404)
