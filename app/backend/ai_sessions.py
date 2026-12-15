"""Administrative configuration and process-local state for AI sessions."""

import json
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path


SESSION_TTL_SECONDS = 8 * 60 * 60
MAX_SESSIONS = 128
MAX_SESSIONS_PER_OWNER = 8
PROFILE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PROFILE_FIELDS = {"id", "label", "provider", "indices", "idle_seconds"}


class AIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class MockProvider:
    @staticmethod
    def probe():
        return True


@dataclass(frozen=True)
class Session:
    id: str
    owner: tuple[str, str]
    indices: tuple[str, ...]
    profile_id: str
    state: str = "idle"

    def public(self):
        return {
            "id": self.id,
            "profile_id": self.profile_id,
            "indices": list(self.indices),
            "state": self.state,
        }


@dataclass
class _SessionEntry:
    session: Session
    idle_seconds: int
    created_at: float
    last_active: float


def _valid_profile_id(value):
    return isinstance(value, str) and len(value) <= 48 and PROFILE_ID.fullmatch(value) is not None


def _validate_config(data):
    if not isinstance(data, dict) or data.keys() != {"enabled", "profiles"}:
        raise AIError(400, "Invalid AI configuration fields")
    if type(data["enabled"]) is not bool or not isinstance(data["profiles"], list):
        raise AIError(400, "Invalid AI configuration")

    profile_ids = set()
    for profile in data["profiles"]:
        if not isinstance(profile, dict) or profile.keys() != PROFILE_FIELDS:
            raise AIError(400, "Invalid AI profile fields")
        profile_id = profile["id"]
        if not _valid_profile_id(profile_id) or profile_id in profile_ids:
            raise AIError(400, "Invalid or duplicate AI profile ID")
        label = profile["label"]
        if not isinstance(label, str) or not label.strip() or len(label) > 80 or not label.isprintable():
            raise AIError(400, "Invalid AI profile label")
        if not isinstance(profile["provider"], str) or profile["provider"] != "mock":
            raise AIError(400, "Invalid AI profile provider")
        indices = profile["indices"]
        if not isinstance(indices, list) or not all(isinstance(index, str) and index for index in indices):
            raise AIError(400, "Invalid AI profile indices")
        if not indices or len(set(indices)) != len(indices):
            raise AIError(400, "Select distinct indices for each AI profile")
        idle_seconds = profile["idle_seconds"]
        if type(idle_seconds) is not int or not 60 <= idle_seconds <= 3600:
            raise AIError(400, "Invalid AI profile idle timeout")
        profile_ids.add(profile_id)


def _json_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON fields")
    return data


def _index_set(indices):
    if not isinstance(indices, (list, tuple, set, frozenset)) or not all(
        isinstance(index, str) for index in indices
    ):
        raise AIError(400, "Invalid index list")
    return set(indices)


def _validate_owner(owner):
    if not isinstance(owner, tuple) or len(owner) != 2 or not all(isinstance(part, str) for part in owner):
        raise AIError(400, "Invalid session owner")


class Sessions:
    def __init__(self, path):
        self._path = Path(path)
        self._lock = threading.RLock()
        self._config = {"enabled": False, "profiles": []}
        self._sessions: dict[str, _SessionEntry] = {}

    def transaction(self):
        """Hold across the final permission check and short state transitions."""
        return self._lock

    def _refresh_config(self):
        try:
            with self._path.open(encoding="utf-8") as source:
                data = json.load(source, object_pairs_hook=_json_object)
            _validate_config(data)
        except (FileNotFoundError, ValueError, RecursionError, AIError):
            data = {"enabled": False, "profiles": []}
        except OSError:
            # Deny this request without mistaking temporary storage failure
            # for administrative deactivation or disclosing the path.
            raise AIError(503, "AI configuration unavailable") from None
        self._apply_config(data)

    def _apply_config(self, data):
        if data != self._config:
            self._sessions.clear()
            self._config = data

    def _write_config(self, data):
        temporary_path = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, delete=False
            ) as output:
                temporary_path = Path(output.name)
                json.dump(data, output, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary_path, self._path)
            temporary_path = None
        except OSError:
            raise AIError(409, "AI configuration could not be saved") from None
        finally:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink()

    def config(self) -> dict:
        with self._lock:
            self._refresh_config()
            return deepcopy(self._config)

    def configure(self, data, known_indices) -> dict:
        _validate_config(data)
        data = deepcopy(data)
        known = _index_set(known_indices)
        if any(not known.issuperset(profile["indices"]) for profile in data["profiles"]):
            raise AIError(400, "AI configuration references an unknown index")
        with self._lock:
            self._refresh_config()
            self._write_config(data)
            self._apply_config(data)
            return deepcopy(self._config)

    def _prune(self, now):
        expired = [
            sid for sid, entry in self._sessions.items()
            if now - entry.created_at >= SESSION_TTL_SECONDS
            or now - entry.last_active >= entry.idle_seconds
        ]
        for sid in expired:
            del self._sessions[sid]

    def create(self, owner, profile_id, indices, allowed) -> Session:
        _validate_owner(owner)
        if not _valid_profile_id(profile_id):
            raise AIError(400, "Invalid AI profile ID")
        if not isinstance(indices, (list, tuple)) or not indices or not all(
            isinstance(index, str) and index for index in indices
        ):
            raise AIError(400, "Select at least one valid index")
        selection = tuple(dict.fromkeys(indices))
        with self._lock:
            self._refresh_config()
            if not self._config["enabled"]:
                raise AIError(409, "AI sessions are disabled")
            profile = next((p for p in self._config["profiles"] if p["id"] == profile_id), None)
            if profile is None:
                raise AIError(404, "AI profile not found")
            scope = set(profile["indices"]).intersection(_index_set(allowed))
            if not scope.issuperset(selection):
                raise AIError(403, "Access denied to selected indices")

            now = time.monotonic()
            self._prune(now)
            # Retain stopped status until the next session is created.
            for old_id, entry in list(self._sessions.items()):
                if entry.session.state == "stopped":
                    del self._sessions[old_id]
            owner_count = sum(entry.session.owner == owner for entry in self._sessions.values())
            if len(self._sessions) >= MAX_SESSIONS or owner_count >= MAX_SESSIONS_PER_OWNER:
                raise AIError(429, "AI session limit reached")
            sid = secrets.token_urlsafe(32)
            while sid in self._sessions:
                sid = secrets.token_urlsafe(32)
            session = Session(sid, owner, selection, profile_id)
            self._sessions[sid] = _SessionEntry(session, profile["idle_seconds"], now, now)
            return session

    def _lookup(self, owner, sid, allowed):
        _validate_owner(owner)
        if not isinstance(sid, str) or not sid:
            raise AIError(400, "Invalid AI session ID")
        self._refresh_config()
        now = time.monotonic()
        self._prune(now)
        entry = self._sessions.get(sid)
        if entry is None or entry.session.owner != owner:
            raise AIError(404, "AI session not found")
        if not _index_set(allowed).issuperset(entry.session.indices):
            raise AIError(403, "Access denied to selected indices")
        return entry

    def get(self, owner, sid, allowed) -> Session:
        with self._lock:
            return self._lookup(owner, sid, allowed).session

    def start(self, owner, sid, allowed) -> Session:
        with self._lock:
            entry = self._lookup(owner, sid, allowed)
            if entry.session.state == "stopped":
                raise AIError(409, "AI session has been stopped")
            if entry.session.state == "idle":
                entry.last_active = time.monotonic()
                try:
                    ready = MockProvider.probe()
                except Exception:
                    raise AIError(409, "AI provider is unavailable") from None
                if ready is not True:
                    raise AIError(409, "AI provider is unavailable")
                entry.session = replace(entry.session, state="ready")
            return entry.session

    def cancel(self, owner, sid, allowed) -> Session:
        with self._lock:
            entry = self._lookup(owner, sid, allowed)
            entry.session = replace(entry.session, state="stopped")
            return entry.session
