"""Operator-configured inference targets and explicit activation."""

import http.client
import io
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import stat
import subprocess
import time
from contextlib import ExitStack

from ai_common import AIError, PROFILE_ID, _json_object


_MAX_CONFIG_BYTES = 64 * 1024
_MAX_REQUEST_BYTES = 64 * 1024
_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_WIRE_BYTES = 256 * 1024
_MAX_OUTPUT_BYTES = 16 * 1024
_TARGET_FIELDS = {"provider", "model", "start_timeout", "request_timeout", "activation"}
# RFC 1918 private ranges, represented as network numbers and prefix lengths.
_LAN_V4 = tuple(map(ipaddress.IPv4Network, (
    (10 << 24, 8), ((172 << 24) + (16 << 16), 12), ((192 << 24) + (168 << 16), 16),
)))
_LAN_V6 = ipaddress.IPv6Network((0xfd << 120, 8))
_LOOPBACK_V6 = ipaddress.IPv6Address("::1")
_ENDPOINT = re.compile(r"(https?)://(\[[0-9A-Fa-f:]+\]|[0-9.]+):([0-9]{1,5})/v1")
_MAC = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
_SERVICE = re.compile(r"ai-[a-z0-9]+(?:-[a-z0-9]+)*\.service")
_SHA256 = re.compile(r"[0-9A-Fa-f]{64}")


def _ipv4_lan(address):
    return any(address in network for network in _LAN_V4)


def _endpoint(value):
    match = _ENDPOINT.fullmatch(value) if isinstance(value, str) and len(value) <= 80 else None
    if not match:
        raise ValueError
    scheme, host, port_text = match.groups()
    address = ipaddress.ip_address(host.strip("[]"))
    port = int(port_text)
    if isinstance(address, ipaddress.IPv4Address):
        allowed = address.is_loopback or _ipv4_lan(address)
    else:
        allowed = address == _LOOPBACK_V6 or address in _LAN_V6
    if not 1 <= port <= 65535 or not allowed:
        raise ValueError
    return scheme, address, port


def _broadcast(value):
    address = ipaddress.IPv4Address(value)
    # The configuration has no netmask. Accept only private /24 broadcasts.
    if not _ipv4_lan(address) or address.packed[-1] != 255:
        raise ValueError
    return str(address)


def _magic_packet(value):
    if not isinstance(value, str) or not _MAC.fullmatch(value):
        raise ValueError
    mac = bytes.fromhex(value.replace(":", ""))
    if mac[0] & 1 or not any(mac):
        raise ValueError
    return b"\xff" * 6 + mac * 16


def _validate_activation(activation):
    if not isinstance(activation, dict):
        raise ValueError
    kind = activation.get("kind")
    if kind == "always" and activation.keys() == {"kind"}:
        return
    if kind == "wol" and activation.keys() == {"kind", "mac", "broadcast"}:
        _magic_packet(activation["mac"])
        if not isinstance(activation["broadcast"], str):
            raise ValueError
        _broadcast(activation["broadcast"])
        return
    if kind == "local" and activation.keys() == {"kind", "service"}:
        service = activation["service"]
        if isinstance(service, str) and len(service) <= 64 and _SERVICE.fullmatch(service):
            return
    raise ValueError


def _validate_target(target):
    if not isinstance(target, dict) or not _TARGET_FIELDS <= target.keys():
        raise ValueError
    model = target["model"]
    if not isinstance(model, str) or not 1 <= len(model) <= 200 or not model.isprintable():
        raise ValueError
    if model != model.strip():
        raise ValueError
    for field, maximum in (("start_timeout", 600), ("request_timeout", 300)):
        if type(target[field]) is not int or not 5 <= target[field] <= maximum:
            raise ValueError
    _validate_activation(target["activation"])

    fields = target.keys() - _TARGET_FIELDS
    if target["provider"] == "local" and fields in ({"endpoint"}, {"endpoint", "api_key"}):
        if "api_key" in target:
            key = target["api_key"]
            if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,512}", key):
                raise ValueError
        return _endpoint(target["endpoint"])
    if target["provider"] == "pull" and fields == {"token_sha256"}:
        digest = target["token_sha256"]
        if isinstance(digest, str) and _SHA256.fullmatch(digest):
            return None
    raise ValueError


def load_targets(path) -> dict[str, dict]:
    """Load the operator's targets. An absent configuration means no targets."""
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError
            raw = source.read(_MAX_CONFIG_BYTES + 1)
        if len(raw) > _MAX_CONFIG_BYTES:
            raise ValueError
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object)
        if not isinstance(data, dict) or data.keys() != {"targets"} or not isinstance(data["targets"], dict):
            raise ValueError
        targets = data["targets"]
        tokens = set()
        for slug, target in targets.items():
            if len(slug) > 48 or not PROFILE_ID.fullmatch(slug):
                raise ValueError
            _validate_target(target)
            if target["provider"] == "pull":
                target["token_sha256"] = target["token_sha256"].lower()
                if target["token_sha256"] in tokens:
                    raise ValueError
                tokens.add(target["token_sha256"])
        return targets
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise AIError(503, "AI target configuration unavailable.") from None


def _configured_endpoint(target):
    try:
        return _validate_target(target)
    except ValueError:
        raise AIError(503, "Invalid AI target configuration.") from None


def activate(target, *, timeout) -> None:
    """Run the operator's configured activation. An always-on target is a no-op."""
    _configured_endpoint(target)
    if timeout <= 0:
        raise AIError(504, "AI activation timed out.")
    timeout = min(timeout, target["start_timeout"])
    activation = target["activation"]
    try:
        if activation["kind"] == "wol":
            packet = _magic_packet(activation["mac"])
            destination = (_broadcast(activation["broadcast"]), 9)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.settimeout(timeout)
                sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sender.sendto(packet, destination)
        elif activation["kind"] == "local":
            subprocess.run(
                ["/usr/bin/systemctl", "--user", "start", activation["service"]],
                check=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except (OSError, subprocess.SubprocessError):
        raise AIError(503, "AI target activation failed.") from None


def _request_body(model, messages, max_tokens):
    if type(max_tokens) is not int or not 1 <= max_tokens <= 2048:
        raise AIError(400, "Invalid AI token limit.")
    if not isinstance(messages, (list, tuple)) or not 1 <= len(messages) <= 64:
        raise AIError(400, "Invalid AI messages.")
    characters = 0
    for message in messages:
        if (
            not isinstance(message, dict)
            or message.keys() != {"role", "content"}
            or message["role"] not in ("system", "developer", "user", "assistant")
            or not isinstance(message["content"], str)
        ):
            raise AIError(400, "Invalid AI messages.")
        characters += len(message["content"])
        if characters > _MAX_REQUEST_BYTES:
            raise AIError(413, "AI request is too large.")
    try:
        body = json.dumps(
            {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": False},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except UnicodeError:
        raise AIError(400, "Invalid AI messages.") from None
    if len(body) > _MAX_REQUEST_BYTES:
        raise AIError(413, "AI request is too large.")
    return body


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


class _ResponseReader(io.RawIOBase):
    """Supply http.client with a buffered reader bounded by time and wire size."""

    def __init__(self, connection, deadline):
        self._connection = connection
        self._deadline = deadline
        self._bytes_left = _MAX_WIRE_BYTES

    def makefile(self, mode):
        return io.BufferedReader(self)

    def readable(self):
        return True

    def readinto(self, buffer):
        if self._bytes_left <= 0:
            raise ValueError
        self._connection.settimeout(_remaining(self._deadline))
        count = self._connection.recv_into(buffer, min(len(buffer), self._bytes_left))
        self._bytes_left -= count
        return count


def _post(endpoint, api_key, body, deadline):
    scheme, address, port = endpoint
    host = str(address)
    authority = f"[{host}]:{port}" if address.version == 6 else f"{host}:{port}"
    headers = [
        "POST /v1/chat/completions HTTP/1.1",
        f"Host: {authority}",
        "Content-Type: application/json",
        "Accept: application/json",
        "Accept-Encoding: identity",
        "Connection: close",
        f"Content-Length: {len(body)}",
    ]
    if api_key is not None:
        headers.append(f"Authorization: Bearer {api_key}")

    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    with ExitStack() as stack:
        connection = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
        connection.settimeout(_remaining(deadline))
        connection.connect((host, port))
        if scheme == "https":
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            connection.settimeout(_remaining(deadline))
            connection = stack.enter_context(context.wrap_socket(connection, server_hostname=host))
        connection.settimeout(_remaining(deadline))
        connection.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body)
        with http.client.HTTPResponse(_ResponseReader(connection, deadline), method="POST") as response:
            response.begin()
            if response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ValueError
            if response.length is not None and response.length > _MAX_RESPONSE_BYTES:
                raise ValueError
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES or response.length not in (None, 0):
                raise ValueError
        return raw


def complete(target, messages, *, timeout, max_tokens=512) -> str:
    """Send one bounded chat completion request and verify the returned model."""
    endpoint = _configured_endpoint(target)
    if endpoint is None:
        raise AIError(503, "AI target requires a pull worker.")
    if type(timeout) not in (int, float) or not 0 < timeout < math.inf:
        raise AIError(400, "Invalid AI request timeout.")

    body = _request_body(target["model"], messages, max_tokens)
    deadline = time.monotonic() + min(timeout, target["request_timeout"])
    try:
        raw = _post(endpoint, target.get("api_key"), body, deadline)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object)
        if not isinstance(data, dict) or data.get("model") != target["model"] or "error" in data:
            raise ValueError
        choices = data.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ValueError
        message = choices[0].get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ValueError
        content = message.get("content")
        if not isinstance(content, str) or not content.strip() or len(content.encode("utf-8")) > _MAX_OUTPUT_BYTES:
            raise ValueError
        _remaining(deadline)
        return content
    except TimeoutError:
        raise AIError(504, "AI inference timed out.") from None
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        raise AIError(502, "AI inference failed.") from None


def probe(target, *, timeout) -> bool:
    """Check readiness with a small synthetic completion."""
    try:
        reply = complete(target, [{"role": "user", "content": "Reply with OK."}], timeout=timeout, max_tokens=16)
    except AIError:
        return False
    return reply.strip().upper() == "OK"
