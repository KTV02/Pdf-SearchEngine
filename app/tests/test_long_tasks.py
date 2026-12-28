"""OCR and cloud syncs that take days: on a busy computer, with pauses and restarts, and next to a backup."""
import json
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import convert_folder
import pytest
import task_queue
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from test_backend_units import create_test_index, mirrored_index, onedrive, write_text_pdf  # noqa: F401

SLEEP = time.sleep


def write_pages(path, texts):
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    for text in texts:
        pdf.drawString(72, 720, text)
        pdf.showPage()
    pdf.save()


def page_texts(path):
    return [page.extract_text().strip() for page in PdfReader(str(path)).pages]


class Pause(Exception):
    coordinator_pause_requested = True


@pytest.fixture
def computer(monkeypatch):
    """A computer whose load the test controls. Waiting takes no time."""
    state = SimpleNamespace(cpu=0, memory=50, now=1000.0)
    monkeypatch.setattr(convert_folder, "time", SimpleNamespace(
        monotonic=lambda: state.now, sleep=lambda seconds: setattr(state, "now", state.now + seconds)))
    monkeypatch.setattr(convert_folder, "psutil", SimpleNamespace(
        cpu_percent=lambda interval: state.cpu, virtual_memory=lambda: SimpleNamespace(percent=state.memory)))
    return state


@pytest.fixture
def ocr(monkeypatch, tmp_path, computer):
    """Recognizes a page as `<its text> erkannt` and remembers which pages it had to read."""
    state = SimpleNamespace(pages=[], before_page=lambda text: None)

    def recognize(path, number, text_only=False):
        with open(path, "rb") as source:
            text = PdfReader(source).pages[number - 1].extract_text().strip()
        state.before_page(text)
        state.pages.append(text)
        write_text_pdf(tmp_path / "recognized.pdf", f"{text} erkannt")
        return (tmp_path / "recognized.pdf").read_bytes()

    # These synthetic pages stand for scans in the interruption tests.
    monkeypatch.setattr(convert_folder, "page_has_searchable_text", lambda page: False)
    monkeypatch.setattr(convert_folder, "get_pdf_page_count", lambda path: len(page_texts(path)))
    monkeypatch.setattr(convert_folder, "recognize_page", recognize)
    return state


def test_a_busy_cpu_only_slows_the_ocr_down(computer):
    computer.cpu = 100
    convert_folder.wait_for_resources()
    assert 20 <= computer.now - 1000 < 30


def test_ocr_gives_up_only_if_the_memory_stays_full(computer):
    computer.memory = 99
    pauses = []

    def should_pause():
        pauses.append(1)
        if len(pauses) == 100:
            computer.memory = 50

    convert_folder.wait_for_resources(should_pause)
    assert 490 <= computer.now - 1000 <= 500

    computer.memory = 99
    with pytest.raises(Exception, match="too little free memory"):
        convert_folder.wait_for_resources()
    assert computer.now - 1500 < 1810


def test_a_pause_does_not_wait_for_a_free_cpu(computer):
    computer.cpu = 100

    def should_pause():
        raise Pause

    with pytest.raises(Pause):
        convert_folder.wait_for_resources(should_pause)
    assert computer.now == 1000


def test_interrupted_ocr_continues_at_the_next_page(ocr, tmp_path):
    texts = [f"Seite {number}" for number in range(1, 7)]
    source, output, pages = tmp_path / "source.pdf", tmp_path / "output.pdf", tmp_path / "pages"
    write_pages(source, texts)

    def should_pause():
        if len(ocr.pages) == 4:
            raise Pause

    with pytest.raises(Pause):
        convert_folder.convert_pdf_to_searchable(str(source), str(output), should_pause, str(pages))
    assert ocr.pages == texts[:4]
    assert not output.exists()

    ocr.pages.clear()
    (pages / "2.pdf").write_bytes(b"%PDF-1.4 half")
    convert_folder.convert_pdf_to_searchable(str(source), str(output), pages_dir=str(pages))
    assert ocr.pages == ["Seite 2", "Seite 5", "Seite 6"]
    assert page_texts(output) == [f"{text} erkannt" for text in texts]
    assert sorted(path.name for path in pages.iterdir()) == [f"{number}.pdf" for number in range(1, 7)]


def test_ocr_works_without_space_for_the_saved_pages(ocr, monkeypatch, tmp_path):
    write_pages(tmp_path / "source.pdf", ["eins", "zwei"])
    monkeypatch.setattr(convert_folder.os, "replace", lambda *paths: (_ for _ in ()).throw(OSError("No space left")))
    convert_folder.convert_pdf_to_searchable(
        str(tmp_path / "source.pdf"), str(tmp_path / "output.pdf"), pages_dir=str(tmp_path / "pages"))
    assert page_texts(tmp_path / "output.pdf") == ["eins erkannt", "zwei erkannt"]
    assert list((tmp_path / "pages").iterdir()) == []


@pytest.mark.skipif(not shutil.which("tesseract"), reason="needs Tesseract")
def test_ocr_without_images_finds_the_same_text(backend_module, computer, tmp_path):
    from PIL import Image, ImageDraw, ImageFont

    pages = []
    for number in (1, 2):
        page = Image.new("L", (1654, 2339), 255)
        for line in range(12):
            ImageDraw.Draw(page).text((150, 200 + 120 * line), f"Rechnung {number}{line} über 47,11 Euro",
                                      font=ImageFont.load_default(48))
        pages.append(page)
    source = tmp_path / "source.pdf"
    pages[0].save(source, save_all=True, append_images=pages[1:], resolution=200)
    documents = {}
    for text_only in (False, True):
        output = tmp_path / f"{text_only}.pdf"
        convert_folder.convert_pdf_to_searchable(str(source), str(output), text_only=text_only)
        documents[text_only] = backend_module.build_index_document(str(output), "source.pdf")
    assert documents[True] == {**documents[False], "path": str(tmp_path / "True.pdf")}
    assert documents[True]["content"].count("47,11 Euro") == 24
    assert (tmp_path / "True.pdf").stat().st_size * 5 < (tmp_path / "False.pdf").stat().st_size


@pytest.fixture
def scans(mirrored_index, ocr, monkeypatch):  # noqa: F811
    """Cloud documents a, b and c. Each one is a scan with three pages."""
    module = mirrored_index.module

    def download(_connection, remote_item, local_path):
        name = remote_item["relative_path"][0]
        write_pages(Path(local_path), [f"{name}{number}" for number in (1, 2, 3)])

    monkeypatch.setattr(module, "download_onedrive_file", download)
    monkeypatch.setattr(module, "is_pdf_searchable", lambda path: False)
    monkeypatch.setattr(time, "sleep", SLEEP)  # The simulated OneDrive account does not wait.
    mirrored_index.texts = {f"{name}.pdf": name for name in "abc"}
    mirrored_index.ocr = ocr
    return mirrored_index


ALL_PAGES = [f"{name}{number}" for name in "abc" for number in (1, 2, 3)]


def test_cloud_ocr_continues_at_the_next_page_after_a_pause(scans, monkeypatch):
    module = scans.module
    pauses = []

    def check_coordinator():
        if len(scans.ocr.pages) == 5 and not pauses:
            raise module.CoordinatorPauseRequested({"cancel_requested": True})

    monkeypatch.setattr(module, "make_coordinator_pause_checker", lambda task_id: check_coordinator)
    monkeypatch.setattr(module, "await_coordinator_open", lambda *args, **options: pauses.append(
        (scans.titles("erkannt"), len(os.listdir(module.OCR_PAGES_FOLDER))),
    ) if options["blocked_status"] == "paused" else None)
    assert scans.sync("sync")["status"] == "done"
    # Document a was finished, and the first two pages of b were kept.
    assert pauses == [(["a.pdf"], 1)]
    assert scans.ocr.pages == ALL_PAGES
    assert scans.titles("erkannt") == ["a.pdf", "b.pdf", "c.pdf"]
    assert os.listdir(module.OCR_PAGES_FOLDER) == []


def test_cloud_ocr_continues_at_the_next_page_after_a_restart(scans):
    def stop(text):
        if text == "b3":
            raise SystemExit

    scans.ocr.before_page = stop
    with pytest.raises(SystemExit):
        scans.sync("sync")
    scans.ocr.before_page = lambda text: None
    assert scans.sync("sync")["status"] == "done"
    # Not even document a, which was recognized but not yet saved in the index.
    assert scans.ocr.pages == ALL_PAGES
    assert scans.titles("erkannt") == ["a.pdf", "b.pdf", "c.pdf"]
    assert os.listdir(scans.module.OCR_PAGES_FOLDER) == []


def test_interrupted_upload_continues_at_the_next_page(backend_module, ocr, monkeypatch, tmp_path):
    create_test_index(backend_module, 3)
    upload = tmp_path / "upload.pdf"
    write_pages(upload, ["u1", "u2", "u3"])
    paused = []

    def check_coordinator():
        if len(ocr.pages) == 2 and not paused:
            paused.append(1)
            raise backend_module.CoordinatorPauseRequested({"cancel_requested": True})

    monkeypatch.setattr(backend_module, "is_pdf_searchable", lambda path: False)
    monkeypatch.setattr(backend_module, "make_coordinator_pause_checker", lambda task_id: check_coordinator)
    with pytest.raises(backend_module.CoordinatorPauseRequested):
        backend_module.process_single_file(str(upload), "test_index", coordinator_task_id="upload")
    assert upload.exists()
    backend_module.process_single_file(str(upload), "test_index", coordinator_task_id="upload")
    assert ocr.pages == ["u1", "u2", "u3"]
    stored = list((Path(backend_module.PDF_FOLDER) / "test_index").glob("*.pdf"))
    assert [page_texts(path) for path in stored] == [["u1 erkannt", "u2 erkannt", "u3 erkannt"]]
    assert os.listdir(backend_module.OCR_PAGES_FOLDER) == []


def test_pages_of_forgotten_documents_are_deleted(backend_module):
    folder = Path(backend_module.OCR_PAGES_FOLDER)
    for name, days in (("old", 15), ("new", 13)):
        (folder / name).mkdir(parents=True)
        (folder / name / "1.pdf").write_bytes(b"page")
        os.utime(folder / name, (time.time() - days * 86400,) * 2)
    backend_module.remove_old_ocr_pages()
    assert os.listdir(folder) == ["new"]


def in_background(function, *args):
    thread = threading.Thread(target=function, args=args, daemon=True)
    thread.start()
    return thread


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "nothing happened"
        time.sleep(0.01)


@pytest.fixture
def tasks(monkeypatch):
    monkeypatch.setattr(task_queue, "BACKUP_POLL_SECONDS", 0.01)
    return task_queue.TaskQueueManager()


def test_backup_waits_until_a_task_is_at_rest_and_then_holds_it(tasks):
    events, copied, go_on = [], threading.Event(), threading.Event()

    def long_task():
        go_on.wait(10)
        with tasks.at_rest("busy"):
            wait_until(lambda: events)
        events.append("task goes on")

    def backup():
        with tasks.all_at_rest(["busy", "free"]):
            assert tasks.get_lock("free").locked()
            events.append("copy")
            copied.wait(10)
            events.append("copied")

    tasks.enqueue("busy", long_task)
    wait_until(lambda: tasks.get_lock("busy").locked())
    thread = in_background(backup)
    wait_until(tasks.backup_asks)
    # The other index stays usable while the backup waits.
    done = threading.Event()
    tasks.enqueue("free", done.set)
    assert done.wait(10)
    assert events == []
    go_on.set()
    wait_until(lambda: events)
    copied.set()
    thread.join(10)
    wait_until(lambda: len(events) == 3)
    assert events == ["copy", "copied", "task goes on"]
    wait_until(lambda: not tasks.get_lock("free").locked())
    assert not tasks.backup_asks()


def test_only_the_task_of_an_index_can_say_that_it_is_at_rest(tasks):
    stop, copied = threading.Event(), threading.Event()
    tasks.enqueue("busy", stop.wait, 10)
    wait_until(lambda: tasks.get_lock("busy").locked())

    def backup():
        with tasks.all_at_rest(["busy"]):
            copied.set()

    with tasks.at_rest("busy"):  # This thread runs no task.
        in_background(backup)
        assert not copied.wait(0.2)
    stop.set()
    assert copied.wait(10)


def test_an_index_can_be_read_while_its_task_is_at_rest(tasks):
    events, resting, busy = [], threading.Event(), threading.Event()

    def long_task():
        with tasks.at_rest("index", saved=False):
            resting.set()
            wait_until(lambda: events)
        events.append("task goes on")
        busy.wait(10)

    tasks.enqueue("index", long_task)
    assert resting.wait(10)
    reader, second = tasks.reading_lock("index"), tasks.reading_lock("index")
    assert reader.acquire() and second.acquire()
    second.release()
    events.append("read")
    time.sleep(0.1)
    # The task waits for the read, and it lets nobody else in.
    assert events == ["read"]
    assert not second.acquire()
    reader.release()
    wait_until(lambda: len(events) == 2)
    assert not second.acquire()
    busy.set()

    # Without a task it is the lock of the index.
    wait_until(second.acquire)
    assert tasks.get_lock("index").locked()
    second.release()
    assert not tasks.get_lock("index").locked()


def test_backup_does_not_copy_unsaved_work(tasks):
    stop, copied = threading.Event(), threading.Event()

    def long_task():
        with tasks.at_rest("index", saved=False):
            stop.wait(10)

    def backup():
        with tasks.all_at_rest(["index"]):
            copied.set()

    tasks.enqueue("index", long_task)
    wait_until(lambda: tasks.get_lock("index").locked())
    in_background(backup)
    assert not copied.wait(0.2)
    stop.set()
    assert copied.wait(10)


def test_a_task_that_cannot_stop_does_not_hold_up_the_others(tasks, monkeypatch):
    monkeypatch.setattr(task_queue, "BACKUP_ASK_SECONDS", 0.2)
    monkeypatch.setattr(task_queue, "BACKUP_ASK_INTERVAL_SECONDS", 1)
    stop, copied, breaks = threading.Event(), threading.Event(), []

    def patient_task():
        while not copied.is_set():
            if tasks.backup_asks():
                started = time.monotonic()
                tasks.let_backup_run("patient")
                breaks.append((started, time.monotonic()))
            time.sleep(0.01)

    def backup():
        with tasks.all_at_rest(["patient", "stubborn"]):
            copied.set()

    tasks.enqueue("stubborn", stop.wait, 10)
    tasks.enqueue("patient", patient_task)
    wait_until(lambda: tasks.get_lock("stubborn").locked() and tasks.get_lock("patient").locked())
    thread = in_background(backup)
    wait_until(lambda: len(breaks) == 2)
    # It worked between the two breaks, and both together get the backup in the end.
    assert breaks[1][0] - breaks[0][1] > 0.5
    stop.set()
    thread.join(10)
    assert copied.is_set()


@pytest.fixture
def backup(backend_module, monkeypatch, tmp_path):
    monkeypatch.setattr(task_queue, "BACKUP_POLL_SECONDS", 0.01)
    target = tmp_path / "backups"
    config = backend_module.normalize_backup_config({"target_folder": str(target), "retention_count": 2})
    monkeypatch.setattr(backend_module, "get_backup_config", lambda: config)
    return SimpleNamespace(config=config, target=target, module=backend_module)


def indexed_in(module, snapshot):
    """The cloud documents that a snapshot has in the index, and those in its metadata."""
    import whoosh.index

    folder = snapshot / "index" / "test_index"
    with whoosh.index.open_dir(str(folder)).searcher() as searcher:
        documents = sorted(fields["title"] for _, fields in searcher.reader().iter_docs())
    metadata = json.loads((folder / module.DOCUMENT_METADATA_FILENAME).read_text())["documents"]
    return documents, sorted(entry["title"] for entry in metadata.values())


@pytest.mark.parametrize("moment, saved", [
    ("inside a document", ["a.pdf"]),
    ("after a document", ["a.pdf", "b.pdf"]),
    ("while the coordinator pauses", ["a.pdf"]),
    ("during a download", None),
])
def test_backup_does_not_wait_for_a_whole_cloud_sync(scans, backup, monkeypatch, moment, saved):
    module = scans.module
    threads = []

    def start_backup():
        if not threads:
            threads.append(in_background(module.perform_backup_task, "backup"))
            wait_until(module.task_queue.backup_asks)

    def backup_done():
        return module.task_status["backup"]["status"] == "done"

    if moment == "during a download":
        download = module.download_onedrive_file

        def slow_download(*args):
            if not threads:
                threads.append(in_background(module.perform_backup_task, "backup"))
            wait_until(lambda: "backup" in module.task_status and backup_done())
            download(*args)

        monkeypatch.setattr(module, "download_onedrive_file", slow_download)
    elif moment == "while the coordinator pauses":
        def coordinator_status():
            if len(scans.ocr.pages) >= 3:
                start_backup()
            return {"enabled": True, "available": True, "restricted": bool(threads) and not backup_done()}

        monkeypatch.setattr(module, "coordinator_job_api_active", lambda: False)
        monkeypatch.setattr(module, "job_coordinator", SimpleNamespace(
            enabled=True, get_status=coordinator_status, notify=lambda *args: True, poll_seconds=0.1, wrapup_seconds=0))
    else:
        page = {"inside a document": "b2", "after a document": "b3"}[moment]
        scans.ocr.before_page = lambda text: start_backup() if text == page else None

    # As in real life in the queue of the index, whose lock the task holds until the end.
    scans.task_id = "sync"
    module.task_queue.enqueue("test_index", module.run_cloud_sync_task, "test_index", "sync", "test")
    wait_until(lambda: (module.task_status.get("sync") or {}).get("status") == "done")
    threads[0].join(10)

    assert backup_done()
    snapshot, = backup.target.iterdir()
    if saved:
        assert indexed_in(module, snapshot) == (saved, saved)
    assert scans.ocr.pages == ALL_PAGES
    assert scans.titles("erkannt") == ["a.pdf", "b.pdf", "c.pdf"]


def test_index_can_be_read_until_a_cloud_sync_saves_its_work(scans, monkeypatch):
    module = scans.module
    reads, adding, saving = [], [], []

    def try_to_read():
        lock = module.task_queue.reading_lock("test_index")
        if not lock.acquire():
            return False
        lock.release()
        return True

    def save(*args, **options):
        saving.append(try_to_read())
        return save_metadata(*args, **options)

    def add(*args):
        adding.append(try_to_read())
        return prepare_document(*args)

    save_metadata, prepare_document = module.save_document_metadata, module.index_document_for_schema
    monkeypatch.setattr(module, "save_document_metadata", save)
    monkeypatch.setattr(module, "index_document_for_schema", add)
    scans.ocr.before_page = lambda text: reads.append(try_to_read())
    scans.task_id = "sync"
    module.task_queue.enqueue("test_index", module.run_cloud_sync_task, "test_index", "sync", "test")
    wait_until(lambda: (module.task_status.get("sync") or {}).get("status") == "done")
    assert reads == [True] * len(ALL_PAGES)
    assert adding == [True] * len(scans.texts)
    assert saving and not any(saving)


def test_index_can_be_read_while_an_upload_is_recognized(backend_module, ocr, monkeypatch, tmp_path):
    create_test_index(backend_module, 3)
    write_pages(tmp_path / "upload.pdf", ["u1", "u2"])
    monkeypatch.setattr(backend_module, "is_pdf_searchable", lambda path: False)
    lock, reads = backend_module.task_queue.reading_lock("test_index"), []
    ocr.before_page = lambda text: reads.append(lock.acquire()) or lock.release()
    backend_module.task_queue.enqueue(
        "test_index", backend_module.process_single_file, str(tmp_path / "upload.pdf"), "test_index")
    wait_until(lambda: not (tmp_path / "upload.pdf").exists())
    assert reads == [True, True]


def test_waiting_backup_does_not_hold_up_a_deploy(backup, monkeypatch):
    module = backup.module
    stop, statuses = threading.Event(), []
    update = module.update_task_status

    def recording_update(task_id, status, **kwargs):
        statuses.append(status) if task_id == "backup" else None
        update(task_id, status, **kwargs)

    monkeypatch.setattr(module, "update_task_status", recording_update)
    create_test_index(module, 3)
    module.task_queue.enqueue("test_index", stop.wait, 10)
    wait_until(lambda: module.task_queue.get_lock("test_index").locked())
    thread = in_background(module.perform_backup_task, "backup")
    wait_until(module.task_queue.backup_asks)
    # scripts/deploy.sh waits for "queued" and "processing" only, and a stop leaves nothing behind.
    assert statuses == ["waiting"]
    assert list(backup.target.iterdir()) == []
    stop.set()
    thread.join(10)
    assert statuses == ["waiting", "processing", "done"]


def test_only_complete_snapshots_count(backup, monkeypatch):
    module = backup.module
    create_test_index(module, 3)
    for name in ("pdfsearch-20200101T000000Z", "pdfsearch-20200102T000000Z", "pdfsearch-20200104T000000Z"):
        (backup.target / name).mkdir(parents=True)
        (backup.target / name / "manifest.json").write_text("{}")
    # Older versions gave a snapshot its name at the beginning. This one was interrupted.
    (backup.target / "pdfsearch-20200103T000000Z").mkdir()
    (backup.target / "incomplete-pdfsearch-20200105T000000Z").mkdir()

    copy = module.copy_backup_source
    monkeypatch.setattr(module, "copy_backup_source", lambda *args: (_ for _ in ()).throw(OSError("No space left")))
    with pytest.raises(OSError):
        module.create_backup_snapshot(backup.config, "test")
    assert sorted(path.name[:18] for path in backup.target.iterdir()) == [
        "pdfsearch-20200101", "pdfsearch-20200102", "pdfsearch-20200103", "pdfsearch-20200104"]

    monkeypatch.setattr(module, "copy_backup_source", copy)
    manifest = module.create_backup_snapshot(backup.config, "test")
    assert manifest["pruned_snapshots"] == [
        "pdfsearch-20200103T000000Z", "pdfsearch-20200102T000000Z", "pdfsearch-20200101T000000Z"]
    assert sorted(path.name for path in backup.target.iterdir()) == [
        "pdfsearch-20200104T000000Z", Path(manifest["snapshot_path"]).name]
    assert json.loads((Path(manifest["snapshot_path"]) / "manifest.json").read_text()) == manifest


def test_backup_skips_settings_that_are_being_saved(backup):
    module = backup.module
    create_test_index(module, 3)
    folder = Path(module.INDEX_FOLDER)
    (folder / ".storage_config_x1.json").write_text("{")
    (folder / "test_index" / ".document_metadata_x2.json").write_text("{")
    (folder / "test_index" / "document_metadata.json").write_text("{}")
    snapshot = Path(module.create_backup_snapshot(backup.config, "test")["snapshot_path"])
    copied = {path.name for path in snapshot.rglob("*.json")}
    assert "document_metadata.json" in copied
    assert not {name for name in copied if name.startswith(".")}


def test_mixed_pdf_only_ocr_for_page_without_text(monkeypatch, computer, tmp_path):
    source, output = tmp_path / "source.pdf", tmp_path / "processed.pdf"
    write_pages(source, ["Originaltext", "", "Digitaler Anhang"])
    recognized = tmp_path / "recognized.pdf"
    write_text_pdf(recognized, "Scanwort")
    numbers = []

    def recognize(path, number, text_only=False):
        numbers.append(number)
        return recognized.read_bytes()

    monkeypatch.setattr(convert_folder, "get_pdf_page_count", lambda path: 3)
    monkeypatch.setattr(convert_folder, "recognize_page", recognize)
    convert_folder.convert_pdf_to_searchable(str(source), str(output))
    assert numbers == [2]
    assert page_texts(output) == ["Originaltext", "Scanwort", "Digitaler Anhang"]
    assert page_texts(source) == ["Originaltext", "", "Digitaler Anhang"]


def test_page_without_recognized_text_keeps_its_original(monkeypatch, computer, tmp_path):
    source, output, pages = tmp_path / "source.pdf", tmp_path / "processed.pdf", tmp_path / "pages"
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=500)
    writer.write(source)
    raster = tmp_path / "raster.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(raster)
    monkeypatch.setattr(convert_folder, "get_pdf_page_count", lambda path: 1)
    monkeypatch.setattr(convert_folder, "recognize_page", lambda *args, **options: raster.read_bytes())
    for _ in ("recognized", "saved"):
        convert_folder.convert_pdf_to_searchable(str(source), str(output), pages_dir=str(pages))
        assert PdfReader(output).pages[0].mediabox.width == 300


def test_index_ocr_accepts_only_the_storage_of_the_index(backend_module, monkeypatch, tmp_path):
    managed = tmp_path / "managed"
    current = managed / "example" / "new" / "documents"
    monkeypatch.setattr(backend_module, "MANAGED_CLOUD_FOLDER", str(managed))

    def allowed(path, source="cloud"):
        return backend_module.is_own_pdf_path("example", str(path), source, str(current))

    assert allowed(current / "a.pdf")
    assert allowed(managed / "example" / "earlier" / "documents" / "a.pdf")
    assert not allowed(managed / "other" / "documents" / "a.pdf")
    assert not allowed(managed / "example" / ".." / "other" / "a.pdf")
    assert not allowed(current / "a.pdf", source="upload")
    assert allowed(Path(backend_module.PDF_FOLDER) / "example" / "a.pdf", source="upload")


def test_index_ocr_fills_search_gap_without_replacing_pdf(backend_module, monkeypatch, tmp_path):
    module = backend_module
    path = Path(module.PDF_FOLDER) / "test_index" / "mixed.pdf"
    write_pages(path, ["Originaltext", "", "Digitaler Anhang"])
    original = path.read_bytes()
    ix = create_test_index(module, version=3)
    module.add_to_index("test_index", str(path), path.name)
    with ix.searcher() as searcher:
        doc_id = next(searcher.all_stored_fields())["id"]

    recognized = tmp_path / "recognized.pdf"
    write_text_pdf(recognized, "Nachtrag")
    calls = []

    def recognize(source, number, text_only=False):
        assert text_only
        calls.append(number)
        return recognized.read_bytes()

    monkeypatch.setattr(convert_folder, "recognize_page", recognize)
    monkeypatch.setattr(convert_folder, "wait_for_resources", lambda check: None)
    for task in ("first", "again"):
        module.perform_maintenance_task("test_index", "ocr", task)
        assert module.task_status[task]["status"] == "done"
    with ix.searcher() as searcher:
        result = searcher.document(id=doc_id)
        assert [page.strip() for page in module.document_pages(result)] == [
            "Originaltext", "Nachtrag", "Digitaler Anhang"]
    module.perform_maintenance_task("test_index", "rebuild", "rebuild")
    assert module.task_status["rebuild"]["status"] == "done"
    with ix.searcher() as searcher:
        assert "Nachtrag" in searcher.document(id=doc_id)["content"]
    assert calls == [2]
    assert path.read_bytes() == original
