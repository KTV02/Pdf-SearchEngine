"""Run a pull worker with a locally configured inference target."""

import argparse
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import sys
import threading
import time
from contextlib import ExitStack

import ai_providers
from ai_common import AIError, _json_object
from ai_pull import (
    WORKER_BODY_LIMIT, WORKER_TOKEN, _check_output, _check_payload, _envelope, _valid_id, _valid_name,
)


_SERVER = re.compile(r"(https?)://([0-9.]+|\[[0-9A-Fa-f:]+\])(?::([0-9]{1,5}))?/?")
_HTTP_TIMEOUT = 5
_HEARTBEAT_INTERVAL = 5
_POLL_INTERVAL = 0.5
_MAX_BACKOFF = 5
# The server's JSON encoder can escape multibyte characters in a claim.
_REPLY_LIMIT = 200 * 1024


def _server_address(url):
    match = _SERVER.fullmatch(url) if len(url) <= 80 else None
    if not match:
        raise ValueError
    scheme, host, port_text = match.groups()
    address = ipaddress.ip_address(host.strip("[]"))
    if address.version == 4:
        local = address.is_loopback or ai_providers._ipv4_lan(address)
    else:
        local = address == ai_providers._LOOPBACK_V6 or address in ai_providers._LAN_V6
    port = int(port_text) if port_text else {"https": 443, "http": 80}[scheme]
    if not local or not 1 <= port <= 65535 or (scheme == "http" and not address.is_loopback):
        raise ValueError
    return scheme, address, port


def _load_token(path):
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError
        raw = source.read(131)
    token = (raw[:-2] if raw.endswith(b"\r\n") else raw.removesuffix(b"\n")).decode("ascii")
    if not WORKER_TOKEN.fullmatch(token):
        raise ValueError
    return token


class _Server:
    def __init__(self, address, name, token):
        self._scheme, self._address, self._port = address
        self._host = str(self._address)
        host = f"[{self._host}]" if self._address.version == 6 else self._host
        self._authority = f"{host}:{self._port}"
        self._path = f"/worker/ai/{name}"
        self._token = token
        self._tls = None
        if self._scheme == "https":
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self._tls.load_default_certs()

    def post(self, method, payload):
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) > WORKER_BODY_LIMIT:
            raise AIError(413, "AI worker request is too large.")
        headers = (
            f"POST {self._path}/{method} HTTP/1.1\r\n"
            f"Host: {self._authority}\r\n"
            f"Authorization: Bearer {self._token}\r\n"
            "Content-Type: application/json\r\n"
            "Accept: application/json\r\n"
            "Accept-Encoding: identity\r\n"
            "Connection: close\r\n"
            f"Content-Length: {len(data)}\r\n\r\n"
        )
        deadline = time.monotonic() + _HTTP_TIMEOUT
        remaining = ai_providers._remaining
        family = socket.AF_INET6 if self._address.version == 6 else socket.AF_INET
        try:
            with ExitStack() as stack:
                connection = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
                connection.settimeout(remaining(deadline))
                connection.connect((self._host, self._port))
                if self._tls is not None:
                    connection.settimeout(remaining(deadline))
                    connection = stack.enter_context(self._tls.wrap_socket(connection, server_hostname=self._host))
                connection.settimeout(remaining(deadline))
                connection.sendall(headers.encode("ascii") + data)
                reader = ai_providers._ResponseReader(connection, deadline)
                with http.client.HTTPResponse(reader, method="POST") as response:
                    response.begin()
                    if (
                        response.status != 200
                        or response.getheader("Content-Encoding", "identity").lower() != "identity"
                        or (response.length is not None and response.length > _REPLY_LIMIT)
                    ):
                        raise ValueError
                    raw = response.read(_REPLY_LIMIT + 1)
                    if len(raw) > _REPLY_LIMIT or response.length not in (0, None):
                        raise ValueError
            reply = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object)
            remaining(deadline)
            return reply
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            raise AIError(503, "AI worker transport unavailable.") from None


def _claim(reply, model):
    _check_payload(reply, model, ("job",))
    job = reply["job"]
    if job is None:
        return None
    if (
        not isinstance(job, dict)
        or job.keys() != {"job_id", "lease", "messages", "max_tokens", "timeout_ms"}
        or not _valid_id(job["job_id"])
        or not _valid_id(job["lease"])
        or type(job["timeout_ms"]) is not int
        or not 1 <= job["timeout_ms"] <= 300_000
    ):
        raise AIError(400, "Invalid AI worker job.")
    ai_providers._request_body(model, job["messages"], job["max_tokens"])
    return job


def _heartbeat(server, model, stop):
    retry = _POLL_INTERVAL
    while not stop.is_set():
        try:
            _check_payload(server.post("heartbeat", _envelope(model)), model)
        except AIError:
            delay = retry
            retry = min(retry * 2, _MAX_BACKOFF)
        else:
            delay = _HEARTBEAT_INTERVAL
            retry = _POLL_INTERVAL
        stop.wait(delay)


def _complete(server, target, job, deadline):
    model = target["model"]
    result = {**_envelope(model), "job_id": job["job_id"], "lease": job["lease"]}
    remaining = deadline - time.monotonic()
    try:
        if remaining <= 0:
            raise AIError(504, "AI inference timed out.")
        # Leave time for the result to reach the broker within the lease.
        timeout = remaining - min(remaining * 0.1, 1)
        output = ai_providers.complete(target, job["messages"], timeout=timeout, max_tokens=job["max_tokens"])
        _check_output(output)
        result["output"] = output
    except Exception as error:
        timed_out = isinstance(error, AIError) and error.status == 504
        result["error"] = "inference_timeout" if timed_out else "inference_failed"
    try:
        reply = server.post("result", result)
    except AIError as error:
        if error.status != 413 or "output" not in result:
            raise
        del result["output"]
        result["error"] = "inference_failed"
        reply = server.post("result", result)
    _check_payload(reply, model)


def _run(server, target, stop):
    model = target["model"]
    heartbeat = threading.Thread(target=_heartbeat, args=(server, model, stop), daemon=True)
    heartbeat.start()
    retry = _POLL_INTERVAL
    try:
        while not stop.is_set():
            try:
                job = _claim(server.post("claim", _envelope(model)), model)
                if job is not None:
                    # The broker already subtracted time spent waiting for the claim.
                    _complete(server, target, job, time.monotonic() + job["timeout_ms"] / 1000)
            except AIError:
                stop.wait(retry)
                retry = min(retry * 2, _MAX_BACKOFF)
            else:
                retry = _POLL_INTERVAL
                if job is None:
                    stop.wait(_POLL_INTERVAL)
    finally:
        stop.set()
        heartbeat.join(timeout=_HTTP_TIMEOUT)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run an assistant pull worker.")
    parser.add_argument("--server", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--targets-file", required=True)
    parser.add_argument("--target", required=True)
    options = parser.parse_args(argv)
    try:
        if not _valid_name(options.target):
            raise ValueError
        address = _server_address(options.server)
        token = _load_token(options.token_file)
        target = ai_providers.load_targets(options.targets_file).get(options.target)
        if target is None or target["provider"] != "local":
            raise ValueError
        server = _Server(address, options.target, token)
    except (OSError, ValueError, AIError):
        print("AI worker configuration unavailable.", file=sys.stderr)
        return 2
    try:
        _run(server, target, threading.Event())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
