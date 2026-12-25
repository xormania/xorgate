"""Operate a single Xorgate project from its local Docker host."""
import argparse
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

from .control import Session, console, prepare
from .transport import RemoteError


def uuid(value):
    return str(UUID(value))


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=uuid, help="Registered Xorgate project UUID")
    parser.add_argument("--id", type=uuid, help="Select a particular orchestration or allocate its ID before launch")
    operations = parser.add_subparsers(dest="operation", required=True)
    config = operations.add_parser("prepare", help="Bind a trusted configuration to a local Git checkout")
    config.add_argument("workspace", type=Path)
    config.add_argument("image")
    config.add_argument("setup", type=Path)
    for name in ("launch", "replace", "status", "session", "organization", "inbox", "sync", "watch", "termination"):
        operations.add_parser(name)
    for name in ("work", "assign", "start", "send", "stop", "route", "terminate"):
        command = operations.add_parser(name, help="Submit JSON from stdin")
        command.add_argument("--key", type=uuid, required=True, help="Caller UUID, reused for retries")
        command.add_argument("--origin", type=Path, help="Private JSON with human, representative, interface and conversation")
    operations.add_parser("inspect").add_argument("work_id")
    operations.add_parser("request").add_argument("key", type=uuid)
    operations.add_parser("remove").add_argument("--force", action="store_true", help="Record forced removal even without confirmation")
    history = operations.add_parser("history")
    history.add_argument("stream", choices=["events", "telemetry"])
    history.add_argument("--after", type=int, default=0)
    history.add_argument("--limit", type=int, default=25)
    return parser.parse_args()


def dispatch(args, root):
    project, op = args.project, args.operation
    if op == "prepare":
        location = root / (args.id or str(uuid4()))
        location.mkdir(mode=0o700, parents=True)
        print("Orchestration " + location.name, file=sys.stderr)
        return prepare(location, project, args.workspace.resolve(strict=True), args.image,
                       json.loads(args.setup.read_text()), os.environ["XORGATE_XO_PUBLISHER"],
                       os.environ["XORGATE_XO_SUBSCRIBER"])
    identity = args.id
    if not identity:
        binding = console("xorgate:xorchestrate", "status", project)["binding"]
        if not binding:
            raise RuntimeError("Prepare a session first")
        identity = uuid(binding["orchestration_id"])
    directory = root / identity
    if op == "history":
        return console("xorgate:xorchestrate", "history", project, body={
            "orchestration_id": identity, "stream": args.stream, "after": args.after, "limit": args.limit})
    if op == "watch":
        session = Session(directory, project)
        if session.snapshot["termination"] or session.snapshot["removed"]:
            raise RuntimeError("Session closed")
        for update in session.watch():
            print(json.dumps(update), flush=True)
        return None

    # Serialize local lifecycle changes and durable requests. Feed storage has its own DB row lock.
    with (directory / "control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        session = Session(directory, project)
        if op == "request":
            return json.loads((directory / (args.key + ".json")).read_text())
        if op == "session":
            return session.snapshot
        if op == "remove":
            return session.remove(args.force)
        if op == "termination" and (session.snapshot["termination"] or session.snapshot["interruption"]):
            return session.termination()
        status = session.connect(launch=op == "launch", replace=op == "replace")
        if op in ("launch", "replace", "status"):
            return status
        if op == "termination":
            return session.termination()
        if op == "sync":
            return session.sync()
        if op == "organization":
            report = session.worker.call(op, {})
            session.store("organization", report=report)
            return report
        if op in ("inspect", "inbox"):
            return session.worker.call(op, {"work_id": args.work_id} if op == "inspect" else {})
        data = sys.stdin.buffer.read(1048577)
        if len(data) > 1048576:
            raise ValueError("Command exceeds 1 MiB")
        body = json.loads(data)
        origin = json.loads(args.origin.read_text()) if args.origin else None
        if not isinstance(body, dict) or (origin is not None and not isinstance(origin, dict)):
            raise ValueError("Use JSON objects")
        return session.submit(op, body, args.key, status, origin)


if __name__ == "__main__":
    os.umask(0o077)
    state = os.environ.get("XORGATE_XO_HOME", "~/.local/state/xorgate")
    try:
        print(json.dumps(dispatch(arguments(), Path(state).expanduser().resolve()), allow_nan=False))
    except (RemoteError, RuntimeError) as error:
        sys.exit(str(error))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError, RecursionError):
        sys.exit("Invalid input or inaccessible session resources. Check the JSON, credentials, checkout and Docker host.")
