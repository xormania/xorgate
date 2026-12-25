"""One authenticated HTTP attempt at a time. The caller owns replay and checkpoints."""
import json
import re
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit

_LIMIT = 1024 * 1024
_ROUTES = {
    "status": ("GET", "status"),
    "organization": ("GET", "organization"),
    "work": ("POST", "work"),
    "assign": ("POST", "assignments"),
    "start": ("POST", "sessions"),
    "send": ("POST", "sessions/{session_id}/messages"),
    "stop": ("POST", "sessions/{session_id}/stop"),
    "route": ("POST", "messages"),
    "inbox": ("GET", "inbox"),
    "inspect": ("GET", "work/{work_id}"),
    "terminate": ("POST", "termination"),
    "termination": ("GET", "termination"),
    "events": ("GET", "events"),
    "telemetry": ("GET", "telemetry"),
}


class RemoteError(Exception):
    """Safe for diagnostics. Never include the endpoint, headers or response body."""

    def __init__(self, status: int = 0):
        self.status = status
        super().__init__(f"Remote HTTP {status}" if status else "Remote unavailable or invalid response")


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


@contextmanager
def _response(url, token, method, path, body=None, *, stream=False):
    try:
        target = urlsplit(url)
        local = target.hostname in ("127.0.0.1", "localhost", "::1")
        if (not _text(url) or not url.isascii() or " " in url or "\\" in url
                or not target.hostname or target.port == 0 or target.username is not None
                or target.query or target.fragment or (not stream and target.path not in ("", "/"))
                or not (target.scheme == "https" or (local and target.scheme == "http"))
                or not _text(token) or not token.isascii() or " " in token):
            raise RemoteError()
        # Direct connections never inherit proxy settings or follow a redirect with the bearer.
        connection = HTTPSConnection if target.scheme == "https" else HTTPConnection
        media = "text/event-stream" if stream else "application/json"
        headers = {"Authorization": "Bearer " + token, "Accept": media}
        if body is not None:
            headers["Content-Type"] = "application/json"
        with closing(connection(target.hostname, target.port, timeout=60 if stream else 10)) as client:
            client.request(method, (target.path or "/") + path if stream else path, body, headers)
            with client.getresponse() as response:
                if response.status not in (200, 202):
                    raise RemoteError(response.status)
                kind = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
                if kind != media and response.status != 202:
                    raise RemoteError()
                yield response
    except (OSError, HTTPException, ValueError, RecursionError):
        raise RemoteError() from None


def _object(raw):
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise RemoteError()
    return value


class Worker:
    def __init__(self, url: str, token: str, orchestration_id: str):
        self.url, self._token, self.orchestration_id = url, token, orchestration_id

    def call(self, operation: str, payload: dict) -> dict:
        if operation not in _ROUTES or not isinstance(payload, dict):
            raise ValueError("Invalid worker command")
        method, route = _ROUTES[operation]
        arguments = payload.copy()
        for key in ("session_id", "work_id"):
            if "{" + key + "}" in route:
                identity = arguments.pop(key, None)
                if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", identity):
                    raise ValueError("Invalid worker resource ID")
                route = route.format(**{key: identity})

        body = None
        if method == "POST":
            body = json.dumps(arguments, allow_nan=False, separators=(",", ":")).encode()
            if len(body) > _LIMIT:
                raise ValueError("Worker request exceeds 1 MiB")
        elif arguments:
            if (operation not in ("events", "telemetry") or set(arguments) - {"after", "limit"}
                    or any(type(n) is not int or not 0 <= n < 2**63 for n in arguments.values())):
                raise ValueError("Invalid worker query")
            route += "?" + urlencode(arguments)

        try:
            with _response(self.url, self._token, method, "/v1/" + route, body) as response:
                if response.status == 202 and operation != "terminate":
                    raise RemoteError()
                raw = response.read(4 * _LIMIT + 1)
                if len(raw) > 4 * _LIMIT or response.length not in (0, None):
                    raise RemoteError()
                result = {} if response.status == 202 and not raw else _object(raw)
        except RemoteError as error:
            if operation != "status" or error.status != 404:
                raise
            # PR #137 has no status endpoint. The probe can establish reachability only.
            self.call("events", {"after": 0, "limit": 1})
            return {"orchestration_id": self.orchestration_id, "state": "reachable", "ready": None,
                    "accepting_work": None, "operations": [], "legacy": True}

        if ("orchestration_id" in result or operation == "status") and result.get("orchestration_id") != self.orchestration_id:
            raise RemoteError()
        if operation in ("events", "telemetry") and not isinstance(result.get("events"), list):
            raise RemoteError()
        if operation == "status":
            if (not _text(result.get("state"))
                    or type(result.get("ready")) is not bool or type(result.get("accepting_work")) is not bool
                    or not isinstance(result.get("operations"), list) or not all(map(_text, result["operations"]))):
                raise RemoteError()
            result.pop("legacy", None)
        return result


def subscribe(hub: str, topic: str, subscriber: str, orchestration_id: str,
              *, on_open: Callable[[], object] | None = None) -> Iterator[dict]:
    """Read one private subscription. EOF is a disconnect, not a completed event."""
    if not _text(topic) or topic == "*":
        raise ValueError("A specific Mercure topic is required")
    with _response(hub, subscriber, "GET", "?" + urlencode({"topic": topic}), stream=True) as response:
        if response.status != 200:
            raise RemoteError()
        # Queue live deliveries at the open socket while HTTP catches up. Overlap is harmless.
        if on_open:
            on_open()
        data = bytearray()
        while line := response.readline(_LIMIT + 1):
            if len(line) > _LIMIT:
                raise RemoteError()
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data.extend(line[5:].removeprefix(b" ") + b"\n")
                if len(data) > _LIMIT:
                    raise RemoteError()
            elif not line and data:
                update = _object(data)
                data.clear()
                if (update.get("orchestration_id") != orchestration_id or not _text(update.get("event_id"))
                        or not _text(update.get("type"))):
                    raise RemoteError()
                yield update


def normalize(orchestration_id: str, stream: str, row: dict, *, live: bool = False) -> dict:
    """Map HTTP history and live deliveries to the same stream-specific sequence and payload."""
    if stream not in ("events", "telemetry") or not isinstance(row, dict):
        raise RemoteError()
    item = row.copy()
    if item.pop("orchestration_id", None if live else orchestration_id) != orchestration_id:
        raise RemoteError()
    if live and not _text(item.pop("event_id", None)):
        raise RemoteError()
    seq = item.pop("sequence" if stream == "telemetry" and not live else "seq", None)
    if type(seq) is not int or not 0 < seq < 2**63:
        raise RemoteError()
    if stream == "events":
        if not _text(item.get("type")) or item["type"] == "telemetry":
            raise RemoteError()
    else:
        if live:
            if item.pop("type", None) != "telemetry":
                raise RemoteError()
        else:
            item["observation_id"] = item.pop("event_id", None)
            context = item.pop("context", {})
            if not isinstance(context, dict) or set(context) - {"work_id", "session_id", "operation_id", "actor", "action"}:
                raise RemoteError()
            item.update(context)
        if not _text(item.get("observation_id")) or not _text(item.get("event_type")):
            raise RemoteError()
    return {"seq": seq, "payload": item}
