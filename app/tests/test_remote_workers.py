import io
import json
import os
import tarfile
import time

import pytest

BYPASS_HEADERS = {"X-Test-Bypass": "unit-test-bypass-token-0123456789abcdef"}


def write_text_pdf(path, text):
    from reportlab.pdfgen import canvas

    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 720, text)
    pdf.save()


class FlaskResponse:
    def __init__(self, response):
        self._response = response
        self.status_code = response.status_code

    @property
    def text(self):
        return self._response.get_data().decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)

    def iter_content(self, _size):
        yield self._response.get_data()


class FlaskSession:
    """A requests-like session that sends the worker's requests to the Flask test client."""

    def __init__(self, client):
        self.client = client
        self.headers = {}

    def request(self, method, url, json=None, data=None, headers=None, stream=False, timeout=None, verify=None):
        path = url.split("http://server", 1)[1]
        all_headers = dict(self.headers, **(headers or {}))
        if hasattr(data, "read"):
            data = data.read()
        response = self.client.open(path, method=method, json=json, data=data, headers=all_headers)
        return FlaskResponse(response)


@pytest.fixture
def remote(backend_module):
    from remote_worker import WorkerClient

    app_client = backend_module.app.test_client()
    pdf_folder = os.path.join(backend_module.PDF_FOLDER, "test_index")
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    backend_module.save_index_config("test_index", {"mode": "standalone"}, validate=False)

    def add_worker(name="Desktop"):
        response = app_client.post("/admin/remote-workers", json={"name": name}, headers=BYPASS_HEADERS)
        assert response.status_code == 201
        body = response.get_json()
        return body["worker"], WorkerClient("http://server", body["token"], session=FlaskSession(app_client),
                                                    retry_delays=(0, 0), sleep=lambda _seconds: None)

    def start_rebuild(worker_id=None):
        response = app_client.post("/admin/remote-workers/jobs",
                                   json={"index_name": "test_index", "worker_id": worker_id},
                                   headers=BYPASS_HEADERS)
        assert response.status_code == 202, response.get_data(as_text=True)
        return response.get_json()

    def wait_for_task(task_id, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = backend_module.task_status.get(task_id, {})
            if task.get("status") in ("done", "failed"):
                return task
            time.sleep(0.05)
        raise AssertionError(f"Task did not finish: {backend_module.task_status.get(task_id)}")

    class Remote:
        pass

    helpers = Remote()
    helpers.app_client = app_client
    helpers.pdf_folder = pdf_folder
    helpers.add_worker = add_worker
    helpers.start_rebuild = start_rebuild
    helpers.wait_for_task = wait_for_task
    helpers.module = backend_module
    return helpers


def claim(worker_client):
    from remote_worker import system_info

    response = worker_client.request("POST", "/worker/jobs/claim", json=system_info())
    return None if response.status_code == 204 else response.json()["job"]


def indexed_titles(backend_module):
    ix, _ = backend_module.create_or_open_index("test_index", check_access=False)
    with ix.searcher() as searcher:
        return sorted(doc["title"] for doc in searcher.documents())


def test_remote_rebuild_end_to_end(remote, tmp_path):
    from remote_worker import run_job

    for name, text in (("a.pdf", "Rechnung Alpha 4711815"), ("b.pdf", "Mahnung Beta"), ("c.pdf", "Angebot Gamma")):
        write_text_pdf(tmp_path / "ocr" / "converted" / "test_index" / name, text)
    worker, client = remote.add_worker()
    started = remote.start_rebuild()

    started_status = remote.module.task_status[started["task_id"]]["status"]
    job = claim(client)
    assert job["id"] == started["job"]["id"]
    assert remote.module.task_status[started["task_id"]]["status"] == "remote"
    assert [entry["name"] for entry in job["files"]] == ["a.pdf", "b.pdf", "c.pdf"]
    run_job(client, job, str(tmp_path / "cache"), processes=1)

    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "done", task
    assert task["result"]["document_count"] == 3
    assert indexed_titles(remote.module) == ["a.pdf", "b.pdf", "c.pdf"]
    # Paths are the server's paths, so downloads and previews keep working.
    ix, _ = remote.module.create_or_open_index("test_index", check_access=False)
    with ix.searcher() as searcher:
        paths = sorted(doc["path"] for doc in searcher.documents())
    assert paths == [os.path.join(remote.pdf_folder, name) for name in ("a.pdf", "b.pdf", "c.pdf")]
    # The work happened elsewhere, so it never counted as a job of this server.
    assert started_status == "waiting"
    # The index config stays with the index; the previous index is kept.
    assert remote.module.load_index_config("test_index")["mode"] == "standalone"
    assert os.path.isdir(task["result"]["previous_index_backup"])
    response = remote.app_client.get("/search", query_string={"index_name": "test_index", "q": "4711815"},
                                     headers=BYPASS_HEADERS)
    assert [hit["title"] for hit in response.get_json()] == ["a.pdf"]
    listing = remote.app_client.get("/admin/remote-workers", headers=BYPASS_HEADERS).get_json()
    assert listing["workers"][0]["online"] is True
    assert listing["jobs"][0]["state"] == "done"


def test_remote_rebuild_applies_changes_made_while_the_worker_ran(remote, tmp_path):
    from remote_worker import run_job

    folder = tmp_path / "ocr" / "converted" / "test_index"
    write_text_pdf(folder / "keep.pdf", "Bleibt")
    write_text_pdf(folder / "gone.pdf", "Wird geloescht")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)

    # The worker downloads before the server changes, then builds from the snapshot.
    from remote_worker import download_files
    download_files(client, job, str(tmp_path / "cache"), lambda *args, **kwargs: None)
    os.remove(folder / "gone.pdf")
    write_text_pdf(folder / "new.pdf", "Neu hochgeladen")
    run_job(client, job, str(tmp_path / "cache"), processes=1)

    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "done", task
    assert task["result"]["applied_on_server"] == {"added": 1, "removed": 1}
    assert indexed_titles(remote.module) == ["keep.pdf", "new.pdf"]


def test_worker_endpoints_need_a_valid_worker_token(remote):
    for headers in ({}, BYPASS_HEADERS, {"Authorization": "Bearer pdfw_wrong"}):
        response = remote.app_client.post("/worker/jobs/claim", json={}, headers=headers)
        assert response.status_code == 403


def test_incompatible_worker_is_refused_but_shown(remote):
    from remote_worker import JobCancelled, system_info

    _, client = remote.add_worker()
    remote.start_rebuild()
    info = dict(system_info(), index_format=999)
    with pytest.raises(JobCancelled):
        client.request("POST", "/worker/jobs/claim", json=info)
    listing = remote.app_client.get("/admin/remote-workers", headers=BYPASS_HEADERS).get_json()
    assert listing["workers"][0]["online"] is True
    assert listing["jobs"][0]["state"] == "queued"


def test_cancelled_job_stops_the_worker(remote, tmp_path):
    from remote_worker import JobCancelled, run_job

    write_text_pdf(tmp_path / "ocr" / "converted" / "test_index" / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    response = remote.app_client.post(f"/admin/remote-workers/jobs/{job['id']}/cancel", headers=BYPASS_HEADERS)
    assert response.status_code == 200
    with pytest.raises(JobCancelled):
        run_job(client, job, str(tmp_path / "cache"), processes=1)
    assert remote.module.task_status[started["task_id"]]["status"] == "failed"


def test_job_for_a_specific_worker_is_not_given_to_another(remote):
    target, _ = remote.add_worker("Target")
    _, other = remote.add_worker("Other")
    remote.start_rebuild(worker_id=target["id"])
    assert claim(other) is None


def test_tampered_result_leaves_the_index_untouched(remote, tmp_path, monkeypatch):
    import remote_worker

    write_text_pdf(tmp_path / "ocr" / "converted" / "test_index" / "a.pdf", "Alpha")
    remote.module.add_to_index("test_index", str(tmp_path / "ocr" / "converted" / "test_index" / "a.pdf"), "a.pdf")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)

    original = remote_worker.write_index_archive

    def tampered(index_dir, summary, archive_path):
        summary = dict(summary, documents=summary["documents"] + [{"file": 9, "id": "forged", "title": "x"}])
        original(index_dir, summary, archive_path)

    monkeypatch.setattr(remote_worker, "write_index_archive", tampered)
    remote_worker.run_job(client, job, str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "failed"
    assert "unexpected documents" in task["message"]
    assert indexed_titles(remote.module) == ["a.pdf"]


def test_remote_worker_store_tokens_and_online_state(tmp_path):
    from remote_workers import WORKER_ONLINE_SECONDS, RemoteWorkerStore

    now = [1000.0]
    store = RemoteWorkerStore(str(tmp_path / "workers.json"), str(tmp_path / "jobs"), clock=lambda: now[0])
    worker, token = store.create_worker("  Desktop   PC ")
    assert worker["name"] == "Desktop PC"
    assert token not in (tmp_path / "workers.json").read_text()
    assert store.authenticate(token)["id"] == worker["id"]
    assert store.authenticate(token + "x") is None
    assert store.list_workers()[0]["online"] is False
    store.heartbeat(worker["id"], {"cpu_count": 16, "gpus": ["GPU 0"], "secret": "dropped"})
    assert store.list_workers()[0]["online"] is True
    assert store.list_workers()[0]["info"] == {"cpu_count": 16, "gpus": ["GPU 0"]}
    now[0] += WORKER_ONLINE_SECONDS + 1
    assert store.list_workers()[0]["online"] is False
    assert store.delete_worker(worker["id"])[0] is True
    assert store.authenticate(token) is None


def test_silent_worker_job_is_queued_again_and_fails_in_the_end(tmp_path):
    from remote_workers import JOB_WORKER_TIMEOUT_SECONDS, MAX_JOB_ATTEMPTS, RemoteWorkerStore

    now = [1000.0]
    store = RemoteWorkerStore(str(tmp_path / "workers.json"), str(tmp_path / "jobs"), clock=lambda: now[0])
    worker, _ = store.create_worker("Desktop")
    job = store.create_job("test_index", "task", [])
    for attempt in range(1, MAX_JOB_ATTEMPTS + 1):
        claimed, failed = store.claim_job(worker["id"])
        assert (claimed["id"], claimed["attempts"], failed) == (job["id"], attempt, [])
        assert store.expire_stale_jobs() == []
        now[0] += JOB_WORKER_TIMEOUT_SECONDS + 1
        assert [expired["id"] for expired in store.expire_stale_jobs()] == [job["id"]]
        assert store.get_job(job["id"])["state"] == ("failed" if attempt == MAX_JOB_ATTEMPTS else "queued")
    assert store.claim_job(worker["id"]) == (None, [])


def test_restarted_worker_gets_its_job_again(tmp_path):
    from remote_workers import MAX_JOB_ATTEMPTS, RemoteWorkerStore

    store = RemoteWorkerStore(str(tmp_path / "workers.json"), str(tmp_path / "jobs"))
    worker, _ = store.create_worker("Desktop")
    job = store.create_job("test_index", "task", [])
    for _ in range(MAX_JOB_ATTEMPTS):
        assert store.claim_job(worker["id"])[0]["id"] == job["id"]
    claimed, failed = store.claim_job(worker["id"])
    assert claimed is None
    assert [item["id"] for item in failed] == [job["id"]]


def test_heartbeats_are_rarely_written_to_disk(tmp_path):
    from remote_workers import HEARTBEAT_SAVE_SECONDS, RemoteWorkerStore

    now = [1000.0]
    store = RemoteWorkerStore(str(tmp_path / "workers.json"), str(tmp_path / "jobs"), clock=lambda: now[0])
    worker, _ = store.create_worker("Desktop")
    writes = []
    save = store._save
    store._save = lambda state: (writes.append(now[0]), save(state))
    for _ in range(HEARTBEAT_SAVE_SECONDS // 30):
        store.heartbeat(worker["id"], {"cpu_count": 4})
        assert store.list_workers()[0]["last_seen"] == now[0]
        now[0] += 30
    assert len(writes) == 1
    store.heartbeat(worker["id"], {"cpu_count": 4})
    assert len(writes) == 2


def _archive(tmp_path, members):
    path = tmp_path / "result.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, kind in members:
            info = tarfile.TarInfo(name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            else:
                data = b'{"documents": []}' if name.endswith("summary.json") else b"x"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return path


@pytest.mark.parametrize("members", [
    [("summary.json", "file"), ("index/../../evil", "file")],
    [("summary.json", "file"), ("/abs/path", "file")],
    [("summary.json", "file"), ("index/link", "symlink")],
    [("summary.json", "file"), ("other/file", "file")],
])
def test_result_archive_rejects_unsafe_entries(tmp_path, members):
    from remote_workers import extract_index_archive

    with pytest.raises(ValueError):
        extract_index_archive(_archive(tmp_path, members), str(tmp_path / "out"), max_bytes=10_000)


def test_result_archive_size_limit(tmp_path):
    from remote_workers import extract_index_archive

    path = _archive(tmp_path, [("summary.json", "file"), ("index/MAIN_1.seg", "file")])
    with pytest.raises(ValueError):
        extract_index_archive(path, str(tmp_path / "out"), max_bytes=5)
    assert extract_index_archive(path, str(tmp_path / "ok"), max_bytes=10_000) == {"documents": []}


def test_document_id_is_unchanged_by_single_pass_extraction(tmp_path):
    from indexing import build_index_document, calculate_text_hash

    path = tmp_path / "doc.pdf"
    write_text_pdf(path, "Rechnung 2024 Beispiel")
    document = build_index_document(str(path), "doc.pdf")
    assert document["id"] == calculate_text_hash(str(path))


class FlakySession:
    """Fails the first `failures` requests that match `part` of the URL."""

    def __init__(self, session, part, failures):
        self.session, self.part, self.failures = session, part, failures
        self.headers = session.headers

    def request(self, method, url, **kwargs):
        import requests

        if self.part in url and self.failures > 0:
            self.failures -= 1
            raise requests.ConnectionError("connection refused")
        return self.session.request(method, url, **kwargs)


@pytest.mark.parametrize("part, failures", [("/files/", 2), ("/progress", 99), ("/result", 2)])
def test_short_outages_do_not_lose_documents(remote, tmp_path, part, failures):
    from remote_worker import run_job

    folder = tmp_path / "ocr" / "converted" / "test_index"
    write_text_pdf(folder / "a.pdf", "Alpha")
    write_text_pdf(folder / "b.pdf", "Beta")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    client.session = FlakySession(client.session, part, failures)
    run_job(client, job, str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "done", task
    assert task["result"]["failed_files"] == []
    assert indexed_titles(remote.module) == ["a.pdf", "b.pdf"]


def test_long_outage_interrupts_the_job_and_the_next_claim_continues_it(remote, tmp_path):
    from remote_worker import ServerUnavailable, run_job

    write_text_pdf(tmp_path / "ocr" / "converted" / "test_index" / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    working_session = client.session
    client.session = FlakySession(working_session, "/files/", 99)
    with pytest.raises(ServerUnavailable):
        run_job(client, job, str(tmp_path / "cache"), processes=1)
    assert indexed_titles(remote.module) == []
    client.session = working_session
    again = claim(client)
    assert again["id"] == job["id"]
    run_job(client, again, str(tmp_path / "cache"), processes=1)
    assert remote.wait_for_task(started["task_id"])["status"] == "done"
    assert indexed_titles(remote.module) == ["a.pdf"]


def test_worker_process_pool_keeps_the_file_order(remote, tmp_path):
    from remote_worker import run_job

    folder = tmp_path / "ocr" / "converted" / "test_index"
    for number in range(20):
        write_text_pdf(folder / f"doc{number:02d}.pdf", f"Dokument {number}")
    (folder / "broken.pdf").write_bytes(b"not a pdf")
    write_text_pdf(folder / "zz-copy.pdf", "Dokument 3")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    run_job(client, claim(client), str(tmp_path / "cache"), processes=2)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "done", task
    # Of two files with the same text the first one is indexed, like on the server.
    assert sorted(task["result"]["failed_files"]) == ["broken.pdf", "zz-copy.pdf"]
    assert indexed_titles(remote.module) == [f"doc{number:02d}.pdf" for number in range(20)]


def test_copy_of_a_deleted_file_is_indexed_instead(remote, tmp_path):
    from remote_worker import download_files, run_job

    folder = tmp_path / "ocr" / "converted" / "test_index"
    write_text_pdf(folder / "a-original.pdf", "Gleicher Text")
    write_text_pdf(folder / "b-copy.pdf", "Gleicher Text")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    download_files(client, job, str(tmp_path / "cache"), lambda *args, **kwargs: None)
    os.remove(folder / "a-original.pdf")
    run_job(client, job, str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "done", task
    assert task["result"]["failed_files"] == []
    assert indexed_titles(remote.module) == ["b-copy.pdf"]


def test_cache_keeps_only_the_files_of_the_last_job(remote, tmp_path):
    from remote_worker import run_job

    folder = tmp_path / "ocr" / "converted" / "test_index"
    write_text_pdf(folder / "a.pdf", "Alpha")
    write_text_pdf(folder / "b.pdf", "Beta")
    _, client = remote.add_worker()
    for expected in (2, 1):
        started = remote.start_rebuild()
        run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
        assert remote.wait_for_task(started["task_id"])["status"] == "done"
        assert len(list((tmp_path / "cache").rglob("*.pdf"))) == expected
        if expected == 2:
            os.remove(folder / "b.pdf")


def test_result_with_foreign_paths_is_refused(remote, tmp_path, monkeypatch):
    import remote_worker

    write_text_pdf(tmp_path / "ocr" / "converted" / "test_index" / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    original = remote_worker.build_index_document
    monkeypatch.setattr(remote_worker, "build_index_document",
                        lambda *args, **kwargs: dict(original(*args, **kwargs), path="/etc/passwd"))
    remote_worker.run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "failed"
    assert "does not match" in task["message"]
    assert indexed_titles(remote.module) == []


def test_index_files_cannot_run_code(backend_module, tmp_path):
    import pickle

    from indexing import create_index_schema
    from whoosh import index
    from whoosh.index import TOC

    class Exploit:
        def __reduce__(self):
            return os.mkdir, (str(tmp_path / "exploited"),)

    folder = tmp_path / "evil"
    folder.mkdir()
    ix = index.create_in(str(folder), create_index_schema())
    toc = TOC(create_index_schema(), [Exploit()], 1)
    toc.write(ix.storage, "MAIN")
    with pytest.raises(pickle.UnpicklingError):
        index.open_dir(str(folder)).doc_count()
    assert not (tmp_path / "exploited").exists()


def test_index_unpickler_allows_only_index_classes():
    import pickle

    from indexing import _loads_index_pickle, create_index_schema

    assert _loads_index_pickle(pickle.dumps(create_index_schema(), 2)).names() == create_index_schema().names()
    assert _loads_index_pickle(pickle.dumps((1, b"x", "y", frozenset(["z"])), 2)) == (1, b"x", "y", frozenset(["z"]))
    for module, name in (("os", "system"), ("builtins", "eval"), ("whoosh.compat", "exec_"),
                         ("whoosh.fields", "sys.modules"), ("whoosh.codec.whoosh3", "loads"),
                         ("whoosh.fields", "ensure_schema")):
        with pytest.raises(pickle.UnpicklingError):
            _loads_index_pickle(b"c" + module.encode() + b"\n" + name.encode() + b"\n.")


def test_install_is_visible_to_open_searches_and_keeps_the_old_index(remote, tmp_path):
    from indexing import create_index_schema
    from remote_workers import install_index_files
    from whoosh import index

    def add(ix, title):
        writer = ix.writer()
        writer.add_document(id=title, title=title, path=title, content=title, years="")
        writer.commit()

    live, new, backup = (str(tmp_path / name) for name in ("live", "new", "backup"))
    for folder in (live, new):
        os.makedirs(folder)
    live_ix = index.create_in(live, create_index_schema())
    for title in ("old1", "old2", "old3"):
        add(live_ix, title)
    with open(os.path.join(live, "index_config.json"), "w") as handle:
        handle.write("{}")
    new_ix = index.create_in(new, create_index_schema())
    add(new_ix, "new")

    old_searcher = live_ix.searcher()
    old_generation = live_ix.latest_generation()
    install_index_files(new, live, backup, create_index_schema())

    assert sorted(doc["title"] for doc in old_searcher.documents()) == ["old1", "old2", "old3"]
    refreshed = old_searcher.refresh()
    assert [doc["title"] for doc in refreshed.documents()] == ["new"]
    refreshed.close()
    assert index.open_dir(live).latest_generation() == old_generation + 1
    assert os.path.exists(os.path.join(live, "index_config.json"))
    with index.open_dir(backup).searcher() as searcher:
        assert sorted(doc["title"] for doc in searcher.documents()) == ["old1", "old2", "old3"]
    # The installed index accepts further documents.
    add(index.open_dir(live), "later")
    with index.open_dir(live).searcher() as searcher:
        assert sorted(doc["title"] for doc in searcher.documents()) == ["later", "new"]


def test_restart_applies_an_uploaded_result(remote, tmp_path, monkeypatch):
    from remote_worker import run_job

    write_text_pdf(tmp_path / "ocr" / "converted" / "test_index" / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    enqueue = remote.module.task_queue.enqueue
    # The server stops right after the upload.
    monkeypatch.setattr(remote.module.task_queue, "enqueue", lambda *args, **kwargs: None)
    run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    remote.module.task_status.clear()
    monkeypatch.setattr(remote.module.task_queue, "enqueue", enqueue)
    remote.module.recover_remote_worker_jobs_on_startup()
    assert remote.wait_for_task(started["task_id"])["status"] == "done"
    assert indexed_titles(remote.module) == ["a.pdf"]


def test_failed_cloud_sync_after_the_install_is_reported_correctly(remote, tmp_path, monkeypatch):
    from remote_worker import run_job

    write_text_pdf(tmp_path / "ocr" / "converted" / "test_index" / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    monkeypatch.setattr(remote.module, "index_has_cloud_source", lambda *args: True)

    def broken_sync(*args, **kwargs):
        raise RuntimeError("cloud offline")

    monkeypatch.setattr(remote.module, "sync_cloud_documents", broken_sync)
    run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "failed"
    assert "The new index is live" in task["message"]
    assert indexed_titles(remote.module) == ["a.pdf"]
