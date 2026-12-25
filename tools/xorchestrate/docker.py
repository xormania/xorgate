"""Local Docker adapter. The operator owns the checkout, deployment files and Docker CLI."""

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
from urllib.parse import urlsplit
from uuid import UUID


LABEL = "io.xormania.xorgate.binding"


def _write(path: Path, data: dict) -> None:
    with open(path, "x", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        json.dump(data, file, allow_nan=False, sort_keys=True)


def _mounts(directory: Path, workspace: Path) -> None:
    for path in (directory, workspace):
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir() or "," in str(path):
            raise ValueError("Use real absolute directories without commas for Docker mounts.")
    if workspace in directory.parents or directory in workspace.parents or workspace == directory:
        raise ValueError("Keep session data outside the checkout.")
    if directory.stat().st_mode & 0o077:
        raise ValueError("Session directory must be private (0700).")


def _agent_env(drivers: dict) -> list[str]:
    names = os.environ.get("XORGATE_XO_AGENT_ENV", "")
    allowed = {name for driver in drivers.values() for name in driver.get("options", {}).get("pass_env", [])}
    if any(name.startswith("XORCHESTRATE_") for name in allowed):
        raise ValueError("Do not expose deployment credentials to a harness.")
    if not names:
        return []
    for name in names.split(","):
        if (not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name) or name not in allowed
                or name.startswith(("XORCHESTRATE_", "XORGATE_", "POSTGRES_"))):
            raise ValueError("Provider variables must be explicitly named in driver pass_env.")
    return names.split(",")


def provision(directory: Path, orchestration_id: str, workspace: Path, image: str,
              template: dict, publisher: str, subscriber: str) -> None:
    """Freeze trusted configuration before launching anything. Never mount the private directory."""
    _mounts(directory, workspace)
    if str(UUID(orchestration_id)) != orchestration_id or not image or image.startswith("-"):
        raise ValueError("Invalid orchestration ID or worker image.")
    if (publisher == subscriber or any(not v or not v.isascii() or not v.isprintable() or " " in v
                                        for v in (publisher, subscriber))):
        raise ValueError("Supply distinct Mercure publisher and subscriber credentials.")
    hub, topic = template["mercure"]["hub"], template["mercure"]["topic"]
    url = urlsplit(hub)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.fragment or url.query
            or not hub.isascii() or not hub.isprintable() or " " in hub or "\\" in hub):
        raise ValueError("A trusted HTTPS Mercure hub is required.")
    old = template.get("orchestration_id")
    if "{orchestration_id}" in topic:
        topic = topic.replace("{orchestration_id}", orchestration_id)
    elif old and topic.endswith("/" + old):
        topic = topic[:-len(old)] + orchestration_id
    if orchestration_id not in topic or urlsplit(topic).scheme != "https":
        raise ValueError("Use a private HTTPS topic containing {orchestration_id}.")
    if type(template.get("setup_version", 1)) is not int or template.get("setup_version", 1) != 1:
        raise ValueError("Unsupported Xorchestrate setup version.")
    runtime = {**template["runtime"], "store": {"adapter": "postgres"}}
    setup = {**template, "setup_version": 1, "orchestration_id": orchestration_id, "runtime": runtime,
             "http": {"host": "0.0.0.0", "port": 8080}, "mercure": {"hub": hub, "topic": topic}}
    binding = {"id": orchestration_id, "label": secrets.token_hex(16), "image": image,
               "workspace": str(workspace), "env": _agent_env(runtime["sessions"])}
    _write(directory / "setup.json", setup)
    _write(directory / "secrets.json", {"token": secrets.token_urlsafe(32), "password": secrets.token_urlsafe(32),
                                        "publisher": publisher, "subscriber": subscriber})
    binding["setup_sha256"] = hashlib.sha256((directory / "setup.json").read_bytes()).hexdigest()
    _write(directory / "docker.json", binding)


def _docker(*args: str, env=None) -> str:
    # Pass only variable names on argv. Docker inspect and diagnostics can include credentials.
    try:
        result = subprocess.run(["docker", *args], env={**os.environ, **(env or {})},
                                capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Docker {args[0]} timed out.") from None
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed. Check the local daemon and session resources.")
    return result.stdout.strip()


def _binding(directory: Path) -> tuple[str, dict]:
    record = json.loads((directory / "docker.json").read_text())
    name = "xg-" + UUID(record["id"]).hex
    if hashlib.sha256((directory / "setup.json").read_bytes()).hexdigest() != record["setup_sha256"]:
        raise RuntimeError("The original setup document has changed.")
    return name, record


def _owned(kind: str, name: str, label: str) -> str | None:
    """Fail closed on daemon errors or foreign resources. Act on inspected container IDs."""
    containers = kind == "container"
    names = _docker(kind, "ls", *(["--all"] if containers else []),
                    "--filter", f"name={name}", "--format", "{{.Names}}" if containers else "{{.Name}}")
    if name not in names.splitlines():
        return None
    labels = ".Config.Labels" if containers else ".Labels"
    fmt = '{{ index ' + labels + ' "' + LABEL + '" }}'
    if containers:
        fmt += " {{.Id}}"
    actual, _, identifier = _docker(kind, "inspect", "--format", fmt, name).partition(" ")
    if actual != label:
        raise RuntimeError(f"Refusing to use a foreign Docker {kind}.")
    return identifier if containers else name


def _running(identifier: str) -> bool:
    return _docker("container", "inspect", "--format", "{{.State.Running}}", identifier) == "true"


def start(directory: Path) -> str:
    """Start or recover the same orchestration, preserving its PostgreSQL store and setup."""
    name, binding = _binding(directory)
    _mounts(directory, Path(binding["workspace"]))
    creds = json.loads((directory / "secrets.json").read_text())
    label = binding["label"]
    tag = f"{LABEL}={label}"
    db, volume = name + "-db", name + "-data"
    worker = _owned("container", name, label)
    postgres = _owned("container", db, label)
    if not _owned("volume", volume, label):
        if postgres or worker or (directory / "initialized").exists():
            raise RuntimeError("Missing Xorchestrate data volume. Restore it before recovery.")
        _docker("volume", "create", "--label", tag, volume)
        if not _owned("volume", volume, label):
            raise RuntimeError("Data volume creation failed.")
    (directory / "initialized").touch()
    if not _owned("network", name, label):
        _docker("network", "create", "--label", tag, name)
    shared = ["--detach", "--label", tag, "--network", name]
    if not postgres:
        postgres = _docker("run", *shared, "--name", db, "--env", "POSTGRES_PASSWORD",
                           "--mount", f"type=volume,src={volume},dst=/var/lib/postgresql/data",
                           "postgres:17-trixie", env={"POSTGRES_PASSWORD": creds["password"]})
    elif not _running(postgres):
        _docker("start", postgres)

    # TCP readiness avoids the temporary initialization server, which only accepts Unix sockets.
    for _ in range(60):
        try:
            _docker("exec", postgres, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
            break
        except RuntimeError:
            time.sleep(0.5)
    else:
        raise RuntimeError("PostgreSQL did not become ready.")

    if worker:
        if not _running(worker):
            _docker("start", worker)
    else:
        if any(not os.environ.get(key) for key in binding["env"]):
            raise RuntimeError("A configured provider credential is missing.")
        env = {"XORCHESTRATE_HTTP_TOKEN": creds["token"], "XORCHESTRATE_MERCURE_TOKEN": creds["publisher"],
               "XORCHESTRATE_POSTGRES_DSN": f"postgresql://postgres:{creds['password']}@{db}/postgres"}
        _docker("run", *shared, "--name", name, "--init", "--pull=never", "--publish", "127.0.0.1::8080",
                "--user", f"{os.getuid()}:{os.getgid()}", "--security-opt", "no-new-privileges",
                "--cap-drop", "ALL", "--workdir", "/workspace",
                "--mount", f"type=bind,src={binding['workspace']},dst=/workspace",
                "--mount", f"type=bind,src={directory}/setup.json,dst=/run/xo/setup.json,readonly",
                *(arg for key in [*env, *binding["env"]] for arg in ("--env", key)),
                "--entrypoint", "xo", binding["image"], "worker", "--setup", "/run/xo/setup.json", env=env)
    return endpoint(directory)


def endpoint(directory: Path) -> str:
    name, binding = _binding(directory)
    worker = _owned("container", name, binding["label"])
    if not worker or not _running(worker):
        raise RuntimeError("The Xorchestrate container is not running.")
    address = _docker("port", worker, "8080/tcp")
    if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", address):
        raise RuntimeError("Expected one loopback worker port.")
    return "http://" + address


def remove(directory: Path, *, force: bool = False) -> None:
    """Caller records the termination outcome. Keep the network, database and checkout for recovery."""
    name, binding = _binding(directory)
    worker = _owned("container", name, binding["label"])
    postgres = _owned("container", name + "-db", binding["label"])
    if worker:
        if not force and _running(worker):
            _docker("stop", worker)
        _docker("rm", *(["--force"] if force else []), worker)
    if postgres and _running(postgres):
        _docker("stop", postgres)


def replace(directory: Path) -> str:
    """Replace an exited worker. A running worker requires an explicit lifecycle decision."""
    name, binding = _binding(directory)
    worker = _owned("container", name, binding["label"])
    if worker:
        if _running(worker):
            raise RuntimeError("Cannot replace a running worker.")
        _docker("rm", worker)
    return start(directory)
