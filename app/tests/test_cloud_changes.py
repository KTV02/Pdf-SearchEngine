"""Synthetic change feeds. No requests to real accounts."""
import json

import pytest

import cloud_changes as feeds


GRAPH = "https://graph.microsoft.com/v1.0/me/drive/root/delta?"


def graph_item(key, name, parent="root", kind="file"):
    return {"id": key, "name": name, "parentReference": {"id": parent}, kind: {}, "eTag": "v1"}


def delta(*items, cursor="after"):
    return {"value": list(items), "@odata.deltaLink": GRAPH + cursor}


def paths(rows):
    return [row["relative_path"] for row in rows]


def test_graph_replays_moves_after_last_page_and_retries_partial_pages(backend_module, monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    calls = []
    folder = graph_item("dir", "Before", kind="folder")
    answers = [
        {"value": [graph_item("a", "new.pdf", "dir")], "@odata.nextLink": GRAPH + "page"},
        delta(folder, graph_item("b", "b.pdf")),
        {"value": [{"id": "dir", "deleted": {}}], "@odata.nextLink": GRAPH + "broken"},
        {"value": []},
        delta({"id": "b", "deleted": {}}, dict(folder, name="After"), cursor="next"),
        delta(cursor="unchanged"),
        delta({"id": "dir", "deleted": {}}),
    ]

    def get(connection, method, endpoint, **kwargs):
        if endpoint == "/me/drive/root:/Docs":
            return {"id": "root", "folder": {}}
        calls.append(endpoint)
        return answers.pop(0)

    monkeypatch.setattr(backend_module, "microsoft_graph_json", get)

    def sync():
        return backend_module.list_onedrive_pdf_files({"id": "account"}, "Docs", cache)

    assert paths(sync()) == ["b.pdf", "Before/new.pdf"]
    saved = cache.read_bytes()
    with pytest.raises(RuntimeError):
        sync()
    assert cache.read_bytes() == saved
    assert paths(sync()) == ["After/new.pdf"]
    assert calls[-1] == GRAPH + "after"
    assert sync()[0]["remote_path"] == "Docs/After/new.pdf"
    assert sync() == []
    assert len(calls) == 7


@pytest.mark.parametrize("bad", [
    {"value": [], "@odata.nextLink": "https://example.org/v1.0/list"},
    {"value": [], "@odata.deltaLink": "https://graph.microsoft.com@example.org/v1.0/list"},
    delta(graph_item("x", "lost.pdf", "missing")),
    delta(graph_item("x", "folder", "x", "folder")),
    delta(graph_item("x", "../file.pdf")),
    delta({"id": "root", "deleted": {}}),
    delta({"id": "x", "name": "unknown.pdf"}),
    {"@odata.deltaLink": GRAPH + "no-items"},
])
def test_bad_graph_page_cannot_replace_inventory(bad):
    pages = [bad]
    with pytest.raises(RuntimeError):
        feeds.onedrive(None, "", "root", lambda endpoint: pages.pop())


def test_graph_removal_keeps_children_moved_out_and_last_version():
    parent = graph_item("dir", "parent", kind="folder")
    state, _ = feeds.onedrive(None, "", "root", lambda _: delta(
        parent, graph_item("child", "doc.pdf", "dir"), graph_item("old", "old.pdf", "dir")))
    _, files = feeds.onedrive(state, "", "root", lambda _: delta(
        {"id": "dir", "deleted": {}}, {"id": "child", "deleted": {}}, graph_item("child", "moved.pdf")))
    assert paths(files) == ["moved.pdf"]


def test_google_drive_catches_changes_during_listing_and_scans_only_moved_in_folders():
    def item(key, parent, name, mime="application/pdf"):
        return {"id": key, "name": name, "parents": [parent], "mimeType": mime}

    def event(row):
        return {"fileId": row["id"], "file": row}

    pages = [
        {"startPageToken": "before"},
        {"changes": [event(item("a", "root", "updated.pdf"))], "nextPageToken": "second"},
        {"changes": [], "newStartPageToken": "after"},
        {"changes": [event(item("x", "outside", "ignored.pdf")),
                     event(item("d", "root", "new", feeds.GOOGLE_FOLDER)),
                     {"fileId": "a", "removed": True}], "newStartPageToken": "moved"},
        {"changes": [event(item("d", "root", "renamed", feeds.GOOGLE_FOLDER))], "newStartPageToken": "last"},
        {"changes": [event(item("d", "outside", "renamed", feeds.GOOGLE_FOLDER))], "newStartPageToken": "done"},
    ]
    calls = []

    def get(endpoint, params):
        calls.append(params.get("pageToken", endpoint))
        return pages.pop(0)

    def children(key):
        calls.append(key)
        return [item("a", key, "old.pdf")] if key == "root" else [item("b", key, "b.pdf")]

    state = None
    for expected in [["updated.pdf"], ["new/b.pdf"], ["renamed/b.pdf"], []]:
        state, rows = feeds.google_drive(state, "Docs", "root", get, children)
        assert paths(rows) == expected
    assert calls == ["/changes/startPageToken", "root", "before", "second", "after", "d", "moved", "last"]
    assert not state["nodes"]


def test_dropbox_replays_ordered_events_and_folder_tombstones(backend_module, tmp_path, monkeypatch):
    file = {".tag": "file", "name": "a.pdf", "id": "id:one", "path_display": "/Docs/Sub/a.pdf", "rev": "1"}
    pages = [
        {"entries": [file], "cursor": "one", "has_more": True},
        {"entries": [dict(file, rev="2")], "cursor": "two", "has_more": False},
        {"entries": [], "cursor": "three", "has_more": False},
        {"entries": [{".tag": "deleted", "path_lower": "/docs/sub"}], "cursor": "four", "has_more": False},
    ]
    calls = []

    def post(connection, method, endpoint, json):
        calls.append((endpoint, json))
        return pages.pop(0)

    monkeypatch.setattr(backend_module, "dropbox_json", post)

    def sync():
        return backend_module.list_dropbox_pdf_files({"id": "account"}, "Docs", tmp_path / "snapshot")

    assert sync()[0]["ctag"] == "2"
    assert paths(sync()) == ["Sub/a.pdf"]
    assert sync() == []
    assert calls[0][1]["include_deleted"]
    assert calls[1:] == [("/files/list_folder/continue", {"cursor": v}) for v in ("one", "two", "three")]


@pytest.mark.parametrize("provider,status", [("onedrive", 410), ("google_drive", 410), ("dropbox", 409)])
def test_reset_replaces_snapshot_only_on_success_and_scopes_it(tmp_path, provider, status):
    cache = tmp_path / "state"
    attempts = []

    def read(previous):
        attempts.append(previous is None)
        if previous:
            error = RuntimeError("reset")
            error.status_code = status
            raise error
        return {"cursor": "fresh", "nodes": {}}, []

    for account, folder in (("x", "docs"), ("x", "docs"), ("y", "docs"), ("y", "other")):
        feeds.refresh(cache, provider, {"id": account}, folder, read)
    data = json.loads(cache.read_text())
    data["state"]["nodes"] = {"x": "corrupt"}
    cache.write_text(json.dumps(data))
    feeds.refresh(cache, provider, {"id": "y"}, "other", read)
    assert attempts == [True, False, True, True, True, True]


def test_unchanged_feed_still_retries_download_and_pending_index(backend_module, tmp_path, monkeypatch):
    module = backend_module
    monkeypatch.setattr(module, "get_connected_provider_connection", lambda *args: {"id": "account"})
    pages = [delta(graph_item("x", "doc.pdf")), delta(), delta(), delta()]

    def get(connection, method, endpoint, **kwargs):
        if endpoint == "/me/drive/root":
            return {"id": "root", "folder": {}}
        return pages.pop(0)

    attempts = []

    def download(connection, item, path):
        attempts.append(item["title"])
        if len(attempts) == 1:
            raise RuntimeError("offline")
        (tmp_path / item["title"]).write_bytes(b"fixture")

    monkeypatch.setattr(module, "microsoft_graph_json", get)
    monkeypatch.setattr(module, "download_onedrive_file", download)

    def sync():
        return module.sync_onedrive_connection_folder("test_index", {"cloud": {"root_path": str(tmp_path)}})

    assert sync()["failed_downloads"]
    assert sync()["downloaded_files"] == ["doc.pdf"]
    pending = sync()
    assert pending["downloaded_files"] == ["doc.pdf"]
    module.finish_provider_index_update(pending, [])
    assert sync()["unchanged_files"] == ["doc.pdf"]
    assert attempts == ["doc.pdf", "doc.pdf"]


def test_google_drive_partial_change_never_means_removal(tmp_path):
    cache = tmp_path / "cache"
    file = {"id": "a", "name": "a.pdf", "mimeType": "application/pdf"}
    pages = [{"startPageToken": "first"}, {"changes": [], "newStartPageToken": "next"},
             {"changes": [{"fileId": "a", "file": file}], "newStartPageToken": "bad"},
             {"changes": [{"fileId": "a", "removed": True}]},
             {"changes": [], "newStartPageToken": "last"}]

    def read(previous):
        return feeds.google_drive(previous, "Docs", "root", lambda *_: pages.pop(0), lambda _: [file])

    def sync():
        return feeds.refresh(cache, "google_drive", {"id": "account"}, "Docs", read)

    assert paths(sync()) == ["a.pdf"]
    saved = cache.read_bytes()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            sync()
        assert cache.read_bytes() == saved
    assert paths(sync()) == ["a.pdf"]


def test_dropbox_partial_delete_is_not_published(tmp_path):
    cache = tmp_path / "snapshot"
    file = {".tag": "file", "name": "a.pdf", "id": "id:one", "path_display": "/Docs/a.pdf"}
    pages = [{"entries": [file], "cursor": "start", "has_more": False},
             {"entries": [{".tag": "deleted", "path_lower": "/docs/a.pdf"}], "cursor": "middle", "has_more": True},
             {"entries": [], "has_more": False},
             {"entries": [], "cursor": "same", "has_more": False}]

    def read(previous):
        return feeds.dropbox(previous, "Docs", lambda *_: pages.pop(0))

    def sync():
        return feeds.refresh(cache, "dropbox", {"id": "account"}, "Docs", read)

    assert paths(sync()) == ["a.pdf"]
    with pytest.raises(RuntimeError):
        sync()
    assert paths(sync()) == ["a.pdf"]
