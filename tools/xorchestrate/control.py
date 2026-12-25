"""One project binding. The host owns Docker and credentials, Symfony holds project history."""

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from uuid import UUID, uuid4

from . import docker
from .transport import RemoteError, Worker, normalize, subscribe


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def save(path, value):
    # Persist intent before sending. A lost reply must never turn into a fresh submission.
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as out:
        json.dump(value, out, allow_nan=False)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(path)


def console(*args, body=None):
    run = subprocess.run(["docker", "compose", "exec", "-T", "php", "php", "bin/console", *args],
                         cwd=Path(__file__).resolve().parents[2], input=json.dumps(body or {}, ensure_ascii=False),
                         text=True, capture_output=True, timeout=60)
    if run.returncode:
        try:
            code = json.loads(run.stdout)["error"]["code"]
        except (ValueError, TypeError, KeyError):
            code = "unavailable"
        raise RuntimeError(f"Xorgate registry request failed ({code})")
    return json.loads(run.stdout)


def prepare(directory, project, workspace, image, template, publisher, subscriber):
    """Prepare locally before admitting a single binding. No Docker workloads are started here."""
    current = console("xorgate:project:get", project)
    revision = subprocess.run(["git", "-C", str(workspace), "rev-parse", "--verify", "HEAD^{commit}"],
                              capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    identity = directory.name
    agents = template["agents"]
    desired = {"actors": [a["actor_id"] for a in agents], "lead": template["lead"],
               "roles": {a["actor_id"]: a.get("roles", []) for a in agents},
               "relationships": [{k: edge[k] for k in ("source", "target", "relationship")}
                                 for edge in template.get("relationships", [])]}
    if (desired["lead"] not in desired["actors"] or template["actor"] in desired["actors"]
            or any(a["driver"] not in template["runtime"]["sessions"] for a in agents)):
        raise ValueError("Invalid controller, lead or driver")
    docker.provision(directory, identity, workspace, image, template, publisher, subscriber)
    request = {"request_id": str(uuid4()), "orchestration_id": identity, "revision": revision,
               "expected_version": current["version"], "desired": desired,
               "setup_sha256": hashlib.sha256((directory / "setup.json").read_bytes()).hexdigest()}
    save(directory / "binding.json", {"project": project, "request": request})
    return console("xorgate:xorchestrate", "prepare", project, body=request)


class Session:
    def __init__(self, directory, project):
        self.directory, self.project = directory, project
        self.identity = str(UUID(directory.name))
        binding = json.loads((directory / "binding.json").read_text())
        if binding["project"] != project or binding["request"]["orchestration_id"] != self.identity:
            raise ValueError("Wrong project or orchestration")
        self.snapshot = self.store("session")
        raw = (directory / "setup.json").read_bytes()
        self.setup = json.loads(raw)
        if (self.setup["orchestration_id"] != self.identity
                or self.snapshot["setup_sha256"] != hashlib.sha256(raw).hexdigest()):
            raise ValueError("Session setup does not match the project binding")
        self.secrets = json.loads((directory / "secrets.json").read_text())
        self.worker = None

    def store(self, action, **data):
        return console("xorgate:xorchestrate", action, self.project, body={"orchestration_id": self.identity, **data})

    def connect(self, *, launch=False, replace=False):
        if self.snapshot["removed"]:
            raise RuntimeError("This session has been removed")
        adapter = docker.replace if replace else docker.start if launch else docker.endpoint
        try:
            url = adapter(self.directory)
        except RuntimeError:
            if not self.snapshot["termination"]:
                self.store("observe", report={"orchestration_id": self.identity, "state": "unreachable"})
            raise
        self.worker = Worker(url, self.secrets["token"], self.identity)
        for attempt in range(31 if launch or replace else 1):
            try:
                status = self.worker.call("status", {})
                if not self.snapshot["termination"]:
                    self.store("observe", report=status)
                return status
            except RemoteError as error:
                if not (launch or replace) or error.status or attempt == 30:
                    if not self.snapshot["termination"]:
                        self.store("observe", report={"orchestration_id": self.identity, "state": "unreachable"})
                    raise
                time.sleep(1)

    def submit(self, operation, body, key, status, origin=None):
        """Caller retries with the same UUID. Keep routing context out of the worker's authority model."""
        if {"idempotency_key", "request_id"} & body.keys():
            raise ValueError("Supply the request UUID via --key")
        key = str(UUID(key))
        path = self.directory / (key + ".json")
        fingerprint = digest([operation, body, origin])
        if path.exists():
            previous = json.loads(path.read_text())
            if previous["digest"] != fingerprint:
                raise ValueError("Request key already used for different inputs")
            if "response" in previous:
                return previous["response"]
        else:
            previous = None
        closed = status.get("state") in ("draining", "terminated", "interrupted")
        if self.snapshot["termination"] and not closed:
            raise RuntimeError("Session has terminated")
        closing = self.directory / "termination.json"
        if closed:
            # Only the worker can guarantee a retry will replay a receipt or reject the request.
            if previous is None or self.snapshot["stale"] or status.get("accepting_work") is not False:
                raise RuntimeError("Project changed or worker closed admission")
        elif operation in ("work", "assign", "start", "route", "send") and (
                self.snapshot["stale"] or closing.exists() or status.get("accepting_work") is False
                or status.get("ready") is False):
            raise RuntimeError("Project changed or worker closed admission")
        if operation == "terminate":
            if "deadline" not in body or set(body) - {"deadline", "reason"} or not all(isinstance(v, str) and v for v in body.values()):
                raise ValueError("Termination requires a deadline and permits an optional reason")
            if "terminate" not in status["operations"] and not previous:
                raise RuntimeError("Worker has no controlled termination operation")
            if closing.exists() and json.loads(closing.read_text())["key"] != key:
                raise RuntimeError("Termination already requested")
            save(closing, {"key": key, "body": body})
        entry = {"digest": fingerprint, "operation": operation, "origin": origin}
        save(path, entry)
        try:
            reply = self.worker.call(operation, {**body, "request_id": key})
            if reply.get("request_id") != key:
                raise RemoteError()
        except RemoteError as error:
            # The worker replays a committed drain before checking its deadline.
            # An expired retry with 400 therefore never committed. A lost reply remains ambiguous.
            if operation == "terminate" and (error.status == 400 or (
                    not previous and error.status in (401, 403, 404, 422))):
                closing.unlink(missing_ok=True)
            raise
        save(path, {**entry, "response": reply})
        return reply

    def sync(self, target=None):
        """Advance only committed HTTP pages. A live update cannot prove a gap has been filled."""
        positions = self.store("session")["positions"]
        for stream in ("events", "telemetry"):
            after = positions[stream]
            for _ in range(100):
                if target and after >= target[stream]:
                    break
                page = self.worker.call(stream, {"after": after, "limit": 100})
                rows = [normalize(self.identity, stream, item) for item in page["events"]]
                if stream == "events":
                    next_after = rows[-1]["seq"] if rows else after
                else:
                    next_after = page["next_after"]
                if type(next_after) is not int or next_after < after or (rows and next_after == after):
                    raise RemoteError()
                if not rows and next_after == after:
                    break
                positions = self.store("ingest", stream=stream, rows=rows, after=after, next=next_after)
                after = positions[stream]
                if not target and ((stream == "events" and len(rows) < 100) or page.get("complete") is True):
                    break
            if target and after < target[stream]:
                raise RuntimeError("Final history is pending. Retry termination inspection")
        return positions

    def watch(self):
        hub = self.setup["mercure"]

        def catch_up():
            # A replacement may have a different loopback port. Re-resolve the owned container.
            self.snapshot = self.store("session")
            if self.snapshot["termination"] or self.snapshot["removed"]:
                raise RuntimeError("Session closed")
            self.connect()
            self.sync()

        while True:
            try:
                for update in subscribe(hub["hub"], hub["topic"], self.secrets["subscriber"], self.identity,
                                        on_open=catch_up):
                    stream = "telemetry" if update["type"] == "telemetry" else "events"
                    row = normalize(self.identity, stream, update, live=True)
                    self.store("ingest", stream=stream, rows=[row], after=None, next=None)
                    yield {"stream": stream, **row}
            except RemoteError as error:
                if error.status and error.status < 500:
                    raise
                catch_up()
            time.sleep(2)

    def termination(self):
        if self.snapshot["termination"] or self.snapshot.get("interruption"):
            return self.snapshot["termination"] or self.snapshot["interruption"]
        report = self.worker.call("termination", {})
        closing = self.directory / "termination.json"
        if (report.get("orchestration_id") != self.identity
                or closing.exists() and report.get("request_id") != json.loads(closing.read_text())["key"]):
            raise RemoteError()
        if report.get("state") == "interrupted" and report.get("outcome") == "unconfirmed":
            self.store("interruption", report=report)
        if report.get("state") == "terminated" and report.get("outcome") == "confirmed":
            target = report["durable_positions"]
            if any(type(target[k]) is not int or target[k] < 0 for k in ("events", "telemetry")):
                raise RemoteError()
            self.sync(target)
            self.store("receipt", report=report)
            self.snapshot["termination"] = report
        return report

    def remove(self, force):
        if self.snapshot["removed"]:
            raise RuntimeError("Session already removed")
        if not force and not self.snapshot["termination"]:
            raise RuntimeError("Missing confirmed termination and final history. Use explicit force for an interruption")
        docker.remove(self.directory, force=force)
        return self.store("removed", force=force)
