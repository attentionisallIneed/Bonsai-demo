# v0.1 security correction for Mac retest

Scope: isolated backend only. No Mac UI files, production listeners, real 3060,
GPU workloads or production databases are modified.

## Corrected server behavior

- A new video intent is validated under the same lock as its durable insert.
  Unknown mode/count/dependency => 503 DEPENDENCY_UNKNOWN.
  Expired, malformed or future node observation => 503 STATE_STALE.
  A transition in progress or unavailable inference admission also rejects.
  Game mode rejects with 503 MODE_NOT_ACCEPTING_VIDEO.
  Rejection does not insert a job or idempotency record, spawn work or advance
  state_version. Workers recheck the same gate before starting accepted work.
- First look up the authenticated principal's existing idempotency record.
  Same principal/path/key/body returns the original job regardless of current
  readiness. Same principal/key but changed body returns 409, even during
  unknown/stale/restart state. No resubmission or second row is created.
- Owners and idempotency identities are durable. Keys are structured tuples
  [principal, path, idempotency_key], not delimiter concatenations.
- GET and cancel check ownership before exposing state or consulting a replay.
  Foreign resources return 404 NOT_FOUND, indistinguishable from missing IDs.
  A foreign user's same key is a separate intent, not a lookup into the first
  user's records; it can create its own new job only when admission permits.
- Queue summaries are scoped to the authenticated principal. Job responses do
  not expose the internal owner field. There is no list-all or cross-owner
  operator bypass. control/read-write and video/read-write scopes are explicit.
- Caller-supplied X-Principal, X-User-ID, query parameters and JSON fields do
  not determine identity. Authentication is server-configured. Secrets are not
  logged or persisted as principals. Unknown credentials remain 401.

## Required integration/runtime.py wiring change (Mac-owned composition)

UI HTTP request bodies and endpoint paths are unchanged. Do not modify the UI
to send a principal. The old implicit single-principal factory is deliberately
rejected instead of guessing a token's owner:

    from scripts.qwen4_gateway.candidate_v01 import control_app, Principal

    owner_a = Principal("stable-test-user-a")
    owner_b = Principal("stable-test-user-b")

    # Single upstream session per existing integration listener:
    app_a = control_app(control, token_a, principal=owner_a)
    app_b = control_app(control, token_b, principal=owner_b)

    # Or a single listener with a trusted server-side credential/session registry:
    app = control_app(control, credentials={
        token_a: owner_a,
        refreshed_token_a: owner_a,
        token_b: owner_b,
    })

These names are stable logical identities chosen by the authentication/session
layer, not token hashes or values supplied by the browser. Re-login/refresh for
the same user maps to owner_a. A second valid test identity must map to owner_b.
Do not give an unrelated user the same principal. Credential rotation can rebuild
the app with a new server registry, preserving principal names and the database.
Credentials are transient server inputs; the control library is not an IdP.

Principal default scopes are control:read, control:write, video:read, video:write.
Use explicit smaller scopes for restricted clients, e.g.
Principal("stable-test-user-a", frozenset({"video:read"})).
No scope enables cross-owner task access.

Internal trusted Python calls retain local-controller as their default principal.
HTTP paths always pass the authenticated principal explicitly; they never use
that internal default.

## Existing schema-1 SQLite receipt migration

Use a COPY of the isolated acceptance database for this retest. The store remains
one SQLite state row containing job records; "one task" means len(state.jobs)=1,
not the number of SQLite state rows.

When provenance identifies the original single test user, configure the owner
once at trusted startup:

    control = Control(database, runtime, legacy_principal="stable-test-user-a")

Schema 2 preserves original job IDs, payloads, states, artifacts, receipt IDs and
idempotency digests. Legacy keys are moved into that principal's namespace.
The binding is persisted and cannot be reassigned to a different principal on
later startup. Subsequent restarts need no legacy_principal argument.

If provenance is unknown, omit legacy_principal. Legacy jobs and key records are
preserved but quarantined (no owner, no access, no execution). A first login
cannot claim them. A later explicit trusted startup binding can resolve the
quarantined records. Do not infer ownership from the first request, token, or
client-supplied owner field. No migration/claim HTTP endpoint is provided.

Startup still closes admission, marks actual_mode unknown and preserves uncertain
in-flight state. This does not hide accepted owner receipts. A formerly running
job still follows the existing SUBMISSION_OUTCOME_UNKNOWN recovery behavior and
is not resubmitted. Tests cover preserved queued and succeeded legacy records.

## Evidence and reproduction

    python -B -m unittest discover -s tests -p test_video_security_v01.py -v
    python -B -m unittest discover -s tests -p test_control_v01.py -v
    python -B -m unittest discover -s tests -p test_qwen4_gateway.py -v
    python -B tests/probe_mock_v01.py

The focused suite uses real ephemeral loopback HTTP, independently authenticated
listeners, rotated credentials, the same SQLite file across restart, and separate
read-only SQLite connections to compare state before/after rejection.
Migration fixtures reproduce the original schema-1 format; the Mac's archived
SQLite/browser acceptance suite has NOT been run on this Windows task.

Mac retest remains required: replace only backend files from the new package,
update its owned runtime authentication wiring as above, verify source manifests,
and rerun all 16 real-browser combinations. Preserve initial receipt-loss IDs
and assert exactly one job after owner replay/refresh/restart; unknown/stale
first submissions must leave job count unchanged; second valid identity must
receive 404 on owner GET/cancel and never receive the owner's job_id by replay.
Do not mark three-device or production acceptance based on these mock tests.
