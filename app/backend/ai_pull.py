"""In-memory broker for authenticated assistant workers."""

import copy
import math
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ai_common import AIError, PROFILE_ID
from ai_providers import _MAX_OUTPUT_BYTES, _request_body


VERSION = 1
WORKER_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
WORKER_BODY_LIMIT = 64 * 1024
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{43}")
_HEARTBEAT_TTL = 20
_MAX_HEARTBEATS = 128
_MAX_JOBS = 16
_MAX_TARGET_JOBS = 4
_MAX_LEASES = 32
_CHECK_INTERVAL = 0.25
_ROUTE_CHECK_TIMEOUT = 3
_TIMED_OUT = (504, "AI inference timed out.")
_CANCELLED = (403, "AI request is no longer authorized.")
_UNAVAILABLE = (503, "AI worker is unavailable.")
_STALE = (409, "AI worker lease is stale.")
_ERRORS = {"inference_failed": (502, "AI inference failed."), "inference_timeout": _TIMED_OUT}


def _valid_name(name):
    return isinstance(name, str) and len(name) <= 48 and PROFILE_ID.fullmatch(name) is not None


def _valid_id(value):
    return isinstance(value, str) and _JOB_ID.fullmatch(value) is not None


def _envelope(model):
    return {"version": VERSION, "model": model}


def _check_payload(payload, model, fields=()):
    if (
        not isinstance(payload, dict)
        or payload.keys() != {"version", "model", *fields}
        or type(payload["version"]) is not int
        or payload["version"] != VERSION
        or payload["model"] != model
    ):
        raise AIError(400, "Invalid AI worker payload.")


def _check_output(output):
    try:
        if isinstance(output, str) and len(output) <= _MAX_OUTPUT_BYTES and output.strip():
            if len(output.encode("utf-8")) <= _MAX_OUTPUT_BYTES:
                return
    except UnicodeError:
        pass
    raise AIError(400, "Invalid AI worker output.")


@dataclass
class _Job:
    name: str
    target: dict = field(repr=False)
    messages: list = field(repr=False)
    max_tokens: int
    deadline: float
    valid: Callable[[], bool] | None = field(repr=False)
    id: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    requested: int = 0
    checked: int = 0
    done: bool = False
    error: tuple | None = None
    output: str | None = field(default=None, repr=False)


@dataclass
class _Lease:
    job_id: str = field(repr=False)
    target: dict = field(repr=False)
    deadline: float
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    state: str = "checking"


class PullBroker:
    """Use authenticated target snapshots. Call blocking methods outside policy/session locks.

    The authorization callback checks both the request's access and whether its
    target snapshot is still current. Only its dedicated thread calls it.
    """

    def __init__(self, targets):
        # This reader only reads the operator file. It takes no session lock.
        self._targets = targets
        self._changed = threading.Condition()
        self._heartbeats = {}
        self._jobs = {}
        self._leases = {}
        self._authorizers = 0

    def _model(self, name, target):
        if not _valid_name(name) or not isinstance(target, dict) or target.get("provider") != "pull":
            raise AIError(404, "AI worker target unavailable.")
        return target["model"]

    def _online(self, name, target, now):
        heartbeat = self._heartbeats.get(name)
        return heartbeat is not None and now < heartbeat[1] and heartbeat[0] == target

    def online(self, name, target) -> bool:
        if not _valid_name(name):
            return False
        with self._changed:
            return self._online(name, target, time.monotonic())

    def heartbeat(self, name, target, payload) -> dict:
        model = self._model(name, target)
        _check_payload(payload, model)
        with self._changed:
            # Repeat the check at publication. An earlier authenticated
            # request may have been delayed past a target replacement.
            if self._targets().get(name) != target:
                raise AIError(401, "Worker authentication required.")
            lease = self._leases.get(name)
            if lease and lease.target != target:
                # A replacement worker must not wait out an obsolete lease.
                del self._leases[name]
                job = self._jobs.get(lease.job_id)
                if job:
                    self._finish(job, error=_CANCELLED)
            self._heartbeats.pop(name, None)
            if len(self._heartbeats) >= _MAX_HEARTBEATS:
                del self._heartbeats[next(iter(self._heartbeats))]
            self._heartbeats[name] = (copy.deepcopy(target), time.monotonic() + _HEARTBEAT_TTL)
        return _envelope(model)

    def _finish(self, job, *, error=None, output=None):
        job.done, job.error, job.output = True, error, output
        job.messages = []
        job.valid = None
        del self._jobs[job.id]
        self._changed.notify_all()

    def _authorize(self, job):
        # A stuck callback consumes one of the bounded authorizer slots, but
        # cannot keep the submitter waiting or allow the job to be delivered.
        next_check = time.monotonic()
        try:
            while True:
                with self._changed:
                    while not job.done:
                        now = time.monotonic()
                        if now >= job.deadline:
                            self._finish(job, error=_TIMED_OUT)
                            return
                        if now >= next_check or job.requested > job.checked:
                            ticket, valid = job.requested, job.valid
                            break
                        self._changed.wait(min(next_check, job.deadline) - now)
                    else:
                        return
                try:
                    authorized = valid() is True
                except Exception:
                    authorized = False
                with self._changed:
                    if job.done:
                        return
                    now = time.monotonic()
                    if now >= job.deadline or not authorized:
                        self._finish(job, error=_TIMED_OUT if now >= job.deadline else _CANCELLED)
                        return
                    job.checked = ticket
                    next_check = now + _CHECK_INTERVAL
                    self._changed.notify_all()
        finally:
            with self._changed:
                self._authorizers -= 1

    def _recheck(self, job):
        # Request a check started after this route reserved the job. A check
        # already in progress cannot authorize this claim or result.
        job.requested += 1
        ticket = job.requested
        limit = min(job.deadline, time.monotonic() + _ROUTE_CHECK_TIMEOUT)
        self._changed.notify_all()
        while not job.done:
            now = time.monotonic()
            if now >= limit:
                self._finish(job, error=_TIMED_OUT if now >= job.deadline else _UNAVAILABLE)
                break
            if job.checked >= ticket:
                return True
            self._changed.wait(limit - now)
        return False

    def submit(self, name, target, messages, *, timeout, max_tokens, valid) -> str:
        started = time.monotonic()
        model = self._model(name, target)
        if type(timeout) not in (int, float) or not 0 < timeout < math.inf:
            raise AIError(400, "Invalid AI request timeout.")
        _request_body(model, messages, max_tokens)
        job = _Job(name, copy.deepcopy(target), [dict(message) for message in messages],
                   max_tokens, started + min(timeout, target["request_timeout"]), valid)
        with self._changed:
            now = time.monotonic()
            if now >= job.deadline:
                raise AIError(*_TIMED_OUT)
            if not self._online(name, job.target, now):
                raise AIError(*_UNAVAILABLE)
            target_jobs = sum(pending.name == name for pending in self._jobs.values())
            if self._authorizers >= _MAX_JOBS or target_jobs >= _MAX_TARGET_JOBS:
                raise AIError(429, "AI worker queue is full.")
            self._jobs[job.id] = job
            self._authorizers += 1
            try:
                threading.Thread(target=self._authorize, args=(job,), daemon=True).start()
            except RuntimeError:
                self._authorizers -= 1
                self._finish(job, error=_UNAVAILABLE)
                raise AIError(*_UNAVAILABLE) from None
            try:
                while not job.done:
                    remaining = job.deadline - time.monotonic()
                    if remaining <= 0:
                        self._finish(job, error=_TIMED_OUT)
                        break
                    self._changed.wait(remaining)
                if job.error is not None:
                    raise AIError(*job.error)
                if time.monotonic() >= job.deadline:
                    raise AIError(*_TIMED_OUT)
                return job.output
            finally:
                if not job.done:
                    self._finish(job, error=_CANCELLED)

    def claim(self, name, target, payload) -> dict:
        model = self._model(name, target)
        _check_payload(payload, model)
        reply = {**_envelope(model), "job": None}
        with self._changed:
            now = time.monotonic()
            for worker, lease in list(self._leases.items()):
                if now >= lease.deadline:
                    del self._leases[worker]
            if name in self._leases or not self._online(name, target, now):
                return reply
            if len(self._leases) >= _MAX_LEASES:
                raise AIError(429, "AI worker lease capacity reached.")
            for job in self._jobs.values():
                if job.name == name and target == job.target and now < job.deadline:
                    break
            else:
                return reply
            lease = _Lease(job.id, job.target, job.deadline)
            self._leases[name] = lease
            try:
                if self._recheck(job):
                    now = time.monotonic()
                    timeout_ms = int((job.deadline - now) * 1000)
                    if timeout_ms > 0 and self._online(name, job.target, now):
                        reply["job"] = {
                            "job_id": job.id, "lease": lease.token, "messages": job.messages,
                            "max_tokens": job.max_tokens, "timeout_ms": timeout_ms,
                        }
                        lease.state = "running"
                return reply
            finally:
                if lease.state == "checking" and self._leases.get(name) is lease:
                    del self._leases[name]

    def result(self, name, target, payload) -> dict:
        model = self._model(name, target)
        has_output = isinstance(payload, dict) and "output" in payload
        _check_payload(payload, model, ("job_id", "lease", "output" if has_output else "error"))
        job_id, token = payload["job_id"], payload["lease"]
        if not _valid_id(job_id) or not _valid_id(token):
            raise AIError(400, "Invalid AI worker lease.")
        error, output = None, None
        if has_output:
            output = payload["output"]
            _check_output(output)
        else:
            code = payload["error"]
            if not isinstance(code, str) or code not in _ERRORS:
                raise AIError(400, "Invalid AI worker result.")
            error = _ERRORS[code]
        with self._changed:
            lease = self._leases.get(name)
            if (
                lease is None
                or lease.state != "running"
                or time.monotonic() >= lease.deadline
                or lease.target != target
                or lease.job_id != job_id
                or not secrets.compare_digest(lease.token, token)
            ):
                raise AIError(*_STALE)
            lease.state = "finishing"
            try:
                job = self._jobs.get(job_id)
                if job is None or not self._recheck(job):
                    raise AIError(*_STALE)
                self._finish(job, error=error, output=output)
            finally:
                if self._leases.get(name) is lease:
                    del self._leases[name]
        return _envelope(model)
