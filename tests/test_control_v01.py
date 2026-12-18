"""Real HTTP entrypoint tests against loopback fixtures; no GPU or real 3060."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aiohttp import ClientSession, ClientPayloadError
from aiohttp.test_utils import TestServer

from scripts.qwen4_gateway.control_v01 import Control, PRIMARY, SECONDARY, Refused
from scripts.qwen4_gateway.candidate_v01 import CandidateGateway, public_app, control_app, BudgetEvidence
from scripts.qwen4_gateway.mock_v01 import MockCounter, MockModel, MockRuntime, H3FixtureReceipts

CHAT = "/v1/chat/completions"


class CandidateHTTP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "index.html").write_text("<!doctype html><title>Fixture only</title>")
        (self.root / "catalog.json").write_text("[]")
        self.runtime = MockRuntime(self.root / "jobs")
        self.runtime.adapter = H3FixtureReceipts(self.root / "receipts")
        self.control = Control(self.root / "state.sqlite", self.runtime, ttl_ms=60000, drain_seconds=0.5)
        self.models = {n: MockModel(n) for n in (PRIMARY, SECONDARY)}
        self.servers = []
        backends = {}
        for name, model in self.models.items():
            server = TestServer(model.app(), host="127.0.0.1")
            await server.start_server()
            self.servers.append(server)
            backends[name] = {"url": str(server.make_url("")).rstrip("/"), "model": "fixture-" + name, "key": "fixture"}
        self.counter = MockCounter()
        self.gateway = CandidateGateway(backends, "fixture-public", self.root, self.root / "catalog.json",
                                        self.control, self.counter, self.counter.fingerprint)
        self.public = TestServer(public_app(self.gateway), host="127.0.0.1")
        self.private = TestServer(control_app(self.control, "fixture-control", principal="fixture-owner"), host="127.0.0.1")
        await self.public.start_server()
        await self.private.start_server()
        self.servers += [self.public, self.private]
        self.client = ClientSession()
        await self.control.reconcile(PRIMARY, instance="fixture-primary", ready=True, idle=True, actual_mode="inference")
        await self.control.reconcile(SECONDARY, instance="fixture-secondary", ready=True, idle=True)
        for name in (PRIMARY, SECONDARY):
            status = await self.control.node_status(name)
            code, _ = await self.manage("/nodes/" + name + "/admission",
                {"accepting": True, "state_version": status["state_version"]}, "enable-" + name)
            self.assertEqual(code, 200)

        async def proof():
            rid = "proof-" + str(len(self.models[SECONDARY].calls))
            response = await self.chat(route="qwen4-auto", rid=rid)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["X-Qwen-Node"], SECONDARY)
            await response.read()
            for _ in range(100):
                if self.control.state["requests"][rid]["state"] == "complete":
                    return rid
                await asyncio.sleep(0.002)
            raise RuntimeError("Mock proof not completed")
        self.runtime.proof = proof

    async def asyncTearDown(self):
        for model in self.models.values():
            model.finish.set()
        self.runtime.video_gate.set()
        await self.client.close()
        for server in reversed(self.servers):
            await server.close()
        await self.control.close()
        self.tmp.cleanup()

    async def chat(self, route="qwen4-auto", rid=None, stream=False, extra=None):
        body = {"model": route, "messages": [{"role": "user", "content": "fixture"}],
                "max_tokens": 8, "stream": stream}
        if extra:
            body.update(extra)
        headers = {"Authorization": "Bearer fixture-public"}
        if rid:
            headers["X-Request-ID"] = rid
        return await self.client.post(self.public.make_url(CHAT), json=body, headers=headers)

    async def manage(self, suffix, body=None, key=None, token="fixture-control"):
        headers = {"Authorization": "Bearer " + token}
        if key:
            headers["Idempotency-Key"] = key
        url = self.private.make_url("/control/v1" + suffix)
        response = await (self.client.get(url, headers=headers) if body is None else
                          self.client.post(url, json=body, headers=headers))
        return response.status, await response.json()

    async def switch(self, mode):
        _, status = await self.manage("/status")
        return await self.manage("/transitions", {"desired_mode": mode, "state_version": status["state_version"]},
                                 "switch-" + mode + "-" + str(status["state_version"]))

    async def wait_transition(self, tid):
        for _ in range(200):
            _, state = await self.manage("/transitions/" + tid)
            if state["state"] != "running":
                return state
            await asyncio.sleep(0.01)
        self.fail("Transition did not settle")

    async def freeze(self, name=PRIMARY):
        _, status = await self.manage("/nodes/" + name + "/status")
        return await self.manage("/nodes/" + name + "/admission",
                                 {"accepting": False, "state_version": status["state_version"]}, "freeze-" + name)

    async def test_private_auth_and_public_boundary(self):
        code, _ = await self.manage("/status", token="wrong")
        self.assertEqual(code, 401)
        for path in ("/control/v1/status", "/control/v1/video-jobs"):
            response = await self.client.get(self.public.make_url(path), headers={"Accept": "text/html"})
            self.assertEqual(response.status, 404)
        response = await self.client.get(self.public.make_url("/gateway/status"))
        data = await response.json()
        self.assertEqual(set(data), {"preferred", "nodes"})
        self.assertEqual(set(data["nodes"][0]), {"id", "online", "decode_tps", "n_ctx", "vision"})

    async def test_correlation_and_legacy_route(self):
        response = await self.chat(rid="client-example-001")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["X-Request-ID"], "client-example-001")
        self.assertEqual(response.headers["X-Qwen-Node"], PRIMARY)
        await response.read()
        self.assertEqual(self.models[PRIMARY].calls[-1]["request_id"], "client-example-001")
        response = await self.chat(route="fixture-" + PRIMARY, rid="legacy-model")
        self.assertEqual(response.status, 200)
        await response.read()

    async def test_freeze_drain_race_and_real_mock_failover(self):
        model = self.models[PRIMARY]
        model.hold = True
        old = await self.chat(stream=True, rid="old-flow")
        self.assertIn(b"fixture", await old.content.readline())
        code, transition = await self.switch("video")
        self.assertEqual(code, 202)
        for _ in range(100):
            if not (await self.control.node_status(PRIMARY))["accepting"]:
                break
            await asyncio.sleep(0.002)
        new = await self.chat(rid="new-after-freeze")
        self.assertEqual(new.headers["X-Qwen-Node"], SECONDARY)
        await new.read()
        fixed = await self.chat(route=PRIMARY, rid="fixed-after-freeze")
        self.assertEqual(fixed.status, 503)
        self.assertEqual(self.runtime.events, [])
        self.assertEqual(len(model.calls), 1)
        model.finish.set()
        self.assertIn(b"[DONE]", await old.read())
        result = await self.wait_transition(transition["transition_id"])
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(self.runtime.events, [("release", "inference"), ("load", "video")])
        self.assertEqual((await self.control.node_status(PRIMARY))["in_flight"]["count"], 0)

    async def test_uncertain_stream_never_replays_and_blocks_switch(self):
        self.models[PRIMARY].break_stream = True
        response = await self.chat(stream=True, rid="broken")
        try:
            await response.read()
        except ClientPayloadError:
            pass
        for _ in range(100):
            state = await self.control.node_status(PRIMARY)
            if state["in_flight"]["uncertain"]:
                break
            await asyncio.sleep(0.005)
        self.assertEqual(state["in_flight"], {"known": False, "count": None, "uncertain": 1})
        self.assertEqual(len(self.models[SECONDARY].calls), 0)
        _, transition = await self.switch("video")
        result = await self.wait_transition(transition["transition_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(self.runtime.events, [])

    async def test_strict_budget_and_template_identity(self):
        await self.freeze()
        self.gateway.counter = None
        response = await self.chat()
        self.assertEqual(response.status, 422)
        self.assertEqual((await response.json())["error"]["reason_code"], "CONTEXT_BUDGET_UNVERIFIED")
        self.assertEqual(self.models[SECONDARY].calls, [])
        self.gateway.counter = self.counter
        self.counter.tokens = 65529
        response = await self.chat()
        self.assertEqual(response.status, 422)
        self.counter.tokens = 65528
        response = await self.chat(rid="budget-exact")
        self.assertEqual(response.status, 200)
        await response.read()
        self.counter.instance = "old-instance"
        response = await self.chat()
        self.assertEqual(response.status, 422)

    async def test_media_and_unknown_budget_never_reach_secondary(self):
        await self.freeze()
        response = await self.chat(route=SECONDARY, extra={"messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "fixture://image"}}]}]})
        self.assertEqual(response.status, 422)
        response = await self.chat(extra={"max_tokens": None})
        self.assertEqual(response.status, 422)
        self.assertEqual(self.models[SECONDARY].calls, [])

    async def test_release_failure_never_loads_next_workload(self):
        self.runtime.release_ok = False
        _, transition = await self.switch("video")
        result = await self.wait_transition(transition["transition_id"])
        self.assertEqual(result["error"], "RESOURCE_RELEASE_UNCONFIRMED")
        self.assertEqual(self.runtime.events, [("release", "inference")])
        _, state = await self.manage("/status")
        self.assertEqual(state["actual_mode"], "unknown")
        self.assertFalse(state["accepting"])

    async def test_backup_unavailable_does_not_release_primary(self):
        await self.freeze(SECONDARY)
        _, transition = await self.switch("game")
        result = await self.wait_transition(transition["transition_id"])
        self.assertEqual(result["error"], "FAILOVER_NOT_READY")
        self.assertEqual(self.runtime.events, [])
        self.assertTrue((await self.control.node_status(PRIMARY))["accepting"])

    async def test_timeout_preserves_old_stream(self):
        self.models[PRIMARY].hold = True
        old = await self.chat(stream=True, rid="long")
        _, transition = await self.switch("video")
        result = await self.wait_transition(transition["transition_id"])
        self.assertEqual(result["error"], "DRAIN_TIMEOUT")
        self.assertEqual(self.runtime.events, [])
        self.assertTrue((await self.control.node_status(PRIMARY))["accepting"])
        self.models[PRIMARY].finish.set()
        self.assertIn(b"[DONE]", await old.read())

    async def test_stale_state_and_conflict(self):
        self.control.state["nodes"][SECONDARY]["updated_at"] = "2000-01-01T00:00:00Z"
        await self.freeze()
        response = await self.chat()
        self.assertEqual(response.status, 503)
        self.assertEqual(self.models[SECONDARY].calls, [])
        code, body = await self.manage("/nodes/" + PRIMARY + "/admission",
            {"accepting": True, "state_version": -1}, "stale-version")
        self.assertEqual((code, body["error"]["code"]), (409, "STATE_CONFLICT"))

    async def test_persistent_video_idempotency_and_cancel(self):
        body = {"workflow_ref": "fixture", "inputs_ref": "fixture-input"}
        first, second = await asyncio.gather(self.manage("/video-jobs", body, "same-key"),
                                             self.manage("/video-jobs", body, "same-key"))
        self.assertEqual(first[1]["job_id"], second[1]["job_id"])
        conflict, _ = await self.manage("/video-jobs", {**body, "inputs_ref": "different"}, "same-key")
        self.assertEqual(conflict, 409)
        jid = first[1]["job_id"]
        code, job = await self.manage("/video-jobs/" + jid + "/cancel", {}, "cancel")
        self.assertEqual((code, job["state"]), (200, "cancelled"))
        self.assertEqual(self.runtime.video_runs, 0)

    async def test_video_fifo_uses_real_fake_process_and_existing_h3_receipt(self):
        self.runtime.video_gate.clear()
        _, a = await self.manage("/video-jobs", {"workflow_ref": "fixture", "inputs_ref": "a"}, "a")
        _, b = await self.manage("/video-jobs", {"workflow_ref": "fixture", "inputs_ref": "b"}, "b")
        _, transition = await self.switch("video")
        self.assertEqual((await self.wait_transition(transition["transition_id"]))["state"], "succeeded")
        for _ in range(100):
            _, state = await self.manage("/video-jobs/" + a["job_id"])
            if state["state"] == "running":
                break
            await asyncio.sleep(0.005)
        self.assertEqual(self.runtime.video_runs, 1)
        code, _ = await self.manage("/video-jobs/" + a["job_id"] + "/cancel", {}, "unsafe-cancel")
        self.assertEqual(code, 409)
        self.runtime.video_gate.set()
        for _ in range(200):
            _, state = await self.manage("/video-jobs/" + b["job_id"])
            if state["state"] in ("failed", "succeeded"):
                break
            await asyncio.sleep(0.01)
        self.assertEqual(state["state"], "succeeded", state)
        self.assertEqual(self.runtime.video_runs, 2)
        self.assertEqual(self.runtime.adapter.posts, 2)
        # Run the same graph receipt again: existing H3 recovery avoids another POST.
        again = await asyncio.to_thread(self.runtime.adapter.run, a)
        self.assertTrue(again["receipt"])
        self.assertEqual(self.runtime.adapter.posts, 2)
        self.assertEqual(state["progress"], None)
        for _ in range(100):
            _, restored = await self.manage("/status")
            if restored["actual_mode"] == "inference":
                break
            await asyncio.sleep(0.005)
        self.assertEqual(restored["actual_mode"], "inference")
        self.assertTrue(restored["accepting"])
        code, automatic = await self.manage("/transitions/" + restored["transition_id"])
        self.assertEqual((code, automatic["state"]), (200, "succeeded"))

    async def test_game_requires_explicit_return(self):
        _, transition = await self.switch("game")
        self.assertEqual((await self.wait_transition(transition["transition_id"]))["state"], "succeeded")
        await asyncio.sleep(0.02)
        _, state = await self.manage("/status")
        self.assertEqual(state["actual_mode"], "game")
        self.assertFalse(state["accepting"])
        _, transition = await self.switch("inference")
        self.assertEqual((await self.wait_transition(transition["transition_id"]))["state"], "succeeded")
        response = await self.chat(rid="restored")
        self.assertEqual(response.headers["X-Qwen-Node"], PRIMARY)
        await response.read()


    async def test_failed_load_does_not_resume_admission(self):
        self.runtime.load_ok = False
        _, transition = await self.switch("game")
        state = await self.wait_transition(transition["transition_id"])
        self.assertEqual(state["error"], "LOAD_UNCONFIRMED")
        self.assertFalse((await self.control.node_status(PRIMARY))["accepting"])

    async def test_primary_stale_blocks_release(self):
        self.control.state["nodes"][PRIMARY]["updated_at"] = "2000-01-01T00:00:00Z"
        _, transition = await self.switch("video")
        state = await self.wait_transition(transition["transition_id"])
        self.assertEqual(state["error"], "DEPENDENCY_UNKNOWN")
        self.assertEqual(self.runtime.events, [])

    async def test_context_window_smaller_than_64k_is_respected(self):
        await self.freeze()
        async def smaller(body, path):
            return BudgetEvidence(30, self.counter.fingerprint, "fixture-secondary", max_context=32)
        self.gateway.counter = smaller
        response = await self.chat()
        self.assertEqual(response.status, 422)
        self.assertEqual(self.models[SECONDARY].calls, [])

    async def test_video_failure_blocks_following_job_and_restore(self):
        async def fail(job):
            self.runtime.video_runs += 1
            raise Refused("SUBMISSION_OUTCOME_UNKNOWN")
        self.runtime.run_video = fail
        await self.manage("/video-jobs", {"workflow_ref": "fixture", "inputs_ref": "a"}, "fail-a")
        _, second = await self.manage("/video-jobs", {"workflow_ref": "fixture", "inputs_ref": "b"}, "fail-b")
        _, transition = await self.switch("video")
        await self.wait_transition(transition["transition_id"])
        for _ in range(100):
            _, status = await self.manage("/status")
            if status["actual_mode"] == "unknown":
                break
            await asyncio.sleep(0.005)
        self.assertEqual(status["actual_mode"], "unknown")
        self.assertEqual(self.runtime.video_runs, 1)
        _, remaining = await self.manage("/video-jobs/" + second["job_id"])
        self.assertEqual(remaining["state"], "queued")
        self.assertNotIn(("load", "inference"), self.runtime.events)


class Persistence(unittest.IsolatedAsyncioTestCase):
    async def test_restart_does_not_zero_unknown_or_resubmit(self):
        with TemporaryDirectory() as tmp:
            database = Path(tmp) / "state.sqlite"
            ctl = Control(database)
            await ctl.reconcile(PRIMARY, instance="a", ready=True, idle=True, actual_mode="inference")
            node = await ctl.node_status(PRIMARY)
            admission = {"accepting": True, "state_version": node["state_version"]}
            await ctl.admission(PRIMARY, admission, "on")
            await ctl.reserve(PRIMARY, "interrupted")
            job = await ctl.video_submit({"workflow_ref": "mock", "inputs_ref": "mock"}, "persist-key")
            ctl.state["jobs"][job["job_id"]]["state"] = "running"
            ctl._commit()
            old_epoch = ctl.state["gateway_epoch"]
            await ctl.close()
            ctl = Control(database)
            state = await ctl.node_status(PRIMARY)
            self.assertNotEqual(state["gateway_epoch"], old_epoch)
            self.assertFalse(state["accepting"])
            replay = await ctl.admission(PRIMARY, admission, "on")
            self.assertFalse(replay["accepting"])
            self.assertEqual(state["in_flight"], {"known": False, "count": None, "uncertain": 1})
            await ctl.reconcile(PRIMARY, instance="a", ready=True, idle=True)
            self.assertFalse((await ctl.node_status(PRIMARY))["in_flight"]["known"])
            duplicate = await ctl.video_submit({"workflow_ref": "mock", "inputs_ref": "mock"}, "persist-key")
            self.assertEqual(duplicate["job_id"], job["job_id"])
            self.assertEqual(duplicate["error"], "SUBMISSION_OUTCOME_UNKNOWN")
            await ctl.reconcile(PRIMARY, instance="a", ready=True, idle=True, resolved_ids=["interrupted"])
            self.assertEqual((await ctl.node_status(PRIMARY))["in_flight"]["count"], 0)
            await ctl.close()


class SleepAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_sleep_ram_guard_and_release_evidence(self):
        from scripts.qwen4_gateway.sleep_v01 import BasaltSleepAdapter
        calls = []
        memory = {"ram_available_mib": 100, "sleep_state_mib": 60,
                  "next_workload_reserve_mib": 80, "safety_reserve_mib": 10,
                  "vram_released": True}
        async def resources():
            return memory
        async def transport(method, path, body):
            calls.append((method, path))
            if path == "/sleep":
                return {"status": "asleep"}
            if path == "/wake":
                return {"status": "awake"}
            if path == "/v1/status":
                return {"external_sleep": True, "asleep": True, "auto_load": False}
            return {"live": {"state": "idle", "slots": {"active": 0, "queue_depth": 0}, "queued": 0, "queue": []}}
        adapter = BasaltSleepAdapter(transport, resources, simulation=True)
        with self.assertRaises(Refused) as caught:
            await adapter.release()
        self.assertEqual(caught.exception.code, "RAM_BUDGET_INSUFFICIENT")
        self.assertEqual(calls, [])
        memory["ram_available_mib"] = 200
        self.assertTrue((await adapter.release())["released"])
        self.assertIn(("POST", "/sleep"), calls)
        self.assertFalse((await adapter.wake())["inference_verified"])
        memory["vram_released"] = False
        with self.assertRaises(Refused) as caught:
            await adapter.release()
        self.assertEqual(caught.exception.code, "RESOURCE_RELEASE_UNCONFIRMED")

    async def test_sleep_adapter_cannot_be_armed_for_production(self):
        from scripts.qwen4_gateway.sleep_v01 import BasaltSleepAdapter
        with self.assertRaises(Refused):
            BasaltSleepAdapter(None, None, simulation=False)



if __name__ == "__main__":
    unittest.main(verbosity=2)
