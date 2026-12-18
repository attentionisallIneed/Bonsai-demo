# Contract v0.1 isolated candidate

This is an executable isolated candidate, NOT a production release. Modes are
inference/video/game. All live hardware adapters are unarmed. No SSH deployment,
FRP changes, Windows task changes, public control routes, or physical 3060 probes
are included. Candidate upstream validation permits only disposable IPv4
loopback endpoints and rejects the known production ports.

## Baseline and ownership

- Clean llm-server baseline: 08b9e8de99674df2e1de76e92d3790d55a97c950.
- Candidate branch: codex/control-v01-isolated; isolated worktree qwen-control-v01.
- gateway.py, deploy.py, service, Windows launchers, original UI, and all
  scripts/qwen4_3060 files remain unchanged in this milestone.
- Mac owns UI. This package provides backend interfaces and fixtures only.
- Vendored H3 FIFO/submission/core come from committed AI-movie
  5d0df82a6cac4c59f486c352298824481cc2d437. Only submission.py's scheduler
  import changes. PROVENANCE.json records source hashes. Existing H3 recovery is
  exercised with injected in-memory transport; its default network helper is
  never called.
- Existing untracked Basalt launchers and private configs are not copied or committed.
- Public web baseline is delivered separately with its own file manifest. Its
  optional config.json and recommended-mcp directory are omitted. Do not treat
  this export as a complete rebuild of upstream Llama Chat.

## Running (aiohttp and filelock required)

From the candidate repository:

    python -B -m unittest discover -s tests -p test_control_v01.py -v
    python -B -m unittest discover -s tests -p test_qwen4_gateway.py -v
    python -B -m scripts.qwen4_gateway.run_mock_v01 --mock-only --seconds 60 --connection-file connection.json

The launcher binds four new ephemeral loopback ports, prints the two client
entrypoints, and exits after the configured interval. It uses an isolated
temporary SQLite state and temporary receipts. fixture-public and fixture-control
are public test constants, not production credentials. Never substitute a real
backend URL. No GPU library is imported, no actual video is rendered.

The public and management listeners are different. The management listener has
no CORS; the Mac UI should use its same-origin backend to proxy requests, keeping
the management credential server-side (or a transient test session in memory).
Do not persist a production management key in localStorage or embed it in a
public JS bundle. Public /control/* paths return 404.

## Contract

See contract-v0.1.fixture.json for a complete status example.

GET /control/v1/status
GET /control/v1/nodes/{node}/status
POST /control/v1/nodes/{node}/admission
POST /control/v1/transitions
GET /control/v1/transitions/{id}
POST /control/v1/video-jobs
GET /control/v1/video-jobs/{id}
POST /control/v1/video-jobs/{id}/cancel

All control requests require Authorization: Bearer <session>.
All POSTs require Idempotency-Key (1..128 chars).
Admission body: {"accepting":false,"state_version":<node version>,"transition_id":"..."}.
Transition body: {"desired_mode":"video","state_version":<top-level version>}.
Video body: {"workflow_ref":"fixture","inputs_ref":"fixture"}.
Cancel body: {}.
Admission and transition may additionally supply gateway_epoch.
Identical method/path/key/body returns the same resource without reapplying;
changed body under the same key returns 409. Stable server-authenticated principals scope idempotency and resource ownership.
See SECURITY-FIX-V01.md for explicit authentication wiring and schema-1 migration.

Control is authoritative for mode, transition and video job state. Gateway
registration is authoritative for accepting/in_flight. Node observations must
come from an adapter, never a client-writable status endpoint.
Node updated_at/stale_after_ms controls readiness freshness. Top-level updated_at
records state mutation, not a fresh hardware probe. Unknown in_flight count is null.
state_version changes on persisted mutations; read the current version immediately
before a compare-and-set operation.

Successful chat requests return X-Request-ID and X-Qwen-Node. The gateway sends
the former upstream as x-client-request-id and stores the returned upstream
X-Request-ID without storing payloads. Existing X-Qwen-Route and model aliases
continue to select nodes. The public /gateway/status response shape is unchanged.

Errors are {error:{type,code,message,retryable}} on control.
Public inference preserves type=gateway_error and numeric code, adding reason_code.
401 authentication; 400 malformed requests/missing idempotency key; 409 stale
version, key collision, busy transition or unsupported safe cancellation;
422 unknown/exceeded context budget or unsupported media; 503 unknown/not-ready/
not-accepting/unconfirmed release/load; 504 drain timeout.

## Safety and persistence

One asyncio lock serializes dispatch registration with admission changes. SQLite
commits happen before acknowledging a freeze or forwarding a reserved request.
No lock is held during network traffic. A reserved request remains in_flight
until the upstream response is fully consumed; interrupted or ambiguous work
becomes uncertain. Dispatched work is never replayed across nodes. All proxied
POST helper routes obey the same admission barrier.

Restart changes gateway_epoch, disables admission, marks interrupted requests
uncertain and actual_mode unknown. An idle observation alone does not clear
uncertain requests: adapter-provided terminal receipts are required. Running
video jobs become failed/SUBMISSION_OUTCOME_UNKNOWN with the same job_id and
receipt; they are not resubmitted. Queued jobs remain persisted but do not start
until mode reconciliation and an explicit mode transition.

Failover proof must be a successful newly completed secondary request after the
freeze, registered through this gateway. The mock runtime obtains this proof by
calling the real candidate HTTP endpoint. This is only simulated 3060 evidence.
The old stream drains naturally. Release failure never loads the next workload.
Before resource release a failed switch restores admission only if primary state
is still fresh and known. Once release begins, failures stay closed.
The mock release/load adapters are explicit boundaries, not verified OS operations.
An explicit game exit is required. Successful video queue completion transitions
back to inference; unknown video outcomes stop further work and require reconciliation.
Without observable video progress, progress is null.

The budget adapter receives the full payload after 3060 thinking adaptation. It
must prove the deployed template/tokenizer identity, node instance, full rendered
prompt count, actual context window and output/reasoning accounting. Missing
evidence or output bound rejects secondary routing. The only supplied counter is
clearly labeled mock and is not usable for real token capacity validation.

## Deferred production adapters / remaining blockers

No Windows process, Basalt sleep/wake, graceful cold-stop, H3 launch, GPU release,
or real 3060 adapter is enabled. Existing launchers are fail-open and remain
isolated from this candidate. Basalt sleep may preserve too much RAM; it must not
be used until RAM and VRAM budgets are verified. Windows psutil.terminate is not
evidence of graceful exit. Direct unmanaged callers and launcher bypasses require
a node-local admission barrier before deployment.

Production reconciliation needs trustworthy terminal receipts and instance IDs;
the legacy gateway cannot supply complete request evidence. Storage retention,
operator recovery of uncertain jobs, deployment rollback and service supervision
need production integration. Real tokenizer parity, actual generation,
streaming performance, video playability, GPU release, user-session logout and
three-device acceptance remain unverified.

## Offline packaging

bundle_candidate_v01.py exports an explicit allowlist with hashes, refuses to
overwrite an existing zip, and contains no deployment command. Do not invoke the
legacy deploy.py: it restarts the public gateway. No push or merge is authorized.

The isolated sleep_v01 adapter reuses the existing /metrics, /v1/status, /sleep and /wake contract. It rejects unproven RAM budgets, non-idle metrics and missing external-sleep/VRAM evidence. It accepts only injected simulated transport; /wake alone never proves inference readiness.

Source-checked Basalt detail: external_sleep/asleep/auto_load are read from /v1/status, not assumed to exist at the /metrics root. No real endpoint was called.

Security correction: new video intents fail closed on unknown/stale state; accepted receipts replay before readiness checks within their owner namespace. See SECURITY-FIX-V01.md. Control app construction now requires an explicit stable principal or server-side credentials mapping. Public inference gateway interfaces are unchanged.
