"""Shared assistant request and configuration primitives."""
import re


PROFILE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class AIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _json_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON fields")
    return data
