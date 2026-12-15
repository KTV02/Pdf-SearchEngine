import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


ADMIN = "admin@example.com"
READER = "reader@example.com"
WRITER = "writer@example.com"
ORIGIN = "http://localhost:5050"
SETTINGS = "/admin/ai"
PROFILES = "/ai/profiles"
SESSIONS = "/ai/sessions"
DISABLED = {"enabled": False, "profiles": []}
SELECTION = {"profile_id": "shared", "indices": ["test_index"]}


def profile(**changes):
    return {
        "id": "shared",
        "label": "Synthetic profile",
        "provider": "mock",
        "indices": ["test_index", "example_index"],
        "idle_seconds": 60,
        **changes,
    }


@pytest.fixture
def api(backend_module):
    def request(method, path, *, who=READER, status=200, headers=None, **kwargs):
        identity = {"Tailscale-User-Login": who} if who else {}
        response = backend_module.app.test_client().open(
            path, method=method, headers={**identity, **(headers or {})}, **kwargs
        )
        assert response.status_code == status, response.get_data(as_text=True)
        assert response.cache_control.no_store
        return response

    return request


@pytest.fixture
def configured(api, provider):
    config = {
        "enabled": True,
        "profiles": [profile(), profile(id="restricted", indices=["second_index"])],
    }
    assert api("PUT", SETTINGS, who=ADMIN, json=config).json == config
    return config


@pytest.fixture
def session(api, configured, clock):
    created = api("POST", SESSIONS, status=201, json=SELECTION).json
    assert created == {"id": created["id"], "state": "idle", **SELECTION}
    return f"{SESSIONS}/{created['id']}"


@pytest.fixture
def provider(backend_module, monkeypatch):
    from ai_sessions import MockProvider

    probe = Mock(wraps=MockProvider.probe)
    monkeypatch.setattr(MockProvider, "probe", probe)
    return probe


@pytest.fixture
def clock(backend_module, monkeypatch):
    import ai_sessions

    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(ai_sessions, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def test_default_is_off(api, provider):
    assert api("GET", SETTINGS, who=ADMIN).json == DISABLED
    assert api("GET", PROFILES).json == {"profiles": []}
    api("POST", SESSIONS, json=SELECTION, status=409)
    api("GET", PROFILES, who=None, status=403)
    provider.assert_not_called()


def test_settings_are_admin_only(api, configured):
    assert api("GET", SETTINGS, who=ADMIN).json == configured
    api("GET", SETTINGS, status=403)
    api("PUT", SETTINGS, json=DISABLED, status=403)
    assert api("GET", SETTINGS, who=ADMIN).json == configured


@pytest.mark.parametrize("invalid", [
    {"enabled": 1, "profiles": []},
    {"enabled": True, "profiles": {}},
    {"enabled": True, "profiles": [], "extra": False},
    *({"enabled": True, "profiles": [profile(**changes)]} for changes in [
        {"id": "Invalid/id"}, {"label": " "}, {"provider": "other"},
        {"url": "https://provider.invalid"}, {"indices": []},
        {"indices": ["test_index", "test_index"]}, {"indices": ["unknown_index"]},
        {"idle_seconds": True}, {"idle_seconds": 59}, {"idle_seconds": 3601},
    ]),
    {"enabled": True, "profiles": [profile(), profile()]},
])
def test_invalid_settings_preserve_previous_config(api, session, configured, invalid):
    api("PUT", SETTINGS, who=ADMIN, json=invalid, status=400)
    assert api("GET", SETTINGS, who=ADMIN).json == configured
    assert api("GET", session).json["state"] == "idle"


def test_profiles_and_session_scope_use_shared_read_access(api, configured):
    expected = {
        "id": "shared",
        "label": "Synthetic profile",
        "provider": "mock",
        "indices": ["test_index"],
    }
    assert api("GET", PROFILES).json == {"profiles": [expected]}
    assert api("GET", PROFILES, who=WRITER).json == {"profiles": [expected]}
    assert api("GET", PROFILES, who=ADMIN).json["profiles"] == [
        {key: value for key, value in item.items() if key != "idle_seconds"}
        for item in configured["profiles"]
    ]
    api("POST", SESSIONS, json={**SELECTION, "indices": ["test_index", "example_index"]}, status=403)
    api("POST", SESSIONS, json={"profile_id": "restricted", "indices": ["second_index"]}, status=403)
    api("POST", SESSIONS, who=ADMIN, json={**SELECTION, "indices": ["second_index"]}, status=403)


def test_session_is_bound_to_owner_even_for_an_admin(api, session, provider):
    for who in (WRITER, ADMIN):
        api("GET", session, who=who, status=404)
        api("POST", f"{session}/start", who=who, status=404)
        api("POST", f"{session}/cancel", who=who, status=404)
    assert api("GET", session, who=" Reader@Example.COM ").json["state"] == "idle"
    provider.assert_not_called()


def test_session_access_is_rechecked_after_permission_revocation(api, session, provider, backend_module):
    config = backend_module.load_access_config()
    config["users"][READER]["read"] = []
    backend_module.save_access_config(config)
    assert api("GET", PROFILES).json == {"profiles": []}
    api("GET", session, status=403)
    api("POST", f"{session}/start", status=403)
    api("POST", f"{session}/cancel", status=403)
    provider.assert_not_called()


@pytest.mark.parametrize("change", ["edit", "disable", "invalid-file"])
def test_config_changes_invalidate_existing_sessions(api, session, configured, backend_module, change):
    assert api("POST", f"{session}/start").json["state"] == "ready"
    if change == "invalid-file":
        Path(backend_module.ACCESS_CONFIG_PATH).with_name("ai_config.json").write_text(
            '{"enabled":true,"enabled":false,"profiles":[]}', encoding="utf-8"
        )
    else:
        updated = (
            {**configured, "profiles": [profile(label="Edited profile")]}
            if change == "edit" else {**configured, "enabled": False}
        )
        api("PUT", SETTINGS, who=ADMIN, json=updated)
    api("GET", session, status=404)
    api("POST", f"{session}/start", status=404)
    if change == "edit":
        assert api("GET", PROFILES).json["profiles"][0]["label"] == "Edited profile"
        api("POST", SESSIONS, json=SELECTION, status=201)
    else:
        assert api("GET", PROFILES).json == {"profiles": []}
        api("POST", SESSIONS, json=SELECTION, status=409)


def test_restart_loads_config_without_restoring_sessions(backend_module, configured, session):
    from ai_sessions import AIError, Sessions

    path = Path(backend_module.ACCESS_CONFIG_PATH).with_name("ai_config.json")
    assert json.loads(path.read_text(encoding="utf-8")) == configured
    restarted = Sessions(path)
    assert restarted.config() == configured
    with pytest.raises(AIError) as error:
        restarted.get(("tailscale", READER), session.rsplit("/", 1)[-1], ["test_index"])
    assert error.value.status == 404


@pytest.mark.parametrize(("payload", "status"), [
    ({"json": {**SELECTION, "extra": 1}}, 400),
    ({"json": {**SELECTION, "indices": []}}, 400),
    ({"json": {**SELECTION, "indices": "test_index"}}, 400),
    ({"json": {**SELECTION, "profile_id": "unknown"}}, 404),
    ({"data": "{}", "content_type": "text/plain"}, 400),
    ({"data": "{", "content_type": "application/json"}, 400),
    ({"data": '{"profile_id":"shared","profile_id":"shared","indices":["test_index"]}',
      "content_type": "application/json"}, 400),
    ({"data": " " * 65537, "content_type": "application/json"}, 413),
    ({"content_type": "application/json"}, 413),
])
def test_create_rejects_bad_requests(api, configured, provider, payload, status):
    api("POST", SESSIONS, status=status, **payload)
    provider.assert_not_called()


def test_failed_settings_write_preserves_previous_config(api, session, configured, monkeypatch):
    import ai_sessions

    def fail_replace(source, target):
        raise OSError("synthetic write failure")

    with monkeypatch.context() as patch:
        patch.setattr(ai_sessions.os, "replace", fail_replace)
        response = api("PUT", SETTINGS, who=ADMIN, json=DISABLED, status=409)
    assert response.json == {"error": "AI configuration could not be saved"}
    assert api("GET", SETTINGS, who=ADMIN).json == configured
    assert api("GET", session).json["state"] == "idle"


def test_only_explicit_start_probes_and_stop_is_final(api, session, provider):
    api("GET", PROFILES)
    assert api("GET", session).json["state"] == "idle"
    provider.assert_not_called()
    assert api("POST", f"{session}/start").json["state"] == "ready"
    assert api("POST", f"{session}/cancel").json["state"] == "stopped"
    assert api("GET", session).json["state"] == "stopped"
    api("POST", f"{session}/start", status=409)
    provider.assert_called_once_with()


def test_concurrent_starts_probe_once(api, session, provider):
    start = Barrier(4, timeout=5)
    entered_probe, release_probe = Event(), Event()

    def probe():
        entered_probe.set()
        return release_probe.wait(timeout=5)

    def request_start():
        start.wait()
        return api("POST", f"{session}/start").json

    provider.side_effect = probe
    with ThreadPoolExecutor(max_workers=4) as executor:
        requests = [executor.submit(request_start) for _ in range(4)]
        try:
            assert entered_probe.wait(timeout=5)
            assert not wait(requests, timeout=0.1, return_when=FIRST_COMPLETED).done
        finally:
            release_probe.set()
        assert [request.result()["state"] for request in requests] == ["ready"] * 4
    provider.assert_called_once_with()


@pytest.mark.parametrize("failure", [False, RuntimeError("synthetic probe exception")])
def test_failed_probe_leaves_session_idle_and_can_retry(api, session, provider, failure):
    provider.side_effect = [failure, True]
    response = api("POST", f"{session}/start", status=409)
    assert response.json == {"error": "AI provider is unavailable"}
    assert api("GET", session).json["state"] == "idle"
    assert api("POST", f"{session}/start").json["state"] == "ready"
    assert provider.call_count == 2


@pytest.mark.parametrize("started", [False, True])
def test_polling_does_not_extend_idle_timeout(api, session, clock, started):
    if started:
        clock.now += 30
        assert api("POST", f"{session}/start").json["state"] == "ready"
    clock.now += 59
    assert api("GET", session).json["state"] == ("ready" if started else "idle")
    clock.now += 1
    api("GET", session, status=404)


def test_absolute_lifetime_caps_a_recently_started_session(api, session, clock, monkeypatch):
    import ai_sessions

    monkeypatch.setattr(ai_sessions, "SESSION_TTL_SECONDS", 90)
    clock.now += 50
    api("POST", f"{session}/start")
    clock.now += 39
    api("GET", session)
    clock.now += 1
    api("GET", session, status=404)


def test_owner_and_global_limits_release_slots(api, session, clock, monkeypatch):
    import ai_sessions

    monkeypatch.setattr(ai_sessions, "MAX_SESSIONS", 2)
    monkeypatch.setattr(ai_sessions, "MAX_SESSIONS_PER_OWNER", 1)
    api("POST", SESSIONS, json=SELECTION, status=429)
    api("POST", SESSIONS, who=WRITER, json=SELECTION, status=201)
    api("POST", SESSIONS, who=ADMIN, json=SELECTION, status=429)
    api("POST", f"{session}/cancel")
    api("POST", SESSIONS, who=ADMIN, json=SELECTION, status=201)
    api("POST", SESSIONS, json=SELECTION, status=429)
    clock.now += 60
    api("POST", SESSIONS, json=SELECTION, status=201)


def test_browser_origin_enforced_on_assistant_routes(api, session, provider):
    foreign = {"Origin": "https://foreign.invalid"}
    for method, path, kwargs in [
        ("GET", PROFILES, {}),
        ("GET", session, {}),
        ("POST", f"{session}/start", {}),
        ("POST", f"{session}/cancel", {}),
        ("PUT", SETTINGS, {"who": ADMIN, "json": DISABLED}),
    ]:
        response = api(method, path, headers=foreign, status=403, **kwargs)
        assert "Access-Control-Allow-Origin" not in response.headers
    api("POST", f"{session}/start", headers={"Sec-Fetch-Site": "cross-site"}, status=403)
    assert api("GET", session).json["state"] == "idle"
    provider.assert_not_called()
    response = api("POST", f"{session}/start", headers={"Origin": ORIGIN})
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert response.json["state"] == "ready"


def test_admin_revoked_during_body_read(api, backend_module, monkeypatch):
    import ai_api

    parse = ai_api.body

    def revoke(fields):
        data = parse(fields)
        policy = backend_module.read_access_config()
        policy["users"][ADMIN]["admin"] = False
        backend_module.save_access_config(policy)
        return data

    monkeypatch.setattr(ai_api, "body", revoke)
    api("PUT", SETTINGS, who=ADMIN, json={"enabled": True, "profiles": [profile()]}, status=403)
    assert backend_module.ai_sessions.config() == DISABLED


def test_recheck_read_permission_after_waiting_for_session(api, session, provider, backend_module, monkeypatch):
    store = backend_module.ai_sessions
    waiting = Event()
    transaction = store.transaction

    def enter():
        waiting.set()
        return transaction()

    monkeypatch.setattr(store, "transaction", enter)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction():
            start = pool.submit(api, "POST", session + "/start", status=403)
            assert waiting.wait(timeout=5)
            policy = backend_module.read_access_config()
            policy["users"][READER]["read"] = []
            response = backend_module.app.test_client().put(
                "/admin/access-config", headers={"Tailscale-User-Login": ADMIN}, json=policy
            )
            assert response.status_code == 200
        start.result(timeout=5)
    provider.assert_not_called()


def test_unmatched_assistant_paths_remain_private(api, session, backend_module, monkeypatch):
    activity = Mock()
    monkeypatch.setattr(backend_module, "log_request_client_activity", activity)
    api("DELETE", session, status=405)
    api("GET", session + "/start", status=404)
    api("GET", "/admin/ai/unknown", status=404)
    activity.assert_not_called()


@pytest.mark.parametrize("target", [
    "/ai/sessions/example", "/ai%2fsessions/example", "/%61i%2Fsessions/example",
    "%61i%2fsessions/example", "ai/sessions/example",
    "/admin%2Fai/settings", "http://localhost/worker%2Fai/claim",
])
def test_access_log_excludes_encoded_assistant_paths(backend_module, target):
    record = Mock()
    record.getMessage.return_value = f'client - "GET {target} HTTP/1.1" 200 -'
    access_filter = backend_module.NoisyWerkzeugEndpointFilter()
    assert not access_filter.filter(record)
    record.getMessage.return_value = 'client - "GET /indices HTTP/1.1" 200 -'
    assert access_filter.filter(record)


def test_transient_config_error_blocks_access_without_erasing_sessions(api, session, monkeypatch):
    api("POST", session + "/start")
    original = Path.open

    def unavailable(path, *args, **kwargs):
        if path.name == "ai_config.json":
            raise OSError("synthetic failure")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", unavailable)
        api("GET", PROFILES, status=503)
        api("GET", session, status=503)
        api("PUT", SETTINGS, who=ADMIN, json=DISABLED, status=503)
    assert api("GET", session).json["state"] == "ready"
