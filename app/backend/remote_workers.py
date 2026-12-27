"""
Remote index workers: registry, tokens, jobs and result archives.

A remote worker is another computer (for example a fast desktop) that rebuilds
an index for this server. It only makes outbound HTTP(S) requests to the backend
API, so it works over Tailscale, a LAN, a VPN or a public reverse proxy. It
authenticates with its own bearer token, reports itself with a heartbeat while
it runs, claims rebuild jobs, downloads the job's PDFs and uploads the finished
Whoosh index. The server validates the upload and swaps it in.

This module holds no Flask code; `app.py` wires the HTTP routes.
"""
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import threading
import time
import uuid

from whoosh.codec.whoosh3 import W3Segment
from whoosh.filedb.filestore import FileStorage
from whoosh.index import TOC, clean_files
from whoosh.util.filelock import try_for

logger = logging.getLogger(__name__)

# Bump on incompatible changes of the HTTP protocol between server and worker,
# and when the server would refuse the index that an older worker builds.
WORKER_PROTOCOL_VERSION = 2
# Request header with the `lease` of the claimed job.
WORKER_LEASE_HEADER = "X-Worker-Lease"
# A worker counts as online if its last heartbeat is younger than this.
WORKER_ONLINE_SECONDS = 90
# How often a worker sends a heartbeat while idle or busy.
WORKER_HEARTBEAT_SECONDS = 30
# A claimed job goes back to the queue if its worker has not been seen for this long.
JOB_WORKER_TIMEOUT_SECONDS = 15 * 60
# A job that was started this often without a result fails.
MAX_JOB_ATTEMPTS = 5
# Heartbeats live in memory; they are written to disk (often an SD card) this often.
HEARTBEAT_SAVE_SECONDS = 10 * 60
# Finished jobs kept for the admin panel.
FINISHED_JOB_HISTORY = 20

TOKEN_PREFIX = "pdfw_"
# Staging and previous-index folder inside INDEX_FOLDER (same file system, so
# the finished index is swapped in with a rename). Not a valid index name.
STAGING_DIRNAME = ".remote-workers"
# The job is on the worker / the server has the result.
WORKER_JOB_STATES = ("claimed", "building")
ACTIVE_JOB_STATES = WORKER_JOB_STATES + ("uploaded", "applying")
FINISHED_JOB_STATES = ("done", "failed", "cancelled")

ARCHIVE_SUMMARY_NAME = "summary.json"
ARCHIVE_INDEX_DIR = "index"
ARCHIVE_FILE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
ARCHIVE_MAX_FILES = 20_000
ARCHIVE_MAX_SUMMARY_BYTES = 64 * 1024 * 1024


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_worker_name(name):
    name = " ".join(str(name or "").split())
    if not name or len(name) > 64 or any(ord(char) < 32 for char in name):
        raise ValueError("Worker name must be 1 to 64 printable characters")
    return name


def clean_worker_info(info):
    """Keep only the reported fields the admin panel shows, with bounded sizes."""
    info = info if isinstance(info, dict) else {}
    cleaned = {}
    for key in ("version", "hostname", "platform", "python", "state", "message"):
        value = info.get(key)
        if isinstance(value, str):
            cleaned[key] = value[:200]
    for key in ("cpu_count", "memory_bytes", "protocol", "index_format"):
        value = info.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            cleaned[key] = value
    gpus = info.get("gpus")
    if isinstance(gpus, list):
        cleaned["gpus"] = [str(gpu)[:120] for gpu in gpus[:8]]
    return cleaned


class RemoteWorkerStore:
    """
    Worker registry and job list in one small JSON file (tokens stored as SHA-256
    hashes only), plus one manifest file per job. Thread-safe within the process.
    """

    def __init__(self, path, jobs_dir, clock=time.time):
        self.path = path
        self.jobs_dir = jobs_dir
        self.clock = clock
        self._lock = threading.RLock()
        self._live = {}  # worker id -> {"last_seen", "info"}, newer than the file
        self._manifest = (None, None)  # job id and files of the last manifest read
        self._settled = {}  # job id -> final state that could not be saved yet

    # ---- persistence -------------------------------------------------------

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as handle:
                state = json.load(handle)
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict):
            raise ValueError("Remote worker state is not a JSON object")
        state.setdefault("workers", {})
        state.setdefault("jobs", {})
        for worker_id, live in self._live.items():
            if worker_id in state["workers"]:
                state["workers"][worker_id].update(live)
        for job_id, final in self._settled.items():
            if job_id in state["jobs"]:
                state["jobs"][job_id].update(final)
        return state

    def _save(self, state):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        handle, temp_path = tempfile.mkstemp(dir=directory, prefix=".remote_workers.", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as output:
                json.dump(state, output, indent=2, sort_keys=True)
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.path)
        except BaseException:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise
        self._settled.clear()  # `_load` put them into `state`.
        job = state["jobs"].get(self._manifest[0])
        if job is None or job["state"] in FINISHED_JOB_STATES:
            self._manifest = (None, None)

    def _manifest_path(self, job_id):
        if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
            raise ValueError("Invalid job id")
        return os.path.join(self.jobs_dir, f"{job_id}.json")

    # ---- workers -----------------------------------------------------------

    def _public_worker(self, worker, state, now):
        last_seen = worker.get("last_seen")
        active = next(
            (job for job in state["jobs"].values()
             if job.get("claimed_by") == worker["id"] and job["state"] in ACTIVE_JOB_STATES),
            None,
        )
        return {
            "id": worker["id"],
            "name": worker["name"],
            "created_at": worker.get("created_at"),
            "last_seen": last_seen,
            "online": bool(last_seen and now - last_seen < WORKER_ONLINE_SECONDS),
            "info": worker.get("info", {}),
            "current_job": active["id"] if active else None,
        }

    def create_worker(self, name):
        name = normalize_worker_name(name)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        with self._lock:
            state = self._load()
            worker_id = uuid.uuid4().hex[:12]
            state["workers"][worker_id] = {
                "id": worker_id,
                "name": name,
                "token_hash": hash_token(token),
                "created_at": self.clock(),
                "last_seen": None,
                "info": {},
            }
            self._save(state)
            return self._public_worker(state["workers"][worker_id], state, self.clock()), token

    def delete_worker(self, worker_id):
        """
        Revoke a worker. Its active job fails, also if the result is already
        uploaded. So do the jobs that wait for this worker: another one must not
        see PDFs that were meant for this one only.
        """
        with self._lock:
            state = self._load()
            if worker_id not in state["workers"]:
                return False, []
            del state["workers"][worker_id]
            self._live.pop(worker_id, None)
            failed = []
            for job in state["jobs"].values():
                holds = job.get("claimed_by") == worker_id and job["state"] in WORKER_JOB_STATES + ("uploaded",)
                waits = job.get("worker_id") == worker_id and job["state"] == "queued"
                if holds or waits:
                    self._finish(job, "failed", "The worker was removed.")
                    failed.append(dict(job))
            self._save(state)
            return True, failed

    def has_worker(self, worker_id):
        with self._lock:
            return worker_id in self._load()["workers"]

    def authenticate(self, token):
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None
        token_hash = hash_token(token)
        with self._lock:
            state = self._load()
            match = None
            for worker in state["workers"].values():
                # Compare against every worker so timing does not depend on the position.
                if hmac.compare_digest(worker.get("token_hash", ""), token_hash):
                    match = worker
            return dict(match) if match else None

    def heartbeat(self, worker_id, info):
        with self._lock:
            state = self._load()
            worker = state["workers"].get(worker_id)
            if worker is None:
                return None
            now = self.clock()
            saved_at = self._live.get(worker_id, {}).get("saved_at")
            live = {"last_seen": now, "info": clean_worker_info(info), "saved_at": saved_at}
            self._live[worker_id] = live
            worker.update(live)
            if saved_at is None or now - saved_at >= HEARTBEAT_SAVE_SECONDS:
                live["saved_at"] = worker["saved_at"] = now
                self._save(state)
            return self._public_worker(worker, state, now)

    def list_workers(self):
        with self._lock:
            state = self._load()
            now = self.clock()
            workers = [self._public_worker(worker, state, now) for worker in state["workers"].values()]
        return sorted(workers, key=lambda worker: (worker["name"].lower(), worker["id"]))

    def worker_online(self, worker_id):
        with self._lock:
            worker = self._load()["workers"].get(worker_id)
        return bool(worker and worker.get("last_seen")
                    and self.clock() - worker["last_seen"] < WORKER_ONLINE_SECONDS)

    # ---- jobs --------------------------------------------------------------

    def _finish(self, job, job_state, error=None):
        job["state"] = job_state
        job["finished_at"] = self.clock()
        if error:
            job["error"] = str(error)[:1000]

    def _prune(self, state):
        finished = sorted(
            (job for job in state["jobs"].values() if job["state"] in FINISHED_JOB_STATES),
            key=lambda job: job.get("finished_at") or 0,
        )
        for job in finished[:-FINISHED_JOB_HISTORY]:
            del state["jobs"][job["id"]]
            try:
                os.remove(self._manifest_path(job["id"]))
            except OSError:
                pass

    def create_job(self, index_name, task_id, files, worker_id=None):
        """Queue a rebuild. An index has one unfinished job at a time."""
        job_id = uuid.uuid4().hex
        with self._lock:
            state = self._load()
            if worker_id is not None and worker_id not in state["workers"]:
                raise KeyError("Unknown worker")
            if any(job["index_name"] == index_name and job["state"] not in FINISHED_JOB_STATES
                   for job in state["jobs"].values()):
                raise ValueError("A remote rebuild of this index is already queued or running.")
            job = {
                "id": job_id,
                "index_name": index_name,
                "task_id": task_id,
                "worker_id": worker_id,
                "state": "queued",
                "created_at": self.clock(),
                "claimed_by": None,
                "claimed_at": None,
                # New for every claim, so a worker that lost the job cannot act on it
                # after somebody (maybe the same worker) has claimed it again.
                "lease": None,
                "attempts": 0,
                "progress": {"done": 0, "total": len(files)},
                "error": None,
                "file_count": len(files),
            }
            state["jobs"][job_id] = job
            os.makedirs(self.jobs_dir, exist_ok=True)
            manifest_path = self._manifest_path(job_id)
            try:
                with open(manifest_path, "w", encoding="utf-8") as handle:
                    json.dump({"files": files}, handle)
                self._save(state)
            except BaseException:
                if os.path.exists(manifest_path):
                    os.remove(manifest_path)
                raise
            return dict(job)

    def load_manifest(self, job_id):
        """The files of a job. They never change, and every download needs them."""
        with self._lock:
            if self._manifest[0] != job_id:
                with open(self._manifest_path(job_id), encoding="utf-8") as handle:
                    self._manifest = (job_id, json.load(handle)["files"])
            return self._manifest[1]

    def get_job(self, job_id):
        with self._lock:
            job = self._load()["jobs"].get(job_id)
            return dict(job) if job else None

    def list_jobs(self):
        with self._lock:
            jobs = [dict(job) for job in self._load()["jobs"].values()]
        return sorted(jobs, key=lambda job: job.get("created_at") or 0, reverse=True)

    def _requeue_or_fail(self, job, reason):
        """After a lost worker: try again later, but not forever."""
        if job.get("attempts", 0) >= MAX_JOB_ATTEMPTS:
            self._finish(job, "failed", f"{reason} Gave up after {MAX_JOB_ATTEMPTS} attempts.")
        else:
            job.update(state="queued", claimed_by=None, claimed_at=None, lease=None, error=reason,
                       progress={"done": 0, "total": job.get("file_count") or 0})

    def claim_job(self, worker_id, compatible=True):
        """
        Give the oldest matching queued job to the worker, one job at a time.
        Returns `(job or None, released jobs)`. A worker only claims while it is
        idle, so a job it still holds was interrupted by a restart: it goes back to
        the queue, or fails after too many attempts. This worker usually gets it
        again, unless it runs an incompatible version now: then it gets no job.
        """
        with self._lock:
            state = self._load()
            if worker_id not in state["workers"]:
                return None, []
            released = []
            for job in state["jobs"].values():
                if job.get("claimed_by") == worker_id and job["state"] in WORKER_JOB_STATES:
                    self._requeue_or_fail(job, "The worker restarted.")
                    released.append(dict(job))
            queued = sorted(
                (job for job in state["jobs"].values()
                 if job["state"] == "queued" and job.get("worker_id") in (None, worker_id)),
                key=lambda job: job["created_at"],
            )
            job = queued[0] if queued and compatible else None
            if job is not None:
                job.update(state="claimed", claimed_by=worker_id, claimed_at=self.clock(), error=None,
                           lease=uuid.uuid4().hex, attempts=job.get("attempts", 0) + 1)
            if released or job is not None:
                self._prune(state)
                self._save(state)
            return (dict(job) if job else None), released

    @contextlib.contextmanager
    def unchanged(self, job_id, states, lease=None):
        """
        Yields the job if it is in one of `states` (and held through `lease`), else
        None. No other thread can change any job meanwhile, so keep it short.
        """
        with self._lock:
            job = self.get_job(job_id)
            matches = job and job["state"] in states and (lease is None or job.get("lease") == lease)
            yield job if matches else None

    def job_for_worker(self, job_id, worker_id, lease):
        """The job if this worker holds it through this claim, else None."""
        job = self.get_job(job_id)
        if job and lease and job.get("claimed_by") == worker_id and job.get("lease") == lease \
                and job["state"] in WORKER_JOB_STATES:
            return job
        return None

    def update_job(self, job_id, expected_states=None, expected_lease=None, **fields):
        with self._lock:
            state = self._load()
            job = state["jobs"].get(job_id)
            if job is None or (expected_states and job["state"] not in expected_states):
                return None
            if expected_lease is not None and job.get("lease") != expected_lease:
                return None
            job.update(fields)
            self._save(state)
            return dict(job)

    def finish_job(self, job_id, job_state, error=None, expected_states=None, expected_lease=None):
        if job_state not in FINISHED_JOB_STATES:
            raise ValueError("Invalid final job state")
        with self._lock:
            state = self._load()
            job = state["jobs"].get(job_id)
            if job is None or job["state"] in FINISHED_JOB_STATES:
                return None
            if expected_states and job["state"] not in expected_states:
                return None
            if expected_lease is not None and job.get("lease") != expected_lease:
                return None
            self._finish(job, job_state, error)
            self._prune(state)
            self._save(state)
            return dict(job)

    def settle_job(self, job_id, job_state, error=None):
        """
        Finish a job that nothing else will finish. Never fails: if the state cannot
        be saved (a full disk, for example), it is kept in memory and saved with the
        next change that can be.
        """
        final = {}
        self._finish(final, job_state, error)
        with self._lock:
            self._settled[job_id] = final
            try:
                state = self._load()
                self._prune(state)
                self._save(state)
            except (OSError, ValueError) as save_error:
                logger.warning("The final state of job %s could not be saved yet: %s", job_id, save_error)

    def expire_stale_jobs(self):
        """
        Take jobs back from workers that have been silent for too long. Returns
        them: queued again for any matching worker, or failed after too many attempts.
        """
        with self._lock:
            state = self._load()
            now = self.clock()
            expired = []
            for job in state["jobs"].values():
                if job["state"] not in WORKER_JOB_STATES:
                    continue
                worker = state["workers"].get(job.get("claimed_by")) or {}
                last_contact = max(worker.get("last_seen") or 0, job.get("claimed_at") or 0,
                                   job.get("progress", {}).get("updated_at") or 0)
                if now - last_contact > JOB_WORKER_TIMEOUT_SECONDS:
                    self._requeue_or_fail(job, "The worker stopped responding.")
                    expired.append(dict(job))
            if expired:
                self._prune(state)
                self._save(state)
            return expired


# ---- result archives --------------------------------------------------------

def write_index_archive(index_dir, summary, archive_path):
    """Pack a finished index and its summary (used by the worker)."""
    with tarfile.open(archive_path, "w:gz", compresslevel=6) as tar:
        data = json.dumps(summary).encode("utf-8")
        info = tarfile.TarInfo(ARCHIVE_SUMMARY_NAME)
        info.size = len(data)
        info.mtime = int(time.time())
        tar.addfile(info, fileobj=_BytesReader(data))
        for name in sorted(os.listdir(index_dir)):
            path = os.path.join(index_dir, name)
            if os.path.isfile(path) and not name.endswith("WRITELOCK"):
                tar.add(path, arcname=f"{ARCHIVE_INDEX_DIR}/{name}", recursive=False)


class _BytesReader:
    def __init__(self, data):
        self._data = data
        self._position = 0

    def read(self, size=-1):
        if size is None or size < 0:
            size = len(self._data) - self._position
        chunk = self._data[self._position:self._position + size]
        self._position += len(chunk)
        return chunk


def extract_index_archive(archive_path, destination, max_bytes):
    """
    Unpack a worker's result into `destination` (`summary.json` and `index/`).
    Only regular files with plain names are accepted: no links, devices, absolute
    paths or `..`, and at most `max_bytes` in total. Returns the parsed summary.
    """
    index_dir = os.path.join(destination, ARCHIVE_INDEX_DIR)
    os.makedirs(index_dir, exist_ok=True)
    summary = None
    total = 0
    count = 0
    with tarfile.open(archive_path, "r:*") as tar:
        for member in tar:
            count += 1
            if count > ARCHIVE_MAX_FILES:
                raise ValueError("The result archive has too many files")
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            if member.isdir() and name.rstrip("/") in ("", ARCHIVE_INDEX_DIR):
                continue
            if not member.isfile():
                raise ValueError(f"Unsupported entry in result archive: {member.name}")
            parts = name.split("/")
            if parts == [ARCHIVE_SUMMARY_NAME]:
                if member.size > ARCHIVE_MAX_SUMMARY_BYTES:
                    raise ValueError("The result summary is too large")
                target = os.path.join(destination, ARCHIVE_SUMMARY_NAME)
            elif len(parts) == 2 and parts[0] == ARCHIVE_INDEX_DIR and ARCHIVE_FILE_NAME.fullmatch(parts[1]) \
                    and parts[1] not in (".", ".."):
                target = os.path.join(index_dir, parts[1])
            else:
                raise ValueError(f"Unexpected path in result archive: {member.name}")
            total += member.size
            if total > max_bytes:
                raise ValueError("The result archive is too large")
            source = tar.extractfile(member)
            with open(target, "wb") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
    summary_path = os.path.join(destination, ARCHIVE_SUMMARY_NAME)
    try:
        with open(summary_path, encoding="utf-8") as handle:
            summary = json.load(handle)
    except (OSError, ValueError) as error:
        raise ValueError("The result archive has no valid summary") from error
    if not isinstance(summary, dict) or not isinstance(summary.get("documents"), list):
        raise ValueError("The result summary is incomplete")
    return summary


# ---- installing the result ---------------------------------------------------

WHOOSH_INDEX_NAME = "MAIN"
WHOOSH_LOCK_NAME = f"{WHOOSH_INDEX_NAME}_WRITELOCK"


def is_whoosh_index_file(name):
    """Files Whoosh writes for the default index name `MAIN`."""
    return name.startswith((f"{WHOOSH_INDEX_NAME}_", f"_{WHOOSH_INDEX_NAME}_"))


def matching_index_field(actual, expected):
    # Whoosh compares sortable column instances by identity, even after an
    # ordinary serialization round trip. Compare their configuration instead.
    column = actual.column_type
    expected_column = expected.column_type
    return (
        type(actual) is type(expected)
        and all(getattr(actual, name) == getattr(expected, name)
                for name in ("analyzer", "format", "scorable", "stored", "unique"))
        and type(column) is type(expected_column)
        and (column is None or vars(column) == vars(expected_column))
    )


def read_index_segments(index_dir, schema, *, verify_schema=False):
    """The segments of an index, refusing names that point outside its folder."""
    toc = TOC.read(FileStorage(index_dir), WHOOSH_INDEX_NAME, schema=None if verify_schema else schema)
    if verify_schema and (toc.schema.names() != schema.names() or any(
        not matching_index_field(toc.schema[name], schema[name]) for name in schema.names()
    )):
        raise ValueError("The result uses an incompatible index schema")
    for segment in toc.segments:
        if not isinstance(segment, W3Segment) or not re.fullmatch(
                rf"{WHOOSH_INDEX_NAME}_[0-9a-z]{{1,64}}", str(segment.segment_id())):
            raise ValueError("The result index has an unexpected segment")
    return toc.segments


def backup_index_folder(index_dir, backup_dir):
    """
    Copy an index folder. Whoosh never changes its files in place, so they are
    hard-linked where possible and cost no extra space until they are replaced.
    """
    shutil.rmtree(backup_dir, ignore_errors=True)
    os.makedirs(backup_dir)
    for name in os.listdir(index_dir):
        source, target = os.path.join(index_dir, name), os.path.join(backup_dir, name)
        if name == WHOOSH_LOCK_NAME:
            continue
        if os.path.isdir(source):
            shutil.copytree(source, target)
            continue
        if is_whoosh_index_file(name):
            try:
                os.link(source, target)
                continue
            except OSError:  # The file system has no hard links.
                pass
        shutil.copy2(source, target)


def install_index_files(new_dir, live_dir, backup_dir, schema, lock_timeout=60):
    """
    Replace the content of the live index with the index in `new_dir`.

    This is an ordinary Whoosh commit: the new segment files are added under the
    index's write lock, then one rename publishes a table of contents with the
    next generation number. A search sees either the old or the new index, never
    something in between, and all other files in the folder stay as they are.
    The previous index is kept in `backup_dir`.
    """
    live_storage = FileStorage(live_dir)
    lock = live_storage.lock(WHOOSH_LOCK_NAME)
    if not try_for(lock.acquire, timeout=lock_timeout, delay=0.2):
        raise RuntimeError("The index is locked by another write")
    try:
        segments = read_index_segments(new_dir, schema)
        generation = TOC._latest_generation(live_storage, WHOOSH_INDEX_NAME) + 1
        segment_ids = {segment.segment_id() for segment in segments}
        segment_files = [name for name in os.listdir(new_dir) if name.split(".", 1)[0] in segment_ids]
        backup_index_folder(live_dir, backup_dir)
        moved = []
        try:
            for name in segment_files:
                target = os.path.join(live_dir, name)
                if os.path.exists(target):
                    raise ValueError(f"The index already has a file {name}")
                shutil.move(os.path.join(new_dir, name), target)
                moved.append(target)
            if hasattr(os, "sync"):
                os.sync()  # The segments must be on disk before the index refers to them.
            TOC(schema, segments, generation).write(live_storage, WHOOSH_INDEX_NAME)
        except BaseException:
            for target in moved:
                os.remove(target)
            raise
        try:
            clean_files(live_storage, WHOOSH_INDEX_NAME, generation, segments)
        except Exception:  # The new index is live. The next commit cleans up.
            logger.warning("Old index files could not be removed", exc_info=True)
    finally:
        lock.release()


def manifest_entry_key(entry):
    """
    Two entries with the same key are the same version of a file. The change time is
    set by the file system, so a replacement with the old modification time has a
    different key, too.
    """
    return entry["name"], entry["size"], entry["mtime_ns"], entry["ctime_ns"]
