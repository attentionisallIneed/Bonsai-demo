"""HTTP regressions for Mac's three blockers. All identities/workloads are fixtures."""
import asyncio
import copy
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from aiohttp.test_utils import TestServer
import test_control_v01 as baseline
from scripts.qwen4_gateway.control_v01 import Control, PRIMARY, Refused
from scripts.qwen4_gateway.candidate_v01 import control_app, Principal


class VideoSecurityHTTP(unittest.IsolatedAsyncioTestCase):
    manage = baseline.CandidateHTTP.manage
    chat = baseline.CandidateHTTP.chat

    async def asyncSetUp(self):
        await baseline.CandidateHTTP.asyncSetUp(self)
        self.rotated = TestServer(control_app(self.control, "fixture-rotated", principal="fixture-owner"), host="127.0.0.1")
        self.other = TestServer(control_app(self.control, "fixture-other", principal="fixture-other-owner"), host="127.0.0.1")
        self.reader = TestServer(control_app(self.control, "fixture-reader",
                                  principal=Principal("fixture-owner", frozenset({"video:read"}))), host="127.0.0.1")
        for server in (self.rotated, self.other, self.reader):
            await server.start_server()
            self.servers.append(server)
        self.body = {"workflow_ref": "fixture", "inputs_ref": "fixture-input"}

    async def asyncTearDown(self):
        await baseline.CandidateHTTP.asyncTearDown(self)

    def snapshot(self):
        with closing(sqlite3.connect((self.root / "state.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return json.loads(db.execute("SELECT value FROM state WHERE id=1").fetchone()[0])

    async def as_user(self, server, token, path, body=None, key=None, extra_headers=None):
        headers = {"Authorization": "Bearer " + token, **(extra_headers or {})}
        if key:
            headers["Idempotency-Key"] = key
        url = server.make_url("/control/v1" + path)
        response = await (self.client.get(url, headers=headers) if body is None else
                          self.client.post(url, json=body, headers=headers))
        return response.status, await response.json()

    def unknown(self):
        self.control.state["actual_mode"] = "unknown"
        self.control._commit()

    async def test_unknown_new_submission_503_without_any_insert(self):
        self.unknown()
        before = self.snapshot()
        code, result = await self.manage("/video-jobs", self.body, "new-unknown")
        after = self.snapshot()
        self.assertEqual((code, result["error"]["code"]), (503, "DEPENDENCY_UNKNOWN"))
        self.assertEqual(before, after)
        self.assertEqual(self.runtime.video_runs, 0)
        self.assertEqual(self.runtime.events, [])

    async def test_stale_and_invalid_observation_503_without_insert(self):
        for value in ("2000-01-01T00:00:00Z", "invalid", "2999-01-01T00:00:00Z"):
            with self.subTest(timestamp=value):
                self.control.state["nodes"][PRIMARY]["updated_at"] = value
                self.control._commit()
                before = self.snapshot()
                code, result = await self.manage("/video-jobs", self.body, "new-stale")
                self.assertEqual((code, result["error"]["code"]), (503, "STATE_STALE"))
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.runtime.video_runs, 0)

    async def test_same_principal_receipt_before_readiness_and_payload_conflict(self):
        code, original = await self.manage("/video-jobs", self.body, "lost-receipt")
        self.assertEqual(code, 202)
        self.unknown()
        code, recovered = await self.as_user(self.rotated, "fixture-rotated", "/video-jobs",
                                             self.body, "lost-receipt")
        self.assertEqual(code, 202)
        self.assertEqual(recovered["job_id"], original["job_id"])
        code, result = await self.as_user(self.rotated, "fixture-rotated", "/video-jobs",
                   {**self.body, "inputs_ref": "changed"}, "lost-receipt")
        self.assertEqual((code, result["error"]["code"]), (409, "IDEMPOTENCY_CONFLICT"))
        self.assertEqual(len(self.snapshot()["jobs"]), 1)
        self.assertEqual(self.runtime.video_runs, 0)

    async def test_second_valid_principal_cannot_get_cancel_or_spoof_owner(self):
        _, original = await self.manage("/video-jobs", self.body, "owner-key")
        jid = original["job_id"]
        for path in ("/video-jobs/" + jid, "/video-jobs/" + jid + "?principal=fixture-owner"):
            code, result = await self.as_user(self.other, "fixture-other", path,
                       extra_headers={"X-Principal": "fixture-owner", "X-User-ID": "fixture-owner"})
            self.assertEqual((code, result["error"]["code"]), (404, "NOT_FOUND"))
        before = self.snapshot()
        code, result = await self.as_user(self.other, "fixture-other", "/video-jobs/" + jid + "/cancel",
                                          {}, "cancel-owner", {"X-Principal": "fixture-owner"})
        self.assertEqual((code, result["error"]["code"]), (404, "NOT_FOUND"))
        self.assertEqual(self.snapshot(), before)
        code, own = await self.manage("/video-jobs/" + jid)
        self.assertEqual((code, own["state"]), (200, "queued"))
        _, status = await self.as_user(self.other, "fixture-other", "/status")
        self.assertEqual(status["queue"]["queued"], 0)

    async def test_same_key_is_principal_scoped_and_unknown_cannot_claim(self):
        _, first = await self.manage("/video-jobs", self.body, "shared:key")
        self.unknown()
        code, _ = await self.as_user(self.other, "fixture-other", "/video-jobs", self.body, "shared:key")
        self.assertEqual(code, 503)
        self.assertEqual(len(self.snapshot()["jobs"]), 1)
        await self.control.reconcile(PRIMARY, instance="fixture-primary", ready=True, idle=True, actual_mode="inference")
        code, second = await self.as_user(self.other, "fixture-other", "/video-jobs",
                           {**self.body, "inputs_ref": "other-input"}, "shared:key")
        self.assertEqual(code, 202)
        self.assertNotEqual(second["job_id"], first["job_id"])
        self.assertEqual(len(self.snapshot()["jobs"]), 2)
        code, _ = await self.manage("/video-jobs/" + second["job_id"])
        self.assertEqual(code, 404)
        code, _ = await self.as_user(self.other, "fixture-other", "/video-jobs",
                                    self.body, "shared:key")
        self.assertEqual(code, 409)

    async def test_owner_cancel_replay_survives_unknown(self):
        _, original = await self.manage("/video-jobs", self.body, "submit-cancel")
        jid = original["job_id"]
        _, cancelled = await self.manage("/video-jobs/" + jid + "/cancel", {}, "cancel-key")
        self.assertEqual(cancelled["state"], "cancelled")
        self.unknown()
        code, replay = await self.as_user(self.rotated, "fixture-rotated", "/video-jobs/" + jid + "/cancel",
                                         {}, "cancel-key")
        self.assertEqual((code, replay["job_id"], replay["state"]), (200, jid, "cancelled"))

    async def test_scope_enforcement_and_explicit_server_identity(self):
        with self.assertRaises(ValueError):
            control_app(self.control, "token-without-owner")
        code, result = await self.as_user(self.reader, "fixture-reader", "/video-jobs", self.body, "read-only")
        self.assertEqual((code, result["error"]["code"]), (403, "FORBIDDEN"))
        self.assertEqual(len(self.snapshot()["jobs"]), 0)
        code, _ = await self.as_user(self.other, "not-a-valid-credential", "/video-jobs", self.body, "bad-auth")
        self.assertEqual(code, 401)

    async def test_restart_rotated_session_same_owner_recovery_cross_owner_denial(self):
        _, original = await self.manage("/video-jobs", self.body, "restart-key")
        for server in self.servers:
            await server.close()
        await self.control.close()
        self.control = Control(self.root / "state.sqlite", self.runtime)
        self.private = TestServer(control_app(self.control, credentials={
            "fixture-after-restart": Principal("fixture-owner"),
            "fixture-other-after": Principal("fixture-other-owner")}), host="127.0.0.1")
        await self.private.start_server()
        self.servers = [self.private]
        code, result = await self.as_user(self.private, "fixture-after-restart", "/video-jobs", self.body, "restart-key")
        self.assertEqual((code, result["job_id"]), (202, original["job_id"]))
        code, _ = await self.as_user(self.private, "fixture-other-after", "/video-jobs/" + original["job_id"])
        self.assertEqual(code, 404)
        code, _ = await self.as_user(self.private, "fixture-other-after", "/video-jobs", self.body, "restart-key")
        self.assertEqual(code, 503)
        code, _ = await self.as_user(self.private, "fixture-other-after",
                         "/video-jobs/" + original["job_id"] + "/cancel", {}, "cancel")
        self.assertEqual(code, 404)
        self.assertEqual(len(self.snapshot()["jobs"]), 1)
        serialized = json.dumps(self.snapshot())
        self.assertNotIn("fixture-after-restart", serialized)
        self.assertNotIn("fixture-other-after", serialized)

    async def test_worker_rechecks_freshness_before_running_accepted_job(self):
        _, original = await self.manage("/video-jobs", self.body, "before-stale")
        self.control.state["actual_mode"] = "video"
        self.control.state["nodes"][PRIMARY]["updated_at"] = "2000-01-01T00:00:00Z"
        self.control._commit()
        await self.control._video_worker()
        self.assertEqual(self.runtime.video_runs, 0)
        self.assertEqual(self.snapshot()["jobs"][original["job_id"]]["state"], "queued")


class LegacyMigration(unittest.IsolatedAsyncioTestCase):
    def legacy(self, path):
        body = {"workflow_ref": "old-fixture", "inputs_ref": "old-input"}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        jobs = {
            "legacy-queued": {"job_id": "legacy-queued", "state": "queued", "progress": None,
                              "artifact_ref": None, "error": None, "updated_at": "2026-12-18T00:00:00Z", **body},
            "legacy-success": {"job_id": "legacy-success", "state": "succeeded", "progress": None,
                               "artifact_ref": "fixture://preserved", "receipt": "original-receipt",
                               "error": None, "updated_at": "2026-12-18T00:00:00Z", **body},
        }
        state = {"state_version": 12, "desired_mode": "inference", "actual_mode": "inference",
                 "transition_state": "idle", "transition_step": None, "transition_id": None,
                 "last_error": None, "nodes": {}, "requests": {}, "transitions": {}, "jobs": jobs,
                 "idempotency": {"/video-jobs:legacy:key": {"digest": digest, "id": "legacy-queued"},
                                 "/video-jobs:success-key": {"digest": digest, "id": "legacy-success"}}}
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
            db.execute("INSERT INTO state VALUES (1,?)", (json.dumps(state),))
        return body, copy.deepcopy(jobs)

    async def test_explicit_migration_keeps_jobs_receipts_keys_and_restart_isolation(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "old.sqlite"
            body, old_jobs = self.legacy(path)
            ctl = Control(path, legacy_principal="original-owner")
            for jid, original in old_jobs.items():
                self.assertEqual(ctl._view(ctl.state["jobs"][jid]), original)
            self.assertEqual(ctl.state["schema_version"], 2)
            first = await ctl.video_submit(body, "legacy:key", "original-owner")
            self.assertEqual(first["job_id"], "legacy-queued")
            success = await ctl.video_submit(body, "success-key", "original-owner")
            self.assertEqual(success["receipt"], "original-receipt")
            with self.assertRaises(Refused) as error:
                await ctl.video_submit({**body, "inputs_ref": "changed"}, "legacy:key", "original-owner")
            self.assertEqual(error.exception.status, 409)
            await ctl.close()
            ctl = Control(path)
            replay = await ctl.video_submit(body, "legacy:key", "original-owner")
            self.assertEqual(replay["job_id"], "legacy-queued")
            for action in (
                ctl.video_status("legacy-queued", "other-owner"),
                ctl.video_cancel("legacy-queued", {}, "cancel", "other-owner"),
                ctl.video_submit(body, "legacy:key", "other-owner"),
            ):
                with self.assertRaises(Refused):
                    await action
            self.assertEqual(len(ctl.state["jobs"]), 2)
            await ctl.close()
            with self.assertRaises(ValueError):
                Control(path, legacy_principal="other-owner")

    async def test_unbound_legacy_is_preserved_not_claimed_by_first_login(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "old.sqlite"
            body, original = self.legacy(path)
            ctl = Control(path)
            self.assertEqual(len(ctl.state["jobs"]), 2)
            for jid in original:
                self.assertEqual(ctl._view(ctl.state["jobs"][jid]), original[jid])
                with self.assertRaises(Refused) as error:
                    await ctl.video_status(jid, "first-login")
                self.assertEqual(error.exception.status, 404)
            with self.assertRaises(Refused):
                await ctl.video_submit(body, "legacy:key", "first-login")
            self.assertEqual(len(ctl.state["legacy_idempotency"]), 2)
            await ctl.close()
            # Explicit trusted startup binding can resolve the quarantined legacy.
            ctl = Control(path, legacy_principal="verified-original-owner")
            self.assertEqual((await ctl.video_submit(body, "legacy:key", "verified-original-owner"))["job_id"],
                             "legacy-queued")
            await ctl.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
