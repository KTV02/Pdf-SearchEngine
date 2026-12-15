import io
import json
import os
import tarfile
import threading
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


def test_worker_restarted_with_an_incompatible_version_releases_its_job(remote, tmp_path):
    from remote_worker import JobCancelled, system_info

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    _, other = remote.add_worker("Other")
    started = remote.start_rebuild()
    assert claim(client)["id"] == started["job"]["id"]
    with pytest.raises(JobCancelled):
        client.request("POST", "/worker/jobs/claim", json=dict(system_info(), index_format=999))
    assert remote.module.task_status[started["task_id"]]["status"] == "waiting"
    assert claim(other)["id"] == started["job"]["id"]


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
        claimed, released = store.claim_job(worker["id"])
        assert (claimed["id"], claimed["attempts"], released) == (job["id"], attempt, [])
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
    claimed, released = store.claim_job(worker["id"])
    assert claimed is None
    assert [(item["id"], item["state"]) for item in released] == [(job["id"], "failed")]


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
    (folder / "zz-copy.pdf").write_bytes((folder / "doc03.pdf").read_bytes())
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    run_job(client, claim(client), str(tmp_path / "cache"), processes=2)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "done", task
    # Of two byte-identical copies the first one is indexed.
    assert sorted(task["result"]["failed_files"]) == ["broken.pdf", "zz-copy.pdf"]
    assert indexed_titles(remote.module) == [f"doc{number:02d}.pdf" for number in range(20)]


def test_copy_of_a_deleted_file_is_indexed_instead(remote, tmp_path):
    from remote_worker import download_files, run_job

    folder = tmp_path / "ocr" / "converted" / "test_index"
    write_text_pdf(folder / "a-original.pdf", "Gleicher Text")
    (folder / "b-copy.pdf").write_bytes((folder / "a-original.pdf").read_bytes())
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


def index_folder(tmp_path):
    return tmp_path / "ocr" / "converted" / "test_index"


def rebuild(remote, tmp_path, client):
    from remote_worker import run_job

    started = remote.start_rebuild()
    run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    return remote.wait_for_task(started["task_id"])


def found_titles(remote, query):
    response = remote.app_client.get("/search", query_string={"index_name": "test_index", "q": query},
                                     headers=BYPASS_HEADERS)
    return sorted(hit["title"] for hit in response.get_json())


def test_jobs_for_a_removed_worker_are_not_given_to_another(remote, tmp_path):
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Vertraulich")
    target, _ = remote.add_worker("Target")
    _, other = remote.add_worker("Other")
    started = remote.start_rebuild(worker_id=target["id"])
    assert remote.app_client.delete(f"/admin/remote-workers/{target['id']}", headers=BYPASS_HEADERS).status_code == 200
    assert claim(other) is None
    task = remote.module.task_status[started["task_id"]]
    assert (task["status"], "removed" in task["message"]) == ("failed", True)


@pytest.mark.parametrize("server_can_read_it", [True, False])
def test_documents_the_worker_cannot_read_are_not_lost(remote, tmp_path, monkeypatch, server_can_read_it):
    import remote_worker

    for name, text in (("a.pdf", "Rechnung Alpha"), ("b.pdf", "Rechnung Beta")):
        write_text_pdf(index_folder(tmp_path) / name, text)
        remote.module.add_to_index("test_index", str(index_folder(tmp_path) / name), name)

    def broken(*_args, **_kwargs):
        raise RuntimeError("no PDF library")

    monkeypatch.setattr(remote_worker, "build_index_document", broken)
    if not server_can_read_it:
        monkeypatch.setattr(remote.module, "build_index_document", broken)
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert task["status"] == "done", task
    assert task["result"]["document_count"] == 2
    assert task["result"]["failed_files"] == ([] if server_can_read_it else ["a.pdf", "b.pdf"])
    assert found_titles(remote, "Rechnung") == ["a.pdf", "b.pdf"]


def test_worker_that_calls_everything_a_duplicate_loses_nothing(remote, tmp_path, monkeypatch):
    import remote_worker

    for name, text in (("a.pdf", "Rechnung Alpha"), ("b.pdf", "Rechnung Beta")):
        write_text_pdf(index_folder(tmp_path) / name, text)
        remote.module.add_to_index("test_index", str(index_folder(tmp_path) / name), name)
    original = remote_worker.build_index_document
    monkeypatch.setattr(remote_worker, "build_index_document",
                        lambda *args, **kwargs: dict(original(*args, **kwargs), id="0" * 64, file_sha256="0" * 64))
    _, client = remote.add_worker()
    assert rebuild(remote, tmp_path, client)["status"] == "done"
    assert "b.pdf" in found_titles(remote, "Beta")


def test_missing_pdf_storage_is_not_a_mass_deletion(remote, tmp_path):
    from remote_worker import download_files, run_job

    folder = index_folder(tmp_path)
    write_text_pdf(folder / "a.pdf", "Alpha")
    remote.module.add_to_index("test_index", str(folder / "a.pdf"), "a.pdf")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    download_files(client, job, str(tmp_path / "cache"), lambda *args, **kwargs: None)
    folder.rename(tmp_path / "unmounted")
    run_job(client, job, str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "failed"
    assert "storage" in task["message"]
    assert indexed_titles(remote.module) == ["a.pdf"]
    # Nor does a new job start from an empty list.
    response = remote.app_client.post("/admin/remote-workers/jobs", json={"index_name": "test_index"},
                                      headers=BYPASS_HEADERS)
    assert (response.status_code, "storage" in response.get_json()["error"]) == (400, True)


def test_worker_that_lost_its_job_cannot_deliver(remote, tmp_path, monkeypatch):
    import remote_workers
    from remote_worker import JobCancelled, run_job

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, slow = remote.add_worker("Slow")
    other_worker, other = remote.add_worker("Other")
    started = remote.start_rebuild()
    job = claim(slow)
    store = remote.module.remote_worker_store
    unchanged = store.unchanged
    taken_over = []

    def reassigned_before(job_id, states, lease=None):
        # With the upload complete, and before the server decides whether to accept it.
        if os.path.isdir(remote.module.REMOTE_WORKER_STAGING_FOLDER) and not taken_over and any(
                name.startswith("upload-") for name in os.listdir(remote.module.REMOTE_WORKER_STAGING_FOLDER)):
            # The claim expires at the last moment, and another worker takes the job.
            clock = store.clock
            store.clock = lambda: clock() + remote_workers.JOB_WORKER_TIMEOUT_SECONDS + 1
            store.expire_stale_jobs()
            store.clock = clock
            taken_over.append(None)
            taken_over[0] = claim(other)
        return unchanged(job_id, states, lease)

    monkeypatch.setattr(store, "unchanged", reassigned_before)
    with pytest.raises(JobCancelled):
        run_job(slow, job, str(tmp_path / "cache"), processes=1)
    assert taken_over[0]["id"] == job["id"]
    assert taken_over[0]["lease"] != job["lease"]
    assert store.get_job(job["id"])["claimed_by"] == other_worker["id"]
    assert indexed_titles(remote.module) == []
    run_job(other, taken_over[0], str(tmp_path / "cache2"), processes=1)
    assert remote.wait_for_task(started["task_id"])["status"] == "done"


def test_same_worker_cannot_use_an_earlier_claim(remote, tmp_path):
    from remote_worker import JobCancelled

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    remote.start_rebuild()
    first, second = claim(client), claim(client)
    assert first["id"] == second["id"]
    for action, method in (("progress", "POST"), ("files/0", "GET"), ("result", "PUT")):
        with pytest.raises(JobCancelled):
            client.job_request(first, method, action)
    client.job_request(first, "POST", "fail", json={"error": "late"})
    assert remote.module.remote_worker_store.get_job(first["id"])["state"] == "claimed"
    assert client.job_request(second, "GET", "files/0").status_code == 200


def test_worker_gets_only_the_files_of_the_snapshot(remote, tmp_path):
    from remote_worker import FileGone, run_job

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alter Inhalt")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Neuer Inhalt, nicht fuer den Worker")
    with pytest.raises(FileGone):
        client.job_request(job, "GET", "files/0")
    # The server indexes the new version itself.
    run_job(client, job, str(tmp_path / "cache"), processes=1)
    assert remote.wait_for_task(started["task_id"])["status"] == "done"
    assert found_titles(remote, "Neuer") == ["a.pdf"]


@pytest.mark.parametrize("moment", ["queued", "claimed", "uploaded"])
def test_job_ends_when_the_index_becomes_cloud_only(remote, tmp_path, monkeypatch, moment):
    from remote_worker import JobCancelled, run_job

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()

    def make_cloud_only():
        remote.module.save_index_config("test_index", {"mode": "cloud"}, validate=False)

    if moment == "queued":
        make_cloud_only()
        assert claim(client) is None
    elif moment == "claimed":
        job = claim(client)
        make_cloud_only()
        with pytest.raises(JobCancelled):
            client.job_request(job, "GET", "files/0")
    else:
        enqueue = remote.module.task_queue.enqueue
        monkeypatch.setattr(remote.module.task_queue, "enqueue",
                            lambda *args: (make_cloud_only(), enqueue(*args)))
        run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert task["status"] == "failed"
    assert "Only indexes with uploaded PDFs" in task["message"]
    assert indexed_titles(remote.module) == []


def test_upload_needs_a_length_and_free_disk_space(remote, tmp_path, monkeypatch):
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    remote.start_rebuild()
    job = claim(client)
    monkeypatch.setattr(remote.module, "REMOTE_WORKER_MIN_FREE_BYTES", 10 ** 18)
    with pytest.raises(RuntimeError, match="disk space"):
        client.job_request(job, "PUT", "result", data=b"x")


def test_result_summary_size_limit(tmp_path, monkeypatch):
    import remote_workers

    monkeypatch.setattr(remote_workers, "ARCHIVE_MAX_SUMMARY_BYTES", 5)
    with pytest.raises(ValueError, match="summary is too large"):
        remote_workers.extract_index_archive(_archive(tmp_path, [("summary.json", "file")]), str(tmp_path / "out"),
                                             max_bytes=10_000)


@pytest.mark.parametrize("version", [1, 2])
def test_hybrid_rebuild_keeps_cloud_documents(remote, tmp_path, monkeypatch, version):
    """The cloud documents never disappear, also if the cloud folder is unavailable."""
    from indexing import create_index_schema, has_search_v2
    from whoosh import index

    module = remote.module
    index_path = module.get_index_folder_path("test_index")
    index.create_in(index_path, create_index_schema(version))
    cloud_root = tmp_path / "cloud"
    write_text_pdf(cloud_root / "reports" / "cloud.pdf", "Wolke gemeinsam Krankenversicherung")
    write_text_pdf(index_folder(tmp_path) / "local.pdf", "Lokal gemeinsam")
    module.add_to_index("test_index", str(index_folder(tmp_path) / "local.pdf"), "local.pdf")
    module.save_index_config("test_index", {"mode": "hybrid", "cloud": {
        "provider": "mounted_folder", "root_path": str(cloud_root), "sync_enabled": False}}, validate=False)
    monkeypatch.setattr(module, "validate_index_config_for_save", lambda _config: None)
    module.run_cloud_sync_task("test_index", "first-sync", "test")
    assert module.task_status["first-sync"]["status"] == "done", module.task_status["first-sync"]
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]
    before = module.load_document_metadata("test_index")["documents"]

    cloud_root.rename(tmp_path / "offline")
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert task["status"] == "done", task
    assert task["result"]["document_count"] == 2
    assert has_search_v2(module.open_index(index_path).schema)
    assert found_titles(remote, "Versicherung") == ["cloud.pdf"]
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]
    after = module.load_document_metadata("test_index")["documents"]
    cloud_id = next(key for key, entry in before.items() if entry["source"] == "cloud")
    assert after[cloud_id]["file_hash"] == before[cloud_id]["file_hash"]
    local_id = module.calculate_file_hash(str(index_folder(tmp_path) / "local.pdf"))
    assert after[local_id]["file_hash"] == local_id
    # The cloud folder gets its own, ordinary task. Its failure is visible there.
    sync = remote.wait_for_task(task["result"]["cloud_sync_task_id"])
    assert sync["status"] == "failed"
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]


def test_hybrid_rebuild_stops_if_the_cloud_documents_cannot_be_kept(remote, tmp_path, monkeypatch):
    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "local.pdf", "Lokal")
    module.save_index_config("test_index", {"mode": "hybrid", "cloud": {
        "provider": "mounted_folder", "root_path": str(tmp_path / "cloud")}}, validate=False)
    open_dir = module.index.open_dir

    def unreadable(path, **kwargs):
        if os.path.basename(str(path)) == "test_index":
            raise OSError("input/output error")
        return open_dir(path, **kwargs)

    _, client = remote.add_worker()
    monkeypatch.setattr(module.index, "open_dir", unreadable)
    task = rebuild(remote, tmp_path, client)
    assert task["status"] == "failed"
    assert "cloud documents cannot be kept" in task["message"]


def test_first_upload_during_a_rebuild_is_not_lost_with_the_storage(remote, tmp_path):
    """The job started with an empty index, so its snapshot has no files."""
    from remote_worker import run_job

    folder = index_folder(tmp_path)
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    write_text_pdf(folder / "first.pdf", "Erstes Dokument")
    remote.module.add_to_index("test_index", str(folder / "first.pdf"), "first.pdf")
    folder.rename(tmp_path / "unmounted")
    run_job(client, job, str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert (task["status"], "storage" in task["message"]) == ("failed", True)
    assert found_titles(remote, "Erstes") == ["first.pdf"]


def test_missing_storage_is_noticed_without_metadata(remote, tmp_path):
    folder = index_folder(tmp_path)
    write_text_pdf(folder / "a.pdf", "Alpha")
    remote.module.add_to_index("test_index", str(folder / "a.pdf"), "a.pdf")
    os.remove(remote.module.get_document_metadata_path("test_index"))
    folder.rename(tmp_path / "unmounted")
    response = remote.app_client.post("/admin/remote-workers/jobs", json={"index_name": "test_index"},
                                      headers=BYPASS_HEADERS)
    assert (response.status_code, "storage" in response.get_json()["error"]) == (400, True)


def test_rebuild_after_the_last_document_was_deleted(remote, tmp_path):
    from remote_worker import run_job

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    os.remove(index_folder(tmp_path) / "a.pdf")  # It is not in the current index either.
    run_job(client, job, str(tmp_path / "cache"), processes=1)
    task = remote.wait_for_task(started["task_id"])
    assert (task["status"], task["result"]["document_count"]) == ("done", 0)


@pytest.mark.parametrize("pdf_readable", [True, False])
def test_rebuild_of_an_unreadable_index_needs_all_files(remote, tmp_path, monkeypatch, pdf_readable):
    module = remote.module
    pdf = index_folder(tmp_path) / "a.pdf"
    write_text_pdf(pdf, "Alpha")
    module.add_to_index("test_index", str(pdf), "a.pdf")
    if not pdf_readable:
        pdf.write_bytes(b"damaged")

    def unreadable(_index_name):
        raise OSError("input/output error")

    monkeypatch.setattr(module, "LiveIndex", unreadable)
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert task["status"] == ("done" if pdf_readable else "failed")
    assert indexed_titles(module) == ["a.pdf"]


@pytest.mark.parametrize("change", ["settings", "worker"])
def test_nothing_the_last_check_covers_changes_while_the_index_goes_live(remote, tmp_path, monkeypatch, change):
    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    worker, client = remote.add_worker()
    install = module.install_index_files
    seen, threads = [], []

    def change_it():
        if change == "settings":
            module.save_index_config("test_index", {"mode": "cloud"}, validate=False)
        else:
            path = f"/admin/remote-workers/{worker['id']}"
            assert module.app.test_client().delete(path, headers=BYPASS_HEADERS).status_code == 200

    def install_with_change(*args):
        threads.append(threading.Thread(target=change_it))
        threads[0].start()
        threads[0].join(0.5)
        seen.append((module.load_index_config("test_index")["mode"],
                     module.remote_worker_store.has_worker(worker["id"])))
        install(*args)

    monkeypatch.setattr(module, "install_index_files", install_with_change)
    assert rebuild(remote, tmp_path, client)["status"] == "done"
    threads[0].join(5)
    assert seen == [("standalone", True)]
    if change == "settings":
        assert module.load_index_config("test_index")["mode"] == "cloud"
    else:
        assert not module.remote_worker_store.has_worker(worker["id"])


@pytest.mark.parametrize("state", ["claimed", "building", "uploaded"])
def test_task_of_a_removed_worker_stays_failed(remote, tmp_path, monkeypatch, state):
    """The worker is removed right after the job changed, before the request has ended."""
    from remote_worker import JobCancelled, run_job

    module = remote.module
    store = module.remote_worker_store
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    worker, client = remote.add_worker()
    started = remote.start_rebuild()
    threads = []

    def remove_worker():
        path = f"/admin/remote-workers/{worker['id']}"
        assert module.app.test_client().delete(path, headers=BYPASS_HEADERS).status_code == 200

    def then_remove(method):
        def wrapper(*args, **kwargs):
            result = method(*args, **kwargs)
            changed = state == "claimed" if method.__name__ == "claim_job" else kwargs.get("state") == state
            if changed and not threads:
                threads.append(threading.Thread(target=remove_worker))
                threads[0].start()
                threads[0].join(0.5)  # Does not end while the request holds the lock.
            return result
        return wrapper

    monkeypatch.setattr(store, "claim_job", then_remove(store.claim_job))
    monkeypatch.setattr(store, "update_job", then_remove(store.update_job))
    with module.task_queue.get_lock("test_index"):
        try:
            run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
        except (JobCancelled, RuntimeError):
            pass
        threads[0].join(5)
    module.task_queue._ensure_queue("test_index")
    module.task_queue.queues["test_index"].join()
    task = module.task_status[started["task_id"]]
    assert (task["status"], "removed" in task["message"]) == ("failed", True)
    assert store.get_job(started["job"]["id"])["state"] == "failed"
    assert indexed_titles(module) == []
    assert not os.path.exists(os.path.join(module.REMOTE_WORKER_STAGING_FOLDER, started["job"]["id"]))


def test_result_that_waits_for_other_work_does_not_hold_up_a_deploy(remote, tmp_path):
    from remote_worker import run_job

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    with remote.module.task_queue.get_lock("test_index"):
        run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
        assert remote.module.task_status[started["task_id"]]["status"] == "waiting"
    assert remote.wait_for_task(started["task_id"])["status"] == "done"


def test_startup_removes_files_of_finished_jobs(remote):
    module = remote.module
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    remote.app_client.post(f"/admin/remote-workers/jobs/{started['job']['id']}/cancel", headers=BYPASS_HEADERS)
    for name in (started["job"]["id"], "0" * 32, "previous"):
        os.makedirs(os.path.join(module.REMOTE_WORKER_STAGING_FOLDER, name))
    module.recover_remote_worker_jobs_on_startup()
    assert os.listdir(module.REMOTE_WORKER_STAGING_FOLDER) == ["previous"]


@pytest.mark.parametrize("moment", ["uploaded", "applying"])
def test_result_of_a_removed_worker_is_not_installed(remote, tmp_path, monkeypatch, moment):
    from remote_worker import run_job

    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    worker, client = remote.add_worker()

    def remove_worker():
        path = f"/admin/remote-workers/{worker['id']}"
        assert module.app.test_client().delete(path, headers=BYPASS_HEADERS).status_code == 200

    if moment == "applying":
        validate = module.validate_remote_index
        monkeypatch.setattr(module, "validate_remote_index", lambda *args: (remove_worker(), validate(*args))[1])
    started = remote.start_rebuild()
    with module.task_queue.get_lock("test_index"):
        run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
        if moment == "uploaded":
            remove_worker()
    task = remote.wait_for_task(started["task_id"])
    assert (task["status"], "removed" in task["message"]) == ("failed", True)
    module.task_queue.queues["test_index"].join()
    assert indexed_titles(module) == []
    assert not os.path.exists(os.path.join(module.REMOTE_WORKER_STAGING_FOLDER, started["job"]["id"]))


@pytest.mark.parametrize("path", ["heartbeat", "progress"])
def test_late_sign_of_life_does_not_revive_a_claim(remote, path):
    import remote_workers
    from remote_worker import JobCancelled

    _, client = remote.add_worker()
    remote.start_rebuild()
    job = claim(client)
    store = remote.module.remote_worker_store
    clock = store.clock
    store.clock = lambda: clock() + remote_workers.JOB_WORKER_TIMEOUT_SECONDS + 1
    if path == "heartbeat":
        client.request("POST", "/worker/heartbeat", json={})
    else:
        with pytest.raises(JobCancelled):
            client.job_request(job, "POST", "progress", json={})
    assert store.get_job(job["id"])["state"] == "queued"


def test_hybrid_rebuild_stops_if_the_current_index_is_missing(remote, tmp_path):
    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "local.pdf", "Lokal")
    module.save_index_config("test_index", {"mode": "hybrid", "cloud": {
        "provider": "mounted_folder", "root_path": str(tmp_path / "cloud")}}, validate=False)
    live_folder = module.get_index_folder_path("test_index")
    for name in os.listdir(live_folder):
        if name.endswith(".toc"):
            os.remove(os.path.join(live_folder, name))
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert task["status"] == "failed"
    assert "cloud documents cannot be kept" in task["message"]


@pytest.mark.parametrize("forged", ["cloud-" + "0" * 64, "0" * 63, "A" * 64, "0" * 64 + "\n"])
def test_result_may_only_contain_ids_of_uploaded_pdfs(remote, tmp_path, monkeypatch, forged):
    import remote_worker

    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    remote.module.add_to_index("test_index", str(index_folder(tmp_path) / "a.pdf"), "a.pdf")
    original = remote_worker.build_index_document
    monkeypatch.setattr(remote_worker, "build_index_document",
                        lambda *args, **kwargs: dict(original(*args, **kwargs), id=forged))
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert (task["status"], "unexpected documents" in task["message"]) == ("failed", True)
    assert found_titles(remote, "Alpha") == ["a.pdf"]


def test_uploaded_pdf_cannot_take_the_place_of_a_cloud_document(remote, tmp_path, monkeypatch):
    module = remote.module
    cloud_root = tmp_path / "cloud"
    write_text_pdf(cloud_root / "cloud.pdf", "Wolke gemeinsam")
    write_text_pdf(index_folder(tmp_path) / "local.pdf", "Lokal gemeinsam")
    module.save_index_config("test_index", {"mode": "hybrid", "cloud": {
        "provider": "mounted_folder", "root_path": str(cloud_root), "sync_enabled": False}}, validate=False)
    local_id = module.calculate_file_hash(str(index_folder(tmp_path) / "local.pdf"))
    # A cloud document with the id of an uploaded PDF.
    monkeypatch.setattr(module, "validate_index_config_for_save", lambda _config: None)
    monkeypatch.setattr(module, "make_cloud_document_id", lambda *_args: local_id)
    module.run_cloud_sync_task("test_index", "sync", "test")
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf"]
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert (task["status"], "same id" in task["message"]) == ("failed", True)
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf"]


@pytest.mark.parametrize("full_from", ["applying", "extracting"])
def test_full_disk_ends_the_job_and_its_task(remote, tmp_path, monkeypatch, full_from):
    """A deploy waits for the task, and an unfinished job blocks the next rebuild."""
    module, store = remote.module, remote.module.remote_worker_store
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    module.add_to_index("test_index", str(index_folder(tmp_path) / "a.pdf"), "a.pdf")
    _, client = remote.add_worker()
    save, update_job, extract = store._save, store.update_job, module.extract_index_archive

    def no_space(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    def update(job_id, **kwargs):
        if kwargs.get("state") == "applying" and full_from == "applying":
            monkeypatch.setattr(store, "_save", no_space)
        return update_job(job_id, **kwargs)

    def extract_on_full_disk(*_args, **_kwargs):
        monkeypatch.setattr(store, "_save", no_space)
        no_space()

    monkeypatch.setattr(store, "update_job", update)
    if full_from == "extracting":
        monkeypatch.setattr(module, "extract_index_archive", extract_on_full_disk)
    task = rebuild(remote, tmp_path, client)
    assert (task["status"], "No space left" in task["message"]) == ("failed", True)
    assert found_titles(remote, "Alpha") == ["a.pdf"]
    assert [job["state"] for job in store.list_jobs()] == ["failed"]

    # There is space again: nothing is in the way of the next rebuild.
    monkeypatch.setattr(store, "_save", save)
    monkeypatch.setattr(store, "update_job", update_job)
    monkeypatch.setattr(module, "extract_index_archive", extract)
    assert rebuild(remote, tmp_path, client)["status"] == "done"
    with open(store.path, encoding="utf-8") as handle:
        assert sorted(job["state"] for job in json.load(handle)["jobs"].values()) == ["done", "failed"]
    assert store._settled == {}


def test_upload_that_cannot_be_accepted_leaves_no_file(remote, tmp_path, monkeypatch):
    store = remote.module.remote_worker_store
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    remote.start_rebuild()
    job = claim(client)

    def no_space(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_save", no_space)
    with pytest.raises(Exception):
        client.job_request(job, "PUT", "result", data=b"x")
    assert os.listdir(remote.module.REMOTE_WORKER_STAGING_FOLDER) == []


def test_two_rebuild_requests_at_once_create_one_job(remote, tmp_path, monkeypatch):
    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    both, list_files = threading.Barrier(2), module.list_index_pdf_files

    def list_together(index_name):
        files = list_files(index_name)
        both.wait(timeout=10)
        return files

    monkeypatch.setattr(module, "list_index_pdf_files", list_together)
    codes = []

    def request():
        codes.append(module.app.test_client().post("/admin/remote-workers/jobs", json={"index_name": "test_index"},
                                                   headers=BYPASS_HEADERS).status_code)

    threads = [threading.Thread(target=request) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [202, 400]
    assert len(module.remote_worker_store.list_jobs()) == 1
    assert len(os.listdir(module.remote_worker_store.jobs_dir)) == 1


def damaged_settings(module, monkeypatch, damage):
    """Returns a function that makes the settings of the index unreadable or wrong."""
    path = module.get_index_config_path("test_index")

    def break_settings():
        if damage != "storage":
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(damage)
            return

        def failing_open(name, *args, **kwargs):
            if name == path:
                raise OSError(5, "Input/output error")
            return open(name, *args, **kwargs)

        monkeypatch.setattr(module, "open", failing_open, raising=False)

    return break_settings


DAMAGES = ["storage", "{", "[]", "{}", '{"mode": "hybrid", "cloud": null}', '{"mode": "hybrid", "cloud": {"root_path": 1}}',
           '{"mode": ["hybrid"]}', '{"mode": "other"}']


@pytest.mark.parametrize("damage", DAMAGES)
def test_unreadable_settings_do_not_cost_the_cloud_documents(remote, tmp_path, monkeypatch, damage):
    module = remote.module
    cloud_root = tmp_path / "cloud"
    write_text_pdf(cloud_root / "cloud.pdf", "Wolke gemeinsam")
    write_text_pdf(index_folder(tmp_path) / "local.pdf", "Lokal gemeinsam")
    module.add_to_index("test_index", str(index_folder(tmp_path) / "local.pdf"), "local.pdf")
    module.save_index_config("test_index", {"mode": "hybrid", "cloud": {
        "provider": "mounted_folder", "root_path": str(cloud_root), "sync_enabled": False}}, validate=False)
    monkeypatch.setattr(module, "validate_index_config_for_save", lambda _config: None)
    module.run_cloud_sync_task("test_index", "sync", "test")
    break_settings = damaged_settings(module, monkeypatch, damage)
    live_index = module.LiveIndex

    def live_index_without_settings(index_name):
        break_settings()
        return live_index(index_name)

    monkeypatch.setattr(module, "LiveIndex", live_index_without_settings)
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert (task["status"], "unchanged" in task["message"]) == ("failed", True)
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]


@pytest.mark.parametrize("damage", DAMAGES)
def test_worker_gets_no_pdf_while_the_settings_cannot_be_read(remote, tmp_path, monkeypatch, damage):
    """The index may have become a cloud-only one."""
    from remote_worker import ServerUnavailable

    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    remote.start_rebuild()
    job = claim(client)
    damaged_settings(module, monkeypatch, damage)()
    with pytest.raises(ServerUnavailable):
        client.job_request(job, "GET", "files/0")
    with pytest.raises(ServerUnavailable):
        claim(client)
    response = remote.app_client.post("/admin/remote-workers/jobs", json={"index_name": "test_index"},
                                      headers=BYPASS_HEADERS)
    assert (response.status_code, "settings" in response.get_json()["error"]) == (500, True)


@pytest.mark.parametrize("failing", ["jobs", "staging"])
def test_startup_recovery_is_repeated_until_it_works(remote, tmp_path, monkeypatch, failing):
    from remote_worker import ServerUnavailable, run_job, system_info

    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    queued, enqueue = [], module.task_queue.enqueue
    # The server stops right after the upload.
    monkeypatch.setattr(module.task_queue, "enqueue", lambda *args: queued.append(args))
    run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    queued.clear()
    module.task_status.clear()

    broken = threading.Event()
    broken.set()
    load, stat_file = module.remote_worker_store._load, os.stat

    def failing_load():
        if failing == "jobs" and broken.is_set():
            raise OSError(5, "Input/output error")
        return load()

    def failing_stat(path, *args, **kwargs):
        if failing == "staging" and broken.is_set() and str(path).endswith(module.REMOTE_WORKER_RESULT_NAME):
            raise OSError(5, "Input/output error")
        return stat_file(path, *args, **kwargs)

    monkeypatch.setattr(module.remote_worker_store, "_load", failing_load)
    monkeypatch.setattr(os, "stat", failing_stat)
    monkeypatch.setattr(module, "REMOTE_RECOVERY_RETRY_SECONDS", 0.2)
    module.recover_remote_worker_jobs_on_startup()
    assert queued == []
    # Nothing else touches the jobs until then.
    with pytest.raises(ServerUnavailable):
        client.request("POST", "/worker/heartbeat", json=system_info())

    broken.clear()
    deadline = time.time() + 10
    while not queued and time.time() < deadline:
        time.sleep(0.05)
    client.request("POST", "/worker/heartbeat", json=system_info())
    module.ensure_remote_jobs_recovered()
    assert len(queued) == 1
    enqueue(*queued[0])
    assert remote.wait_for_task(started["task_id"])["status"] == "done"
    assert indexed_titles(module) == ["a.pdf"]


def test_replacement_with_the_same_size_and_time_is_indexed(remote, tmp_path):
    path = index_folder(tmp_path) / "a.pdf"
    write_text_pdf(path, "alpha")
    before = path.stat()
    _, client = remote.add_worker()
    assert rebuild(remote, tmp_path, client)["status"] == "done"

    replacement = tmp_path / "replacement.pdf"
    write_text_pdf(replacement, "bravo")
    # The same length, whatever the PDF library writes for the dates and the id.
    data = replacement.read_bytes()
    data = data + b"\n" * max(0, before.st_size - len(data))
    replacement.write_bytes(data)
    if len(data) > before.st_size:
        pytest.skip("the replacement is longer")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(replacement, path)
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert rebuild(remote, tmp_path, client)["status"] == "done"
    assert found_titles(remote, "bravo") == ["a.pdf"]
    assert found_titles(remote, "alpha") == []


def test_repeated_recovery_leaves_running_results_alone(remote, tmp_path, monkeypatch):
    """The first result is applied already when the second one cannot be queued."""
    from remote_worker import run_job

    module = remote.module
    other_folder = tmp_path / "ocr" / "converted" / "other_index"
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    write_text_pdf(other_folder / "b.pdf", "Beta")
    module.create_or_open_index("other_index", check_access=False)
    _, client = remote.add_worker()
    enqueue = module.task_queue.enqueue
    monkeypatch.setattr(module.task_queue, "enqueue", lambda *_args: None)  # The server stops after the uploads.
    tasks = {}
    for name in ("test_index", "other_index"):
        response = remote.app_client.post("/admin/remote-workers/jobs", json={"index_name": name},
                                          headers=BYPASS_HEADERS)
        tasks[name] = response.get_json()["task_id"]
        run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    module.task_status.clear()

    applying, go_on, attempts = threading.Event(), threading.Event(), []
    validate = module.validate_remote_index

    def slow_validation(*args):
        applying.set()
        assert go_on.wait(10)
        return validate(*args)

    def enqueue_second_one_later(*args):
        attempts.append(args[0])
        if len(attempts) == 2:
            assert applying.wait(10)
            raise RuntimeError("can't start new thread")
        enqueue(*args)

    monkeypatch.setattr(module, "validate_remote_index", slow_validation)
    monkeypatch.setattr(module.task_queue, "enqueue", enqueue_second_one_later)
    monkeypatch.setattr(module, "REMOTE_RECOVERY_RETRY_SECONDS", 60)
    module.recover_remote_worker_jobs_on_startup()
    assert not module.remote_jobs_recovered
    module.ensure_remote_jobs_recovered()
    go_on.set()
    for task_id in tasks.values():
        assert remote.wait_for_task(task_id)["status"] == "done", module.task_status
    assert len(attempts) == 3 and attempts[1] == attempts[2]


def test_result_that_cannot_be_queued_ends_the_job(remote, tmp_path, monkeypatch):
    from remote_worker import JobCancelled, run_job

    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    enqueue = module.task_queue.enqueue

    def no_thread(*_args):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(module.task_queue, "enqueue", no_thread)
    with pytest.raises(JobCancelled):  # The worker sends it again, but the job has ended.
        run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
    assert module.task_status[started["task_id"]]["status"] == "failed"
    assert os.listdir(module.REMOTE_WORKER_STAGING_FOLDER) == []
    monkeypatch.setattr(module.task_queue, "enqueue", enqueue)
    assert rebuild(remote, tmp_path, client)["status"] == "done"


def hybrid_index(remote, tmp_path, monkeypatch, cloud_root):
    module = remote.module
    write_text_pdf(index_folder(tmp_path) / "local.pdf", "Lokal gemeinsam")
    module.add_to_index("test_index", str(index_folder(tmp_path) / "local.pdf"), "local.pdf")
    monkeypatch.setattr(module, "validate_index_config_for_save", lambda _config: None)

    def use(root):
        module.save_index_config("test_index", {"mode": "hybrid", "cloud": {
            "provider": "mounted_folder", "root_path": str(root), "sync_enabled": False}}, validate=False)

    use(cloud_root)
    module.run_cloud_sync_task("test_index", "first-sync", "test")
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]
    return use


@pytest.mark.parametrize("change", ["link is gone", "other folder"])
def test_cloud_documents_stay_if_their_path_is_outside_the_cloud_folder_now(remote, tmp_path, monkeypatch, change):
    from remote_worker import run_job

    target, cloud_root = tmp_path / "volume", tmp_path / "link"
    write_text_pdf(target / "cloud.pdf", "Wolke gemeinsam")
    cloud_root.symlink_to(target)
    use = hybrid_index(remote, tmp_path, monkeypatch, cloud_root)
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    with remote.module.task_queue.get_lock("test_index"):
        run_job(client, claim(client), str(tmp_path / "cache"), processes=1)
        if change == "link is gone":
            cloud_root.unlink()
            target.rename(tmp_path / "offline")
        else:
            use(tmp_path / "not-there")
    task = remote.wait_for_task(started["task_id"])
    assert (task["status"], task["result"]["document_count"]) == ("done", 2)
    # The sync afterwards fails, so it does not bring them back.
    assert remote.wait_for_task(task["result"]["cloud_sync_task_id"])["status"] == "failed"
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]


def test_settings_changed_while_a_result_is_applied_stop_it(remote, tmp_path, monkeypatch):
    module = remote.module
    cloud_root = tmp_path / "cloud"
    write_text_pdf(cloud_root / "cloud.pdf", "Wolke gemeinsam")
    use = hybrid_index(remote, tmp_path, monkeypatch, cloud_root)
    apply_changes = module.apply_remote_changes

    def change_settings(*args):
        result = apply_changes(*args)
        use(tmp_path / "other")
        return result

    monkeypatch.setattr(module, "apply_remote_changes", change_settings)
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert (task["status"], "cloud settings" in task["message"]) == ("failed", True)
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]


def test_settings_changed_and_back_while_a_result_is_applied_keep_cloud_documents(remote, tmp_path, monkeypatch):
    """The live index is read with standalone settings, so it has no cloud documents to keep."""
    module = remote.module
    cloud_root = tmp_path / "cloud"
    write_text_pdf(cloud_root / "cloud.pdf", "Wolke gemeinsam")
    use = hybrid_index(remote, tmp_path, monkeypatch, cloud_root)
    live_index = module.LiveIndex

    def read_while_standalone(*args):
        module.save_index_config("test_index", {"mode": "standalone"}, validate=False)
        try:
            return live_index(*args)
        finally:
            use(cloud_root)

    monkeypatch.setattr(module, "LiveIndex", read_while_standalone)
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    # Without the cloud document, only the sync afterwards would bring it back.
    assert (task["status"], task["result"]["document_count"]) == ("done", 2)
    assert found_titles(remote, "gemeinsam") == ["cloud.pdf", "local.pdf"]


def test_cloud_documents_keep_their_file_checksum_through_a_remote_rebuild(remote, tmp_path, monkeypatch):
    module = remote.module
    cloud_root = tmp_path / "cloud"
    write_text_pdf(cloud_root / "cloud.pdf", "Wolke gemeinsam")
    hybrid_index(remote, tmp_path, monkeypatch, cloud_root)

    def checksums():
        ix, _ = module.create_or_open_index("test_index", check_access=False)
        with ix.searcher() as searcher:
            return {fields["title"]: fields.get(module.CLOUD_FILE_CHECKSUM_FIELD)
                    for fields in searcher.all_stored_fields()}

    before = checksums()
    assert before["cloud.pdf"] == module.calculate_file_md5(str(cloud_root / "cloud.pdf"))
    assert before["local.pdf"] is None
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert task["status"] == "done"
    assert checksums() == before


def test_result_whose_ids_point_to_other_documents_is_refused(remote, tmp_path, monkeypatch):
    """Deleting one document would remove the other one."""
    from whoosh.fields import ID, Schema, TEXT
    import remote_worker

    for name, text in (("a.pdf", "Alpha"), ("b.pdf", "Beta")):
        write_text_pdf(index_folder(tmp_path) / name, text)
    original = remote_worker.build_index

    def swapped(job, local_paths, index_dir, processes, report):
        documents, failed = original(job, local_paths, index_dir, processes, report)
        ix = remote_worker.index.open_dir(index_dir)
        with ix.searcher() as searcher:
            stored = list(searcher.documents())
        ix.close()
        other = {stored[0]["id"]: stored[1]["id"], stored[1]["id"]: stored[0]["id"]}
        writer = remote_worker.index.create_in(index_dir, ix.schema).writer()
        for document in stored:
            # Indexed under the id of the other document, stored with its own.
            writer.add_document(**dict(document, id=other[document["id"]], _stored_id=document["id"]))
        writer.commit()
        return documents, failed

    monkeypatch.setattr(remote_worker, "build_index", swapped)
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert (task["status"], "does not match its summary" in task["message"]) == ("failed", True)
    assert indexed_titles(remote.module) == []


def test_restart_shows_the_task_of_a_running_worker(remote, tmp_path):
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    started = remote.start_rebuild()
    job = claim(client)
    client.job_request(job, "POST", "progress", json={"phase": "optimizing", "done": 1, "total": 1})
    remote.module.task_status.clear()
    remote.module.recover_remote_worker_jobs_on_startup()
    task = remote.module.task_status[started["task_id"]]
    assert (task["status"], "1/1" in task["message"]) == ("remote", True)


def test_old_files_that_cannot_be_removed_do_not_fail_the_installation(remote, tmp_path, monkeypatch):
    import remote_workers

    def broken(*_args):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(remote_workers, "clean_files", broken)
    write_text_pdf(index_folder(tmp_path) / "a.pdf", "Alpha")
    _, client = remote.add_worker()
    assert rebuild(remote, tmp_path, client)["status"] == "done"
    assert found_titles(remote, "Alpha") == ["a.pdf"]


def test_manifest_is_read_once_per_job(tmp_path):
    from remote_workers import RemoteWorkerStore

    store = RemoteWorkerStore(str(tmp_path / "workers.json"), str(tmp_path / "jobs"))
    first, second = (store.create_job(name, "task", [{"n": 0, "name": name}]) for name in ("one", "two"))
    assert store.load_manifest(first["id"]) is store.load_manifest(first["id"])
    assert store.load_manifest(second["id"])[0]["name"] == "two"
    assert store.load_manifest(first["id"])[0]["name"] == "one"
    store.finish_job(first["id"], "done")
    assert store._manifest == (None, None)


@pytest.mark.parametrize("old_version, expected_error", [
    (True, "incompatible worker version"),
    (False, "incompatible index schema"),
])
def test_v1_archive_cannot_replace_the_live_index(remote, tmp_path, monkeypatch, old_version, expected_error):
    import remote_worker
    from indexing import create_index_schema

    path = index_folder(tmp_path) / "A.007.X.pdf"
    write_text_pdf(path, "Beleg AB-1-23")
    remote.module.add_to_index("test_index", str(path), path.name)
    before = remote.module.open_index(remote.module.get_index_folder_path("test_index")).latest_generation()
    original_archive = remote_worker.write_index_archive
    monkeypatch.setattr(remote_worker, "create_index_schema", lambda: create_index_schema(1))

    def archive(index_dir, summary, archive_path):
        original_archive(index_dir, dict(summary, index_format=1) if old_version else summary, archive_path)

    monkeypatch.setattr(remote_worker, "write_index_archive", archive)
    _, client = remote.add_worker()
    task = rebuild(remote, tmp_path, client)
    assert task["status"] == "failed"
    assert expected_error in task["message"]
    assert found_titles(remote, "title:X") == [path.name]
    ix = remote.module.open_index(remote.module.get_index_folder_path("test_index"))
    assert ix.latest_generation() == before


def test_v1_worker_is_refused_before_claim(remote):
    from remote_worker import JobCancelled, system_info

    _, client = remote.add_worker()
    with pytest.raises(JobCancelled):
        client.request("POST", "/worker/jobs/claim", json=dict(system_info(), index_format=1))


def test_rebuild_keeps_different_bytes_with_the_same_text_and_reuses_the_cache(remote, tmp_path, monkeypatch):
    import remote_worker
    from indexing import FILE_HASH_FIELD
    from whoosh import index

    module = remote.module
    folder = index_folder(tmp_path)
    live_path = module.get_index_folder_path("test_index")
    index.create_in(live_path, module.create_index_schema(2))
    original = folder / "a-original.pdf"
    version = folder / "b-version.pdf"
    copy = folder / "c-copy.pdf"
    write_text_pdf(original, "Derselbe Text")
    version.write_bytes(original.read_bytes() + b"\n% distinct revision\n")
    copy.write_bytes(original.read_bytes())
    module.add_to_index("test_index", str(original), original.name)
    with pytest.raises(module.DuplicateDocumentError):
        module.add_to_index("test_index", str(version), version.name)

    _, client = remote.add_worker()
    for attempt in range(2):
        if attempt:
            def unexpected_download(*args):
                pytest.fail("The downloaded PDFs should be reused")

            monkeypatch.setattr(remote_worker, "download_file", unexpected_download)
        started = remote.start_rebuild()
        job = claim(client)
        remote_worker.run_job(client, job, str(tmp_path / "cache"), processes=1)
        task = remote.wait_for_task(started["task_id"])
        assert task["status"] == "done", task
        assert task["result"]["failed_files"] == [copy.name]
        assert task["result"]["document_count"] == 2
        if attempt == 0:
            previous = module.open_index(task["result"]["previous_index_backup"])
            assert FILE_HASH_FIELD not in previous.schema
            assert previous.doc_count() == 1

    assert indexed_titles(module) == [original.name, version.name]
    ix = module.open_index(live_path)
    with ix.searcher() as searcher:
        assert {doc["id"] for doc in searcher.documents()} == {
            module.calculate_file_hash(str(original)), module.calculate_file_hash(str(version)),
        }
    hits = remote.app_client.get("/search", query_string={"index_name": "test_index", "q": "derselbe"},
                                 headers=BYPASS_HEADERS).get_json()
    assert len(hits) == 1 and hits[0]["has_versions"]
