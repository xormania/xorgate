# Run a project with Xorchestrate

Xorgate owns the project, the desired team, the container and retention. Xorchestrate owns execution and the actual team. One project can have one current orchestration. Its UUID survives replacement of an exited worker. Agent conversations each have their own `session.id`. Stopping one conversation can leave its work open.

The host operator runs the Python 3.11+ command from the Xorgate checkout on Linux or WSL. Docker access and configuration stay outside the web application. The Symfony Console bridge writes through the same project services the dashboard and MCP read. No web request waits for a worker, launches a command or receives a deployment credential.

## Before launch

1. Start Xorgate with [the normal setup](../README.md#start-the-development-application). Register a project at `/projects` and copy its UUID. Choose a dedicated local Git clone with a commit checked out. The operator selects the checkout. A registered URL is editable metadata and does not establish its identity.
2. [Prepare the worker image](xorchestrate-docker.md) with the project's dependencies and agent executable. Review the [setup template](xorchestrate.example.json), copy it outside the workspace, and substitute the real hub, topic and driver. The document can select executable commands. Shared and per-agent context and instructions are sent on the first turn. Configure permissions separately.
3. Choose an orchestration UUID in advance if needed for topic-specific JWTs. Export distinct `XORGATE_XO_PUBLISHER` and `XORGATE_XO_SUBSCRIBER` tokens in the operator environment. The HTTPS Mercure hub is supplied by the deployment. Use a private topic with the literal placeholder `{orchestration_id}`.

```bash
project=YOUR_REGISTERED_PROJECT_UUID
session=$(python3 -c 'import uuid; print(uuid.uuid4())')
# Issue the topic credentials for this session before preparing it.
python3 -m tools.xorchestrate "$project" --id "$session" prepare \
  /absolute/path/to/checkout YOUR_LOCAL_IMAGE /private/path/setup.json
python3 -m tools.xorchestrate "$project" launch
python3 -m tools.xorchestrate "$project" status
```

Preparation records the current project version, Git HEAD, desired organization and digest of the generated setup. HEAD describes the checkout at preparation. It does not attest to uncommitted files or establish a tested revision. An edit to project metadata marks the binding stale and blocks new assignments and messages. Inspection, recovery and shutdown remain available.

Host state defaults to `~/.local/state/xorgate/<orchestration_id>`. Set `XORGATE_XO_HOME` consistently to relocate it. Keep it outside both checkouts, private and backed up. It contains sensitive setup, credentials, Docker resource ownership, request digests and responses. The application DB holds project bindings, selected private history, worker observations and final receipts. Protect both locations. Raw history and organization are operator-only.

## Submit work and communicate

Xorgate sends the caller UUID as `request_id` and checks that it is echoed by the worker. Use a new UUID for each mutation. Keep the UUID and original JSON until the result is known. Pass command JSON on stdin. Only the private host journal receives optional `--origin /path/to/context.json` with human, representative, conversation and interface references. The worker currently authenticates the single controller. These references confer no authority.

```bash
key=$(python3 -c 'import uuid; print(uuid.uuid4())')
echo '{"goal":"Review the change","inputs":{"revision":"abc123"}}' |
  python3 -m tools.xorchestrate "$project" work --key "$key"
python3 -m tools.xorchestrate "$project" request "$key"
```

Use the returned work and conversation IDs below. Command names map to the [worker API](https://github.com/minspec/xorchestrate/blob/cb3f47921a3d70c3012ba2eda30dadf805b97466/docs/managed-worker.md).

| Host command after the project UUID | Input or behavior |
| --- | --- |
| `assign --key UUID` | `{"work_id":"W","actor_id":"primary","role":"lead"}` |
| `start --key UUID` | `{"work_id":"W"}` starts the lead. Optional `actor_id` selects a configured agent. |
| `send --key UUID` | `{"session_id":"S","message":{"text":"Check rollback."}}` addresses one conversation. |
| `route --key UUID` | `{"work_id":"W","thread_id":"review","destination":{"actor":"primary"},"body":"Report findings."}` queues a routed message. |
| `stop --key UUID` | `{"session_id":"S"}` stops one conversation. |
| `inbox`, `inspect W` | Read the controller inbox or a work snapshot. |
| `organization`, `session` | Fetch the actual organization, or inspect the stored desired and observed state. No automatic reconciliation. |
| `watch`, `sync` | Subscribe to private updates with HTTP catch-up, or pull both feeds once. |
| `history telemetry --after 0 --limit 25` | Read private stored observations. Use `events` for the other stream. |

After a lost reply, repeat the command with the same UUID, JSON and origin before removing the worker. The local journal rejects changed inputs. On a current binding, a worker reporting `draining`, `terminated` or `interrupted` with admission closed can still return a committed receipt for a pending request. New work stays blocked. The receipt describes the original result. Use `organization` or `inspect` for current state.

The two durable HTTP checkpoints advance only after committing their pages. A live update is reconciled by orchestration, stream and sequence. Replay does not advance past missing HTTP history. A sync pass is bounded to 100 pages per stream. Run it again for a longer backlog. HTTP history can omit inbox message bodies. Use `inbox` for remaining unacknowledged messages.

## Recovery and shutdown

`launch` starts or reopens the current worker. `replace` recreates an exited worker with the same private setup, checkout, orchestration and database. After a replacement, run `sync` to catch up. Live child processes end with the container. Start a new conversation to continue their work. For a previous orchestration use `--id UUID` before the command.

The host targets [worker API v1 at cb3f479](https://github.com/minspec/xorchestrate/tree/cb3f47921a3d70c3012ba2eda30dadf805b97466). `GET /v1/status` reports identity, readiness, operations, configured agents, active agents and separate publication health. An unavailable hub can coexist with a ready worker. Earlier workers that cannot identify themselves through this endpoint are rejected.

For workers advertising `terminate`, send `{"deadline":"<future UTC timestamp>","reason":"assignment_complete"}` to `terminate --key UUID`. An accepted request closes local admission. Poll `termination` until confirmed. Reuse the original key and deadline after a lost response. After a crash during drain, replace the exited worker and inspect termination again. The worker reports an interrupted drain as unconfirmed. The operator can still synchronize retained evidence before forced removal.

A confirmed receipt must match the orchestration. Xorgate pulls both feeds through their reported positions before saving the receipt and allowing `remove`. Publication can still be pending. Review the receipt for unresolved work, evidence and telemetry completeness. An elapsed deadline leaves the operator in control of forced removal. Use `remove --force` deliberately. Forced removal records the decision separately from confirmation. Neither removal path deletes the checkout, database volume, private journal or project history.

## Verification

Run `python3 -m unittest discover -s tests/xorchestrate` for transport, deployment and lifecycle behavior. `bin/check` includes those checks and the migrated PostgreSQL integration suite. The existing registry smoke exercises the project page, CLI and MCP before and after restart.

For the joint live exercise, lose a keyed work response and repeat it, verify one work item, disconnect Mercure and request termination. After confirmation, restart the worker and verify the same durable receipt, recover both feeds and remove the worker. Separately, interrupt the worker during drain and verify that the replacement reports an unconfirmed interruption. Check the recorded outcome on the project page and through `xorgate_xorchestrate_status`.
