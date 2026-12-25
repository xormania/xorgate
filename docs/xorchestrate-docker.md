# Local workload image and storage

Use a local Docker daemon on Linux or WSL, a trusted image with `xo` on its PATH, and a dedicated checkout. The host adapter runs the workload as the operator’s UID and GID. The worker has write access to the checkout at `/workspace`. Use a worktree or separate clone without private host files. Keep Xorgate’s own application, credentials and session data outside that checkout. The image, startup document, harness and repository code share a trust boundary. Docker administrators can inspect container credentials.

## Example development image

For the [worker at 825727a](https://github.com/minspec/xorchestrate/tree/825727a98c59222efd9c85c70855f643bba03892), use the [matching xcontracts checkout](https://github.com/xormania/xcontracts/tree/6abe0e368b46f228edc69354b3bbe24413a00836). From Xorgate, with both source trees available locally, build the example with BuildKit.

```bash
docker build -f tools/xorchestrate/worker.Dockerfile \
  --build-context xcontracts=/absolute/path/to/xcontracts \
  -t xorgate-worker /absolute/path/to/xorchestrate
```

This is a base image for development. It resolves the Python package dependencies at build time. Derive a local image with the executable named in `runtime.sessions`, its dependencies and the project's toolchain. Supply the final image ID from `docker image inspect --format '{{.Id}}' YOUR_IMAGE` to keep replacements on that build. The adapter runs `xo worker --setup /run/xo/setup.json` from that image.

## Credentials and recovery

Use a private HTTPS Mercure hub reachable from both the host and Docker. The topic template can end in the sample orchestration ID or contain `{orchestration_id}`. Scope separate publisher and subscriber JWTs to this orchestration. The host retains the subscriber JWT. The worker receives the publisher JWT, HTTP credential and PostgreSQL connection through its environment.

For optional provider credentials, list each required variable in that driver’s `options.pass_env`. Export `XORGATE_XO_AGENT_ENV=MY_PROVIDER_KEY,OTHER_KEY` when preparing the session. Supply those variables in the operator's environment on launch and replacement. Names are retained locally. Keep values out of the startup document and Git.

The session has its own Docker network, PostgreSQL 17 database and named data volume. The database port is private. The worker HTTP port is published on a dynamically assigned IPv4 loopback port. The host checks resource ownership before operating on an existing container. Retain the default PostgreSQL telemetry setup for durable observations.

Replacing an exited worker keeps the database running. Removal stops the database and retains the database container, network, data volume, local session directory and checkout. Preserve these together for recovery. A missing initialized volume stops recovery to avoid silently opening an empty store. Artifacts written elsewhere inside the worker's writable layer disappear when Docker removes the worker. Store durable files on the checkout or another configured persistent backend.
