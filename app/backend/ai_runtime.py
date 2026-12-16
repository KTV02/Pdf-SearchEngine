"""Bounded model startup shared by sessions using the same operator target."""

import threading
import time
from dataclasses import dataclass, field, replace

import ai_providers
from ai_common import AIError
from ai_pull import PullBroker


@dataclass
class Startup:
    name: str
    target: dict = field(repr=False)
    deadline: float
    state: str = "checking"
    superseded: threading.Event = field(default_factory=threading.Event, repr=False)
    members: dict = field(default_factory=dict, repr=False)


class ModelRuntime:
    """The sessions lock guards admission and publication, never model I/O."""

    def __init__(self, sessions, access):
        self.sessions = sessions
        self.access = access
        self.starts = {}
        self.broker = PullBroker(sessions.targets)

    def begin(self, entry):
        # Called inside the session and policy transaction.
        name = entry.target_name
        now = time.monotonic()
        previous = self.starts.get(name)
        live = previous is not None and now < previous.deadline and any(
            member and member.startup is previous
            for member in (self.sessions._sessions.get(sid) for sid in previous.members)
        )
        if live and previous.target == entry.target:
            job = previous
        else:
            if previous is None and len(self.starts) >= 4:
                raise AIError(429, "Too many models starting.")
            job = Startup(name, entry.target, now + entry.target["start_timeout"])
            self.starts[name] = job
            if previous is None:
                try:
                    threading.Thread(target=self._serve, args=(job,), daemon=True).start()
                except RuntimeError:
                    del self.starts[name]
                    raise AIError(503, "Unable to start model check.") from None
            else:
                previous.superseded.set()
                # A replaced or expired attempt can no longer publish results.
                for sid in previous.members:
                    old = self.sessions._sessions.get(sid)
                    if old and old.startup is previous:
                        old.startup = None
                        old.last_active = now
                        old.session = replace(old.session, state="failed")
        entry.last_active = now
        entry.startup = job
        entry.session = replace(entry.session, state=job.state)
        job.members[entry.session.id] = entry.session.owner

    def _serve(self, job):
        # A fresh start after cancellation has its own budget. Keep a single
        # runner per target while an older bounded operation is winding down.
        while True:
            self._run(job)
            with self.sessions.transaction():
                current = self.starts.get(job.name)
                if current is job:
                    del self.starts[job.name]
                    return
                job = current

    def _update(self, job, state=None, *, finish=False):
        with self.sessions.transaction():
            if self.starts.get(job.name) is not job:
                return False
            if state:
                job.state = state
            for sid, owner in list(job.members.items()):
                entry = self.sessions._sessions.get(sid)
                if entry is None or entry.startup is not job:
                    del job.members[sid]
                    continue
                try:
                    with self.access(owner) as actor:
                        self.sessions._lookup(owner, sid, actor["read"])
                        if entry.startup is not job:
                            del job.members[sid]
                            continue
                        self.sessions.active_target(entry)
                        if state:
                            entry.session = replace(entry.session, state=state)
                            if finish:
                                entry.startup = None
                                entry.last_active = time.monotonic()
                except AIError:
                    del job.members[sid]
                    entry.startup = None
                    entry.last_active = time.monotonic()
                    entry.session = replace(entry.session, state="failed")
            return bool(job.members) and time.monotonic() < job.deadline

    def _probe(self, job, timeout):
        target = job.target
        if target["provider"] == "local":
            return ai_providers.probe(target, timeout=timeout)
        if not self.broker.online(job.name, target):
            return False
        try:
            reply = self.broker.submit(
                job.name, target, [{"role": "user", "content": "Reply with OK."}],
                timeout=timeout, max_tokens=16, valid=lambda: self._update(job)
            )
            return reply.strip().upper() == "OK"
        except AIError:
            return False

    def _run(self, job):
        ready = False
        try:
            if not self._update(job):
                return
            target = job.target
            # A running machine or service needs no activation.
            kind = target["activation"]["kind"]
            if kind != "always":
                if target["provider"] == "pull":
                    running = self.broker.online(job.name, target)
                else:
                    ready = ai_providers.probe(target, timeout=min(2, job.deadline - time.monotonic()))
                    running = ready
                if not running and self._update(job, "activating"):
                    ai_providers.activate(target, timeout=job.deadline - time.monotonic())
            while not ready and self._update(job, "checking"):
                remaining = job.deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready = self._probe(job, min(remaining, target["request_timeout"]))
                if not ready and job.superseded.wait(max(0, min(1, job.deadline - time.monotonic()))):
                    return
        except Exception:
            # Transport errors may include credentials, addresses or model data.
            ready = False
        finally:
            success = ready and time.monotonic() < job.deadline
            self._update(job, "ready" if success else "failed", finish=True)
