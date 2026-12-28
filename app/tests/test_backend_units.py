import io
import logging
import shutil
import subprocess
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


BYPASS_HEADERS = {"X-Test-Bypass": "unit-test-bypass-token-0123456789abcdef"}


def write_blank_pdf(path):
    from pypdf import PdfWriter

    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    with path.open("wb") as f:
        writer.write(f)


def write_text_pdf(path, text):
    from reportlab.pdfgen import canvas

    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 720, text)
    pdf.save()


def write_pdf_without_pages(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj\n"
        b"<< /Type /Catalog >>\n"
        b"endobj\n"
        b"xref\n"
        b"0 2\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"trailer\n"
        b"<< /Size 2 /Root 1 0 R >>\n"
        b"startxref\n"
        b"45\n"
        b"%%EOF\n"
    )


class FakeResponse:
    def __init__(self, status_code=200, json_payload=None, content=b""):
        self.headers = {}
        self.status_code = status_code
        self._json_payload = json_payload if json_payload is not None else {}
        self.content = content
        self.text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)

    def json(self):
        return self._json_payload

    def iter_content(self, chunk_size=1024):
        yield self.content

    def close(self):
        return None


def test_extract_years_from_title_returns_full_years(backend_module):
    years = backend_module.extract_years_from_title("rechnung_2024_scan.23.pdf")

    assert 2024 in years
    assert 2023 in years
    assert 20 not in years


@pytest.mark.parametrize("index_name", ["../bad", "bad/name", "bad.name", "", None])
def test_validate_index_name_rejects_unsafe_values(backend_module, index_name):
    with pytest.raises(ValueError):
        backend_module.validate_index_name(index_name)


def test_resolve_index_pdf_path_accepts_authorized_index_file(backend_module):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_blank_pdf(pdf_path)

    with backend_module.app.test_request_context(headers=BYPASS_HEADERS):
        resolved_path, index_name = backend_module.resolve_index_pdf_path(str(pdf_path))

    assert resolved_path == str(pdf_path)
    assert index_name == "test_index"


def test_resolve_index_pdf_path_rejects_path_outside_pdf_root(backend_module, tmp_path):
    outside_pdf = tmp_path / "outside.pdf"
    write_blank_pdf(outside_pdf)

    with backend_module.app.test_request_context(headers=BYPASS_HEADERS):
        with pytest.raises(PermissionError):
            backend_module.resolve_index_pdf_path(str(outside_pdf))


def test_tailscale_reader_only_sees_configured_indices(backend_module):
    client = backend_module.app.test_client()

    response = client.get(
        "/indices",
        headers={"Tailscale-User-Login": "reader@example.com"},
    )

    assert response.status_code == 200
    assert response.json["available_indices"] == ["test_index"]
    assert response.json["current_user"]["login"] == "reader@example.com"
    assert response.json["current_user"]["is_admin"] is False


def test_tailscale_reader_cannot_queue_write_task(backend_module):
    client = backend_module.app.test_client()

    response = client.post(
        "/process-tmp",
        json={"index_name": "test_index"},
        headers={"Tailscale-User-Login": "reader@example.com"},
    )

    assert response.status_code == 403
    assert "Access denied" in response.json["error"]


def test_repeated_task_status_requests_log_client_once(backend_module, caplog):
    backend_module.task_status["task-1"] = {
        "status": "processing",
        "index_name": "test_index",
    }
    caplog.set_level(logging.INFO, logger=backend_module.logger.name)
    client = backend_module.app.test_client()

    for _ in range(2):
        response = client.get(
            "/task-status/task-1",
            headers={"Tailscale-User-Login": "writer@example.com"},
        )
        assert response.status_code == 200

    messages = [record.getMessage() for record in caplog.records]
    connected_messages = [
        message
        for message in messages
        if message.startswith("Client connected:")
    ]
    assert connected_messages == [
        "Client connected: Tailscale user writer@example.com (127.0.0.1) via GET /task-status/task-1"
    ]
    assert not any("Testunit detected" in message for message in messages)


def test_tailscale_writer_can_queue_write_task(backend_module, monkeypatch):
    queued = []

    class FakeQueue:
        def enqueue(self, index_name, task_func, *args, **kwargs):
            queued.append((index_name, task_func, args, kwargs))

    monkeypatch.setattr(backend_module, "task_queue", FakeQueue())
    client = backend_module.app.test_client()

    response = client.post(
        "/process-tmp",
        json={"index_name": "test_index"},
        headers={"Tailscale-User-Login": "writer@example.com"},
    )

    assert response.status_code == 202
    assert response.json["task_id"]
    assert queued
    assert queued[0][0] == "test_index"


def test_non_admin_cannot_fetch_access_config(backend_module):
    client = backend_module.app.test_client()

    response = client.get(
        "/admin/access-config",
        headers={"Tailscale-User-Login": "reader@example.com"},
    )

    assert response.status_code == 403


def test_env_admin_tailscale_user_can_fetch_access_config(backend_module):
    client = backend_module.app.test_client()

    response = client.get(
        "/admin/access-config",
        headers={"Tailscale-User-Login": "env-admin@example.com"},
    )

    assert response.status_code == 200
    assert "config" in response.json


def test_admin_can_save_access_config(backend_module):
    client = backend_module.app.test_client()
    payload = {
        "config": {
            "indices": ["test_index", "example_index"],
            "users": {
                "person@example.com": {
                    "admin": False,
                    "read": ["example_index"],
                    "write": []
                }
            }
        }
    }

    response = client.put(
        "/admin/access-config",
        json=payload,
        headers={"Tailscale-User-Login": "admin@example.com"},
    )

    assert response.status_code == 200
    assert response.json["config"]["users"]["person@example.com"]["read"] == ["example_index"]


def test_admin_can_create_new_index(backend_module):
    client = backend_module.app.test_client()

    response = client.post(
        "/admin/indices",
        json={"index_name": "new_index"},
        headers={"Tailscale-User-Login": "admin@example.com"},
    )

    assert response.status_code == 201
    assert "new_index" in response.json["config"]["indices"]
    assert (Path(backend_module.INDEX_FOLDER) / "new_index").exists()
    assert (Path(backend_module.PDF_FOLDER) / "new_index").exists()


def test_index_config_defaults_to_standalone(backend_module):
    client = backend_module.app.test_client()

    response = client.get(
        "/index-config",
        query_string={"index_name": "test_index"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.json["mode"] == "standalone"
    assert response.json["capabilities"]["uploads_enabled"] is True
    assert response.json["capabilities"]["cloud_sync_enabled"] is False


def test_admin_can_convert_index_to_hybrid_with_cloud_folder(backend_module, tmp_path, monkeypatch):
    cloud_root = tmp_path / "cloud-drive"
    cloud_root.mkdir()
    queued = []

    class FakeQueue:
        def enqueue(self, index_name, task_func, *args, **kwargs):
            queued.append((index_name, task_func, args, kwargs))

    monkeypatch.setattr(backend_module, "task_queue", FakeQueue())
    client = backend_module.app.test_client()

    response = client.put(
        "/index-config",
        json={
            "index_name": "test_index",
            "index_config": {
                "mode": "hybrid",
                "cloud": {
                    "root_path": str(cloud_root),
                    "display_root_name": "drive",
                    "sync_interval_seconds": 60,
                    "sync_enabled": True,
                    "delete_standalone_duplicates": True,
                },
            },
        },
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.json["index_config"]["mode"] == "hybrid"
    assert response.json["index_config"]["capabilities"]["uploads_enabled"] is True
    assert response.json["index_config"]["capabilities"]["cloud_sync_enabled"] is True
    assert queued
    assert queued[0][1] is backend_module.run_cloud_sync_task


def test_admin_can_view_cloud_providers(backend_module):
    client = backend_module.app.test_client()

    response = client.get("/cloud-providers", headers=BYPASS_HEADERS)

    assert response.status_code == 200
    providers = {provider["id"]: provider for provider in response.json["providers"]}
    assert providers["mounted_folder"]["configured"] is True
    assert providers["onedrive"]["configured"] is False
    assert providers["onedrive"]["requires_login"] is True
    assert response.json["provider_settings"]["onedrive"]["configured"] is False
    assert response.json["connections"] == []


def test_admin_can_save_cloud_provider_registration(backend_module):
    client = backend_module.app.test_client()

    response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "onedrive",
            "settings": {
                "client_id": "client-id-from-ui",
                "tenant": "common",
                "scopes": "offline_access User.Read Files.ReadWrite",
                "request_timeout_seconds": 30,
            },
        },
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.json["provider_settings"]["onedrive"]["client_id"] == "client-id-from-ui"
    assert response.json["provider_settings"]["onedrive"]["configured"] is True
    assert Path(backend_module.CLOUD_PROVIDER_CONFIG_PATH).exists()

    providers_response = client.get("/cloud-providers", headers=BYPASS_HEADERS)
    providers = {provider["id"]: provider for provider in providers_response.json["providers"]}
    assert providers["onedrive"]["configured"] is True


def test_admin_can_start_onedrive_device_login_from_ui_saved_registration(backend_module, monkeypatch):
    client = backend_module.app.test_client()
    save_response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "onedrive",
            "settings": {
                "client_id": "client-id-from-ui",
                "tenant": "common",
                "scopes": "offline_access User.Read Files.ReadWrite",
                "request_timeout_seconds": 30,
            },
        },
        headers=BYPASS_HEADERS,
    )
    assert save_response.status_code == 200

    def fake_post(url, data=None, timeout=None):
        assert url.endswith("/oauth2/v2.0/devicecode")
        assert data["client_id"] == "client-id-from-ui"
        assert timeout == 30
        return FakeResponse(json_payload={
            "device_code": "device-code",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://microsoft.com/devicelogin",
            "verification_uri_complete": "https://microsoft.com/devicelogin?code=ABCD-EFGH",
            "message": "Use code ABCD-EFGH",
            "expires_in": 900,
            "interval": 5,
        })

    started_threads = []
    monkeypatch.setattr(backend_module.requests, "post", fake_post)
    monkeypatch.setattr(backend_module, "start_cloud_auth_polling_thread", lambda connection_id: started_threads.append(connection_id))

    response = client.post(
        "/cloud-connections/start",
        json={"provider": "onedrive", "display_name": "Family OneDrive"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 202
    connection = response.json["connection"]
    assert connection["provider"] == "onedrive"
    assert connection["status"] == "pending"
    assert connection["user_code"] == "ABCD-EFGH"
    assert started_threads == [connection["id"]]
    assert backend_module.cloud_auth_sessions[connection["id"]]["device_code"] == "device-code"


def test_non_admin_writer_can_create_own_index(backend_module):
    client = backend_module.app.test_client()

    response = client.post(
        "/admin/indices",
        json={"index_name": "writer_index"},
        headers={"Tailscale-User-Login": "writer@example.com"},
    )

    assert response.status_code == 201
    assert response.json["config"] is None
    assert "writer_index" in response.json["available_indices"]

    indices_response = client.get(
        "/indices",
        headers={"Tailscale-User-Login": "writer@example.com"},
    )
    assert "writer_index" in indices_response.json["available_indices"]
    assert "writer_index" in indices_response.json["current_user"]["writable_indices"]


def test_non_admin_reader_cannot_create_existing_index_without_write_access(backend_module):
    client = backend_module.app.test_client()

    response = client.post(
        "/admin/indices",
        json={"index_name": "example_index"},
        headers={"Tailscale-User-Login": "reader@example.com"},
    )

    assert response.status_code == 403


def test_non_admin_writer_can_view_providers_but_not_save_registration(backend_module):
    client = backend_module.app.test_client()

    providers_response = client.get(
        "/cloud-providers",
        headers={"Tailscale-User-Login": "writer@example.com"},
    )
    assert providers_response.status_code == 200
    assert providers_response.json["can_manage_provider_settings"] is False
    provider_ids = {provider["id"] for provider in providers_response.json["providers"]}
    assert {"onedrive", "google_drive", "dropbox"}.issubset(provider_ids)

    save_response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "onedrive",
            "settings": {
                "client_id": "client-id-from-user",
                "tenant": "common",
                "scopes": "offline_access User.Read Files.ReadWrite",
                "request_timeout_seconds": 30,
            },
        },
        headers={"Tailscale-User-Login": "writer@example.com"},
    )
    assert save_response.status_code == 403


def test_non_admin_reader_cannot_start_cloud_login_for_read_only_index(backend_module):
    client = backend_module.app.test_client()

    response = client.post(
        "/cloud-connections/start",
        json={"provider": "onedrive", "index_name": "test_index"},
        headers={"Tailscale-User-Login": "reader@example.com"},
    )

    assert response.status_code == 403


def test_non_admin_writer_can_start_onedrive_login_for_writable_index(backend_module, monkeypatch):
    client = backend_module.app.test_client()
    save_response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "onedrive",
            "settings": {
                "client_id": "client-id-from-ui",
                "tenant": "common",
                "scopes": "offline_access User.Read Files.ReadWrite",
                "request_timeout_seconds": 30,
            },
        },
        headers=BYPASS_HEADERS,
    )
    assert save_response.status_code == 200

    monkeypatch.setattr(
        backend_module.requests,
        "post",
        lambda *args, **kwargs: FakeResponse(json_payload={
            "device_code": "device-code",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://microsoft.com/devicelogin",
            "expires_in": 900,
            "interval": 5,
        }),
    )
    monkeypatch.setattr(backend_module, "start_cloud_auth_polling_thread", lambda connection_id: None)

    response = client.post(
        "/cloud-connections/start",
        json={"provider": "onedrive", "display_name": "My OneDrive", "index_name": "test_index"},
        headers={"Tailscale-User-Login": "writer@example.com"},
    )

    assert response.status_code == 202
    connection = response.json["connection"]
    assert connection["provider"] == "onedrive"
    assert backend_module.cloud_auth_sessions[connection["id"]]["owner"]["login"] == "writer@example.com"


def test_non_admin_writer_cannot_configure_mounted_host_folder(backend_module, tmp_path):
    mounted_root = tmp_path / "external_cloud"
    mounted_root.mkdir()
    client = backend_module.app.test_client()

    response = client.put(
        "/index-config",
        json={
            "index_name": "test_index",
            "index_config": {
                "mode": "cloud",
                "cloud": {
                    "provider": "mounted_folder",
                    "root_path": str(mounted_root),
                },
            },
        },
        headers={"Tailscale-User-Login": "writer@example.com"},
    )

    assert response.status_code == 403
    assert "mounted or synced host folder" in response.json["error"]


def test_admin_can_save_google_drive_and_dropbox_provider_registration(backend_module):
    client = backend_module.app.test_client()

    google_response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "google_drive",
            "settings": {
                "client_id": "google-client-id",
                "client_secret": "google-secret",
                "redirect_uri": "https://pdf.example.com/cloud-connections/callback/google_drive",
                "scopes": "https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/userinfo.email",
                "request_timeout_seconds": 30,
            },
        },
        headers=BYPASS_HEADERS,
    )
    assert google_response.status_code == 200
    assert google_response.json["provider_settings"]["google_drive"]["configured"] is True
    assert google_response.json["provider_settings"]["google_drive"]["client_secret_saved"] is True

    dropbox_response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "dropbox",
            "settings": {
                "app_key": "dropbox-app-key",
                "app_secret": "dropbox-secret",
                "redirect_uri": "https://pdf.example.com/cloud-connections/callback/dropbox",
                "scopes": "account_info.read files.metadata.read files.content.read files.content.write",
                "request_timeout_seconds": 30,
            },
        },
        headers=BYPASS_HEADERS,
    )
    assert dropbox_response.status_code == 200
    assert dropbox_response.json["provider_settings"]["dropbox"]["configured"] is True
    assert dropbox_response.json["provider_settings"]["dropbox"]["app_secret_saved"] is True


def test_google_drive_browser_login_callback_saves_connection(backend_module, monkeypatch):
    client = backend_module.app.test_client()
    response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "google_drive",
            "settings": {
                "client_id": "google-client-id",
                "redirect_uri": "https://pdf.example.com/cloud-connections/callback/google_drive",
                "scopes": "https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/userinfo.email",
                "request_timeout_seconds": 30,
            },
        },
        headers=BYPASS_HEADERS,
    )
    assert response.status_code == 200

    start_response = client.post(
        "/cloud-connections/start",
        json={"provider": "google_drive", "display_name": "Google", "index_name": "test_index"},
        headers={"Tailscale-User-Login": "writer@example.com"},
    )
    assert start_response.status_code == 202
    session = start_response.json["connection"]
    assert "accounts.google.com" in session["authorization_url"]

    def fake_post(url, data=None, timeout=None):
        assert url == backend_module.GOOGLE_OAUTH_TOKEN_URL
        assert data["client_id"] == "google-client-id"
        assert data["grant_type"] == "authorization_code"
        assert data["code_verifier"]
        return FakeResponse(json_payload={
            "access_token": "google-access-token",
            "refresh_token": "google-refresh-token",
            "expires_in": 3600,
            "scope": data.get("scope", ""),
        })

    def fake_get(url, headers=None, params=None, timeout=None):
        assert url == backend_module.GOOGLE_USERINFO_URL
        return FakeResponse(json_payload={
            "id": "google-user",
            "name": "Google User",
            "email": "google@example.com",
        })

    monkeypatch.setattr(backend_module.requests, "post", fake_post)
    monkeypatch.setattr(backend_module.requests, "get", fake_get)

    callback_response = client.get(
        "/cloud-connections/callback/google_drive",
        query_string={"state": backend_module.cloud_auth_sessions[session["id"]]["state"], "code": "auth-code"},
        headers={"Tailscale-User-Login": "writer@example.com"},
    )

    assert callback_response.status_code == 200
    saved_connection = backend_module.get_cloud_connection(session["id"])
    assert saved_connection["provider"] == "google_drive"
    assert saved_connection["owner"]["login"] == "writer@example.com"
    assert saved_connection["token"]["refresh_token"] == "google-refresh-token"
    assert saved_connection["account"]["mail"] == "google@example.com"


def test_dropbox_browser_login_callback_saves_connection(backend_module, monkeypatch):
    backend_module.app.config["LOCAL_SINGLE_USER_MODE"] = True
    client = backend_module.app.test_client()
    response = client.put(
        "/cloud-provider-settings",
        json={
            "provider": "dropbox",
            "settings": {
                "app_key": "dropbox-app-key",
                "redirect_uri": "https://pdf.example.com/cloud-connections/callback/dropbox",
                "scopes": "account_info.read files.metadata.read files.content.read files.content.write",
                "request_timeout_seconds": 30,
            },
        },
        headers=BYPASS_HEADERS,
    )
    assert response.status_code == 200

    start_response = client.post(
        "/cloud-connections/start",
        json={"provider": "dropbox", "display_name": "Dropbox", "index_name": "test_index"},
    )
    assert start_response.status_code == 202
    session = start_response.json["connection"]
    assert "dropbox.com/oauth2/authorize" in session["authorization_url"]

    def fake_post(url, data=None, headers=None, timeout=None):
        if url == backend_module.DROPBOX_TOKEN_URL:
            assert data["client_id"] == "dropbox-app-key"
            assert data["grant_type"] == "authorization_code"
            assert data["code_verifier"]
            return FakeResponse(json_payload={
                "access_token": "dropbox-access-token",
                "refresh_token": "dropbox-refresh-token",
                "expires_in": 14400,
                "scope": "account_info.read files.metadata.read files.content.read files.content.write",
            })
        assert url.endswith("/users/get_current_account")
        return FakeResponse(json_payload={
            "account_id": "dbid:test",
            "email": "dropbox@example.com",
            "name": {"display_name": "Dropbox User"},
        })

    monkeypatch.setattr(backend_module.requests, "post", fake_post)

    callback_response = client.get(
        "/cloud-connections/callback/dropbox",
        query_string={"state": backend_module.cloud_auth_sessions[session["id"]]["state"], "code": "auth-code"},
    )

    assert callback_response.status_code == 200
    saved_connection = backend_module.get_cloud_connection(session["id"])
    assert saved_connection["provider"] == "dropbox"
    assert saved_connection["owner"]["type"] == "local"
    assert saved_connection["token"]["refresh_token"] == "dropbox-refresh-token"
    assert saved_connection["account"]["mail"] == "dropbox@example.com"


def test_admin_can_save_onedrive_cloud_config_with_managed_root(backend_module, monkeypatch):
    backend_module.MICROSOFT_GRAPH_CLIENT_ID = "client-id"
    backend_module.upsert_cloud_connection({
        "id": "onedrive-test",
        "provider": "onedrive",
        "display_name": "OneDrive Test",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
        "account": {"userPrincipalName": "user@example.com"},
    })
    ensured_paths = []
    monkeypatch.setattr(
        backend_module,
        "ensure_onedrive_remote_folder_path",
        lambda connection, remote_path: ensured_paths.append(remote_path) or {"id": "folder-id"},
    )
    queued = []

    class FakeQueue:
        def enqueue(self, index_name, task_func, *args, **kwargs):
            queued.append((index_name, task_func, args, kwargs))

    monkeypatch.setattr(backend_module, "task_queue", FakeQueue())

    client = backend_module.app.test_client()
    response = client.put(
        "/index-config",
        json={
            "index_name": "test_index",
            "index_config": {
                "mode": "cloud",
                "cloud": {
                    "provider": "onedrive",
                    "connection_id": "onedrive-test",
                    "remote_path": "Documents/PDFs",
                    "sync_enabled": False,
                },
            },
        },
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    cloud = response.json["index_config"]["cloud"]
    managed_root = Path(cloud["managed_root_path"])
    assert managed_root.exists()
    assert managed_root.is_relative_to(Path(backend_module.MANAGED_CLOUD_FOLDER))
    assert cloud["root_path"] == cloud["managed_root_path"]
    assert Path(cloud["preview_folder"]).is_relative_to(managed_root / ".pdfsearchengine" / "previews")
    assert ensured_paths == ["Documents/PDFs", "Documents/PDFs/.pdfsearchengine/previews/test_index"]
    assert queued


def test_manual_cloud_sync_rejects_saved_disconnected_account(backend_module, monkeypatch):
    backend_module.MICROSOFT_GRAPH_CLIENT_ID = "client-id"
    connection = {
        "id": "onedrive-failed",
        "provider": "onedrive",
        "display_name": "Family OneDrive",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
        "account": {"userPrincipalName": "user@example.com"},
    }
    backend_module.upsert_cloud_connection(connection)
    monkeypatch.setattr(
        backend_module,
        "ensure_onedrive_remote_folder_path",
        lambda connection, remote_path: {"id": "folder-id"},
    )
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": "onedrive",
                "connection_id": "onedrive-failed",
                "remote_path": "Documents/PDFs",
                "sync_enabled": True,
            },
        },
    )
    connection["status"] = "failed"
    backend_module.upsert_cloud_connection(connection)

    client = backend_module.app.test_client()
    response = client.post(
        "/sync-cloud",
        json={"index_name": "test_index"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 400
    assert "Family OneDrive" in response.json["error"]
    assert "save the index mode before syncing" in response.json["error"]


def test_manual_cloud_sync_allows_retryable_failed_account(backend_module, monkeypatch):
    backend_module.MICROSOFT_GRAPH_CLIENT_ID = "client-id"
    connection = {
        "id": "onedrive-retry",
        "provider": "onedrive",
        "display_name": "Retry OneDrive",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
        "account": {"userPrincipalName": "user@example.com"},
    }
    backend_module.upsert_cloud_connection(connection)
    monkeypatch.setattr(
        backend_module,
        "ensure_onedrive_remote_folder_path",
        lambda connection, remote_path: {"id": "folder-id"},
    )
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": "onedrive",
                "connection_id": "onedrive-retry",
                "remote_path": "Documents/PDFs",
                "sync_enabled": True,
            },
        },
    )
    connection["status"] = "failed"
    connection["last_error"] = "Microsoft Graph request failed: 500 INTERNAL SERVER ERROR"
    backend_module.upsert_cloud_connection(connection)
    queued = []

    class FakeQueue:
        def enqueue(self, index_name, task_func, *args, **kwargs):
            queued.append((index_name, task_func, args, kwargs))

    monkeypatch.setattr(backend_module, "task_queue", FakeQueue())

    client = backend_module.app.test_client()
    response = client.post(
        "/sync-cloud",
        json={"index_name": "test_index"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 202
    assert response.json["task_id"]
    assert queued


def test_transient_refresh_error_does_not_mark_connection_failed(backend_module, monkeypatch):
    backend_module.MICROSOFT_GRAPH_CLIENT_ID = "client-id"
    connection = backend_module.upsert_cloud_connection({
        "id": "onedrive-refresh",
        "provider": "onedrive",
        "display_name": "Refresh OneDrive",
        "status": "connected",
        "token": {
            "access_token": "expired-access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(1),
        },
        "account": {"userPrincipalName": "user@example.com"},
    })
    monkeypatch.setattr(
        backend_module.requests,
        "post",
        lambda *args, **kwargs: FakeResponse(
            status_code=500,
            json_payload={"error": {"message": "INTERNAL SERVER ERROR"}},
            content=b"INTERNAL SERVER ERROR",
        ),
    )

    monkeypatch.setattr(backend_module.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError):
        backend_module.refresh_onedrive_token_if_needed(connection, force=True)

    saved_connection = backend_module.get_cloud_connection("onedrive-refresh")
    assert saved_connection["status"] == "connected"
    assert "INTERNAL SERVER ERROR" in saved_connection["last_error"]


def test_non_admin_cannot_fetch_storage_config(backend_module):
    client = backend_module.app.test_client()

    response = client.get(
        "/admin/storage-config",
        headers={"Tailscale-User-Login": "reader@example.com"},
    )

    assert response.status_code == 403


def test_admin_can_fetch_storage_config(backend_module):
    client = backend_module.app.test_client()

    response = client.get(
        "/admin/storage-config",
        headers={"Tailscale-User-Login": "admin@example.com"},
    )

    assert response.status_code == 200
    assert response.json["storage"]["pdf_folder"] == backend_module.PDF_FOLDER
    assert response.json["storage"]["index_folder"] == backend_module.INDEX_FOLDER
    assert response.json["backup"]["target_folder"]


def test_admin_can_save_backup_config(backend_module, tmp_path):
    client = backend_module.app.test_client()
    backup_target = tmp_path / "onedrive-backups"

    response = client.put(
        "/admin/storage-config",
        json={
            "backup": {
                "enabled": True,
                "target_folder": str(backup_target),
                "interval_hours": 6,
                "retention_count": 3,
                "include_deleted": False,
                "include_configs": True,
            }
        },
        headers={"Tailscale-User-Login": "admin@example.com"},
    )

    assert response.status_code == 200
    assert response.json["backup"]["enabled"] is True
    assert response.json["backup"]["target_folder"] == str(backup_target)
    assert response.json["backup"]["interval_hours"] == 6
    assert response.json["backup"]["retention_count"] == 3
    assert Path(backend_module.STORAGE_CONFIG_PATH).exists()


def test_create_backup_snapshot_copies_pdf_and_index_data(backend_module, tmp_path):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_blank_pdf(pdf_path)

    index_marker = Path(backend_module.INDEX_FOLDER) / "test_index" / "segments.txt"
    index_marker.parent.mkdir(parents=True, exist_ok=True)
    index_marker.write_text("index segment")

    backup_config = backend_module.normalize_backup_config({
        "target_folder": str(tmp_path / "backups"),
        "retention_count": 2,
        "include_deleted": True,
        "include_configs": True,
    })

    manifest = backend_module.create_backup_snapshot(backup_config, trigger="test")
    snapshot_path = Path(manifest["snapshot_path"])

    assert (snapshot_path / "pdfs" / "test_index" / "doc.pdf").exists()
    assert (snapshot_path / "index" / "test_index" / "segments.txt").read_text() == "index segment"
    assert (snapshot_path / "configs" / "access_config.json").exists()
    assert (snapshot_path / "manifest.json").exists()


def test_extract_zip_safely_rejects_zip_slip(backend_module, tmp_path):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as zip_file:
        zip_file.writestr("../../escape.pdf", b"not a real pdf")
    payload.seek(0)

    with zipfile.ZipFile(payload) as zip_file:
        with pytest.raises(ValueError):
            backend_module.extract_zip_safely(zip_file, tmp_path / "extract")


def test_download_rejects_outside_path(backend_module, tmp_path):
    outside_pdf = tmp_path / "outside.pdf"
    write_blank_pdf(outside_pdf)
    client = backend_module.app.test_client()

    response = client.post(
        "/download",
        json={"path": str(outside_pdf)},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 403


def test_download_returns_authorized_pdf(backend_module):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_blank_pdf(pdf_path)
    client = backend_module.app.test_client()

    response = client.post(
        "/download",
        json={"path": str(pdf_path)},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.mimetype == "application/pdf"


def test_registered_reader_can_search_and_download_only_a_granted_index(backend_module):
    client = backend_module.app.test_client()
    reader = {"Tailscale-User-Login": "reader@example.com"}
    for name, expected_status in [("test_index", 200), ("second_index", 403)]:
        pdf_path = Path(backend_module.PDF_FOLDER) / name / "doc.pdf"
        write_blank_pdf(pdf_path)
        ix, _ = backend_module.create_or_open_index(name)
        with ix.writer() as writer:
            writer.add_document(id="doc", title="Synthetic", path=str(pdf_path), content="Synthetic OCR")
        search = client.get("/search", query_string={"q": "synthetic", "index_name": name}, headers=reader)
        assert search.status_code == expected_status
        download = client.post("/download", json={"index_name": name, "id": "doc"}, headers=reader)
        assert download.status_code == expected_status
        download.close()


def test_indexed_preview_rechecks_access_and_reuses_path_across_ranges(backend_module, monkeypatch):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_blank_pdf(pdf_path)
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    with ix.writer() as writer:
        writer.add_document(id="doc", path=str(pdf_path), content="synthetic OCR")

    original_open = backend_module.index.open_dir
    opens = []

    def count_open(directory):
        opens.append(directory)
        return original_open(directory)

    monkeypatch.setattr(backend_module.index, "open_dir", count_open)
    client = backend_module.app.test_client()
    params = {"index_name": "test_index", "id": "doc", "page": "all"}
    reader = {"Tailscale-User-Login": "reader@example.com"}
    href = "/preview"
    head = client.head(href, query_string=params, headers=reader)
    assert head.status_code == 200
    assert head.data == b""
    assert head.content_length == pdf_path.stat().st_size
    assert "private" in head.headers["Cache-Control"]

    for ranges, expected in (("bytes=0-7", pdf_path.read_bytes()[:8]),
                              ("bytes=-8", pdf_path.read_bytes()[-8:])):
        response = client.get(href, query_string=params, headers={**reader, "Range": ranges})
        assert response.status_code == 206
        assert response.headers["Accept-Ranges"] == "bytes"
        assert response.data == expected
        response.close()

    assert client.get(href, query_string=params, headers={
        **reader, "Range": "bytes=999999-",
    }).status_code == 416
    assert client.get(href, query_string=params, headers={
        **reader, "If-None-Match": head.headers["ETag"],
    }).status_code == 304
    assert len(opens) == 1

    access = backend_module.load_access_config()
    access["users"]["reader@example.com"]["read"] = []
    backend_module.save_access_config(access)
    assert client.get(href, query_string=params, headers=reader).status_code == 403
    assert len(opens) == 1

    replacement = pdf_path.with_name("replacement.pdf")
    write_text_pdf(replacement, "replacement content")
    with ix.writer() as writer:
        writer.update_document(id="doc", path=str(replacement), content="replacement OCR")
    admin = {"Tailscale-User-Login": "admin@example.com"}
    response = client.get(href, query_string=params, headers=admin)
    assert response.data == replacement.read_bytes()
    response.close()
    assert len(opens) == 2

    with ix.writer() as writer:
        writer.delete_by_term("id", "doc")
    assert client.get(href, query_string=params, headers=admin).status_code == 404
    assert len(opens) == 3


def test_preview_releases_stream_slot_when_client_closes(backend_module, monkeypatch):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_blank_pdf(pdf_path)
    monkeypatch.setattr(backend_module, "PREVIEW_REQUESTS", threading.BoundedSemaphore(1))
    client = backend_module.app.test_client()
    params = {"path": str(pdf_path), "page": "all"}
    with client.get("/preview", query_string=params, headers=BYPASS_HEADERS, buffered=False) as stream:
        assert stream.status_code == 200
        busy = client.get("/preview", query_string=params, headers=BYPASS_HEADERS)
        assert busy.status_code == 503
        assert busy.headers["Retry-After"] == "1"
        assert busy.headers["Cache-Control"] == "no-store"
    with client.get("/preview", query_string=params, headers=BYPASS_HEADERS) as retry:
        assert retry.status_code == 200


def test_busy_page_work_leaves_native_preview_available(backend_module, monkeypatch):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_text_pdf(pdf_path, "synthetic needle")
    monkeypatch.setattr(backend_module, "PDF_PAGE_WORK", threading.BoundedSemaphore(1))
    client = backend_module.app.test_client()
    params = {"path": str(pdf_path)}
    with backend_module.PDF_PAGE_WORK:
        assert client.get("/preview", query_string=params, headers=BYPASS_HEADERS).status_code == 503
        assert client.get("/find-hit-page", query_string={**params, "q": "needle"},
                          headers=BYPASS_HEADERS).status_code == 503
        with client.head("/preview", query_string={**params, "page": "all"},
                         headers=BYPASS_HEADERS) as native:
            assert native.status_code == 200
    assert client.get("/find-hit-page", query_string={**params, "q": "needle"},
                      headers=BYPASS_HEADERS).json == {"page": 1}
    with client.get("/preview", query_string=params, headers=BYPASS_HEADERS) as page:
        assert page.status_code == 200
        assert page.data.startswith(b"%PDF")
    assert not list(Path(backend_module.TMP_FOLDER).glob("*.pdf"))
    with client.post("/download", json={**params, "pages": [1]}, headers=BYPASS_HEADERS) as download:
        assert download.status_code == 200
        assert download.headers["Content-Disposition"].startswith("attachment;")
        assert download.data.startswith(b"%PDF")
    assert not list(Path(backend_module.TMP_FOLDER).glob("*.pdf"))


def test_low_data_preview_page_returns_rendered_jpeg(backend_module, monkeypatch):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_blank_pdf(pdf_path)
    preview_image = Path(backend_module.TMP_FOLDER) / "preview.jpg"
    preview_image.parent.mkdir(parents=True, exist_ok=True)
    preview_image.write_bytes(b"\xff\xd8preview\xff\xd9")

    def fake_render_low_data_preview_page(path, page_num, cache_path, index_name, cloud_config):
        assert path == str(pdf_path)
        assert page_num == 1
        assert index_name == "test_index"
        assert cloud_config is None
        Path(cache_path).parent.mkdir(parents=True, exist_ok=True)
        Path(cache_path).write_bytes(preview_image.read_bytes())

    monkeypatch.setattr(
        backend_module,
        "render_low_data_preview_page",
        fake_render_low_data_preview_page,
    )
    client = backend_module.app.test_client()

    response = client.get(
        "/preview",
        query_string={"path": str(pdf_path), "page": "1", "low_data": "1"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.mimetype == "image/jpeg"
    assert response.headers["X-Low-Data-Preview"] == "1"
    assert response.data.startswith(b"\xff\xd8")


def test_low_data_preview_all_returns_scrollable_viewer(backend_module):
    pdf_path = Path(backend_module.PDF_FOLDER) / "test_index" / "doc.pdf"
    write_blank_pdf(pdf_path)
    client = backend_module.app.test_client()

    response = client.get(
        "/preview",
        query_string={"path": str(pdf_path), "page": "all", "low_data": "1"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.mimetype == "text/html"
    html = response.get_data(as_text=True)
    assert 'data-page="1"' in html
    assert 'low_data: "1"' in html
    assert "IntersectionObserver" in html


def test_replace_file_via_target_folder_stages_replace_in_target_dir(backend_module, tmp_path, monkeypatch):
    source_path = tmp_path / "tmp_mount" / "merged.pdf"
    target_path = tmp_path / "ocr_mount" / "doc.pdf"
    source_path.parent.mkdir()
    target_path.parent.mkdir()
    source_path.write_bytes(b"new content")
    target_path.write_bytes(b"old content")

    original_replace = backend_module.os.replace
    replace_calls = []

    def recording_replace(source, target):
        replace_calls.append((Path(source), Path(target)))
        assert Path(source).parent == target_path.parent
        original_replace(source, target)

    monkeypatch.setattr(backend_module.os, "replace", recording_replace)

    backend_module.replace_file_via_target_folder(str(source_path), str(target_path))

    assert target_path.read_bytes() == b"new content"
    assert replace_calls
    assert replace_calls[0][1] == target_path
    assert source_path.exists()


def test_process_tmp_endpoint_queues_index_task(backend_module, monkeypatch):
    queued = []

    class FakeQueue:
        def enqueue(self, index_name, task_func, *args, **kwargs):
            queued.append((index_name, task_func, args, kwargs))

    monkeypatch.setattr(backend_module, "task_queue", FakeQueue())
    client = backend_module.app.test_client()

    response = client.post(
        "/process-tmp",
        json={"index_name": "test_index"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 202
    assert response.json["task_id"]
    assert queued
    assert queued[0][0] == "test_index"
    assert queued[0][1] is backend_module.process_tmp_folder


def test_append_document_endpoint_queues_index_task(backend_module, monkeypatch):
    queued = []

    class FakeQueue:
        def enqueue(self, index_name, task_func, *args, **kwargs):
            queued.append((index_name, task_func, args, kwargs))

    monkeypatch.setattr(backend_module, "task_queue", FakeQueue())
    client = backend_module.app.test_client()

    response = client.post(
        "/append-document",
        data={
            "index_name": "test_index",
            "id": "doc-1",
            "file": (io.BytesIO(b"%PDF-1.4\n"), "append.pdf"),
        },
        headers=BYPASS_HEADERS,
        content_type="multipart/form-data",
    )

    assert response.status_code == 202
    assert response.json["task_id"]
    assert queued
    assert queued[0][0] == "test_index"
    assert queued[0][1] is backend_module.process_append_document

    args = queued[0][2]
    assert args[0] == "test_index"
    assert args[1] == "doc-1"
    assert Path(args[2]).exists()
    assert args[3] == "append.pdf"
    assert args[4] == response.json["task_id"]
    assert args[5] is True


def test_append_document_endpoint_rejects_non_pdf(backend_module):
    client = backend_module.app.test_client()

    response = client.post(
        "/append-document",
        data={
            "index_name": "test_index",
            "id": "doc-1",
            "file": (io.BytesIO(b"not a pdf"), "append.txt"),
        },
        headers=BYPASS_HEADERS,
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    assert response.json["error"] == "Only PDF files can be appended"


def test_update_task_status_adds_timestamps(backend_module):
    backend_module.task_status.clear()

    backend_module.update_task_status("task-1", "queued", message="queued", index_name="test_index")
    created_at = backend_module.task_status["task-1"]["created_at"]

    backend_module.update_task_status("task-1", "done", message="done", index_name="test_index")
    task = backend_module.task_status["task-1"]

    assert task["created_at"] == created_at
    assert task["updated_at"] >= created_at
    assert task["status"] == "done"


def test_job_coordinator_is_disabled_by_default(backend_module):
    status = backend_module.job_coordinator.get_status()

    assert status["enabled"] is False
    assert status["restricted"] is False


def test_node_red_coordinator_accepts_common_status_shapes(backend_module):
    coordinator = backend_module.NodeRedJobCoordinator(base_url="http://node-red:1880")

    assert coordinator.normalize_status({"heavy_jobs_restricted": True})["restricted"] is True
    assert coordinator.normalize_status({"heavy_jobs_restricted": "false"})["restricted"] is False
    assert coordinator.normalize_status({"state": "locked"})["restricted"] is True
    assert coordinator.normalize_status({"can_start_heavy_jobs": False})["restricted"] is True
    assert coordinator.normalize_status({"can_start_heavy_jobs": "false"})["restricted"] is True
    assert coordinator.normalize_status({"state": "idle"})["restricted"] is False


def test_node_red_coordinator_defaults_to_health_in_job_api_mode(backend_module, monkeypatch):
    monkeypatch.setenv("NODERED_COORDINATOR_URL", "http://node-red:1881")
    monkeypatch.delenv("NODERED_COORDINATOR_STATUS_ENDPOINT", raising=False)
    monkeypatch.delenv("JOB_COORDINATOR_STATUS_ENDPOINT", raising=False)

    coordinator = backend_module.NodeRedJobCoordinator.from_env()
    assert coordinator.status_endpoint == "/coordinator/health"

    monkeypatch.setenv("NODERED_COORDINATOR_JOB_API_ENABLED", "false")
    legacy = backend_module.NodeRedJobCoordinator.from_env()
    assert legacy.status_endpoint == "/job-coordinator/status"


def test_job_coordinator_status_endpoint_reports_disabled_state(backend_module):
    client = backend_module.app.test_client()

    response = client.get(
        "/job-coordinator/status",
        query_string={"index_name": "test_index"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.json["enabled"] is False
    assert response.json["status"]["restricted"] is False


def test_wait_for_clamav_returns_readiness_details(backend_module, monkeypatch):
    def refusing_client():
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(backend_module, "get_clamav_client", refusing_client)

    is_ready, message = backend_module.wait_for_clamav(max_wait=0, return_message=True)

    assert is_ready is False
    assert "No response from" in message
    assert "connection refused" in message


def test_similar_documents_returns_same_company_invoice(backend_module):
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    writer = ix.writer()
    writer.update_document(
        id="target",
        title="acme_invoice_2024_001.pdf",
        path="/tmp/acme_invoice_2024_001.pdf",
        content=(
            "ACME GmbH Hauptstrasse 1 Berlin\n"
            "Rechnung 2024-001 Betrag 123,45 EUR\n"
            "Vielen Dank fuer Ihren Einkauf bei ACME GmbH"
        ),
        years="2024",
    )
    writer.update_document(
        id="same-company",
        title="acme_invoice_2024_002.pdf",
        path="/tmp/acme_invoice_2024_002.pdf",
        content=(
            "ACME GmbH Hauptstrasse 1 Berlin\n"
            "Rechnung 2024-002 Betrag 88,10 EUR\n"
            "Vielen Dank fuer Ihren Einkauf bei ACME GmbH"
        ),
        years="2024",
    )
    writer.update_document(
        id="different-company",
        title="other_invoice_2024.pdf",
        path="/tmp/other_invoice_2024.pdf",
        content=(
            "Other AG Industrieweg 9 Hamburg\n"
            "Rechnung 2024-777 Betrag 91,00 EUR\n"
            "Zahlung innerhalb von 14 Tagen"
        ),
        years="2024",
    )
    writer.commit()

    client = backend_module.app.test_client()
    response = client.get(
        "/similar-documents",
        query_string={"index_name": "test_index", "id": "target", "limit": 1},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert response.json["results"][0]["id"] == "same-company"
    assert response.json["results"][0]["id"] != "target"


def test_similar_documents_from_uploaded_pdf_returns_matches(backend_module, monkeypatch):
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    writer = ix.writer()
    writer.update_document(
        id="same-company",
        title="acme_invoice_2024_002.pdf",
        path="/tmp/acme_invoice_2024_002.pdf",
        content=(
            "ACME GmbH Hauptstrasse 1 Berlin\n"
            "Rechnung 2024-002 Betrag 88,10 EUR\n"
            "Vielen Dank fuer Ihren Einkauf bei ACME GmbH"
        ),
        years="2024",
    )
    writer.update_document(
        id="different-company",
        title="other_invoice_2024.pdf",
        path="/tmp/other_invoice_2024.pdf",
        content=(
            "Other AG Industrieweg 9 Hamburg\n"
            "Rechnung 2024-777 Betrag 91,00 EUR\n"
            "Zahlung innerhalb von 14 Tagen"
        ),
        years="2024",
    )
    writer.commit()

    monkeypatch.setattr(
        backend_module,
        "extract_pdf_text_content",
        lambda file_path, file_title="", allow_ocr=False: (
            "ACME GmbH Hauptstrasse 1 Berlin\n"
            "Rechnung 2024-001 Betrag 123,45 EUR\n"
            "Vielen Dank fuer Ihren Einkauf bei ACME GmbH"
        ),
    )

    client = backend_module.app.test_client()
    response = client.post(
        "/similar-documents-from-file",
        data={
            "index_name": "test_index",
            "file": (io.BytesIO(b"%PDF-1.4\n"), "external_acme.pdf"),
        },
        headers=BYPASS_HEADERS,
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert response.json["title"] == "external_acme.pdf"
    assert response.json["results"][0]["id"] == "same-company"


def build_filler_text(prefix, line_count):
    return "\n".join(
        f"Position {prefix}{index} Artikel {prefix}artikel{index} Menge {index}"
        for index in range(line_count)
    )


def test_similar_documents_finds_invoice_in_middle_of_bundled_pdf(backend_module):
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    writer = ix.writer()
    bundled_content = "\n".join([
        "Alpha Versand GmbH Seeweg 3 Kiel Rechnung",
        build_filler_text("alpha", 120),
        "Zebrafutter Handelshaus Moorstrasse 12 Bremen Rechnung Zebrafutter",
        build_filler_text("zebra", 120),
        "Omega Moebel KG Bergstrasse 7 Ulm Rechnung",
        build_filler_text("omega", 120),
    ])
    assert len(bundled_content) > 3 * 3000
    writer.update_document(
        id="bundled",
        title="sammelrechnungen.pdf",
        path="/tmp/sammelrechnungen.pdf",
        content=bundled_content,
        years="2024",
    )
    writer.update_document(
        id="zebra-invoice",
        title="zebra_2023.pdf",
        path="/tmp/zebra_2023.pdf",
        content="Zebrafutter Handelshaus Moorstrasse 12 Bremen Rechnung Zebrafutter",
        years="2023",
    )
    writer.update_document(
        id="unrelated",
        title="utility-a.pdf",
        path="/tmp/utility-a.pdf",
        content="Stadtwerke Kassel Abschlag Strom Rechnung",
        years="2023",
    )
    writer.commit()

    client = backend_module.app.test_client()
    response = client.get(
        "/similar-documents",
        query_string={"index_name": "test_index", "id": "bundled", "limit": 5},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert "zebrafutter" in response.json["terms"]
    assert response.json["results"][0]["id"] == "zebra-invoice"


def test_similar_documents_uses_shared_invoice_number_and_date(backend_module):
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    writer = ix.writer()
    writer.update_document(
        id="invoice",
        title="invoice-a.pdf",
        path="/tmp/invoice-a.pdf",
        content="Rechnung Nr 4711815 vom 03.02.2024 Betrag 1.234,56 EUR",
        years="2024",
    )
    writer.update_document(
        id="reminder",
        title="reminder-a.pdf",
        path="/tmp/reminder-a.pdf",
        content="Zahlungserinnerung zur Rechnung 4711815 vom 03.02.2024",
        years="2024",
    )
    writer.update_document(
        id="other",
        title="anderes.pdf",
        path="/tmp/anderes.pdf",
        content="Rechnung Nr 1000001 vom 09.09.2023 Betrag 10,00 EUR",
        years="2023",
    )
    writer.commit()

    client = backend_module.app.test_client()
    response = client.get(
        "/similar-documents",
        query_string={"index_name": "test_index", "id": "invoice", "limit": 2},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert "4711815" in response.json["terms"]
    assert "03.02.2024" in response.json["terms"]
    assert response.json["results"][0]["id"] == "reminder"


@pytest.mark.parametrize("version, amount_key", [(1, ("1.234", "56")), (2, "1.234,56")])
def test_similar_documents_matches_amount_as_phrase(backend_module, version, amount_key):
    ix = create_test_index(backend_module, version)
    writer = ix.writer()
    writer.update_document(
        id="invoice",
        title="invoice-a.pdf",
        path="/tmp/invoice-a.pdf",
        content="Rechnung Gesamtbetrag 1.234,56 EUR",
        years="2024",
    )
    writer.update_document(
        id="same-amount",
        title="kontoauszug.pdf",
        path="/tmp/kontoauszug.pdf",
        content="Kontoauszug Lastschrift 1.234,56 EUR",
        years="2024",
    )
    writer.update_document(
        id="scattered-parts",
        title="liste.pdf",
        path="/tmp/liste.pdf",
        content="Liste 1.234 Stueck und 56 Kartons",
        years="2024",
    )
    writer.commit()

    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "Gesamtbetrag 1.234,56 EUR", min_document_frequency=2
        )
    assert ("1.234,56", amount_key) in selected
    assert all(key != "1.234" for _, key in selected)

    client = backend_module.app.test_client()
    response = client.get(
        "/similar-documents",
        query_string={"index_name": "test_index", "id": "invoice", "limit": 5},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert "1.234,56" in response.json["terms"]
    result_ids = [result["id"] for result in response.json["results"]]
    assert result_ids[0] == "same-amount"
    assert "scattered-parts" not in result_ids


def test_search_matches_amount_only_when_parts_are_adjacent(backend_module):
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    writer = ix.writer()
    writer.update_document(
        id="exact",
        title="exact.pdf",
        path="/tmp/exact.pdf",
        content="Betrag 123,45 EUR",
        years="2024",
    )
    writer.update_document(
        id="scattered",
        title="scattered.pdf",
        path="/tmp/scattered.pdf",
        content="Haus 123 und Zimmer 45",
        years="2024",
    )
    writer.commit()

    client = backend_module.app.test_client()
    response = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "123,45"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert [result["id"] for result in response.json] == ["exact"]


def test_similarity_candidates_keep_compound_numbers_together(backend_module):
    from whoosh.fields import TEXT

    candidates = list(backend_module.iter_similarity_candidates(
        TEXT().analyzer,
        "Rechnung RE-2024-00123 vom 03.02.2024 ueber 123,45 EUR (Mueller-Luedenscheidt)",
    ))
    assert ("rechnung", "rechnung") in candidates
    assert (("re", "2024", "00123"), "re-2024-00123") in candidates
    assert ("03.02.2024", "03.02.2024") in candidates
    assert (("123", "45"), "123,45") in candidates
    assert ("mueller", "mueller") in candidates
    assert ("luedenscheidt", "luedenscheidt") in candidates


def test_similarity_noise_filter_keeps_numbers_dates_and_identifiers(backend_module):
    noise = backend_module.is_similarity_noise_term
    assert noise("und")
    assert noise("ab")
    assert not noise("4711815")
    assert not noise("03.02.2024")
    assert not noise("1.234")
    assert not noise("re2024")


def test_similarity_terms_cover_end_of_very_long_document(backend_module):
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    writer = ix.writer()
    filler_terms = [f"fuell{index}" for index in range(2000)]
    writer.update_document(id="filler", title="filler.pdf", path="/tmp/filler.pdf",
                           content=" ".join(filler_terms) + " zielwort", years="2024")
    writer.update_document(id="other-a", title="a.pdf", path="/tmp/a.pdf", content="anderes", years="2024")
    writer.update_document(id="other-b", title="b.pdf", path="/tmp/b.pdf", content="sonstiges", years="2024")
    writer.commit()

    lines = [
        " ".join(filler_terms[(row * 10 + column) % len(filler_terms)] for column in range(10))
        for row in range(10000)
    ]
    content = "\n".join(lines) + "\n" + " ".join(["zielwort"] * 5)

    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(searcher, ix.schema, content)

    assert len(selected) <= backend_module.SIMILARITY_MAX_TERMS
    assert ("zielwort", "zielwort") in selected


def test_split_similarity_segments_covers_whole_text(backend_module):
    content = "\n".join(f"zeile {index} " + "x" * 50 for index in range(400))
    segments = backend_module.split_similarity_segments(content)
    assert len(segments) > 1
    assert "".join(segments) == content


def test_ocr_passes_german_and_english_to_tesseract(monkeypatch, tmp_path):
    import convert_folder
    from PIL import Image

    input_pdf = tmp_path / "input.pdf"
    write_blank_pdf(input_pdf)
    page_pdf = tmp_path / "page.pdf"
    write_blank_pdf(page_pdf)
    calls = []

    def fake_ocr(image, lang, **options):
        calls.append(lang)
        return page_pdf.read_bytes()

    monkeypatch.setattr(convert_folder, "get_pdf_page_count", lambda path: 1)
    monkeypatch.setattr(convert_folder, "wait_for_resources", lambda should_pause: None)
    monkeypatch.setattr(convert_folder, "convert_from_path", lambda *args, **kwargs: [Image.new("RGB", (10, 10), "black")])
    monkeypatch.setattr(convert_folder, "correct_image_orientation", lambda image: image)
    monkeypatch.setattr(convert_folder, "image_to_pdf_or_hocr", fake_ocr)

    convert_folder.convert_pdf_to_searchable(str(input_pdf), str(tmp_path / "out.pdf"))

    assert calls == ["deu+eng"]


def create_test_index(backend_module, version):
    from whoosh import index as whoosh_index

    folder = Path(backend_module.get_index_folder_path("test_index"))
    folder.mkdir(parents=True, exist_ok=True)
    return whoosh_index.create_in(str(folder), backend_module.create_index_schema(version))


def index_test_documents(backend_module, documents, version=2):
    ix = create_test_index(backend_module, version)
    writer = ix.writer()
    for doc_id, content in documents.items():
        writer.update_document(id=doc_id, title=f"{doc_id}.pdf", path=f"/tmp/{doc_id}.pdf",
                               content=content, years="2024")
    writer.commit()
    return ix


def search_ids(backend_module, query):
    response = backend_module.app.test_client().get(
        "/search",
        query_string={"index_name": "test_index", "q": query},
        headers=BYPASS_HEADERS,
    )
    assert response.status_code == 200
    return [result["id"] for result in response.json]


def test_search_amount_also_finds_near_variants_ranked_after_exact(backend_module):
    index_test_documents(backend_module, {
        "exact": "Betrag 123,45 EUR",
        "neighbour": "Betrag 123.46 EUR",
    })
    assert search_ids(backend_module, "123,45") == ["exact", "neighbour"]


def test_search_long_number_matches_only_exactly(backend_module):
    index_test_documents(backend_module, {
        "exact": "Rechnung 4711815",
        "neighbour": "Rechnung 4711816",
    })
    assert search_ids(backend_module, "4711815") == ["exact"]


def test_search_short_identifier_also_finds_longer_identifiers(backend_module):
    index_test_documents(backend_module, {
        "exact": "Rechnung RE-123",
        "longer": "Rechnung RE-123-4",
    })
    assert set(search_ids(backend_module, "RE-123")) == {"exact", "longer"}


def test_search_keeps_and_semantics_for_hyphenated_words(backend_module):
    index_test_documents(backend_module, {"separated": "alpha invoice beta"})
    assert search_ids(backend_module, "alpha-beta") == ["separated"]


def test_similarity_keeps_full_label_for_values_the_index_stores_lossy(backend_module):
    from whoosh.fields import TEXT

    candidates = list(backend_module.iter_similarity_candidates(
        TEXT().analyzer, "Rechnung RE-1-123 Rabatt 12,5% Betrag 99,95"
    ))
    assert ("rechnung", "rechnung") in candidates
    assert (("re", "123"), "re-1-123") in candidates
    assert (("12",), "12,5") in candidates
    assert (("99", "95"), "99,95") in candidates
    assert "123" not in [key for key, _ in candidates]


def test_similarity_links_invoices_sharing_a_lossy_identifier(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "Rechnung RE-1-123",
        "partner": "Mahnung RE-1-123",
        "decoy": "Beleg RE-2-123",
    }, version=1)
    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "Rechnung RE-1-123", min_document_frequency=2
        )
    assert ("re-1-123", ("re", "123")) in selected

    response = backend_module.app.test_client().get(
        "/similar-documents",
        query_string={"index_name": "test_index", "id": "source"},
        headers=BYPASS_HEADERS,
    )
    assert response.status_code == 200
    assert response.json["results"][0]["id"] == "partner"


def test_exact_value_matcher_checks_whole_word_before_the_value(backend_module):
    contains = backend_module.build_exact_value_matcher("RE-123")
    assert contains("Nr.:RE-123 offen")
    assert not contains("1" + "a" * 64 + "-RE-123")
    assert not contains("RE-123-4")
    assert backend_module.build_exact_value_matcher("RE_2024") is None


def test_search_quoted_identifier_is_checked_against_stored_text(backend_module):
    index_test_documents(backend_module, {
        "wanted": "Rechnung RE-2024-1-00123",
        "other": "Rechnung RE-2024-2-00123",
    })
    assert search_ids(backend_module, '"RE-2024-1-00123"') == ["wanted"]


def test_similarity_ignores_terms_only_found_in_deleted_documents(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "merchant sharedword",
        "deleted": "merchant",
        "live": "sharedword",
    })
    writer = ix.writer()
    writer.delete_by_term("id", "deleted")
    writer.commit(optimize=False)

    with ix.searcher() as searcher:
        assert searcher.doc_frequency("content", "merchant") == 2
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "merchant sharedword", min_document_frequency=2
        )

    assert [key for _, key in selected] == ["sharedword"]


def test_similarity_works_in_an_index_with_two_documents(backend_module):
    index_test_documents(backend_module, {
        "first": "Acme Werkzeug Rechnung",
        "second": "Acme Werkzeug Gutschrift",
    })
    response = backend_module.app.test_client().get(
        "/similar-documents",
        query_string={"index_name": "test_index", "id": "first"},
        headers=BYPASS_HEADERS,
    )
    assert response.status_code == 200
    assert [result["id"] for result in response.json["results"]] == ["second"]


def test_similarity_keeps_term_whose_frequency_is_inflated_by_deletions(backend_module):
    documents = {f"filler-{index}": f"fuellwort{index}" for index in range(8)}
    documents.update({"source": "seltenwort quelle", "partner": "seltenwort partner"})
    documents.update({f"deleted-{index}": "seltenwort" for index in range(7)})
    ix = index_test_documents(backend_module, documents)
    writer = ix.writer()
    for index in range(7):
        writer.delete_by_term("id", f"deleted-{index}")
    writer.commit(optimize=False)

    with ix.searcher() as searcher:
        assert searcher.doc_count() == 10
        assert searcher.doc_frequency("content", "seltenwort") == 9
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "seltenwort quelle", min_document_frequency=2
        )

    assert "seltenwort" in [key for _, key in selected]


def test_similarity_does_not_link_identifier_with_dropped_character(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "Rechnung RE-123",
        "other": "Mahnung RE-2-123",
    })
    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "Rechnung RE-123", min_document_frequency=2
        )
    assert ("re", "123") not in [key for _, key in selected]


def test_similarity_keeps_long_numeric_compound_as_one_exact_value(backend_module):
    from whoosh.fields import TEXT

    candidates = list(backend_module.iter_similarity_candidates(
        TEXT().analyzer, "Vorgang AB-12-34-56-78-90-12345"
    ))
    assert candidates == [
        ("vorgang", "vorgang"),
        (("ab", "12", "34", "56", "78", "90", "12345"), "ab-12-34-56-78-90-12345"),
    ]


def test_search_long_identifier_does_not_match_identifier_with_dropped_character(backend_module):
    index_test_documents(backend_module, {
        "wanted": "Rechnung RE-2024-1-00123",
        "other": "Rechnung RE-2024-2-00123",
    })
    assert search_ids(backend_module, "RE-2024-1-00123") == ["wanted"]


def test_search_word_with_dropped_digit_is_still_a_phrase(backend_module):
    index_test_documents(backend_module, {
        "adjacent": "alpha-1-beta receipt",
        "separated": "alpha invoice beta receipt",
    })
    # Two words, so the single-value check does not apply; only the parser decides.
    assert search_ids(backend_module, "alpha-1-beta receipt") == ["adjacent"]


def test_search_keeps_identifier_with_underscore(backend_module):
    index_test_documents(backend_module, {"wanted": "Vorgang RE_2024 erledigt"})
    assert search_ids(backend_module, "RE_2024") == ["wanted"]


def test_search_long_identifier_is_not_found_inside_a_longer_identifier(backend_module):
    index_test_documents(backend_module, {
        "longer": "Rechnung RE-2024-00123-4",
        "number-before": "Rechnung 2-RE-2024-00123",
        "glued-label": "Rechnungsnr.:RE-2024-00123.",
    })
    assert search_ids(backend_module, "RE-2024-00123") == ["glued-label"]


def test_search_finds_exact_identifier_behind_many_lossy_matches(backend_module):
    documents = {f"lossy-{index}": "Rechnung RE-2024-2-00123" for index in range(200)}
    documents["wanted"] = "Rechnung RE-2024-1-00123"
    index_test_documents(backend_module, documents, version=1)
    assert search_ids(backend_module, "RE-2024-1-00123") == ["wanted"]


def test_similarity_does_not_link_identifier_to_a_longer_identifier(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "Rechnung RE-123",
        "other": "Mahnung RE-123-4",
    })
    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "Rechnung RE-123", min_document_frequency=2
        )
    assert ("re", "123") not in [key for _, key in selected]


def test_similarity_ceiling_counts_only_verified_phrase_matches(backend_module):
    documents = {"source": "Quelle RE-123", "partner": "Partner RE-123", "unrelated": "Sonstiges"}
    documents.update({f"lossy-{index}": f"Beleg{index} RE-1-123" for index in range(7)})
    ix = index_test_documents(backend_module, documents)
    with ix.searcher() as searcher:
        assert searcher.doc_count() == 10
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "Quelle RE-123", min_document_frequency=2
        )
    assert ("re", "123") in [key for _, key in selected]


def test_search_exact_amount_ranks_before_near_variant_in_shorter_document(backend_module):
    filler = " ".join(f"wort{index}" for index in range(400))
    documents = {f"exact-{index}": f"Betrag 123,45 EUR {filler}" for index in range(5)}
    documents["neighbour"] = "Betrag 123.46"
    index_test_documents(backend_module, documents)
    ids = search_ids(backend_module, "123,45")
    assert set(ids[:5]) == {f"exact-{index}" for index in range(5)}
    assert ids[5:] == ["neighbour"]


def test_search_long_single_number_is_not_found_inside_a_longer_number(backend_module):
    index_test_documents(backend_module, {
        "exact": "Rechnung 4711815",
        "longer": "Nr 4711815-4",
    })
    assert search_ids(backend_module, "4711815") == ["exact"]


def test_search_long_identifier_with_any_separator_is_checked(backend_module):
    index_test_documents(backend_module, {
        "wanted": "Rechnung RE+2024+1+00123",
        "other": "Rechnung RE+2024+2+00123",
    })
    assert search_ids(backend_module, "RE+2024+1+00123") == ["wanted"]


def test_similarity_keeps_every_value_behind_the_same_index_tokens(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "RE-1-123 RE-2-123",
        "partner": "Mahnung RE-2-123",
    }, version=1)
    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "RE-1-123 RE-2-123", min_document_frequency=2
        )
    assert ("re-1-123 / re-2-123", ("re", "123")) in selected


def test_similarity_treats_value_with_dropped_digit_as_number(backend_module):
    from whoosh.fields import TEXT

    candidates = list(backend_module.iter_similarity_candidates(TEXT().analyzer, "Akte ref-2"))
    assert candidates == [("akte", "akte"), (("ref",), "ref-2")]


def test_split_similarity_segments_keeps_long_run_without_whitespace(backend_module):
    run = "x" * 3001
    content = run + " tail"
    segments = backend_module.split_similarity_segments(content)
    assert "".join(segments) == content
    assert any(run in segment for segment in segments)


def test_similarity_long_single_number_must_match_exactly(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "Termin 03.02.2024",
        "other": "Termin 03.02.2024-4",
    })
    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "Termin 03.02.2024", min_document_frequency=2
        )
    keys = [key for _, key in selected]
    assert "03.02.2024" not in keys
    assert "termin" in keys


def test_similarity_builds_each_value_index_once_per_request(backend_module, monkeypatch):
    source = " ".join(f"ID{index}-1" for index in range(50))
    ix = index_test_documents(backend_module, {
        "source": source,
        "other": " ".join(f"ID{index}-2" for index in range(50)),
    }, version=1)
    built = []
    original = backend_module.NumericValueIndex

    class CountingIndex(original):
        def __init__(self, text, wanted=None):
            built.append(len(text or ""))
            super().__init__(text, wanted=wanted)

    monkeypatch.setattr(backend_module, "NumericValueIndex", CountingIndex)
    with ix.searcher() as searcher:
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, source, min_document_frequency=2
        )

    assert selected == []
    assert len(built) == 2


@pytest.mark.parametrize("value,text,expected", [
    ("RE-123", "Nr.:RE-123 offen", True),
    ("RE-123", "RE-123-4", False),
    ("RE-123", "2-RE-123", False),
    ("RE-123", "x" * 70 + "1-RE-123", False),
    ("re-1-123", "Rechnung RE-1-123.", True),
    ("re-1-123", "Rechnung RE-2-123", False),
    ("4711815", "Nr 4711815-4", False),
    ("4711815", "Nr RE-4711815", True),
    ("03.02.2024", "am 03.02.2024, ok", True),
    ("1.234,56", "EUR 1.234,56", True),
    ("1.234,56", "EUR 11.234,56", False),
    ("4711815", "m²-4711815", True),
])
def test_value_index_agrees_with_regex_matcher(backend_module, value, text, expected):
    matcher = backend_module.build_exact_value_matcher(value, min_runs=1)
    index = backend_module.NumericValueIndex(text)
    assert matcher(text) is expected
    assert index.contains(backend_module.value_runs(value)) is expected


def test_similarity_value_indexes_are_not_rebuilt_for_many_documents(backend_module, monkeypatch):
    source = " ".join(f"ID{index}-1" for index in range(50))
    documents = {"source": source}
    documents.update({
        f"other-{number}": " ".join(f"ID{index}-2" for index in range(50))
        for number in range(16)
    })
    ix = index_test_documents(backend_module, documents)
    built = []
    original = backend_module.NumericValueIndex

    class CountingIndex(original):
        def __init__(self, text, wanted=None):
            built.append(1)
            super().__init__(text, wanted=wanted)

    monkeypatch.setattr(backend_module, "NumericValueIndex", CountingIndex)
    with ix.searcher() as searcher:
        backend_module.select_similarity_terms(searcher, ix.schema, source, min_document_frequency=2)

    assert len(built) <= len(documents)


def test_similarity_long_number_frequency_counts_only_exact_values(backend_module):
    documents = {"source": "Kunde 4711815", "partner": "Kunde 4711815", "unrelated": "Sonstiges"}
    documents.update({f"lossy-{index}": f"Beleg{index} 4711815-4" for index in range(7)})
    ix = index_test_documents(backend_module, documents)
    with ix.searcher() as searcher:
        assert searcher.doc_count() == 10
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, "Kunde 4711815", min_document_frequency=2
        )
    assert "4711815" in [key for _, key in selected]


def test_search_quoted_long_identifier_with_parentheses_is_checked(backend_module):
    index_test_documents(backend_module, {
        "wanted": "Rechnung RE(2024)00123",
        "longer": "Rechnung RE(2024)00123-4",
    })
    assert search_ids(backend_module, '"RE(2024)00123"') == ["wanted"]


def test_search_amount_finds_variant_in_the_same_notation(backend_module):
    index_test_documents(backend_module, {
        "exact": "Betrag 123,45 EUR",
        "variant": "Betrag 123,46 EUR",
        "scattered": "Haus 123 und 46",
    })
    assert search_ids(backend_module, "123,45") == ["exact", "variant"]


def test_split_similarity_segments_never_cuts_a_token(backend_module):
    content = "ab " * 999 + "4711815 " + "cd " * 1500
    segments = backend_module.split_similarity_segments(content)
    assert "".join(segments) == content
    assert any("4711815" in segment for segment in segments)


def test_split_similarity_segments_respects_segment_limit(backend_module):
    content = "".join("x" * 1599 + "\n" for _ in range(60))
    segments = backend_module.split_similarity_segments(content, 3000, max_segments=32)
    assert len(segments) <= 32
    assert "".join(segments) == content


def test_cloud_sync_indexes_updates_and_removes_cloud_documents(backend_module, tmp_path):
    cloud_root = tmp_path / "drive"
    cloud_pdf = cloud_root / "one" / "test.pdf"
    write_text_pdf(cloud_pdf, "cloud sync unique alpha")
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "root_path": str(cloud_root),
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )
    backend_module.task_status.clear()

    backend_module.run_cloud_sync_task("test_index", "cloud-task-1", "test")

    assert backend_module.task_status["cloud-task-1"]["status"] == "done"
    client = backend_module.app.test_client()
    folder_response = client.get(
        "/folder-tree",
        query_string={"index_name": "test_index", "path": "drive/one"},
        headers=BYPASS_HEADERS,
    )

    assert folder_response.status_code == 200
    assert folder_response.json["files"][0]["title"] == "test.pdf"
    assert folder_response.json["files"][0]["source"] == "cloud"
    assert folder_response.json["files"][0]["virtual_path"] == "drive/one/test.pdf"
    assert folder_response.json["files"][0]["size"] > 0
    assert folder_response.json["files"][0]["modified_at"]

    search_response = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "alpha"},
        headers=BYPASS_HEADERS,
    )
    assert search_response.status_code == 200
    assert search_response.json[0]["source"] == "cloud"
    assert search_response.json[0]["virtual_path"] == "drive/one/test.pdf"

    write_text_pdf(cloud_pdf, "cloud sync unique beta")
    backend_module.run_cloud_sync_task("test_index", "cloud-task-2", "test")

    old_search = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "alpha"},
        headers=BYPASS_HEADERS,
    )
    new_search = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "beta"},
        headers=BYPASS_HEADERS,
    )
    assert old_search.status_code == 200
    assert old_search.json == []
    assert new_search.status_code == 200
    assert new_search.json[0]["virtual_path"] == "drive/one/test.pdf"

    cloud_pdf.unlink()
    backend_module.run_cloud_sync_task("test_index", "cloud-task-3", "test")

    deleted_search = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "beta"},
        headers=BYPASS_HEADERS,
    )
    assert deleted_search.status_code == 200
    assert deleted_search.json == []


def test_cloud_sync_skips_local_scan_when_provider_reports_no_changes(backend_module, tmp_path, monkeypatch):
    cloud_root = tmp_path / "drive"
    cloud_pdf = cloud_root / "one" / "test.pdf"
    write_text_pdf(cloud_pdf, "cloud sync unique alpha")
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "root_path": str(cloud_root),
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )

    backend_module.run_cloud_sync_task("test_index", "cloud-task-initial", "test")
    assert backend_module.task_status["cloud-task-initial"]["status"] == "done"

    hash_calls = []

    def fail_if_hash_recalculated(file_path, chunk_size=1024 * 1024):
        hash_calls.append(file_path)
        raise AssertionError("unchanged cloud file should not be re-hashed")

    def fail_if_local_cloud_walk(index_name, config=None):
        raise AssertionError("unchanged provider sync should not walk local cloud files")

    def fail_if_coordinator_waits(*args, **kwargs):
        raise AssertionError("unchanged provider sync should not request a coordinator lock")

    def fail_if_coordinator_notified(*args, **kwargs):
        raise AssertionError("unchanged provider sync should not notify the coordinator")

    monkeypatch.setattr(
        backend_module,
        "sync_cloud_provider_to_local",
        lambda index_name, config: {
            "checked_remote_files": 1,
            "downloaded_files": [],
            "removed_local_files": [],
            "unchanged_files": ["one/test.pdf"],
        },
    )
    monkeypatch.setattr(
        backend_module,
        "list_cloud_pdf_files",
        fail_if_local_cloud_walk,
    )
    monkeypatch.setattr(backend_module, "calculate_file_hash", fail_if_hash_recalculated)
    monkeypatch.setattr(backend_module, "wait_before_indexing_task", fail_if_coordinator_waits)
    monkeypatch.setattr(backend_module, "notify_coordinator", fail_if_coordinator_notified)

    backend_module.run_cloud_sync_task("test_index", "cloud-task-unchanged", "test")

    task = backend_module.task_status["cloud-task-unchanged"]
    assert task["status"] == "done"
    assert task["result"]["added_files"] == []
    assert task["result"]["updated_files"] == []
    assert task["result"]["unchanged_files"] == ["drive/one/test.pdf"]
    assert hash_calls == []


def test_cloud_sync_requests_coordinator_only_when_indexing_changes(backend_module, tmp_path, monkeypatch):
    cloud_root = tmp_path / "drive"
    cloud_pdf = cloud_root / "one" / "test.pdf"
    write_text_pdf(cloud_pdf, "cloud sync unique alpha")
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "root_path": str(cloud_root),
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )

    wait_calls = []
    coordinator_events = []

    def fake_wait_before_indexing_task(index_name, task_id, job_type, **kwargs):
        wait_calls.append((index_name, task_id, job_type, kwargs))

    def fake_notify_coordinator(action, index_name, task_id, job_type, extra=None):
        coordinator_events.append((action, job_type, extra or {}))
        return True

    monkeypatch.setattr(backend_module, "wait_before_indexing_task", fake_wait_before_indexing_task)
    monkeypatch.setattr(backend_module, "notify_coordinator", fake_notify_coordinator)

    backend_module.run_cloud_sync_task("test_index", "cloud-task-index", "test")

    assert [call[2] for call in wait_calls] == [backend_module.CLOUD_INDEX_JOB_TYPE]
    assert [
        (action, job_type)
        for action, job_type, _extra in coordinator_events
    ] == [
        ("task_started", backend_module.CLOUD_INDEX_JOB_TYPE),
        ("task_finished", backend_module.CLOUD_INDEX_JOB_TYPE),
    ]
    task = backend_module.task_status["cloud-task-index"]
    assert task["status"] == "done"
    assert task["result"]["added_files"] == ["drive/one/test.pdf"]
    assert task["result"]["coordinator_job_type"] == backend_module.CLOUD_INDEX_JOB_TYPE


def test_cloud_sync_indexes_pdf_without_pages_by_metadata(backend_module, tmp_path):
    cloud_root = tmp_path / "drive"
    cloud_pdf = cloud_root / "Studium" / "example-document.pdf"
    write_pdf_without_pages(cloud_pdf)
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "root_path": str(cloud_root),
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )
    backend_module.task_status.clear()

    backend_module.run_cloud_sync_task("test_index", "cloud-task-pageless", "test")

    task = backend_module.task_status["cloud-task-pageless"]
    assert task["status"] == "done"
    assert task["result"]["failed_files"] == []
    assert task["result"]["added_files"] == [
        "drive/Studium/example-document.pdf"
    ]

    client = backend_module.app.test_client()
    folder_response = client.get(
        "/folder-tree",
        query_string={"index_name": "test_index", "path": "drive/Studium"},
        headers=BYPASS_HEADERS,
    )
    assert folder_response.status_code == 200
    assert folder_response.json["files"][0]["title"] == "example-document.pdf"

    search_response = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "example"},
        headers=BYPASS_HEADERS,
    )
    assert search_response.status_code == 200
    assert search_response.json[0]["virtual_path"] == "drive/Studium/example-document.pdf"


def test_onedrive_cloud_sync_mirrors_remote_documents_before_indexing(backend_module, monkeypatch):
    backend_module.MICROSOFT_GRAPH_CLIENT_ID = "client-id"
    backend_module.upsert_cloud_connection({
        "id": "onedrive-sync",
        "provider": "onedrive",
        "display_name": "OneDrive Sync",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
        "account": {"userPrincipalName": "user@example.com"},
    })
    monkeypatch.setattr(backend_module, "ensure_onedrive_remote_folder_path", lambda connection, remote_path: {"id": "folder-id"})
    remote_files = [{
        "remote_item_id": "remote-1",
        "relative_path": "one/test.pdf",
        "remote_path": "Tracked/one/test.pdf",
        "title": "test.pdf",
        "size": 120,
        "etag": "etag-1",
        "ctag": "ctag-1",
        "last_modified_at": "2026-01-01T00:00:00Z",
    }]

    def fake_download(connection, remote_item, local_path):
        write_text_pdf(Path(local_path), "onedrive sync unique alpha")

    monkeypatch.setattr(backend_module, "list_onedrive_pdf_files", lambda connection, remote_root_path, cache: list(remote_files))
    monkeypatch.setattr(backend_module, "download_onedrive_file", fake_download)
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": "onedrive",
                "connection_id": "onedrive-sync",
                "remote_path": "Tracked",
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )

    backend_module.run_cloud_sync_task("test_index", "onedrive-sync-1", "test")

    assert backend_module.task_status["onedrive-sync-1"]["status"] == "done"
    config = backend_module.load_index_config("test_index")
    mirrored_pdf = Path(config["cloud"]["root_path"]) / "one" / "test.pdf"
    assert mirrored_pdf.exists()
    client = backend_module.app.test_client()
    search_response = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "onedrive sync unique"},
        headers=BYPASS_HEADERS,
    )
    assert search_response.status_code == 200
    assert search_response.json[0]["source"] == "cloud"
    assert search_response.json[0]["virtual_path"] == "drive/one/test.pdf"

    remote_files.clear()
    backend_module.run_cloud_sync_task("test_index", "onedrive-sync-2", "test")

    assert not mirrored_pdf.exists()
    deleted_search = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "onedrive sync unique"},
        headers=BYPASS_HEADERS,
    )
    assert deleted_search.status_code == 200
    assert deleted_search.json == []


@pytest.mark.parametrize(
    "provider,connection_id,ensure_func,list_func,download_func",
    [
        ("google_drive", "google-drive-sync", "ensure_google_drive_remote_folder_path", "list_google_drive_pdf_files", "download_google_drive_file"),
        ("dropbox", "dropbox-sync", "ensure_dropbox_remote_folder_path", "list_dropbox_pdf_files", "download_dropbox_file"),
    ],
)
def test_api_cloud_provider_sync_mirrors_remote_documents_before_indexing(
    backend_module,
    monkeypatch,
    provider,
    connection_id,
    ensure_func,
    list_func,
    download_func,
):
    backend_module.upsert_cloud_connection({
        "id": connection_id,
        "provider": provider,
        "display_name": provider,
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
    })
    monkeypatch.setattr(backend_module, ensure_func, lambda connection, remote_path: {"id": "folder-id"})
    remote_files = [{
        "remote_item_id": "remote-1",
        "relative_path": "one/test.pdf",
        "remote_path": "Tracked/one/test.pdf",
        "title": "test.pdf",
        "size": 120,
        "etag": "etag-1",
        "ctag": "ctag-1",
        "last_modified_at": "2026-01-01T00:00:00Z",
    }]

    def fake_download(connection, remote_item, local_path):
        write_text_pdf(Path(local_path), f"{provider} sync unique alpha")

    monkeypatch.setattr(backend_module, list_func, lambda connection, remote_root_path, cache: list(remote_files))
    monkeypatch.setattr(backend_module, download_func, fake_download)
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": provider,
                "connection_id": connection_id,
                "remote_path": "Tracked",
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )

    backend_module.run_cloud_sync_task("test_index", f"{provider}-sync-1", "test")

    assert backend_module.task_status[f"{provider}-sync-1"]["status"] == "done"
    config = backend_module.load_index_config("test_index")
    mirrored_pdf = Path(config["cloud"]["root_path"]) / "one" / "test.pdf"
    assert mirrored_pdf.exists()
    client = backend_module.app.test_client()
    search_response = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": f"{provider} sync unique"},
        headers=BYPASS_HEADERS,
    )
    assert search_response.status_code == 200
    assert search_response.json[0]["source"] == "cloud"
    assert search_response.json[0]["virtual_path"] == "drive/one/test.pdf"

    remote_files.clear()
    backend_module.run_cloud_sync_task("test_index", f"{provider}-sync-2", "test")

    assert not mirrored_pdf.exists()


@pytest.mark.parametrize(
    "provider,connection_id,ensure_func,upload_func,delete_func",
    [
        ("google_drive", "google-drive-update", "ensure_google_drive_remote_folder_path", "upload_google_drive_file_to_path", "delete_google_drive_file_by_path"),
        ("dropbox", "dropbox-update", "ensure_dropbox_remote_folder_path", "upload_dropbox_file_to_path", "delete_dropbox_file_by_path"),
    ],
)
def test_api_cloud_provider_update_and_delete_use_remote_cloud_path(
    backend_module,
    monkeypatch,
    tmp_path,
    provider,
    connection_id,
    ensure_func,
    upload_func,
    delete_func,
):
    backend_module.upsert_cloud_connection({
        "id": connection_id,
        "provider": provider,
        "display_name": provider,
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
    })
    monkeypatch.setattr(backend_module, ensure_func, lambda connection, remote_path: {"id": "folder-id"})
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": provider,
                "connection_id": connection_id,
                "remote_path": "Tracked",
                "sync_enabled": False,
            },
        },
    )
    uploads = []
    deletes = []
    monkeypatch.setattr(
        backend_module,
        upload_func,
        lambda connection, remote_path, local_path, content_type="application/octet-stream", **_kwargs: uploads.append(
            (remote_path, local_path, content_type)
        ) or {"remote_path": remote_path},
    )
    monkeypatch.setattr(
        backend_module,
        delete_func,
        lambda connection, remote_path, *_args: deletes.append(remote_path) or {"remote_path": remote_path, "deleted": True},
    )
    local_pdf = tmp_path / "updated.pdf"
    write_text_pdf(local_pdf, "updated document")
    root_path = backend_module.load_index_config("test_index")["cloud"]["root_path"]
    backend_module.save_provider_sync_manifest(root_path, {"files": {"one/test.pdf": {"remote_item_id": "item"}}})

    update_result = backend_module.sync_cloud_provider_document_update(
        "test_index",
        {"source": "cloud", "cloud_relative_path": "one/test.pdf"},
        str(local_pdf),
    )
    delete_result = backend_module.delete_cloud_provider_document(
        "test_index",
        {"source": "cloud", "cloud_relative_path": "one/test.pdf"},
    )

    assert update_result == {"remote_path": "Tracked/one/test.pdf"}
    assert delete_result == {"remote_path": "Tracked/one/test.pdf", "deleted": True}
    assert uploads == [("Tracked/one/test.pdf", str(local_pdf), "application/pdf")]
    assert deletes == ["Tracked/one/test.pdf"]


def test_onedrive_provider_document_update_uses_remote_cloud_path(backend_module, monkeypatch, tmp_path):
    backend_module.upsert_cloud_connection({
        "id": "onedrive-update",
        "provider": "onedrive",
        "display_name": "OneDrive Update",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
    })
    monkeypatch.setattr(backend_module, "ensure_onedrive_remote_folder_path", lambda connection, remote_path: {"id": "folder-id"})
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": "onedrive",
                "connection_id": "onedrive-update",
                "remote_path": "Tracked",
                "sync_enabled": False,
            },
        },
    )
    uploads = []
    monkeypatch.setattr(
        backend_module,
        "upload_onedrive_file_to_path",
        lambda connection, remote_path, local_path, content_type="application/octet-stream": uploads.append(
            (remote_path, local_path, content_type)
        ) or {"remote_path": remote_path},
    )
    local_pdf = tmp_path / "updated.pdf"
    write_text_pdf(local_pdf, "updated document")

    result = backend_module.sync_cloud_provider_document_update(
        "test_index",
        {"source": "cloud", "cloud_relative_path": "one/test.pdf"},
        str(local_pdf),
    )

    assert result == {"remote_path": "Tracked/one/test.pdf"}
    assert uploads == [("Tracked/one/test.pdf", str(local_pdf), "application/pdf")]


def test_onedrive_provider_delete_uses_remote_cloud_path(backend_module, monkeypatch):
    backend_module.upsert_cloud_connection({
        "id": "onedrive-delete",
        "provider": "onedrive",
        "display_name": "OneDrive Delete",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
    })
    monkeypatch.setattr(backend_module, "ensure_onedrive_remote_folder_path", lambda connection, remote_path: {"id": "folder-id"})
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": "onedrive",
                "connection_id": "onedrive-delete",
                "remote_path": "Tracked",
                "sync_enabled": False,
            },
        },
    )
    deleted_paths = []
    monkeypatch.setattr(
        backend_module,
        "delete_onedrive_file_by_path",
        lambda connection, remote_path: deleted_paths.append(remote_path) or {"remote_path": remote_path, "deleted": True},
    )

    result = backend_module.delete_cloud_provider_document(
        "test_index",
        {"source": "cloud", "cloud_relative_path": "one/test.pdf"},
    )

    assert result == {"remote_path": "Tracked/one/test.pdf", "deleted": True}
    assert deleted_paths == ["Tracked/one/test.pdf"]


def test_onedrive_low_data_preview_uploads_hidden_cloud_preview(backend_module, monkeypatch, tmp_path):
    backend_module.upsert_cloud_connection({
        "id": "onedrive-preview",
        "provider": "onedrive",
        "display_name": "OneDrive Preview",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
    })
    monkeypatch.setattr(backend_module, "ensure_onedrive_remote_folder_path", lambda connection, remote_path: {"id": "folder-id"})
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "provider": "onedrive",
                "connection_id": "onedrive-preview",
                "remote_path": "Tracked",
                "sync_enabled": False,
            },
        },
    )
    config = backend_module.load_index_config("test_index")
    pdf_path = Path(config["cloud"]["root_path"]) / "one" / "preview.pdf"
    write_text_pdf(pdf_path, "preview text")
    uploads = []
    monkeypatch.setattr(
        backend_module,
        "upload_onedrive_file_to_path",
        lambda connection, remote_path, local_path, content_type="application/octet-stream": uploads.append(
            (remote_path, local_path, content_type)
        ) or {"remote_path": remote_path},
    )
    cache_path = Path(config["cloud"]["preview_folder"]) / "ab" / "cache.jpg"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_bytes(b"jpg")

    result = backend_module.sync_low_data_preview_to_provider("test_index", config, str(cache_path))

    assert result == {"remote_path": "Tracked/.pdfsearchengine/previews/test_index/ab/cache.jpg"}
    assert uploads == [("Tracked/.pdfsearchengine/previews/test_index/ab/cache.jpg", str(cache_path), "image/jpeg")]


def test_cloud_low_data_preview_cache_uses_hidden_cloud_folder(backend_module, tmp_path, monkeypatch):
    cloud_root = tmp_path / "drive"
    cloud_pdf = cloud_root / "one" / "preview.pdf"
    write_text_pdf(cloud_pdf, "cloud preview cache text")
    backend_module.save_index_config(
        "test_index",
        {
            "mode": "cloud",
            "cloud": {
                "root_path": str(cloud_root),
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )
    backend_module.run_cloud_sync_task("test_index", "cloud-task-preview", "test")

    def fake_render(pdf_path, page_num, cache_path, index_name, cloud_config):
        assert cloud_config["cloud"]["root_path"] == str(cloud_root)
        output = Path(cache_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"synthetic preview")

    monkeypatch.setattr(backend_module, "render_low_data_preview_page", fake_render)
    with backend_module.app.test_client().get(
        "/preview", query_string={"path": str(cloud_pdf), "page": "1", "low_data": "1"},
        headers=BYPASS_HEADERS,
    ) as response:
        assert response.status_code == 200
        assert response.mimetype == "image/jpeg"
    preview_folder = cloud_root / ".pdfsearchengine" / "previews" / "test_index"
    assert len(list(preview_folder.glob("*/*.jpg"))) == 1


@pytest.mark.parametrize("identical_bytes", [True, False])
def test_hybrid_cloud_sync_archives_only_a_byte_identical_standalone_copy(backend_module, tmp_path, identical_bytes):
    local_pdf = Path(backend_module.PDF_FOLDER) / "test_index" / "already_indexed.pdf"
    write_text_pdf(local_pdf, "hybrid duplicate unique text")
    backend_module.add_to_index("test_index", str(local_pdf), local_pdf.name)

    cloud_root = tmp_path / "drive"
    cloud_pdf = cloud_root / "one" / "already_indexed.pdf"
    cloud_pdf.parent.mkdir(parents=True)
    shutil.copy2(local_pdf, cloud_pdf)
    if not identical_bytes:
        with cloud_pdf.open("ab") as file:
            file.write(b"\n% distinct revision\n")

    backend_module.save_index_config(
        "test_index",
        {
            "mode": "hybrid",
            "cloud": {
                "root_path": str(cloud_root),
                "display_root_name": "drive",
                "sync_enabled": False,
            },
        },
    )
    backend_module.run_cloud_sync_task("test_index", "cloud-task-dedupe", "test")

    client = backend_module.app.test_client()
    response = client.get(
        "/search",
        query_string={"index_name": "test_index", "q": "hybrid duplicate"},
        headers=BYPASS_HEADERS,
    )

    assert response.status_code == 200
    assert len(response.json) == 1
    if not identical_bytes:
        assert local_pdf.exists()
        assert response.json[0]["has_versions"]
        return
    assert response.json[0]["source"] == "cloud"
    assert response.json[0]["path"] == str(cloud_pdf)
    assert not local_pdf.exists()
    assert (
        Path(backend_module.DELETED_FOLDER)
        / "test_index"
        / "cloud-deduplicated"
        / "already_indexed.pdf"
    ).exists()


def test_queued_uploads_keep_their_bytes_and_original_names(backend_module, monkeypatch):
    app = backend_module
    jobs = []
    work_paths = []
    monkeypatch.setattr(app.task_queue, "enqueue", lambda key, fn, *args: jobs.append((fn, args)))
    monkeypatch.setattr(app, "wait_before_indexing_task", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "notify_coordinator", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "make_coordinator_pause_checker", lambda task_id: None)
    monkeypatch.setattr(app, "is_pdf_searchable", lambda path: True)
    monkeypatch.setattr(app, "add_to_index", lambda *args, **kwargs: None)

    def compress(source, destination, **kwargs):
        work_paths.append(Path(destination))
        shutil.copyfile(source, destination)

    monkeypatch.setattr(app, "compress_pdf", compress)
    client = app.app.test_client()
    files = [("test_index", "example-intake.pdf", b"fixture-A"), ("test_index", "example-intake.pdf", b"fixture-B"),
             ("second_index", "example-intake.pdf", b"fixture-C"), ("second_index", "文書.pdf", b"fixture-D")]
    for index, name, content in files:
        response = client.post("/add-document", headers=BYPASS_HEADERS, data={
            "index_name": index, "file": (io.BytesIO(content), name),
        })
        assert response.status_code == 202

    sources = [Path(args[1]) for _, args in jobs]
    assert [p.read_bytes() for p in sources] == [content for _, _, content in files]
    assert len({p.parent for p in sources}) == len(files)
    for handler, args in jobs:
        handler(*args)
    library = Path(app.PDF_FOLDER)
    assert (library / "test_index/example-intake.pdf").read_bytes() == b"fixture-A"
    assert (library / "test_index/example-intake_1.pdf").read_bytes() == b"fixture-B"
    assert (library / "second_index/example-intake.pdf").read_bytes() == b"fixture-C"
    assert (library / "second_index/document.pdf").read_bytes() == b"fixture-D"
    assert len({p.parent for p in work_paths}) == len(files)
    assert all(not p.parent.exists() for p in sources + work_paths)


def test_upload_rejection_and_queue_failure_leave_no_pending_task(backend_module, monkeypatch):
    app = backend_module
    client = app.app.test_client()
    empty = client.post("/add-document", headers=BYPASS_HEADERS, data={"index_name": "test_index"})
    assert empty.status_code == 400 and empty.json["code"] == "invalid_file"

    def cannot_queue(*args):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(app, "notify_coordinator", lambda *args, **kwargs: None)
    monkeypatch.setattr(app.task_queue, "enqueue", cannot_queue)
    response = client.post("/add-document", headers=BYPASS_HEADERS, data={
        "index_name": "test_index", "file": (io.BytesIO(b"test"), "example-queue-input.pdf"),
    })
    assert response.status_code == 500
    assert not list(Path(app.TMP_FOLDER).glob(".upload-*"))
    assert [t["status"] for t in app.task_status.values()] == ["failed"]


def test_upload_task_reports_antivirus_readiness_failure(backend_module, tmp_path, monkeypatch):
    upload_path = tmp_path / "upload.pdf"
    upload_path.write_bytes(b"%PDF-1.4\n")

    def fake_wait_for_clamav(max_wait=None, return_message=False):
        if return_message:
            return False, "socket refused"
        return False

    monkeypatch.setattr(backend_module, "wait_for_clamav", fake_wait_for_clamav)
    backend_module.task_status.clear()

    backend_module.process_uploaded_file(
        "test_index",
        str(upload_path),
        "upload.pdf",
        "task-av",
        skip_av=False,
    )

    task = backend_module.task_status["task-av"]

    assert task["status"] == "failed"
    assert task["message"] == "Antivirus not ready"
    assert task["result"]["failed_files"] == ["upload.pdf"]
    assert task["result"]["failed_details"] == [
        {"file": "upload.pdf", "error": "Antivirus not ready: socket refused"}
    ]
    assert not upload_path.exists()


def test_zip_upload_task_reports_processed_duplicate_and_failed_files(backend_module, tmp_path, monkeypatch):
    zip_path = tmp_path / "upload.zip"
    with zipfile.ZipFile(zip_path, "w") as zip_file:
        zip_file.writestr("good.pdf", b"good")
        zip_file.writestr("duplicate.pdf", b"duplicate")
        zip_file.writestr("failed.pdf", b"failed")

    class FakeWriter:
        def commit(self):
            pass

    class FakeIndex:
        def writer(self):
            return FakeWriter()

    def fake_process_single_file(file_path, index_name, ix=None, writer=None, coordinator_task_id=None):
        filename = Path(file_path).name
        if filename == "duplicate.pdf":
            return "duplicate"
        if filename == "failed.pdf":
            raise RuntimeError("cannot process")
        return True

    monkeypatch.setattr(backend_module, "create_or_open_index", lambda index_name, check_access=False: (FakeIndex(), index_name))
    monkeypatch.setattr(backend_module, "process_single_file", fake_process_single_file)
    backend_module.task_status.clear()

    backend_module.process_uploaded_file("test_index", str(zip_path), "upload.zip", "task-zip", skip_av=True)

    task = backend_module.task_status["task-zip"]
    result = task["result"]

    assert task["status"] == "done"
    assert result["processed_files"] == ["good.pdf"]
    assert result["duplicate_files"] == ["duplicate.pdf"]
    assert result["duplicates_skipped"] == 1
    assert result["failed_files"] == ["failed.pdf"]
    assert result["failed_details"] == [{"file": "failed.pdf", "error": "cannot process"}]


def test_zip_upload_pauses_after_current_document_when_coordinator_locks(backend_module, tmp_path, monkeypatch):
    zip_path = tmp_path / "upload.zip"
    with zipfile.ZipFile(zip_path, "w") as zip_file:
        zip_file.writestr("first.pdf", b"first")
        zip_file.writestr("second.pdf", b"second")

    events = []
    commits = []

    class FakeCoordinator:
        enabled = True
        poll_seconds = 0.01
        wrapup_seconds = 0
        default_seconds_per_document = 20

        def __init__(self):
            self.status_calls = 0

        def get_status(self):
            self.status_calls += 1
            if self.status_calls in {2, 3}:
                return {
                    "enabled": True,
                    "available": True,
                    "restricted": True,
                    "reason": "Jellyfin stream active",
                    "checked_at": "now",
                    "source": "test",
                    "error": None,
                }
            return {
                "enabled": True,
                "available": True,
                "restricted": False,
                "reason": "",
                "checked_at": "now",
                "source": "test",
                "error": None,
            }

        def notify(self, action, payload=None):
            events.append(action)
            return True

    class FakeWriter:
        def commit(self, *args, **kwargs):
            commits.append("commit")

        def cancel(self):
            pass

    class FakeIndex:
        def writer(self):
            return FakeWriter()

    def fake_process_single_file(file_path, index_name, ix=None, writer=None, coordinator_task_id=None):
        return True

    monkeypatch.setattr(backend_module, "job_coordinator", FakeCoordinator())
    monkeypatch.setattr(
        backend_module,
        "create_or_open_index",
        lambda index_name, check_access=False: (FakeIndex(), index_name),
    )
    monkeypatch.setattr(backend_module, "process_single_file", fake_process_single_file)
    monkeypatch.setattr(
        backend_module,
        "estimate_remaining_indexing_seconds",
        lambda remaining_count, durations=None: remaining_count * 60,
    )
    backend_module.task_status.clear()

    backend_module.process_uploaded_file(
        "test_index",
        str(zip_path),
        "upload.zip",
        "task-zip-pause",
        skip_av=True,
    )

    task = backend_module.task_status["task-zip-pause"]
    result = task["result"]
    state = backend_module.load_coordinator_state_file()

    assert task["status"] == "done"
    assert result["processed_files"] == ["first.pdf", "second.pdf"]
    assert "task_blocked" in events
    assert "task_resumed" in events
    assert len(commits) >= 2
    assert state["paused_tasks"] == {}


def test_admin_can_inspect_archived_roles(backend_module, tmp_path, monkeypatch):
    roles_path = tmp_path / 'missing' / 'roles.json'
    monkeypatch.setattr(backend_module, 'ROLE_CONFIG_PATH', str(roles_path))
    client = backend_module.app.test_client()
    assert backend_module.load_roles() == {}
    backend_module.save_roles({'198.51.100.1': 'reader'})
    response = client.get('/roles', headers={'Tailscale-User-Login': 'admin@example.com'})
    assert response.status_code == 200
    assert response.json == {'198.51.100.1': 'reader'}


def test_test_bypass_requires_explicit_test_mode(backend_module, monkeypatch):
    monkeypatch.delenv("PDFSEARCH_TEST_MODE", raising=False)
    with backend_module.app.test_request_context(headers=BYPASS_HEADERS):
        assert backend_module.is_test_bypass_request() is False


def test_test_bypass_rejects_short_tokens_even_in_test_mode(backend_module, monkeypatch):
    monkeypatch.setenv("PDFSEARCH_TEST_MODE", "true")
    monkeypatch.setenv("TEST_BYPASS_TOKEN", "short-token")
    with backend_module.app.test_request_context(headers={"X-Test-Bypass": "short-token"}):
        assert backend_module.is_test_bypass_request() is False


def test_test_bypass_rejects_wrong_token(backend_module):
    with backend_module.app.test_request_context(headers={"X-Test-Bypass": "x" * 40}):
        assert backend_module.is_test_bypass_request() is False
    with backend_module.app.test_request_context(headers=BYPASS_HEADERS):
        assert backend_module.is_test_bypass_request() is True


def test_mail_token_comparison_rejects_missing_and_wrong_values(backend_module):
    assert backend_module.mail_token_matches("mail-token") is True
    assert backend_module.mail_token_matches("wrong") is False
    assert backend_module.mail_token_matches(None) is False
    assert backend_module.mail_token_matches("") is False


def test_exact_value_matcher_finds_occurrence_overlapping_a_rejected_one(backend_module):
    value = "a-a-1-a-a"
    # The first occurrence follows `2`; its last `a` starts the valid second one.
    text = "2-a-a-1-a-a-a-1-a-a"
    assert backend_module.build_exact_value_matcher(value, min_runs=1)(text) is True
    assert backend_module.NumericValueIndex(text).contains(backend_module.value_runs(value)) is True


def test_value_index_finds_values_with_shared_runs(backend_module):
    text = " ".join(f"RE-2024-{index:05d}" for index in range(2000))
    wanted = {("re", "2024", "01999"), ("re", "2024", "99999")}
    index = backend_module.NumericValueIndex(text, wanted=wanted)
    assert index.contains(["re", "2024", "01999"]) is True
    assert index.contains(["re", "2024", "99999"]) is False
    assert index.entry_count == 1


def test_similarity_reads_each_document_once_even_beyond_budget(backend_module, monkeypatch):
    source = " ".join(f"ID{index}-1" for index in range(50))
    documents = {"source": source}
    documents.update({
        f"other-{number}": " ".join(f"ID{index}-1" for index in range(50))
        for number in range(3)
    })
    ix = index_test_documents(backend_module, documents)
    monkeypatch.setattr(backend_module, "SIMILARITY_MAX_SCANNED_CHARS", len(source) * 2)
    with ix.searcher() as searcher:
        reads = []
        original = searcher.stored_fields

        def counting_stored_fields(docnum):
            reads.append(docnum)
            return original(docnum)

        monkeypatch.setattr(searcher, "stored_fields", counting_stored_fields)
        backend_module.select_similarity_terms(searcher, ix.schema, source, min_document_frequency=2)

    assert len(reads) == len(set(reads))
    assert len(reads) <= 2


def test_similarity_with_shared_invoice_prefix_scales_linearly(backend_module):
    import time

    numbers = [f"RE-2024-{index:05d}" for index in range(1000)]
    register = "Register " + " ".join(numbers)
    ix = index_test_documents(backend_module, {"source": register, "copy": register})
    with ix.searcher() as searcher:
        started = time.perf_counter()
        selected = backend_module.select_similarity_terms(
            searcher, ix.schema, register, min_document_frequency=2
        )
        elapsed = time.perf_counter() - started
    assert any(isinstance(key, tuple) for _, key in selected)
    assert elapsed < 2.0


def test_superscript_digit_is_not_treated_as_value(backend_module):
    ix = index_test_documents(backend_module, {"doc": "Fläche m²-kWh"})
    candidates = list(backend_module.iter_similarity_candidates(ix.schema["content"].analyzer, "Fläche m²-kWh"))
    assert all(not isinstance(key, tuple) for key, _ in candidates)
    assert backend_module.is_numeric_similarity_term("m²") is False
    assert backend_module.is_long_number("1²²²²²²²") is False


def test_similarity_results_need_the_exact_long_number(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "Rechnung RE-2024-1-00123",
        "partner": "Mahnung RE-2024-1-00123",
        "other": "Gutschrift RE-2024-2-00123",
    })
    terms, results = backend_module.find_similar_documents(ix, "Rechnung RE-2024-1-00123", exclude_id="source")
    assert "re-2024-1-00123" in terms
    assert [result["id"] for result in results] == ["partner"]


@pytest.mark.parametrize("query", [
    "RE-2024-1-00123",
    "(RE-2024-1-00123)",
    "content:RE-2024-1-00123",
    "(content:\"RE-2024-1-00123\")",
])
def test_search_long_number_is_exact_in_groups_and_fields(backend_module, query):
    index_test_documents(backend_module, {
        "exact": "Rechnung RE-2024-1-00123",
        "other": "Rechnung RE-2024-2-00123",
    })
    assert search_ids(backend_module, query) == ["exact"]


def test_value_index_with_one_very_long_wanted_value_is_linear(backend_module):
    import time

    runs = ["segment"] * 1000
    runs[500] = "2024"
    chunk = "-".join(runs)
    started = time.perf_counter()
    for _ in range(10):
        index = backend_module.NumericValueIndex(chunk, wanted={tuple(runs), ("segment", "2024")})
    assert time.perf_counter() - started < 0.5
    assert index.contains(["segment", "2024"]) is True
    assert index.contains(runs) is False  # Longer than VALUE_INDEX_MAX_RUNS.


def test_similarity_read_budget_counts_every_fetched_document(backend_module, monkeypatch):
    source = "Kunde 4711815"
    documents = {"source": source}
    documents.update({f"big-{index}": "Kunde 4711815 " + "x" * 5000 for index in range(20)})
    ix = index_test_documents(backend_module, documents)
    monkeypatch.setattr(backend_module, "SIMILARITY_MAX_SCANNED_CHARS", 6000)
    with ix.searcher() as searcher:
        read_chars = []
        original = searcher.stored_fields

        def counting_stored_fields(docnum):
            fields = original(docnum)
            read_chars.append(len(fields.get("content") or ""))
            return fields

        monkeypatch.setattr(searcher, "stored_fields", counting_stored_fields)
        backend_module.select_similarity_terms(searcher, ix.schema, source, min_document_frequency=2)

    assert sum(read_chars) <= 6000 + 5100


def test_similarity_counts_exact_long_number_in_title(backend_module):
    ix = index_test_documents(backend_module, {
        "source": "Rechnung RE-2024-1-00123",
        "partner": "Mahnung RE-2024-1-00123",
        "titled": "Gutschrift",
    })
    writer = ix.writer()
    writer.update_document(id="titled", title="RE-2024-1-00123 credit-note.pdf", path="/tmp/titled.pdf", content="Gutschrift", years="2024")
    writer.commit()
    _, results = backend_module.find_similar_documents(ix, "Rechnung RE-2024-1-00123", exclude_id="source")
    assert sorted(result["id"] for result in results) == ["partner", "titled"]


@pytest.mark.parametrize("query", [
    "Rechnung RE-2024-1-00123",
    "RE-2024-1-00123^2",
    "Rechnung AND (RE-2024-1-00123)",
    "\"RE-2024-1-00123\" Rechnung",
    "title:RE-2024-1-00123 OR content:RE-2024-1-00123",
    "\"Rechnung RE-2024-1-00123\"",
    "RE-2024-1-00123~",
])
def test_search_long_number_is_exact_inside_query_syntax(backend_module, query):
    index_test_documents(backend_module, {
        "exact": "Rechnung RE-2024-1-00123",
        "other": "Rechnung RE-2024-2-00123",
    })
    assert search_ids(backend_module, query) == ["exact"]


def test_search_excluding_long_number_excludes_only_exact(backend_module):
    index_test_documents(backend_module, {
        "exact": "Rechnung RE-2024-1-00123",
        "other": "Rechnung RE-2024-2-00123",
    })
    assert search_ids(backend_module, "Rechnung NOT RE-2024-1-00123") == ["other"]


def test_search_field_scoped_amount_variants_stay_in_field(backend_module):
    index_test_documents(backend_module, {"amount": "Betrag 123,46 EUR"})
    assert search_ids(backend_module, "title:123,45") == []
    assert search_ids(backend_module, "content:123,45") == ["amount"]


def test_value_indexes_share_one_wanted_lookup(backend_module):
    wanted = backend_module.WantedValues({("re", "1"), ("x", "2")})
    first = backend_module.NumericValueIndex("re-1", wanted=wanted)
    second = backend_module.NumericValueIndex("x-2", wanted=wanted)
    assert first._wanted is second._wanted is wanted.values
    assert first.contains(["re", "1"]) and second.contains(["x", "2"])


def test_search_quoted_phrase_checks_the_number_at_the_phrase(backend_module):
    index_test_documents(backend_module, {
        "exact": "Rechnung:\n RE-2024-1-00123 offen",
        "elsewhere": "Rechnung RE-2024-2-00123. Gutschrift zu RE-2024-1-00123.",
    })
    assert search_ids(backend_module, '"Rechnung RE-2024-1-00123"') == ["exact"]


def test_exact_value_matcher_with_phrase(backend_module):
    contains = backend_module.build_exact_value_matcher("Rechnung RE-2024-1-00123", min_runs=1)
    assert contains("Die Rechnung - RE-2024-1-00123 ist offen") is True
    assert contains("Rechnung RE-2024-1-00123-4") is False
    assert contains("Rechnung RE-2024-2-00123 und RE-2024-1-00123") is False


@pytest.mark.parametrize("text,expected", [
    ("2024-12-11-Rechnung 1234567 - Telekom.pdf", True),
    ("Rechnung:1234567", True),
    ("Rechnung 1234567-4", False),
    ("Rechnung 9-1234567", False),
])
def test_exact_value_matcher_phrase_boundaries(backend_module, text, expected):
    contains = backend_module.build_exact_value_matcher("Rechnung 1234567", min_runs=1)
    assert contains(text) is expected


def test_search_quoted_phrase_finds_label_with_colon_and_date_prefix(backend_module):
    index_test_documents(backend_module, {
        "colon": "Rechnung:1234567",
        "dated": "2024-12-11-Rechnung 1234567 - Telekom",
        "other": "Rechnung 1234567-4",
    })
    assert sorted(search_ids(backend_module, '"Rechnung 1234567"')) == ["colon", "dated"]


@pytest.mark.parametrize("query", ["1234567", "\"Rechnung 1234567\"", "RE-2024-1-00123"])
def test_search_long_number_followed_by_file_extension(backend_module, query):
    ix = index_test_documents(backend_module, {"other": "Rechnung 1234567-4 RE-2024-2-00123.pdf"})
    writer = ix.writer()
    writer.update_document(id="titled", title="Rechnung 1234567.pdf RE-2024-1-00123.pdf",
                           path="/tmp/titled.pdf", content="Telekom", years="2024")
    writer.commit()
    assert search_ids(backend_module, query) == ["titled"]


def test_search_quoted_phrase_with_slop_keeps_exact_number(backend_module):
    ix = index_test_documents(backend_module, {
        "gap": "Rechnung Nummer 1234567",
        "other": "Rechnung Nummer 1234567-4. Gutschrift zu 1234567.",
    })
    writer = ix.writer()
    writer.update_document(id="titled", title="Rechnung 1234567.pdf", path="/tmp/titled.pdf",
                           content="Telekom", years="2024")
    writer.commit()
    assert sorted(search_ids(backend_module, '"Rechnung 1234567"~3')) == ["gap", "titled"]


@pytest.mark.parametrize("query", [
    "4711815 OR 4711816",
    "rechnung OR 4711815",
    "telekom OR RE-2024-1-00123",
    "telekom OR \"Rechnung 4711815\"",
    "rechnung OR (4711815)",
    "content:(rechnung 4711815)",
    "rechnung (content:4711815 telekom)",
])
def test_search_long_number_in_later_or_operand_and_nested_groups(backend_module, query):
    index_test_documents(backend_module, {
        "exact": "Rechnung 4711815 RE-2024-1-00123 Telekom",
        "other": "Rechnung 4711815-4 RE-2024-2-00123 Telekom",
    })
    response = backend_module.app.test_client().get(
        "/search", query_string={"index_name": "test_index", "q": query}, headers=BYPASS_HEADERS
    )
    assert response.status_code == 200
    ids = [result["id"] for result in response.json]
    assert "exact" in ids
    if " OR " not in query:
        assert ids == ["exact"]


@pytest.mark.parametrize("query", ["rechnung 1-2-3-4-5-6-7", "\"1-2-3-4-5-6-7\" rechnung"])
def test_search_with_unindexable_long_number_does_not_fail(backend_module, query):
    index_test_documents(backend_module, {"doc": "Rechnung"})
    response = backend_module.app.test_client().get(
        "/search", query_string={"index_name": "test_index", "q": query}, headers=BYPASS_HEADERS
    )
    assert response.status_code == 200


def test_fuzzy_search_stops_at_time_limit_and_keeps_results(backend_module, monkeypatch):
    index_test_documents(backend_module, {"exact": "Betrag 123,45", "variant": "Betrag 123,46"})
    import search_query

    monkeypatch.setattr(search_query, "FUZZY_SEARCH_TIME_LIMIT_SECONDS", 0.0)
    response = backend_module.app.test_client().get(
        "/search", query_string={"index_name": "test_index", "q": "123,45"}, headers=BYPASS_HEADERS
    )
    assert response.status_code == 200
    assert response.json[0]["id"] == "exact"


def test_fuzzy_search_time_limit_keeps_hits_found_so_far(backend_module, monkeypatch):
    index_test_documents(backend_module, {"variant": "Betrag 123,46", "exact": "Betrag 123,45"})
    import search_query

    original = search_query.TimeLimitCollector

    class TimesOutAfterFirstHit(original):
        def collect_matches(self):
            for sub_docnum in self.child.matches():
                self.child.collect(sub_docnum)
                raise search_query.TimeLimit

    monkeypatch.setattr(search_query, "TimeLimitCollector", TimesOutAfterFirstHit)
    assert search_ids(backend_module, "123,45") == ["exact", "variant"]


@pytest.mark.parametrize("text", ["Kunde RE 2024 00123", "Kunde RE - 2024 - 00123"])
def test_search_long_value_with_ocr_spacing(backend_module, text):
    index_test_documents(backend_module, {"spaced": text, "other": "Kunde RE 2024 2 00123"})
    assert search_ids(backend_module, "RE-2024-00123") == ["spaced"]
    assert search_ids(backend_module, "Kunde RE-2024-00123") == ["spaced"]


def test_similarity_verifies_small_documents_first(backend_module, monkeypatch):
    big = "Kunde RE-2024-1-00123 " + " ".join(f"wort{index}" for index in range(5000))
    documents = {"source": "Kunde RE-2024-1-00123", "big": big}
    documents.update({f"small-{index}": "Kunde RE-2024-1-00123" for index in range(3)})
    ix = index_test_documents(backend_module, documents)
    with ix.searcher() as searcher:
        read = []
        original = searcher.stored_fields

        def counting_stored_fields(docnum):
            fields = original(docnum)
            read.append(fields["id"])
            return fields

        monkeypatch.setattr(searcher, "stored_fields", counting_stored_fields)
        backend_module.select_similarity_terms(
            searcher, ix.schema, "Kunde RE-2024-1-00123", min_document_frequency=2
        )
    assert read[-1] == "big"


@pytest.mark.parametrize("value,expected", [
    ("12.345,67", True),
    ("1.234.567,89", True),
    ("1,234,567.89", True),
    ("12345,67", True),
    ("-12.345,67 €", True),
    ("01.02.2024", False),
    ("4711815", False),
    ("RE-2024-1-00123", False),
])
def test_is_amount(backend_module, value, expected):
    assert backend_module.is_amount(value) is expected
    assert backend_module.is_long_number(value) is (not expected)


@pytest.mark.parametrize("query", ["12.345,67", "content:12.345,67", "\"12.345,67\""])
def test_search_large_amount_also_finds_near_variants(backend_module, query):
    index_test_documents(backend_module, {
        "exact": "Betrag 12.345,67 EUR",
        "variant": "Betrag 12.345,68 EUR",
    })
    assert search_ids(backend_module, query) == ["exact", "variant"]


def test_search_long_number_in_query_still_disables_variants(backend_module):
    index_test_documents(backend_module, {
        "exact": "Kunde 4711815",
        "variant": "Kunde 4711816",
    })
    assert search_ids(backend_module, "Kunde 4711815") == ["exact"]


class FakeCloudResponse:
    def __init__(self, status_code=200, payload=None, chunks=(), headers=None):
        self.status_code = status_code
        self.payload = payload
        self.chunks = chunks
        self.headers = headers or {}
        self.text = ""
        self.closed = False

    def json(self):
        if self.payload is None:
            raise ValueError("no JSON")
        return self.payload

    def iter_content(self, chunk_size):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True


def graph_error(status_code, code, headers=None):
    return FakeCloudResponse(status_code, {"error": {"code": code, "message": ""}}, headers=headers)


@pytest.fixture
def onedrive(backend_module, monkeypatch):
    """A connected OneDrive account whose HTTP answers come from `onedrive.answers`."""
    class OneDrive:
        answers = []
        calls = []
        waits = []

    drive = OneDrive()
    drive.answers, drive.calls, drive.waits = [], [], []
    backend_module.MICROSOFT_GRAPH_CLIENT_ID = "client-id"
    drive.connection = backend_module.upsert_cloud_connection({
        "id": "onedrive-retry",
        "provider": "onedrive",
        "display_name": "OneDrive",
        "status": "connected",
        "token": {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": backend_module.utc_expires_at(3600),
        },
        "account": {"userPrincipalName": "user@example.com"},
    })

    def fake_request(method, url, **kwargs):
        drive.calls.append((method, url, kwargs["headers"]["Authorization"]))
        answer = drive.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(backend_module.requests, "request", fake_request)
    monkeypatch.setattr(backend_module.time, "sleep", drive.waits.append)
    return drive


def test_temporary_cloud_errors_are_retried(backend_module, onedrive):
    onedrive.answers = [
        graph_error(500, "UnknownError"),
        graph_error(429, "TooManyRequests", headers={"Retry-After": "40"}),
        backend_module.requests.ConnectionError("reset"),
        FakeCloudResponse(200, {"value": [{"name": "a"}]}),
    ]
    assert backend_module.onedrive_list_children(onedrive.connection, "") == [{"name": "a"}]
    assert onedrive.waits == [2, 40, 15]


def test_permanent_cloud_errors_are_not_retried(backend_module, onedrive):
    onedrive.answers = [graph_error(404, "itemNotFound")]
    with pytest.raises(RuntimeError, match=r"HTTP 404"):
        backend_module.microsoft_graph_json(onedrive.connection, "GET", "/me/drive/root")
    assert onedrive.waits == []


def test_cloud_retries_end_after_the_last_delay(backend_module, onedrive):
    attempts = len(backend_module.CLOUD_RETRY_DELAYS_SECONDS) + 1
    onedrive.answers = [graph_error(503, "serviceNotAvailable") for _ in range(attempts)]
    with pytest.raises(RuntimeError, match=r"HTTP 503"):
        backend_module.microsoft_graph_json(onedrive.connection, "GET", "/me/drive/root")
    assert onedrive.waits == list(backend_module.CLOUD_RETRY_DELAYS_SECONDS)


def test_cloud_request_that_creates_something_is_not_sent_twice(backend_module, onedrive):
    onedrive.answers = [backend_module.requests.ConnectionError("reset")]
    with pytest.raises(backend_module.requests.ConnectionError):
        backend_module.microsoft_graph_json(onedrive.connection, "POST", "/me/drive/root/children", json={})
    assert onedrive.waits == []


def test_browser_requests_wait_only_briefly_for_the_cloud(backend_module, onedrive):
    request = lambda: backend_module.microsoft_graph_json(onedrive.connection, "GET", "/me/drive/root")
    with backend_module.app.test_request_context("/"):
        onedrive.answers = [graph_error(503, "busy"), FakeCloudResponse(200, {"id": "root"})]
        assert request() == {"id": "root"}
        assert onedrive.waits == [2]
        # No second attempt before the time that the provider asks for, and none after a timeout.
        for answer, error in (
            (graph_error(503, "busy", headers={"Retry-After": "300"}), RuntimeError),
            (backend_module.requests.Timeout("slow"), backend_module.requests.Timeout),
        ):
            onedrive.answers = [answer]
            with pytest.raises(error):
                request()
    assert onedrive.waits == [2]


def test_retry_after_is_respected(backend_module, onedrive):
    later = (datetime.now(timezone.utc) + timedelta(seconds=100)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    onedrive.answers = [
        graph_error(429, "busy", headers={"Retry-After": later}),
        graph_error(429, "busy", headers={"Retry-After": "nonsense"}),
        graph_error(429, "busy", headers={"Retry-After": "3600"}),
    ]
    with pytest.raises(RuntimeError, match="HTTP 429"):
        backend_module.microsoft_graph_json(onedrive.connection, "GET", "/me/drive/root")
    assert 95 <= onedrive.waits[0] <= 100
    assert onedrive.waits[1:] == [5]


@pytest.mark.parametrize("failure", ["timeout", 429, 503, 500])
def test_change_by_path_is_sent_once(backend_module, onedrive, monkeypatch, tmp_path, failure):
    """Somebody else may replace the file while we wait."""
    timeout = backend_module.requests.Timeout
    error = timeout if failure == "timeout" else RuntimeError
    local_file = tmp_path / "a.pdf"
    local_file.write_bytes(b"content")

    def answer():
        return timeout("slow") if failure == "timeout" else graph_error(failure, "busy", headers={"Retry-After": "1"})

    onedrive.answers = [answer()]
    with pytest.raises(error):
        backend_module.delete_onedrive_file_by_path(onedrive.connection, "Tracked/a.pdf")
    # The upload looks up the folder first.
    onedrive.answers = [FakeCloudResponse(200, {"id": "root"}), answer()]
    with pytest.raises(error):
        backend_module.upload_onedrive_file_to_path(onedrive.connection, "a.pdf", str(local_file))
    monkeypatch.setattr(backend_module, "refresh_dropbox_token_if_needed", lambda connection, force=False: connection)
    onedrive.answers = [answer()]
    with pytest.raises(error):
        backend_module.delete_dropbox_file_by_path({"provider": "dropbox", "token": {}}, "Tracked/a.pdf")
    assert onedrive.waits == []
    assert onedrive.answers == []


def test_onedrive_pdf_without_a_type_is_an_error(backend_module, onedrive, monkeypatch):
    monkeypatch.setattr(backend_module, "ensure_onedrive_remote_folder_path", lambda *_args: {})
    children = [{"name": "notes.pdf", "package": {}}, {"name": "odd"}, {"id": "1", "name": "a.pdf", "file": {}}]
    onedrive.answers = [FakeCloudResponse(200, {"value": children})]
    assert [item["title"] for item in backend_module.list_onedrive_pdf_files(onedrive.connection, "")] == ["a.pdf"]
    onedrive.answers = [FakeCloudResponse(200, {"value": [{"id": "1", "name": "a.pdf"}]})]
    with pytest.raises(RuntimeError, match="incomplete file list"):
        backend_module.list_onedrive_pdf_files(onedrive.connection, "")


def test_onedrive_subfolders_are_listed_by_id(backend_module, onedrive, monkeypatch):
    """So a folder is found also if somebody renames or moves it during the listing."""
    monkeypatch.setattr(backend_module, "ensure_onedrive_remote_folder_path", lambda *_args: {})
    onedrive.answers = [
        FakeCloudResponse(200, {"value": [{"id": "A!1", "name": "a", "folder": {}}]}),
        FakeCloudResponse(200, {"value": [{"id": "A!2", "name": "b.pdf", "file": {}}]}),
    ]
    file, = backend_module.list_onedrive_pdf_files(onedrive.connection, "Tracked")
    assert (file["relative_path"], file["remote_path"]) == ("a/b.pdf", "Tracked/a/b.pdf")
    assert [url.partition("/me/drive")[2] for _, url, _ in onedrive.calls] == [
        "/root:/Tracked:/children", "/items/A%211/children"]


@pytest.mark.parametrize("provider", ["onedrive", "google_drive"])
@pytest.mark.parametrize("confirmed", [True, False])
def test_folder_deleted_during_a_cloud_listing_is_left_out(backend_module, monkeypatch, provider, confirmed):
    def folder(name):
        return {"id": name, "name": name, "folder": {}, "mimeType": backend_module.GOOGLE_DRIVE_FOLDER_MIME_TYPE}

    def pdf(name):
        return {"id": name, "name": name, "file": {}, "mimeType": "application/pdf"}

    # Somebody deletes "old" while its subfolder is listed.
    answers = {
        "root": [[folder("old"), folder("new")], [folder("new")] if confirmed else [folder("old"), folder("new")]],
        "old": [[pdf("a.pdf"), folder("inner")], None],
        "inner": [None],
        "new": [[pdf("b.pdf")]],
    }

    def list_children(_connection, parent, folder_id=None):
        answer = answers[folder_id or parent or "root"].pop(0)
        if answer is None:
            raise backend_module.CloudRequestError("Cloud", graph_error(404, "itemNotFound"))
        return answer

    monkeypatch.setattr(backend_module, f"ensure_{provider}_remote_folder_path", lambda *_args: {"id": "root"})
    monkeypatch.setattr(backend_module, f"{provider}_list_children", list_children)
    if provider == "google_drive":
        monkeypatch.setattr(backend_module, "google_drive_json", lambda *a, **k: {
            "id": "root", "startPageToken": "first", "newStartPageToken": "last", "changes": []})
    list_files = getattr(backend_module, f"list_{provider}_pdf_files")
    if confirmed:
        assert [item["relative_path"] for item in list_files({}, "")] == ["new/b.pdf"]
    else:
        # Not deleted, so its files must stay in the index.
        with pytest.raises(RuntimeError, match="HTTP 404"):
            list_files({}, "")


@pytest.mark.parametrize("last_page", [{}, {"value": None}, {"error": "odd"}])
def test_incomplete_onedrive_listing_is_an_error(backend_module, onedrive, last_page):
    onedrive.answers = [
        FakeCloudResponse(200, {"value": [{"name": "a"}], "@odata.nextLink": "https://example.com/next"}),
        FakeCloudResponse(200, last_page),
    ]
    with pytest.raises(RuntimeError, match="incomplete file list"):
        backend_module.onedrive_list_children(onedrive.connection, "")


@pytest.mark.parametrize("pages,complete", [
    ([{"files": [{"id": "1"}], "nextPageToken": "2"}, {"files": []}], True),
    ([{"files": [{"id": "1"}], "nextPageToken": "2"}, {}], False),
    ([{"files": [{"id": "1"}], "incompleteSearch": True}], False),
])
def test_incomplete_google_drive_listing_is_an_error(backend_module, monkeypatch, pages, complete):
    monkeypatch.setattr(backend_module, "google_drive_json", lambda *_args, **_kwargs: pages.pop(0))
    if complete:
        assert backend_module.google_drive_list_files({}, "query", "id") == [{"id": "1"}]
        return
    with pytest.raises(RuntimeError, match="incomplete file list"):
        backend_module.google_drive_list_files({}, "query", "id")


@pytest.mark.parametrize("pages,complete", [
    ([{"entries": [], "has_more": True, "cursor": "c"}, {"entries": [], "has_more": False, "cursor": "last"}], True),
    ([{"entries": [], "has_more": True, "cursor": "c"}, {"has_more": False}], False),
    ([{"entries": []}], False),
    ([{"entries": [], "has_more": True}], False),
])
def test_incomplete_dropbox_listing_is_an_error(backend_module, monkeypatch, pages, complete):
    monkeypatch.setattr(backend_module, "ensure_dropbox_remote_folder_path", lambda *_args: {})
    monkeypatch.setattr(backend_module, "dropbox_json", lambda *_args, **_kwargs: pages.pop(0))
    if complete:
        assert backend_module.list_dropbox_pdf_files({}, "") == []
        return
    with pytest.raises(RuntimeError, match="incomplete file list"):
        backend_module.list_dropbox_pdf_files({}, "")


def test_parallel_syncs_renew_a_token_once(backend_module, onedrive, monkeypatch):
    expired = dict(onedrive.connection, token=dict(
        onedrive.connection["token"], expires_at="2026-01-01T00:00:00Z"))
    backend_module.upsert_cloud_connection(expired)
    renewals = []

    def fake_post(url, data=None, timeout=None):
        renewals.append(data["refresh_token"])
        threading.Event().wait(0.2)
        if len(renewals) > 1:
            return FakeCloudResponse(400, {"error": "invalid_grant"})
        return FakeCloudResponse(200, {"access_token": "renewed", "refresh_token": "next", "expires_in": 3600})

    monkeypatch.setattr(backend_module.requests, "post", fake_post)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(
            backend_module.refresh_onedrive_token_if_needed(dict(expired), force=True)["token"]["access_token"]))
        for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert renewals == ["refresh-token"]
    assert results == ["renewed"] * 3
    stored = backend_module.get_cloud_connection("onedrive-retry")
    assert (stored["status"], stored["token"]["access_token"]) == ("connected", "renewed")


def test_parallel_syncs_share_a_failed_token_refresh(backend_module, onedrive, monkeypatch):
    attempts = []

    def fake_post(url, data=None, timeout=None):
        attempts.append(url)
        threading.Event().wait(0.05)
        return graph_error(503, "busy")

    monkeypatch.setattr(backend_module.requests, "post", fake_post)
    errors = []

    def refresh():
        try:
            backend_module.refresh_onedrive_token_if_needed(dict(onedrive.connection), force=True)
        except RuntimeError as error:
            errors.append(str(error))

    threads = [threading.Thread(target=refresh) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(attempts) == len(backend_module.CLOUD_RETRY_DELAYS_SECONDS) + 1
    assert errors == ["Unable to refresh OneDrive connection: busy"] * 3
    # A later call tries again.
    refresh()
    assert len(attempts) == 2 * (len(backend_module.CLOUD_RETRY_DELAYS_SECONDS) + 1)


def test_failed_token_refresh_keeps_a_new_login(backend_module, onedrive, monkeypatch):
    def fake_post(url, data=None, timeout=None):
        # The user logs in again while the old login is being renewed.
        backend_module.upsert_cloud_connection(dict(onedrive.connection, token=dict(
            onedrive.connection["token"], access_token="new-login")))
        return FakeCloudResponse(400, {"error": "invalid_grant"})

    monkeypatch.setattr(backend_module.requests, "post", fake_post)
    with pytest.raises(RuntimeError, match="invalid_grant"):
        backend_module.refresh_onedrive_token_if_needed(onedrive.connection, force=True)
    stored = backend_module.get_cloud_connection("onedrive-retry")
    assert (stored["status"], stored["token"]["access_token"]) == ("connected", "new-login")


def test_browser_request_does_not_wait_for_a_stuck_token_refresh(backend_module, onedrive, monkeypatch):
    monkeypatch.setattr(backend_module, "CLOUD_RETRY_MAX_WAIT_IN_REQUEST_SECONDS", 0.05)
    with backend_module.cloud_token_refresh_locks["onedrive-retry"]:
        with backend_module.app.test_request_context("/"):
            with pytest.raises(RuntimeError, match="being renewed"):
                backend_module.refresh_onedrive_token_if_needed(onedrive.connection, force=True)
            # A valid token needs no refresh.
            assert backend_module.refresh_onedrive_token_if_needed(onedrive.connection)["id"] == "onedrive-retry"


def test_interrupted_cloud_download_starts_again(backend_module, onedrive, tmp_path):
    target = tmp_path / "download-target" / "a.pdf"
    onedrive.answers = [
        FakeCloudResponse(200, chunks=[b"half", backend_module.requests.exceptions.ChunkedEncodingError("cut")]),
        FakeCloudResponse(200, chunks=[b"whole ", b"file"]),
    ]
    backend_module.download_onedrive_file(onedrive.connection, {"remote_item_id": "1"}, str(target))
    assert target.read_bytes() == b"whole file"
    assert [path.name for path in target.parent.iterdir()] == ["a.pdf"]


def test_long_sync_uses_the_renewed_token(backend_module, onedrive, monkeypatch):
    expired = dict(onedrive.connection, token=dict(
        onedrive.connection["token"], expires_at="2026-01-01T00:00:00Z"))
    backend_module.upsert_cloud_connection(expired)
    renewals = []

    def fake_post(url, data=None, timeout=None):
        renewals.append(data["refresh_token"])
        return FakeCloudResponse(200, {"access_token": "renewed", "refresh_token": "next", "expires_in": 3600})

    monkeypatch.setattr(backend_module.requests, "post", fake_post)
    onedrive.answers = [FakeCloudResponse(200, {}) for _ in range(3)]
    for _ in range(3):
        backend_module.microsoft_graph_json(expired, "GET", "/me/drive/root")
    assert renewals == ["refresh-token"]
    assert {authorization for _, _, authorization in onedrive.calls} == {"Bearer renewed"}


@pytest.fixture
def mirrored_index(backend_module, onedrive, monkeypatch):
    """A cloud index whose remote files and downloads the test controls."""
    class Mirror:
        pass

    mirror = Mirror()
    mirror.module = backend_module
    mirror.texts = {}
    mirror.broken = {}
    mirror.downloads = []
    mirror.statuses = []

    def remote_files(_connection, _path, cache=None):
        return [{
            "remote_item_id": name, "relative_path": name, "remote_path": f"Tracked/{name}", "title": name,
            "size": 1, "etag": text, "ctag": text, "last_modified_at": "2026-01-01T00:00:00Z",
        } for name, text in sorted(mirror.texts.items())]

    def download(_connection, remote_item, local_path):
        name = remote_item["relative_path"]
        mirror.statuses.append(backend_module.task_status[mirror.task_id]["status"])
        if name in mirror.broken:
            raise mirror.broken[name]
        mirror.downloads.append(name)
        write_text_pdf(Path(local_path), mirror.texts[name])

    def sync(task_id):
        mirror.task_id = task_id
        mirror.downloads.clear()
        backend_module.run_cloud_sync_task("test_index", task_id, "test")
        return backend_module.task_status[task_id]

    def titles(query):
        response = backend_module.app.test_client().get(
            "/search", query_string={"index_name": "test_index", "q": query}, headers=BYPASS_HEADERS)
        return sorted(hit["title"] for hit in response.json)

    monkeypatch.setattr(backend_module, "ensure_onedrive_remote_folder_path", lambda *_args: {"id": "folder"})
    monkeypatch.setattr(backend_module, "list_onedrive_pdf_files", remote_files)
    monkeypatch.setattr(backend_module, "download_onedrive_file", download)
    backend_module.save_index_config("test_index", {"mode": "cloud", "cloud": {
        "provider": "onedrive", "connection_id": "onedrive-retry", "remote_path": "Tracked",
        "display_root_name": "drive", "sync_enabled": False,
    }})
    mirror.sync, mirror.titles = sync, titles
    return mirror


def test_aborted_cloud_sync_continues_where_it_stopped(mirrored_index):
    mirrored_index.texts = {f"{name}.pdf": f"gemeinsam {name}" for name in "abcdef"}
    outage = RuntimeError("Microsoft Graph request failed (HTTP 503): busy")
    mirrored_index.broken = {f"{name}.pdf": outage for name in "cdef"}
    task = mirrored_index.sync("aborted")
    assert task["status"] == "failed"
    assert "HTTP 503" in task["message"]
    assert task["result"]["added_files"] == ["drive/a.pdf", "drive/b.pdf"]
    assert [item["file"] for item in task["result"]["failed_details"]] == \
        ["drive", "c.pdf", "d.pdf", "e.pdf", "f.pdf"]
    assert mirrored_index.downloads == ["a.pdf", "b.pdf"]
    # What was downloaded before the outage is searchable already.
    assert mirrored_index.titles("gemeinsam") == ["a.pdf", "b.pdf"]

    mirrored_index.broken = {}
    task = mirrored_index.sync("continued")
    assert task["status"] == "done"
    # f.pdf was not tried; the files that failed come last.
    assert mirrored_index.downloads == ["f.pdf", "c.pdf", "d.pdf", "e.pdf"]
    assert len(task["result"]["added_files"]) == 4
    assert mirrored_index.titles("gemeinsam") == [f"{name}.pdf" for name in "abcdef"]
    assert mirrored_index.sync("unchanged")["result"]["checked_documents"] == 6
    assert mirrored_index.downloads == []


def test_files_that_always_fail_do_not_keep_the_others_waiting(mirrored_index):
    mirrored_index.texts = {f"{name}.pdf": f"gemeinsam {name}" for name in "abcde"}
    # The provider says no to these files: the others are not affected at all.
    blocked = mirrored_index.module.CloudRequestError("Microsoft Graph", graph_error(403, "accessDenied"))
    mirrored_index.broken = {f"{name}.pdf": blocked for name in "abcd"}
    task = mirrored_index.sync("blocked")
    assert task["status"] == "done"
    assert task["result"]["failed_files"] == ["a.pdf", "b.pdf", "c.pdf", "d.pdf"]
    assert mirrored_index.titles("gemeinsam") == ["e.pdf"]

    # These errors could also be an outage. Then the sync stops, but the next one
    # begins with the other files.
    mirrored_index.texts["f.pdf"] = "gemeinsam f"
    odd = mirrored_index.module.CloudRequestError("Microsoft Graph", graph_error(500, "UnknownError"))
    mirrored_index.broken = {f"{name}.pdf": odd for name in "abcd"}
    assert mirrored_index.sync("odd")["status"] == "failed"
    assert mirrored_index.titles("gemeinsam") == ["e.pdf", "f.pdf"]


def test_every_failed_file_gets_its_turn(mirrored_index):
    mirrored_index.texts = {f"{name}.pdf": f"gemeinsam {name}" for name in "abcdef"}
    odd = mirrored_index.module.CloudRequestError("Microsoft Graph", graph_error(500, "UnknownError"))
    mirrored_index.broken = {f"{name}.pdf": odd for name in "abcdef"}
    for task_id in ("first", "second"):
        assert mirrored_index.sync(task_id)["status"] == "failed"
    # Now every file has failed once. Half of them work again.
    mirrored_index.broken = {f"{name}.pdf": odd for name in "abc"}
    for task_id in ("third", "fourth"):
        mirrored_index.sync(task_id)
    assert mirrored_index.titles("gemeinsam") == ["d.pdf", "e.pdf", "f.pdf"]


def test_sync_released_by_the_coordinator_still_continues_after_a_restart(mirrored_index, monkeypatch):
    module = mirrored_index.module
    answers = [{"restricted": True}, {"restricted": False}]
    saved = []

    class Coordinator:
        enabled, job_api_active = True, False
        default_seconds_per_document = wrapup_seconds = poll_seconds = 0

        def get_status(self):
            return answers.pop(0) if answers else {"restricted": False}

        def notify(self, action, _payload):
            saved.append((action, [state["job_type"] for state in module.list_paused_indexing_tasks().values()]))

    monkeypatch.setattr(module, "job_coordinator", Coordinator())
    mirrored_index.texts = {"a.pdf": "eins", "b.pdf": "zwei"}
    assert mirrored_index.sync("sync")["status"] == "done"
    job_type = module.CLOUD_INDEX_JOB_TYPE
    assert saved == [("task_blocked", [job_type]), ("task_resumed", [job_type]), ("task_started", [job_type]),
                     ("task_finished", [])]


_DRIVE_PDFS = {}


def drive_pdf(text):
    """The bytes of a small PDF with this text, the same for each call."""
    if text not in _DRIVE_PDFS:
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "file.pdf"
            write_text_pdf(path, text)
            _DRIVE_PDFS[text] = path.read_bytes()
    return _DRIVE_PDFS[text]


def drive_item(item_id, modified="2026-01-01", text=None, mime_type="application/pdf"):
    import hashlib
    content = drive_pdf(text or item_id)
    return {"id": item_id, "name": "a.pdf", "mimeType": mime_type, "modifiedTime": modified,
            "md5Checksum": hashlib.md5(content).hexdigest(), "size": str(len(content)), "text": text or item_id}


@pytest.fixture
def drive_index(backend_module, monkeypatch, tmp_path):
    """A Google Drive index with one folder; the test controls its items."""
    class Drive:
        items, downloads, changes = [], [], []
        lose_responses = 0  # Uploads whose answer gets lost after Google Drive saved the file.

        def sync(self):
            self.downloads.clear()
            task = f"sync-{len(self.changes)}-{len(self.downloads)}-{id(self.items)}"
            module.run_cloud_sync_task("test_index", task, "test")

        def indexed(self):
            """The stored fields of the cloud document and its metadata."""
            ix, _ = module.create_or_open_index("test_index", check_access=False)
            with ix.searcher() as searcher:
                documents = [dict(fields) for fields in searcher.all_stored_fields()]
            assert len(documents) == 1, documents
            return documents[0], module.get_document_metadata_entry("test_index", documents[0]["id"])

        def indexed_text(self):
            return self.indexed()[0]["content"].split()[0]

        def delete(self):
            self.changes.clear()
            document, metadata = self.indexed()
            module.delete_cloud_provider_document("test_index", metadata, document)
            return self.changes

        def edit(self, **kwargs):
            self.changes.clear()
            document, metadata = self.indexed()
            module.sync_cloud_provider_document_update("test_index", metadata, __file__, document, **kwargs)
            return self.changes

        def refuses_changes(self, message):
            for change in (self.edit, self.delete):
                with pytest.raises(RuntimeError, match=message):
                    change()
                assert self.changes == []

    module, drive = backend_module, Drive()
    (tmp_path / "drive").mkdir()

    class Answer:
        headers = {"Location": "https://upload"}
        status_code, content = 200, b"x"

        def json(self):
            method, endpoint = drive.changes[-1]
            return {"id": "new" if method == "POST" else endpoint.split("/files/")[1].split("?")[0]}

    class Metadata:
        def __init__(self, item_id):
            self.item = next((item for item in drive.items if item["id"] == item_id), {})

        def json(self):
            return {"id": self.item.get("id"), "md5Checksum": self.item.get("md5Checksum")}

    def request(_connection, method, endpoint, **_kwargs):
        endpoint = endpoint.replace(module.GOOGLE_DRIVE_UPLOAD_BASE_URL, "").split("?")[0]
        if method == "GET":
            return Metadata(endpoint.split("/files/")[1])
        drive.changes.append((method, endpoint))
        return Answer()

    def upload(_url, data, **_kwargs):
        """The PATCHed file gets the uploaded content."""
        import hashlib
        content = data.read()
        method, endpoint = drive.changes[-1]
        for item in drive.items:
            if method == "PATCH" and endpoint == f"/files/{item['id']}":
                item.update(content=content, md5Checksum=hashlib.md5(content).hexdigest())
        if drive.lose_responses:
            drive.lose_responses -= 1
            raise module.requests.ConnectionError("connection reset")
        return Answer()

    def download(_connection, item, path):
        drive.downloads.append(item["remote_item_id"])
        entry = next(entry for entry in drive.items if entry["id"] == item["remote_item_id"])
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(entry.get("content") or drive_pdf(entry["text"]))

    def children(_connection, query, _fields):
        return [] if "'root' in parents" not in query else [dict(item) for item in drive.items]

    def changes(_connection, method, endpoint, **kwargs):
        if endpoint == "/changes/startPageToken":
            return {"startPageToken": "start"}
        if endpoint == "/changes":
            return {"changes": [dict(fileId=item["id"], file=dict(item, parents=["root"]))
                                for item in drive.items], "newStartPageToken": "next"}
        return request(_connection, method, endpoint, **kwargs).json()

    monkeypatch.setattr(module, "google_drive_json", changes)
    monkeypatch.setattr(module, "google_drive_list_files", children)
    monkeypatch.setattr(module, "google_drive_folder_path", lambda *_args, **_kwargs: {"id": "root"})
    monkeypatch.setattr(module, "google_drive_request", request)
    monkeypatch.setattr(module, "get_google_drive_provider_config", lambda *_args: {"request_timeout_seconds": 1})
    monkeypatch.setattr(module.requests, "put", upload)
    monkeypatch.setattr(module, "download_google_drive_file", download)
    monkeypatch.setattr(module, "get_connected_provider_connection", lambda *_args: {"id": "connection"})
    monkeypatch.setattr(module, "validate_index_config_for_save", lambda _config: None)
    module.save_index_config("test_index", {"mode": "cloud", "cloud": {
        "provider": "google_drive", "connection_id": "connection", "remote_path": "Tracked",
        "root_path": str(tmp_path / "drive"), "sync_enabled": False}}, validate=False)
    return drive


@pytest.mark.parametrize("order", ["older first", "newer first"])
def test_google_drive_changes_the_file_whose_content_is_indexed(drive_index, order):
    """Several files with the same name: an edit or a deletion must not hit another one."""
    items = [drive_item("older", "2026-01-01"), drive_item("newer", "2026-02-01")]
    drive_index.items = items if order == "older first" else items[::-1]
    drive_index.sync()
    indexed = drive_index.indexed_text()
    assert indexed in {"older", "newer"}
    assert drive_index.delete() == [("DELETE", f"/files/{indexed}")]
    assert drive_index.edit() == [("PATCH", f"/files/{indexed}")]


def test_google_drive_changes_nothing_after_the_file_changed_in_drive(drive_index):
    drive_index.items = [drive_item("pdf", text="first")]
    drive_index.sync()
    drive_index.items = [drive_item("pdf", "2026-02-01", text="second")]
    drive_index.refuses_changes("changed in Google Drive")
    drive_index.sync()
    assert drive_index.indexed_text() == "second"
    assert drive_index.delete() == [("DELETE", "/files/pdf")]


def test_google_drive_changes_nothing_if_another_file_took_the_name(drive_index):
    drive_index.items = [drive_item("old")]
    drive_index.sync()
    drive_index.items = [drive_item("replacement")]
    drive_index.refuses_changes("changed in Google Drive")


def test_google_drive_same_content_twice_is_the_document_either_way(drive_index):
    drive_index.items = [drive_item("one", "2026-01-01", text="same"), drive_item("two", "2026-02-01", text="same")]
    drive_index.sync()
    assert drive_index.delete() == [("DELETE", "/files/two")]


def test_google_drive_file_that_is_gone_is_created_again_by_an_edit(drive_index):
    drive_index.items = [drive_item("old")]
    drive_index.sync()
    drive_index.items = []
    assert drive_index.edit() == [("POST", "/files")]
    assert drive_index.delete() == []


def test_google_drive_never_changes_a_folder_with_the_name_of_a_pdf(drive_index):
    drive_index.items = [drive_item("pdf")]
    drive_index.sync()
    drive_index.items = [drive_item("pdf"), drive_item("folder", "2026-02-01", mime_type="application/vnd.google-apps.folder")]
    assert drive_index.delete() == [("DELETE", "/files/pdf")]


def test_google_drive_document_without_checksum_needs_a_unique_name(drive_index, backend_module):
    """Cloud documents indexed by older versions have no checksum."""
    module = backend_module
    drive_index.items = [drive_item("only")]
    drive_index.sync()
    document, _ = drive_index.indexed()
    ix, _ = module.create_or_open_index("test_index", check_access=False)
    writer = ix.writer()
    document.pop(module.CLOUD_FILE_CHECKSUM_FIELD)
    writer.update_document(**document)
    writer.commit()
    drive_index.items = [drive_item("only")]
    assert drive_index.delete() == [("DELETE", "/files/only")]
    drive_index.items = [drive_item("only"), drive_item("other", "2026-02-01")]
    drive_index.refuses_changes("Several files")
    # A rebuild on the server indexes the cloud files again, with their checksums.
    module.perform_maintenance_task("test_index", "rebuild", "rebuild-task")
    assert module.task_status["rebuild-task"]["status"] == "done"
    assert drive_index.indexed()[0][module.CLOUD_FILE_CHECKSUM_FIELD]
    assert drive_index.delete() == [("DELETE", f"/files/{drive_index.indexed_text()}")]


@pytest.mark.parametrize("failure", [None, FileNotFoundError(), subprocess.CalledProcessError(2, "qpdf")])
def test_page_compression_uses_qpdf_and_reports_failure(backend_module, monkeypatch, failure):
    commands = []

    def run(command, check):
        commands.append(command)
        assert check
        if failure:
            raise failure

    monkeypatch.setattr(backend_module.subprocess, "run", run)
    assert backend_module.compress_pdf_page("in.pdf", "out.pdf") is (failure is None)
    assert [(command[0], command[-2:]) for command in commands] == [("qpdf", ["in.pdf", "out.pdf"])]


def append_to_drive_document(drive_index, module, tmp_path, monkeypatch, task_id):
    """qpdf is not in the test image: the PDFs are merged without compression."""
    import shutil
    monkeypatch.setattr(module, "prepare_pdf_for_merge", lambda path, **_kwargs: (path, []))
    monkeypatch.setattr(module, "compress_pdf", lambda source, target, **_kwargs: shutil.copyfile(source, target))
    document, _ = drive_index.indexed()
    extra = tmp_path / f"{task_id}.pdf"
    write_text_pdf(extra, "appended")
    drive_index.changes.clear()
    module.process_append_document("test_index", document["id"], str(extra), "extra.pdf", task_id, skip_av=True)
    return module.task_status[task_id]


def test_google_drive_append_changes_the_indexed_file(drive_index, backend_module, tmp_path, monkeypatch):
    drive_index.items = [drive_item("older", "2026-01-01"), drive_item("newer", "2026-02-01")]
    drive_index.sync()
    indexed = drive_index.indexed_text()
    assert append_to_drive_document(drive_index, backend_module, tmp_path, monkeypatch, "append")["status"] == "done"
    assert drive_index.changes == [("PATCH", f"/files/{indexed}")]
    document, _ = drive_index.indexed()
    item = next(item for item in drive_index.items if item["id"] == indexed)
    assert document[backend_module.CLOUD_FILE_CHECKSUM_FIELD] == item["md5Checksum"]
    assert "appended" in document["content"]


def test_google_drive_append_after_an_interrupted_sync_changes_nothing(drive_index, backend_module, tmp_path,
                                                                      monkeypatch):
    """The local copy is another file of the same name that is not indexed yet."""
    module = backend_module
    drive_index.items = [drive_item("indexed", "2026-01-01")]
    drive_index.sync()
    drive_index.items = [drive_item("indexed", "2026-01-01"), drive_item("other", "2026-02-01")]
    drive_index.downloads.clear()
    module.sync_google_drive_connection_folder("test_index", module.load_index_config("test_index"))
    assert drive_index.downloads == ["other"]
    task = append_to_drive_document(drive_index, module, tmp_path, monkeypatch, "append")
    assert (task["status"], "not the indexed version" in task["message"]) == ("failed", True)
    assert drive_index.changes == []
    assert drive_index.indexed_text() == "indexed"


@pytest.mark.parametrize("changed_meanwhile", [False, True])
def test_google_drive_failed_append_restores_only_an_unchanged_upload(drive_index, backend_module, tmp_path,
                                                                     monkeypatch, changed_meanwhile):
    module = backend_module
    drive_index.items = [drive_item("pdf", text="first")]
    drive_index.sync()
    original = drive_index.items[0]["md5Checksum"]
    for_schema = module.index_document_for_schema

    def commit_fails(ix, document):
        if "appended" in document.get("content", ""):
            if changed_meanwhile:  # Someone saved another version in Google Drive.
                drive_index.items[0].update(content=drive_pdf("by someone else"), md5Checksum="other")
            raise OSError("disk full")
        return for_schema(ix, document)

    monkeypatch.setattr(module, "index_document_for_schema", commit_fails)
    task = append_to_drive_document(drive_index, module, tmp_path, monkeypatch, "append")
    assert task["status"] == "failed"
    assert ("previous version is kept in" in task["message"]) == changed_meanwhile
    if changed_meanwhile:
        assert drive_index.changes == [("PATCH", "/files/pdf")]
        assert drive_index.items[0]["md5Checksum"] == "other"
    else:
        assert drive_index.changes == [("PATCH", "/files/pdf"), ("PATCH", "/files/pdf")]
        assert drive_index.items[0]["md5Checksum"] == original
    assert drive_index.indexed_text() == "first"


@pytest.mark.parametrize("twins", [False, True])
def test_google_drive_append_with_a_lost_upload_answer_restores_the_uploaded_file(
        drive_index, backend_module, tmp_path, monkeypatch, twins):
    """Without the answer the upload's file id is unknown: the rollback must not look the file up again."""
    module = backend_module
    drive_index.items = [drive_item("one", "2026-01-01", text="same")]
    if twins:
        drive_index.items.append(drive_item("two", "2026-02-01", text="same"))
    drive_index.sync()
    original = drive_index.items[0]["md5Checksum"]
    target = drive_index.items[-1]["id"]
    drive_index.lose_responses = 1
    task = append_to_drive_document(drive_index, module, tmp_path, monkeypatch, "append")
    assert task["status"] == "failed"
    assert drive_index.changes == [("PATCH", f"/files/{target}")] * 2
    assert {item["md5Checksum"] for item in drive_index.items} == {original}
    assert drive_index.indexed_text() == "same"


def test_google_drive_delete_task_deletes_the_indexed_file_or_nothing(drive_index, backend_module):
    module = backend_module
    drive_index.items = [drive_item("older", "2026-01-01"), drive_item("newer", "2026-02-01")]
    drive_index.sync()
    indexed = drive_index.indexed_text()
    document, _ = drive_index.indexed()
    drive_index.items = [drive_item("older", "2026-01-01", text="edited"), drive_item("newer", "2026-02-01",
                                                                                     text="edited too")]
    drive_index.changes.clear()
    module.process_delete_document("test_index", document["id"], "delete-refused")
    assert module.task_status["delete-refused"]["status"] == "failed"
    assert drive_index.changes == []
    assert drive_index.indexed_text() == indexed
    drive_index.items = [drive_item("older", "2026-01-01"), drive_item("newer", "2026-02-01")]
    module.process_delete_document("test_index", document["id"], "delete-done")
    assert module.task_status["delete-done"]["status"] == "done"
    assert drive_index.changes == [("DELETE", f"/files/{indexed}")]


def test_cloud_document_keeps_its_checksum_in_an_index_of_an_older_version(backend_module, tmp_path):
    from whoosh import index as whoosh_index
    from whoosh.fields import ID, TEXT, Schema
    module = backend_module
    folder = tmp_path / "old_index"
    folder.mkdir()
    whoosh_index.create_in(str(folder), Schema(id=ID(stored=True, unique=True), title=TEXT(stored=True),
                                               path=TEXT(stored=True), content=TEXT(stored=True),
                                               years=TEXT(stored=True)))
    ix = module.open_index(str(folder))
    writer = ix.writer()
    writer.add_document(id="cloud-1", title="a.pdf", path="/a.pdf", content="x", years="", file_md5="abc")
    writer.commit()
    module.open_index(str(folder)).writer().commit(optimize=True)
    with module.open_index(str(folder)).searcher() as searcher:
        assert searcher.document(id="cloud-1")["file_md5"] == "abc"


def test_renamed_pdf_gets_a_new_virtual_path_and_years(backend_module):
    folder = Path(backend_module.PDF_FOLDER) / "test_index"
    write_text_pdf(folder / "2024_original.pdf", "Angebot")
    backend_module.add_to_index("test_index", str(folder / "2024_original.pdf"), "2024_original.pdf")
    entry, = backend_module.ensure_document_metadata("test_index")["documents"].values()
    assert (entry["virtual_path"], entry["years"]) == (
        backend_module.build_standalone_virtual_path("2024_original.pdf"), "2024")

    (folder / "2024_original.pdf").rename(folder / "renamed.pdf")
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    document = backend_module.build_index_document(str(folder / "renamed.pdf"), "renamed.pdf", byte_identity=True)
    writer = ix.writer()
    writer.update_document(**backend_module.index_document_for_schema(ix, document))
    writer.commit()
    renamed, = backend_module.ensure_document_metadata("test_index")["documents"].values()
    assert renamed["id"] == entry["id"]
    assert (renamed["title"], renamed["virtual_path"], renamed["years"]) == (
        "renamed.pdf", backend_module.build_standalone_virtual_path("renamed.pdf"), [])
    assert renamed["path"] == str(folder / "renamed.pdf")


def test_two_cloud_files_with_the_same_name(mirrored_index, monkeypatch):
    """Google Drive allows that."""
    module = mirrored_index.module
    list_files, download = module.list_onedrive_pdf_files, module.download_onedrive_file
    failures = [RuntimeError("busy")]

    def failing_once(*args):
        if failures:
            raise failures.pop()
        download(*args)

    monkeypatch.setattr(module, "list_onedrive_pdf_files", lambda *args: list_files(*args) * 2)
    monkeypatch.setattr(module, "download_onedrive_file", failing_once)
    mirrored_index.texts = {"a.pdf": "eins"}
    for task_id in ("first", "second"):
        assert mirrored_index.sync(task_id)["status"] == "done"
        mirrored_index.texts["a.pdf"] += " neu"
    failures.append(RuntimeError("busy"))
    assert mirrored_index.sync("third")["status"] == "done"
    assert mirrored_index.sync("fourth")["status"] == "done"
    assert mirrored_index.titles("neu") == ["a.pdf"]


@pytest.mark.parametrize("task", ["rebuild", "verify"])
def test_rebuild_and_verify_report_an_interrupted_cloud_sync(mirrored_index, task):
    module = mirrored_index.module
    mirrored_index.texts = {f"{name}.pdf": f"gemeinsam {name}" for name in "abcd"}
    mirrored_index.broken = {f"{name}.pdf": RuntimeError("busy") for name in "bcd"}
    mirrored_index.task_id = task
    if task == "rebuild":
        module.perform_maintenance_task("test_index", "rebuild", task)
    else:
        module.run_verify_index_task("test_index", task)
    status = module.task_status[task]
    assert status["status"] == "failed"
    assert status["result"]["cloud_sync"]["failed_files"] == ["b.pdf", "c.pdf", "d.pdf"]
    assert mirrored_index.titles("gemeinsam") == ["a.pdf"]


def test_provider_errors_that_concern_one_item(backend_module):
    def one_item(status_code, code):
        return backend_module.CloudRequestError("Provider", graph_error(status_code, code)).concerns_one_item

    assert all(one_item(status, "x") for status in (403, 404, 409, 423))
    assert not any(one_item(status, "x") for status in (401, 408, 429, 500, 503))
    assert not one_item(403, "User Rate Limit Exceeded")


def test_cloud_sync_saves_its_progress_while_it_runs(mirrored_index, monkeypatch):
    module = mirrored_index.module
    monkeypatch.setattr(module, "PROVIDER_SYNC_MANIFEST_SAVE_SECONDS", 0)
    saved = []
    interrupted = []
    download = module.download_onedrive_file

    def recording_download(connection, remote_item, local_path):
        # What a new process would find if this one was killed now.
        root = module.load_index_config("test_index")["cloud"]["root_path"]
        manifest = module.load_provider_sync_manifest(root)
        saved.append(sorted(manifest["files"]))
        interrupted.append(module.list_paused_indexing_tasks("test_index").get("sync", {}).get("job_type"))
        download(connection, remote_item, local_path)

    monkeypatch.setattr(module, "download_onedrive_file", recording_download)
    mirrored_index.texts = {"a.pdf": "eins", "b.pdf": "zwei", "c.pdf": "drei"}
    assert mirrored_index.sync("sync")["status"] == "done"
    assert saved == [[], ["a.pdf"], ["a.pdf", "b.pdf"]]
    # A restart continues the sync as long as it is not finished.
    assert interrupted == ["cloud_sync"] * 3
    assert module.list_paused_indexing_tasks("test_index") == {}


def test_interrupted_manual_sync_continues_after_a_restart(mirrored_index, monkeypatch):
    module = mirrored_index.module
    queued = []
    monkeypatch.setattr(module.task_queue, "enqueue", lambda *args: queued.append(args))
    for task_id, index_name in (("interrupted", "test_index"), ("gone", "removed_index")):
        module.save_paused_indexing_task(task_id, {
            "job_type": "cloud_sync", "phase": "downloading", "index_name": index_name, "reason": "manual"})
    module.resume_paused_indexing_jobs_on_startup()
    assert queued == [("test_index", module.run_cloud_sync_task, "test_index", "interrupted", "manual")]
    assert list(module.list_paused_indexing_tasks()) == ["interrupted"]
    # The scheduler does not add a second one.
    assert module.queue_cloud_sync_task("test_index") == "interrupted"

    mirrored_index.texts = {"a.pdf": "eins"}
    assert mirrored_index.sync("interrupted")["status"] == "done"
    assert module.list_paused_indexing_tasks() == {}
    assert not module.cloud_sync_task_active("test_index")


def test_changed_file_downloaded_by_an_aborted_sync_still_reaches_the_index(mirrored_index, monkeypatch):
    mirrored_index.texts = {"a.pdf": "alterstand", "b.pdf": "bleibt"}
    assert mirrored_index.sync("first")["status"] == "done"

    # The sync stops after the download and before the index update.
    mirrored_index.texts["a.pdf"] = "neuerstand"
    module = mirrored_index.module
    ensure_metadata = module.ensure_document_metadata

    def stopped(*_args, **_kwargs):
        raise RuntimeError("stopped")

    monkeypatch.setattr(module, "ensure_document_metadata", stopped)
    assert mirrored_index.sync("stopped")["status"] == "failed"
    monkeypatch.setattr(module, "ensure_document_metadata", ensure_metadata)
    # Older versions know only the top level of an entry. After a rollback they must
    # not take the file for unchanged.
    root = module.load_index_config("test_index")["cloud"]["root_path"]
    files = module.load_provider_sync_manifest(root)["files"]
    remote = {item["relative_path"]: item for item in module.list_onedrive_pdf_files(None, "")}
    assert module.cloud_remote_item_changed(remote["a.pdf"], files["a.pdf"])
    assert not module.cloud_remote_item_changed(remote["b.pdf"], files["b.pdf"])

    task = mirrored_index.sync("continued")
    assert mirrored_index.downloads == []
    assert task["result"]["updated_files"] == ["drive/a.pdf"]
    assert mirrored_index.titles("neuerstand") == ["a.pdf"]
    assert mirrored_index.titles("alterstand") == []
    assert mirrored_index.sync("unchanged")["result"]["updated_files"] == []


def test_one_broken_cloud_file_does_not_stop_the_sync(mirrored_index):
    mirrored_index.texts = {"a.pdf": "gemeinsam eins", "b.pdf": "gemeinsam zwei"}
    assert mirrored_index.sync("first")["status"] == "done"
    mirrored_index.texts.update({"a.pdf": "gemeinsam eins neu", "c.pdf": "gemeinsam drei", "d.pdf": "gemeinsam vier"})
    error = mirrored_index.module.CloudRequestError("Microsoft Graph", graph_error(403, "blocked"))
    mirrored_index.broken = {"a.pdf": error, "c.pdf": error}

    task = mirrored_index.sync("second")
    assert task["status"] == "done"
    assert sorted(task["result"]["failed_files"]) == ["a.pdf", "c.pdf"]
    # The previous version of a.pdf stays searchable.
    assert mirrored_index.titles("gemeinsam") == ["a.pdf", "b.pdf", "d.pdf"]

    mirrored_index.broken = {}
    assert mirrored_index.sync("third")["result"]["failed_files"] == []
    assert mirrored_index.downloads == ["a.pdf", "c.pdf"]
    assert mirrored_index.titles("gemeinsam") == ["a.pdf", "b.pdf", "c.pdf", "d.pdf"]


def test_downloading_cloud_sync_does_not_hold_up_a_deploy(mirrored_index, monkeypatch):
    module = mirrored_index.module
    index_statuses = []
    build = module.build_index_document

    def recording_build(*args, **kwargs):
        index_statuses.append(module.task_status[mirrored_index.task_id]["status"])
        return build(*args, **kwargs)

    monkeypatch.setattr(module, "build_index_document", recording_build)
    mirrored_index.texts = {"a.pdf": "eins"}
    mirrored_index.sync("sync")
    # scripts/deploy.sh waits for "queued" and "processing" only.
    assert mirrored_index.statuses == ["syncing"]
    assert index_statuses == ["processing"]
    module.cloud_sync_index_state["test_index"] = {"task_id": "active"}
    module.update_task_status("active", module.CLOUD_DOWNLOAD_TASK_STATUS, index_name="test_index")
    assert module.cloud_sync_task_active("test_index")


def test_task_queue_works_again_after_its_thread_could_not_start(monkeypatch):
    import task_queue

    manager, done = task_queue.TaskQueueManager(), threading.Event()
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", lambda _thread: (_ for _ in ()).throw(RuntimeError("no thread")))
        with pytest.raises(RuntimeError, match="no thread"):
            manager.enqueue("test_index", done.set)
    manager.enqueue("test_index", done.set)
    assert done.wait(5)


@pytest.mark.parametrize("damage", ["{", '{"mode": "hybrid", "cloud": null}'])
def test_failed_cloud_sync_does_not_overwrite_damaged_settings(backend_module, damage):
    """Saving the defaults would turn the index into a standalone one."""
    backend_module.create_or_open_index("test_index", check_access=False)
    path = Path(backend_module.get_index_config_path("test_index"))
    path.write_text(damage)
    backend_module.run_cloud_sync_task("test_index", "sync", "test")
    assert backend_module.task_status["sync"]["status"] == "failed"
    assert path.read_text() == damage


def test_cloud_ocr_pause_commits_and_retries_only_current_file(mirrored_index, monkeypatch):
    module = mirrored_index.module
    mirrored_index.texts = {f"{name}.pdf": f"gemeinsam {name}" for name in "abc"}
    attempts = []
    pauses = []

    def convert(source, output, should_pause, **options):
        attempts.append(Path(source).name)
        if len(attempts) == 2:
            Path(output).write_bytes(b"partial")
            raise module.CoordinatorPauseRequested({"cancel_requested": True})
        Path(output).write_bytes(Path(source).read_bytes())

    def wait(index, task, job, **kwargs):
        if kwargs["blocked_status"] == "paused":
            state = kwargs["pause_state"]
            pauses.append(([Path(path).name for path in state["remaining_files"]],
                           mirrored_index.titles("gemeinsam"),
                           list((Path(module.TMP_FOLDER) / "cloud-sync").iterdir())))

    monkeypatch.setattr(module, "is_pdf_searchable", lambda path: False)
    monkeypatch.setattr(module, "convert_pdf_to_searchable", convert)
    monkeypatch.setattr(module, "await_coordinator_open", wait)
    assert mirrored_index.sync("pause")["status"] == "done"
    assert pauses == [(["b.pdf", "c.pdf"], ["a.pdf"], [])]
    assert attempts == ["a.pdf", "b.pdf", "b.pdf", "c.pdf"]
    assert mirrored_index.titles("gemeinsam") == ["a.pdf", "b.pdf", "c.pdf"]


@pytest.mark.parametrize("trigger", ["batch", "time", "pause"])
def test_cloud_checkpoint_survives_restart(mirrored_index, monkeypatch, trigger):
    module = mirrored_index.module
    mirrored_index.texts = {f"{name}.pdf": f"gemeinsam {name}" for name in "abc"}
    prepare = module.prepare_cloud_pdf_for_indexing
    attempts = []

    def interrupt(path, **options):
        attempts.append(Path(path).name)
        if len(attempts) == 2:
            raise SystemExit
        return prepare(path, **options)

    if trigger == "pause":
        monkeypatch.setattr(module, "should_pause_indexing_batch",
                            lambda *args, **kwargs: (True, {"restricted": True}, 100))
        monkeypatch.setattr(module, "await_coordinator_open", lambda *args, **kwargs: None)
    elif trigger == "time":
        monkeypatch.setattr(module, "CLOUD_INDEX_CHECKPOINT_SECONDS", 0)
    else:
        monkeypatch.setattr(module, "CLOUD_INDEX_CHECKPOINT_DOCUMENTS", 1)
    monkeypatch.setattr(module, "prepare_cloud_pdf_for_indexing", interrupt)
    with pytest.raises(SystemExit):
        mirrored_index.sync("first")
    root = module.load_index_config("test_index")["cloud"]["root_path"]
    files = module.load_provider_sync_manifest(root)["files"]
    assert sorted(name for name, entry in files.items() if "index_pending" in entry) == ["b.pdf", "c.pdf"]
    assert mirrored_index.titles("gemeinsam") == ["a.pdf"]
    assert mirrored_index.sync("restart")["status"] == "done"
    assert mirrored_index.downloads == []
    assert attempts == ["a.pdf", "b.pdf", "b.pdf", "c.pdf"]
    assert mirrored_index.titles("gemeinsam") == ["a.pdf", "b.pdf", "c.pdf"]
