"""
PDFSearch remote index worker.

Runs on another computer (for example a fast desktop) and rebuilds indexes for a
PDFSearch server. It only makes outbound HTTP(S) requests to the server's API,
so it works over Tailscale, a LAN, a VPN or a public reverse proxy.

    python remote_worker.py --server https://pdfsearch.example.com:5050 --token-file /data/token

While it runs it reports itself every 30 seconds, so the admin panel shows it as
online. When an admin starts a rebuild on a worker, it downloads the index's
PDFs (cached between runs), extracts the text on all CPU cores, builds the
Whoosh index and uploads it. The server checks the result and swaps it in.

Use the same image version as the server: the index format must match.
"""
import argparse
import collections
import concurrent.futures
import functools
import glob
import hashlib
import logging
import multiprocessing
import os
import platform
import posixpath
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import requests
from whoosh import index

from indexing import INDEX_FORMAT_VERSION, build_index_document, create_index_schema, index_document_for_schema
from remote_workers import (
    WORKER_HEARTBEAT_SECONDS, WORKER_LEASE_HEADER, WORKER_PROTOCOL_VERSION, manifest_entry_key,
    write_index_archive,
)

logger = logging.getLogger("remote_worker")

CLAIM_INTERVAL_SECONDS = 15
RETRY_INTERVAL_SECONDS = 30
PROGRESS_INTERVAL_SECONDS = 5
# Waits between attempts while the server is unreachable or restarting. Together
# shorter than the time after which the server takes the job back (15 minutes).
RETRY_DELAYS_SECONDS = (5, 10, 20, 30, 60, 60, 60, 60, 60, 60)


class JobCancelled(Exception):
    """The server no longer assigns this job to the worker (cancelled or expired)."""


class WorkerStopping(Exception):
    """This worker is shutting down; it gets the job again after its next start."""


class ServerUnavailable(RuntimeError):
    """Connection problem or server error: worth trying again."""


class FileGone(RuntimeError):
    """The server no longer has the file (HTTP 404)."""


class WorkerClient:
    def __init__(self, server, token, session=None, timeout=60, verify=True, retry_delays=RETRY_DELAYS_SECONDS,
                 sleep=time.sleep):
        self.server = server.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"
        self.timeout = timeout
        self.verify = verify
        self.retry_delays = retry_delays
        self.sleep = sleep

    def request(self, method, path, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("verify", self.verify)
        try:
            response = self.session.request(method, self.server + path, **kwargs)
        except requests.RequestException as error:
            raise ServerUnavailable(f"{method} {path}: {error}") from error
        if response.status_code == 409:
            raise JobCancelled(error_text(response))
        if response.status_code == 404:
            raise FileGone(error_text(response))
        if response.status_code >= 500 or response.status_code == 429:
            raise ServerUnavailable(f"{method} {path}: HTTP {response.status_code}: {error_text(response)}")
        if response.status_code >= 400:
            raise RuntimeError(f"{method} {path} failed with HTTP {response.status_code}: {error_text(response)}")
        return response

    def job_request(self, job, method, action, headers=None, **kwargs):
        """A request about a claimed job. The server refuses it once the claim is void."""
        return self.request(method, f"/worker/jobs/{job['id']}/{action}",
                            headers={WORKER_LEASE_HEADER: job["lease"], **(headers or {})}, **kwargs)

    def retry(self, action):
        """Run `action` again while the server is unavailable, then give up."""
        for delay in self.retry_delays:
            try:
                return action()
            except ServerUnavailable as error:
                logger.warning("Server unavailable, trying again in %d s: %s", delay, error)
                self.sleep(delay)
        return action()


def error_text(response):
    try:
        return response.json().get("error") or response.text[:200]
    except ValueError:
        return response.text[:200]


@functools.lru_cache(maxsize=1)
def detect_gpus():
    """Information only: the current pipeline (PyPDF2, Tesseract, Whoosh) uses the CPU."""
    if shutil.which("nvidia-smi"):
        try:
            output = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=5).stdout
            gpus = [line.strip() for line in output.splitlines() if line.strip()]
            if gpus:
                return gpus
        except (OSError, subprocess.SubprocessError):
            pass
    if glob.glob("/dev/dri/renderD*"):
        return ["GPU device present (/dev/dri)"]
    return []


def system_info(state="idle", message=""):
    try:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        memory = 0
    return {
        "protocol": WORKER_PROTOCOL_VERSION,
        "index_format": INDEX_FORMAT_VERSION,
        "version": os.environ.get("PDFSEARCH_VERSION", ""),
        "hostname": socket.gethostname(),
        "platform": f"{platform.system()} {platform.machine()}",
        "python": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
        "memory_bytes": memory,
        "gpus": list(detect_gpus()),
        "state": state,
        "message": message,
    }


class Heartbeat:
    """Keeps the worker visible as online while a long job runs."""

    def __init__(self, client, interval=WORKER_HEARTBEAT_SECONDS):
        self.client = client
        self.interval = interval
        self.state = ("idle", "")
        self._stop = threading.Event()
        self._thread = None

    def __enter__(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self.client.request("POST", "/worker/heartbeat", json=system_info(*self.state), timeout=20)
            except Exception as error:  # Never break the job because of a heartbeat.
                logger.warning("Heartbeat failed: %s", error)


def index_cache_dir(cache_dir, index_name):
    return os.path.join(cache_dir, hashlib.sha256(index_name.encode()).hexdigest()[:16])


def cache_path(cache_dir, index_name, entry):
    key = hashlib.sha256("\0".join(str(part) for part in manifest_entry_key(entry)).encode()).hexdigest()
    return os.path.join(index_cache_dir(cache_dir, index_name), f"{key}.pdf")


def download_file(client, job, entry, path):
    """Download one PDF into the cache. The file appears there only when complete."""
    temp_path = f"{path}.part"
    try:
        response = client.job_request(job, "GET", f"files/{entry['n']}", stream=True)
        try:
            with open(temp_path, "wb") as output:
                for chunk in response.iter_content(1024 * 1024):
                    output.write(chunk)
        except requests.RequestException as error:
            raise ServerUnavailable(f"Download of file {entry['n']} was interrupted: {error}") from error
        if os.path.getsize(temp_path) != entry["size"]:
            raise FileGone("The file changed on the server")
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def download_files(client, job, cache_dir, report):
    """
    Download the job's PDFs that are not cached yet. Returns {n: path}. Files
    that were deleted or changed on the server meanwhile are left out: the
    server adds its current files itself when it applies the result. Cached
    files of this index that the job does not need any more are deleted.
    """
    local_paths = {}
    files = job["files"]
    folder = index_cache_dir(cache_dir, job["index_name"])
    os.makedirs(folder, exist_ok=True)
    for position, entry in enumerate(files):
        path = cache_path(cache_dir, job["index_name"], entry)
        if not (os.path.isfile(path) and os.path.getsize(path) == entry["size"]):
            try:
                client.retry(lambda: download_file(client, job, entry, path))
            except FileGone as error:
                logger.info("File %d is left to the server: %s", entry["n"], error)
                continue
        local_paths[entry["n"]] = path
        report("downloading", position + 1, len(files))
    needed = {os.path.basename(path) for path in local_paths.values()}
    for name in os.listdir(folder):
        if name not in needed:
            os.remove(os.path.join(folder, name))
    return local_paths


def extract_document(arguments):
    """Runs in a worker process: the text extraction is the expensive part."""
    local_path, title, server_path = arguments
    try:
        return "ok", build_index_document(local_path, title, indexed_path=server_path, byte_identity=True)
    except Exception as error:
        return "error", str(error) or error.__class__.__name__


def extract_documents(arguments, processes):
    """
    Yield the extraction results in order. Only a few documents per process are
    in flight, so finished texts do not pile up in memory while the writer works.
    """
    if processes <= 1:
        yield from map(extract_document, arguments)
        return
    # "spawn": forking a process that runs threads (the heartbeat) can deadlock.
    pool = concurrent.futures.ProcessPoolExecutor(max_workers=processes,
                                                  mp_context=multiprocessing.get_context("spawn"))
    try:
        pending = collections.deque()
        for item in arguments:
            pending.append(pool.submit(extract_document, item))
            if len(pending) >= processes * 4:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
    finally:
        pool.shutdown(cancel_futures=True)


def build_index(job, local_paths, index_dir, processes, report):
    """Extract all documents in parallel and write them with one writer, in file order."""
    ix = index.create_in(index_dir, create_index_schema())
    writer = ix.writer(limitmb=256)
    documents, failed, seen_ids = [], [], set()
    entries = [entry for entry in job["files"] if entry["n"] in local_paths]
    arguments = [
        (local_paths[entry["n"]], entry["name"], posixpath.join(job["pdf_folder"], entry["name"]))
        for entry in entries
    ]
    results = extract_documents(arguments, min(processes, len(arguments)))
    try:
        for position, (entry, (status, value)) in enumerate(zip(entries, results)):
            if status != "ok":
                failed.append({"n": entry["n"], "name": entry["name"], "error": value})
            elif value["id"] in seen_ids:
                # Same rule as the server: the first file with this content wins.
                failed.append({"n": entry["n"], "name": entry["name"], "duplicate_of": value["id"],
                               "error": "Duplicate file detected — error: already indexed"})
            else:
                seen_ids.add(value["id"])
                writer.add_document(**index_document_for_schema(ix, value))
                documents.append({"file": entry["n"], "id": value["id"], "title": value["title"]})
            report("indexing", position + 1, len(entries))
        report("optimizing", len(entries), len(entries), force=True)
        writer.commit(optimize=True)
    except BaseException:
        writer.cancel()
        raise
    finally:
        results.close()
    return documents, failed


def run_job(client, job, cache_dir, processes, heartbeat=None, stop_event=None):
    started = time.monotonic()
    logger.info("Job %s: rebuilding '%s' (%d files) with %d processes.",
                job["id"], job["index_name"], len(job["files"]), processes)
    last_report = [0.0]

    def report(phase, done, total, force=False):
        if stop_event is not None and stop_event.is_set():
            raise WorkerStopping()
        if heartbeat is not None:
            heartbeat.state = ("busy", f"{job['index_name']}: {phase} {done}/{total}")
        now = time.monotonic()
        if force or done == total or now - last_report[0] >= PROGRESS_INTERVAL_SECONDS:
            last_report[0] = now
            try:
                client.job_request(job, "POST", "progress", json={"phase": phase, "done": done, "total": total})
            except ServerUnavailable as error:  # The build does not need the server.
                logger.warning("Could not report progress: %s", error)

    work_dir = tempfile.mkdtemp(prefix="pdfsearch-worker-")
    try:
        local_paths = download_files(client, job, cache_dir, report)
        index_dir = os.path.join(work_dir, "index")
        os.makedirs(index_dir)
        documents, failed = build_index(job, local_paths, index_dir, processes, report)
        summary = {
            "protocol": WORKER_PROTOCOL_VERSION,
            "index_format": INDEX_FORMAT_VERSION,
            "job_id": job["id"],
            "index_name": job["index_name"],
            "documents": documents,
            "failed": failed,
            "duration_seconds": round(time.monotonic() - started, 1),
            "worker": {"hostname": socket.gethostname(), "processes": processes},
        }
        archive_path = os.path.join(work_dir, "result.tar.gz")
        write_index_archive(index_dir, summary, archive_path)
        report("uploading", len(documents), len(documents), force=True)

        def upload():
            with open(archive_path, "rb") as archive:
                client.job_request(job, "PUT", "result", data=archive,
                                   headers={"Content-Type": "application/gzip"}, timeout=3600)

        client.retry(upload)
        logger.info("Job %s: uploaded %d documents (%d failed) after %.0f s.",
                    job["id"], len(documents), len(summary["failed"]), summary["duration_seconds"])
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def serve(client, cache_dir, processes, stop_event):
    logger.info("Worker started; reporting to %s.", client.server)
    while not stop_event.is_set():
        try:
            response = client.request("POST", "/worker/jobs/claim", json=system_info())
            if response.status_code == 204:
                stop_event.wait(CLAIM_INTERVAL_SECONDS)
                continue
            job = response.json()["job"]
        except JobCancelled as error:
            # 409 on claim: incompatible versions. Keep reporting so the admin sees why.
            logger.error("The server refuses this worker: %s", error)
            stop_event.wait(RETRY_INTERVAL_SECONDS * 2)
            continue
        except Exception as error:
            logger.warning("Server not reachable: %s", error)
            stop_event.wait(RETRY_INTERVAL_SECONDS)
            continue

        with Heartbeat(client) as heartbeat:
            try:
                run_job(client, job, cache_dir, processes, heartbeat, stop_event)
            except JobCancelled:
                logger.warning("Job %s was cancelled or reassigned; stopped.", job["id"])
            except WorkerStopping:
                logger.info("Stopping; job %s continues when this worker is back.", job["id"])
            except ServerUnavailable as error:
                # Not the job's fault. The next claim starts it again, from the cache.
                logger.error("Job %s interrupted: %s", job["id"], error)
            except Exception as error:
                if stop_event.is_set():
                    continue
                logger.error("Job %s failed: %s", job["id"], error, exc_info=True)
                try:
                    client.job_request(job, "POST", "fail", json={"error": str(error)[:900]})
                except Exception:
                    logger.warning("Could not report the failure; the server times the job out.")


def read_token(args):
    token = os.environ.get("PDFSEARCH_WORKER_TOKEN", "")
    if args.token_file:
        with open(args.token_file, encoding="utf-8") as handle:
            token = handle.read().strip()
    if not token:
        raise SystemExit("No worker token: use --token-file or PDFSEARCH_WORKER_TOKEN.")
    return token


def main(argv=None):
    parser = argparse.ArgumentParser(description="PDFSearch remote index worker")
    parser.add_argument("--server", default=os.environ.get("PDFSEARCH_SERVER_URL"),
                        help="Backend API base URL, e.g. https://pdfsearch.example.com:5050")
    parser.add_argument("--token-file", default=os.environ.get("PDFSEARCH_WORKER_TOKEN_FILE"),
                        help="File containing the worker token from the admin panel")
    parser.add_argument("--cache-dir", default=os.environ.get(
        "PDFSEARCH_WORKER_CACHE", os.path.join(os.path.expanduser("~"), ".cache", "pdfsearch-worker")),
        help="Where downloaded PDFs are kept between rebuilds")
    parser.add_argument("--processes", type=int, default=int(os.environ.get("PDFSEARCH_WORKER_PROCESSES", "0")),
                        help="Text extraction processes (default: all CPU cores)")
    parser.add_argument("--ca-bundle", default=os.environ.get("PDFSEARCH_WORKER_CA_BUNDLE"),
                        help="CA certificate file for a server with a private certificate")
    args = parser.parse_args(argv)
    if not args.server:
        raise SystemExit("No server URL: use --server or PDFSEARCH_SERVER_URL.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    processes = args.processes or os.cpu_count() or 1
    stop_event = threading.Event()
    client = WorkerClient(args.server, read_token(args), verify=args.ca_bundle or True, sleep=stop_event.wait)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop_event.set())
    serve(client, args.cache_dir, processes, stop_event)
    return 0


if __name__ == "__main__":
    sys.exit(main())
