"""Isolated contract v0.1 core. No production process or network adapters."""
import asyncio
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid

PRIMARY = "qwen4-5070ti"
SECONDARY = "qwen4-3060"
MODES = {"inference", "video", "game"}
TERMINAL = {"succeeded", "failed", "cancelled"}


def utc():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def age_ms(value):
    return (datetime.now(timezone.utc) - datetime.fromisoformat(value.replace("Z", "+00:00"))).total_seconds() * 1000


class Refused(Exception):
    def __init__(self, code, status=503, message=None):
        super().__init__(message or code)
        self.code, self.status = code, status


class UnarmedRuntime:
    simulation = False
    """Intentional safety boundary: real hardware is not wired in this candidate."""
    async def prove_failover(self):
        raise Refused("LIVE_OPERATIONS_DISABLED")

    async def release(self, mode):
        raise Refused("LIVE_OPERATIONS_DISABLED")

    async def load(self, mode):
        raise Refused("LIVE_OPERATIONS_DISABLED")

    async def sleep(self):
        # Future adapter may call Basalt /sleep only after RAM+VRAM checks.
        raise Refused("LIVE_OPERATIONS_DISABLED")

    async def run_video(self, job):
        raise Refused("LIVE_OPERATIONS_DISABLED")


class Control:
    def __init__(self, database, runtime=None, ttl_ms=5000, drain_seconds=1):
        self.db = sqlite3.connect(str(database))
        self.db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
        row = self.db.execute("SELECT value FROM state WHERE id=1").fetchone()
        self.lock = asyncio.Lock()
        self.runtime = runtime or UnarmedRuntime()
        self.tasks = set()
        self.ttl_ms = ttl_ms
        self.drain_seconds = drain_seconds
        self.closed = False
        self.state = json.loads(row[0]) if row else {
            "state_version": 0, "desired_mode": "inference", "actual_mode": "unknown",
            "transition_state": "idle", "transition_step": None, "transition_id": None,
            "last_error": None, "nodes": {}, "requests": {}, "transitions": {}, "jobs": {}, "idempotency": {}
        }
        self.state["gateway_epoch"] = str(uuid.uuid4())
        self.state["actual_mode"] = "unknown"
        for node in (PRIMARY, SECONDARY):
            previous = self.state["nodes"].get(node, {})
            self.state["nodes"][node] = {
                "node": node, "ready": False, "accepting": False, "known": False,
                "node_instance_id": previous.get("node_instance_id"),
                "updated_at": utc(), "stale_after_ms": ttl_ms,
                "state_version": previous.get("state_version", 0) + 1,
            }
        for request in self.state["requests"].values():
            if request["state"] in ("active", "reserved"):
                request["state"] = "uncertain"
        for transition in self.state["transitions"].values():
            if transition["state"] not in TERMINAL:
                transition.update(state="failed", error="RESTART_RECONCILIATION_REQUIRED")
                self.state.update(transition_state="failed", last_error={
                    "source": "controller", "code": "RESTART_RECONCILIATION_REQUIRED", "retryable": True})
        for job in self.state["jobs"].values():
            if job["state"] == "running":
                # Never re-submit after a crash. Original job/receipt survives.
                job.update(state="failed", error="SUBMISSION_OUTCOME_UNKNOWN", progress=None)
        self._commit()

    def _commit(self):
        self.state["state_version"] += 1
        self.state["updated_at"] = utc()
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (1, ?)",
                            (json.dumps(self.state, separators=(",", ":")),))

    def _fresh(self, node):
        return node["ready"] and age_ms(node["updated_at"]) <= node["stale_after_ms"]

    def _counts(self, name):
        items = [r for r in self.state["requests"].values() if r["node"] == name]
        uncertain = sum(r["state"] == "uncertain" for r in items)
        known = self.state["nodes"][name]["known"] and uncertain == 0
        return {"known": known, "count": sum(r["state"] == "active" for r in items) if known else None,
                "uncertain": uncertain}

    def _node(self, name):
        if name not in self.state["nodes"]:
            raise Refused("UNKNOWN_NODE", 404)
        node = copy.deepcopy(self.state["nodes"][name])
        node["ready"] = self._fresh(node)
        node["accepting"] = bool(node["accepting"] and node["ready"] and self._counts(name)["known"])
        node["in_flight"] = self._counts(name)
        node["gateway_epoch"] = self.state["gateway_epoch"]
        node.pop("known")
        return node

    async def node_status(self, name):
        async with self.lock:
            return self._node(name)

    async def status(self):
        async with self.lock:
            primary = self._node(PRIMARY)
            return {**{k: copy.deepcopy(self.state[k]) for k in (
                "desired_mode", "actual_mode", "transition_state", "transition_step", "transition_id",
                "last_error", "updated_at", "state_version", "gateway_epoch")},
                "simulation": self.runtime.simulation,
                "ready": primary["ready"], "accepting": primary["accepting"],
                "in_flight": primary["in_flight"], "stale_after_ms": self.ttl_ms,
                "node_instance_id": primary["node_instance_id"],
                "queue": {"source": "living-controller", **{s: sum(j["state"] == s for j in self.state["jobs"].values())
                                                          for s in ("queued", "running")}},
                "nodes": [self._node(n) for n in (PRIMARY, SECONDARY)]}

    async def reconcile(self, name, *, instance, ready, idle, resolved_ids=(), actual_mode=None):
        """Adapter-only observation, not a client-writable HTTP route.
        Terminal request IDs must come from trusted node receipts, never from idle alone.
        """
        async with self.lock:
            node = self.state["nodes"][name]
            changed = node["node_instance_id"] not in (None, instance)
            for rid in resolved_ids:
                request = self.state["requests"].get(rid)
                if request and request["node"] == name and request["state"] == "uncertain":
                    request["state"] = "complete"
            uncertain = any(r["node"] == name and r["state"] == "uncertain"
                            for r in self.state["requests"].values())
            # A changed backend instance cannot establish what an old instance completed.
            node.update(node_instance_id=instance, ready=ready, known=bool(idle and not uncertain),
                        updated_at=utc(), stale_after_ms=self.ttl_ms, state_version=node["state_version"] + 1)
            if changed or not ready:
                node["accepting"] = False
            if actual_mode is not None and name == PRIMARY and actual_mode in MODES:
                self.state["actual_mode"] = actual_mode
            self._commit()

    def _idem(self, path, key, body):
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise Refused("IDEMPOTENCY_KEY_REQUIRED", 400)
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        identity = path + ":" + key  # one isolated control principal in v0.1
        saved = self.state["idempotency"].get(identity)
        if saved and saved["digest"] != digest:
            raise Refused("IDEMPOTENCY_CONFLICT", 409)
        return identity, digest, saved

    def _version(self, body, version):
        if body.get("state_version") != version:
            raise Refused("STATE_CONFLICT", 409)
        if body.get("gateway_epoch", self.state["gateway_epoch"]) != self.state["gateway_epoch"]:
            raise Refused("STATE_CONFLICT", 409)

    async def admission(self, name, body, key):
        async with self.lock:
            self._node(name)
            identity, digest, saved = self._idem("/nodes/" + name + "/admission", key, body)
            if saved:
                # Replay never reopens admission or reports a pre-restart snapshot.
                return self._node(name)
            node = self.state["nodes"][name]
            self._version(body, node["state_version"])
            desired = body.get("accepting")
            if type(desired) is not bool:
                raise Refused("INVALID_ACCEPTING", 400)
            if desired and (not self._fresh(node) or not self._counts(name)["known"]):
                raise Refused("DEPENDENCY_UNKNOWN")
            if desired and name == PRIMARY and (
                self.state["actual_mode"] != "inference" or self.state["transition_state"] == "running"
            ):
                raise Refused("MODE_CONFLICT", 409)
            node.update(accepting=desired, state_version=node["state_version"] + 1)
            node["transition_id"] = body.get("transition_id")
            result = self._node(name)
            self.state["idempotency"][identity] = dict(digest=digest, result=result)
            self._commit()
            return result

    async def reserve(self, name, request_id, expected_instance=None):
        async with self.lock:
            node = self._node(name)
            if expected_instance is not None and node["node_instance_id"] != expected_instance:
                raise Refused("STATE_CONFLICT", 409)
            if not node["ready"] or not node["in_flight"]["known"]:
                raise Refused("DEPENDENCY_UNKNOWN")
            if not node["accepting"]:
                raise Refused("NODE_NOT_ACCEPTING")
            if request_id in self.state["requests"]:
                raise Refused("REQUEST_ID_CONFLICT", 409)
            self.state["requests"][request_id] = dict(
                node=name, state="active", accepted_at=utc(), gateway_epoch=self.state["gateway_epoch"])
            self._commit()

    async def finish(self, request_id, definite, upstream_id=None, successful=False):
        async with self.lock:
            record = self.state["requests"][request_id]
            record.update(state="complete" if definite else "uncertain", completed_at=utc(),
                          upstream_request_id=upstream_id, successful=successful)
            if not definite:
                self.state["nodes"][record["node"]]["accepting"] = False
            self._commit()

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def transition(self, body, key):
        async with self.lock:
            identity, digest, saved = self._idem("/transitions", key, body)
            if saved:
                return copy.deepcopy(self.state["transitions"][saved["id"]])
            self._version(body, self.state["state_version"])
            desired = body.get("desired_mode")
            if desired not in MODES:
                raise Refused("INVALID_MODE", 400)
            if self.state["transition_state"] == "running":
                raise Refused("TRANSITION_IN_PROGRESS", 409)
            if self.state["actual_mode"] == "unknown":
                raise Refused("DEPENDENCY_UNKNOWN")
            if any(j["state"] == "running" for j in self.state["jobs"].values()):
                raise Refused("VIDEO_JOB_RUNNING", 409)
            tid = str(uuid.uuid4())
            record = dict(transition_id=tid, desired_mode=desired, state="running",
                          transition_step="preflight", error=None, updated_at=utc())
            self.state["transitions"][tid] = record
            self.state.update(desired_mode=desired, transition_id=tid, transition_state="running",
                              transition_step="preflight", last_error=None)
            self.state["idempotency"][identity] = dict(digest=digest, id=tid)
            self._commit()
        self._spawn(self._switch(tid))
        return copy.deepcopy(record)

    async def transition_status(self, tid):
        async with self.lock:
            if tid not in self.state["transitions"]:
                raise Refused("NOT_FOUND", 404)
            return copy.deepcopy(self.state["transitions"][tid])

    async def _step(self, tid, step):
        async with self.lock:
            self.state["transitions"][tid].update(transition_step=step, updated_at=utc())
            self.state["transition_step"] = step
            self._commit()

    async def _switch(self, tid):
        released = False
        previous_accepting = False
        try:
            async with self.lock:
                target = self.state["transitions"][tid]["desired_mode"]
                old = self.state["actual_mode"]
                primary = self.state["nodes"][PRIMARY]
                previous_accepting = primary["accepting"]
                if age_ms(primary["updated_at"]) > primary["stale_after_ms"] or (
                    old == "inference" and not self._fresh(primary)
                ):
                    raise Refused("DEPENDENCY_UNKNOWN")
                if target != "inference":
                    secondary = self._node(SECONDARY)
                    if not secondary["accepting"]:
                        raise Refused("FAILOVER_NOT_READY")
                if not self._counts(PRIMARY)["known"]:
                    raise Refused("STATE_UNKNOWN")
                primary.update(accepting=False, state_version=primary["state_version"] + 1)
                frozen_at = utc()
                self._commit()
            if target == old:
                raise Refused("ALREADY_IN_MODE", 409)
            if target != "inference":
                await self._step(tid, "verify_failover")
                rid = await self.runtime.prove_failover()
                async with self.lock:
                    proof = self.state["requests"].get(rid)
                    if not proof or proof["node"] != SECONDARY or proof["state"] != "complete" or not proof.get("successful") or proof["accepted_at"] < frozen_at:
                        raise Refused("FAILOVER_PROOF_MISSING")
            await self._step(tid, "draining")
            deadline = time.monotonic() + self.drain_seconds
            while True:
                async with self.lock:
                    count = self._counts(PRIMARY)
                    if not count["known"] or count["uncertain"]:
                        raise Refused("STATE_UNKNOWN")
                    if target != "inference" and not self._node(SECONDARY)["accepting"]:
                        raise Refused("FAILOVER_NOT_READY")
                    drained = count["count"] == 0
                if drained:
                    break
                if time.monotonic() >= deadline:
                    raise Refused("DRAIN_TIMEOUT", 504)
                await asyncio.sleep(0.01)
            await self._step(tid, "releasing")
            async with self.lock:
                self.state["actual_mode"] = "unknown"
                self._commit()
            # Once release begins, no rollback may silently reopen the old workload.
            released = True
            evidence = await self.runtime.release(old)
            if not all(evidence.get(k) is True for k in ("idle", "released", "vram_released")):
                raise Refused("RESOURCE_RELEASE_UNCONFIRMED")
            async with self.lock:
                if target != "inference" and not self._node(SECONDARY)["accepting"]:
                    raise Refused("FAILOVER_NOT_READY")
            await self._step(tid, "loading")
            loaded = await self.runtime.load(target)
            if loaded.get("mode") != target or loaded.get("ready") is not True:
                raise Refused("LOAD_UNCONFIRMED")
            if target == "inference" and loaded.get("inference_verified") is not True:
                raise Refused("INFERENCE_UNVERIFIED")
            async with self.lock:
                primary = self.state["nodes"][PRIMARY]
                primary.update(ready=target == "inference", accepting=target == "inference",
                               updated_at=utc(), state_version=primary["state_version"] + 1)
                self.state.update(actual_mode=target, transition_state="succeeded", transition_step="complete")
                self.state["transitions"][tid].update(state="succeeded", transition_step="complete", updated_at=utc())
                self._commit()
            if target == "video":
                self._spawn(self._video_worker())
        except Exception as exc:
            code = exc.code if isinstance(exc, Refused) else "TRANSITION_FAILED"
            async with self.lock:
                primary = self.state["nodes"][PRIMARY]
                if not released and self._fresh(primary) and self._counts(PRIMARY)["known"]:
                    primary["accepting"] = previous_accepting
                self.state.update(transition_state="failed", last_error={"source": "controller", "code": code, "retryable": True})
                self.state["transitions"][tid].update(state="failed", error=code, updated_at=utc())
                self._commit()

    async def video_submit(self, body, key):
        async with self.lock:
            identity, digest, saved = self._idem("/video-jobs", key, body)
            if saved:
                return copy.deepcopy(self.state["jobs"][saved["id"]])
            if set(body) != {"workflow_ref", "inputs_ref"} or not all(isinstance(v, str) and 0 < len(v) <= 256 for v in body.values()):
                raise Refused("INVALID_VIDEO_REQUEST", 400)
            jid = str(uuid.uuid4())
            job = dict(job_id=jid, state="queued", progress=None, artifact_ref=None, error=None,
                       updated_at=utc(), **body)
            self.state["jobs"][jid] = job
            self.state["idempotency"][identity] = dict(digest=digest, id=jid)
            self._commit()
            run = self.state["actual_mode"] == "video" and self.state["transition_state"] != "running"
        if run:
            self._spawn(self._video_worker())
        return copy.deepcopy(job)

    async def video_status(self, jid):
        async with self.lock:
            if jid not in self.state["jobs"]:
                raise Refused("NOT_FOUND", 404)
            return copy.deepcopy(self.state["jobs"][jid])

    async def video_cancel(self, jid, body, key):
        async with self.lock:
            identity, digest, saved = self._idem("/video-jobs/" + jid + "/cancel", key, body)
            if saved:
                return copy.deepcopy(self.state["jobs"][jid])
            job = self.state["jobs"].get(jid)
            if not job:
                raise Refused("NOT_FOUND", 404)
            if job["state"] == "running":
                # Existing H3 adapter has no proven graceful cancellation.
                raise Refused("SAFE_CANCELLATION_UNAVAILABLE", 409)
            if job["state"] == "queued":
                job.update(state="cancelled", updated_at=utc())
            self.state["idempotency"][identity] = dict(digest=digest, id=jid)
            self._commit()
            return copy.deepcopy(job)

    async def _video_worker(self):
        processed = False
        while True:
            async with self.lock:
                if self.state["actual_mode"] != "video" or self.state["transition_state"] == "running":
                    return
                if any(j["state"] == "running" for j in self.state["jobs"].values()):
                    return
                job = next((j for j in self.state["jobs"].values() if j["state"] == "queued"), None)
                if job is None:
                    restore = ({"desired_mode": "inference", "state_version": self.state["state_version"]}
                               if processed else None)
                    saved = None
                else:
                    job.update(state="running", updated_at=utc())
                    self._commit()
                    saved = copy.deepcopy(job)
            if saved is None:
                if restore:
                    try:
                        await self.transition(restore, "queue-complete-" + str(restore["state_version"]))
                    except Refused:
                        # A newer operator action wins; never force a stale transition.
                        pass
                return
            processed = True
            try:
                result = await self.runtime.run_video(saved)
                if not result.get("artifact_ref") or not result.get("receipt"):
                    raise Refused("VIDEO_RESULT_UNCONFIRMED")
                async with self.lock:
                    job.update(state="succeeded", artifact_ref=result["artifact_ref"],
                               receipt=result["receipt"], updated_at=utc())
                    self._commit()
            except Exception as exc:
                async with self.lock:
                    code = exc.code if isinstance(exc, Refused) else "VIDEO_OUTCOME_UNKNOWN"
                    job.update(state="failed", error=code, updated_at=utc())
                    self.state.update(actual_mode="unknown", last_error={
                        "source": "video", "code": code, "retryable": True})
                    self._commit()
                return  # Unknown work outcome cannot trigger a load or a second submission.

    async def close(self):
        self.closed = True
        for task in tuple(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.db.close()
