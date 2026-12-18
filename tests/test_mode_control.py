"""Exercise the deployed HTTP/controller code without a GPU, gateway or private configuration."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
import uuid

from scripts.mode_control.control import Controller, Refused
from scripts.mode_control.server import listen
from scripts.mode_control.machine import Machine, PRIMARY, BACKUP, ServiceUnavailable

DEFAULT = dict(variant="Original", context=131072, temperature=1., budget=-1)
VIDEO = dict(workflow_ref="h3-t2v-short", inputs_ref="demo")


class Worker:
    def __init__(self, kind, events):
        self.kind = kind
        self.events = events
        self.running = self.accepting = False
        self.managed = True
        self.in_flight = 0
        self.started = threading.Event()
        self.finish = threading.Event()
        self.finish.set()
        self.settings = None

    def observe(self):
        return dict(present=self.running, managed=self.managed and self.running,
                    ready=self.running, accepting=self.accepting, in_flight=self.in_flight,
                    settings=self.settings)

    def validate(self, workflow, inputs):
        if workflow != VIDEO["workflow_ref"] or inputs != "demo":
            raise ValueError

    def preflight(self, *args):
        self.events.append(self.kind + ".preflight")

    def start(self, cfg=None):
        self.events.append(self.kind + ".start")
        self.settings = cfg
        self.running = True
        self.accepting = self.kind in ("image", "video")

    def stop(self):
        assert not self.accepting and not self.in_flight
        self.events.append(self.kind + ".stop")
        self.running = False

    def freeze(self):
        self.events.append(self.kind + ".freeze")
        self.accepting = False

    def admit(self):
        self.events.append(self.kind + ".admit")
        self.accepting = True

    def probe(self):
        self.events.append("ai.probe")
        return {"request_id": "fake"}

    def run_video(self, job_id, workflow, inputs):
        self.started.set()
        assert self.finish.wait(5)
        self.events.append(job_id)
        return dict(artifact_ref="clip.mp4", receipt="fake")


class Rig:
    default = DEFAULT

    def __init__(self):
        self.events = []
        self.ai = Worker("ai", self.events)
        self.image = Worker("image", self.events)
        self.h3 = Worker("video", self.events)
        self.secondary = True
        self.auto = True

    def vram(self):
        return 1400, 16303

    def check_front(self):
        self.events.append("check_front")

    def front(self):
        self.events.append("front")

    def verify_front(self, cfg):
        self.events.append("verify_front")

    def check_free(self):
        assert not any(worker.running for worker in (self.ai, self.h3, self.image))
        self.events.append("check_free")
        return 1400

    def backup(self, automatic=False):
        self.events.append("auto" if automatic else "backup")
        if not self.secondary or (automatic and not self.auto):
            raise RuntimeError("3060 unavailable")
        return {"node": BACKUP}


class ModeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.rig = Rig()
        self.restart()

    def restart(self):
        if hasattr(self, "ctl"):
            self.ctl.db.close()
        self.ctl = Controller(self.rig, Path(self.folder.name) / "test.db", drain_seconds=0)
        self.addCleanup(self.ctl.db.close)

    def finish(self):
        self.ctl.thread.join(5)
        self.assertFalse(self.ctl.thread.is_alive())
        return self.ctl.status()

    def switch(self, mode, **extra):
        self.ctl.request("transitions", dict(desired_mode=mode,
            state_version=self.ctl.status()["state_version"], **extra), str(uuid.uuid4()))
        return self.finish()

    def test_order_and_real_route_requirement(self):
        self.assertTrue(self.switch("inference")["accepting"])
        self.assertLess(self.rig.events.index("ai.probe"), self.rig.events.index("ai.admit"))
        self.rig.events.clear()
        self.assertEqual(self.switch("game")["actual_mode"], "game")
        self.assertEqual(self.rig.events, ["backup", "ai.freeze", "auto", "auto", "ai.stop", "check_free"])
        self.restart()
        self.assertEqual(self.ctl.status()["actual_mode"], "game")
        with self.assertRaises(Refused):
            self.ctl.request("video-jobs", VIDEO, "no-auto-exit")
        self.assertTrue(self.switch("inference")["accepting"])

    def test_image_mode_and_switch_to_video_after_clean_release(self):
        self.switch("inference")
        self.rig.events.clear()
        status = self.switch("image")
        self.assertIn("image", status["supported_modes"])
        self.assertTrue(status["ready"] and status["image_accepting"])
        self.assertFalse(status["accepting"])
        self.assertEqual(self.rig.events, ["image.preflight", "backup", "ai.freeze", "auto", "auto",
                                           "ai.stop", "check_free", "image.start"])
        with self.assertRaises(Refused):
            self.ctl.request("video-jobs", VIDEO, "never-interrupt-image")
        self.restart()
        self.assertEqual(self.ctl.status()["actual_mode"], "image")
        self.switch("image")
        self.assertEqual(self.rig.events.count("image.start"), 1)
        self.rig.events.clear()
        self.assertEqual(self.switch("video")["actual_mode"], "video")
        self.assertEqual(self.rig.events, ["video.preflight", "image.freeze", "image.stop",
                                           "check_free", "video.start"])
        self.assertEqual(self.switch("image")["actual_mode"], "image")
        self.assertTrue(self.switch("inference")["accepting"])

    def test_invalid_proof_still_blocks_image(self):
        self.switch("inference")
        self.rig.secondary = False
        status = self.switch("image")
        self.assertEqual(status["transition_state"], "failed")
        self.assertTrue(status["accepting"])
        self.assertNotIn("ai.freeze", self.rig.events)
        self.assertNotIn("image.start", self.rig.events)

    def test_http_503_allows_both_h3_modes_and_still_drains(self):
        for target in ("image", "video"):
            self.switch("inference")
            self.rig.events.clear()
            self.rig.backup = Mock(side_effect=ServiceUnavailable("HTTP 503"))
            final = self.switch(target)
            self.assertEqual(final["actual_mode"], target)
            self.assertTrue(final["ready"] and final[target + "_accepting"])
            self.assertIsNone(final["last_error"])
            self.assertIn("公网", final["warning"])
            self.assertIn("503", self.ctl.current()["backup_error"])
            self.assertLess(self.rig.events.index("ai.freeze"), self.rig.events.index("ai.stop"))
            self.assertEqual(self.rig.backup.call_count, 1)

    def test_offline_during_handoff_and_final_probe(self):
        for calls in (1, 2):
            self.switch("inference")
            self.rig.backup = Mock(side_effect=[{"node": BACKUP}] * calls + [ServiceUnavailable("offline")])
            final = self.switch("video")
            self.assertEqual(final["actual_mode"], "video")
            self.assertTrue(final["warning"])

    def test_offline_does_not_allow_busy_or_unknown_work_to_be_terminated(self):
        self.switch("inference")
        self.rig.backup = Mock(side_effect=ServiceUnavailable("offline"))
        for count in (1, None):
            self.rig.ai.in_flight = count
            final = self.switch("image")
            self.assertEqual(final["transition_state"], "failed")
            self.assertTrue(final["accepting"])
        self.assertNotIn("ai.stop", self.rig.events)

    def test_http_error_classification_does_not_downgrade_auth_failures(self):
        machine = Machine.__new__(Machine)
        machine.root = Path(self.folder.name)
        machine.http = Mock()
        from unittest.mock import patch
        with patch.dict("os.environ", BONSAI_API_KEY="test"):
            for code in (401, 403, 502, 503, 504):
                machine.http.open.side_effect = HTTPError("https://test/", code, "test", {}, None)
                with self.assertRaises(RuntimeError) as exc:
                    machine.backup()
                self.assertEqual(isinstance(exc.exception, ServiceUnavailable), code >= 500)

    def test_busy_image_remains_accepting_during_batch(self):
        self.switch("image")
        self.rig.image.in_flight = 2
        status = self.switch("idle")
        self.assertEqual(status["transition_state"], "failed")
        self.assertEqual(status["in_flight"]["count"], 2)
        self.assertTrue(status["image_accepting"])
        self.assertNotIn("image.freeze", self.rig.events)
        self.assertNotIn("image.stop", self.rig.events)
        self.rig.image.in_flight = 0
        self.assertEqual(self.switch("idle")["actual_mode"], "idle")

    def test_missing_image_dependency_does_not_release_llm(self):
        self.switch("inference")
        self.rig.image.preflight = Mock(side_effect=RuntimeError("missing image model"))
        status = self.switch("image")
        self.assertEqual(status["last_error"], "missing image model")
        self.assertTrue(status["accepting"])
        self.assertNotIn("ai.stop", self.rig.events)

    def test_foreign_image_or_two_live_models_block_switches(self):
        self.rig.image.running = True
        self.rig.image.managed = False
        with self.assertRaises(Refused):
            self.switch("inference")
        self.rig.ai.running = True
        self.rig.image.managed = True
        self.assertEqual(self.ctl.status()["actual_mode"], "unknown")
        with self.assertRaises(Refused):
            self.switch("idle")
        self.assertEqual(self.rig.events, [])

    def test_no_backup_no_pause_and_invalid_setup_no_stop(self):
        self.switch("inference")
        self.rig.secondary = False
        self.assertTrue(self.switch("idle")["accepting"])
        self.assertNotIn("ai.freeze", self.rig.events)
        self.rig.secondary = True
        self.rig.ai.preflight = Mock(side_effect=RuntimeError("missing model"))
        status = self.switch("inference", settings=dict(DEFAULT, variant="Uncensored"))
        self.assertTrue(status["accepting"])
        self.assertEqual(status["last_error"], "missing model")
        self.assertNotIn("ai.stop", self.rig.events)

    def test_freeze_automatic_proof_and_timeout_roll_back(self):
        self.switch("inference")
        self.rig.auto = False
        self.assertTrue(self.switch("video")["accepting"])
        self.rig.auto = True
        for count in [1, None, False]:
            self.rig.ai.in_flight = count
            self.assertTrue(self.switch("game")["accepting"])
        self.assertNotIn("ai.stop", self.rig.events)
        self.assertNotIn("video.start", self.rig.events)

    def test_release_failed_never_launches_next_model(self):
        self.switch("inference")
        self.rig.check_free = Mock(side_effect=RuntimeError("VRAM busy"))
        self.assertEqual(self.switch("video")["last_error"], "VRAM busy")
        self.assertNotIn("video.start", self.rig.events)

    def test_unmanaged_process_protected(self):
        self.rig.ai.running = True
        self.rig.ai.managed = False
        status = self.ctl.status()
        self.assertFalse(status["in_flight"]["known"])
        with self.assertRaises(Refused):
            self.switch("video")
        self.assertFalse(self.rig.events)

    def test_recovery_requires_verified_inference(self):
        self.switch("video")
        self.rig.ai.probe = Mock(side_effect=RuntimeError("probe failed"))
        self.assertFalse(self.switch("inference")["accepting"])
        self.assertNotIn("ai.admit", self.rig.events)
        self.rig.ai.probe = Mock(return_value={})
        self.assertTrue(self.switch("inference")["accepting"])

    def test_fifo_duplicate_cancel_and_keep_video(self):
        self.switch("inference")
        self.rig.h3.finish.clear()
        first = self.ctl.request("video-jobs", VIDEO, "a")["job_id"]
        self.assertTrue(self.rig.h3.started.wait(2))
        self.assertEqual(self.ctl.request("video-jobs", VIDEO, "a")["job_id"], first)
        with self.assertRaises(Refused):
            self.switch("game")
        second = self.ctl.request("video-jobs", VIDEO, "b")["job_id"]
        third = self.ctl.request("video-jobs", VIDEO, "c")["job_id"]
        self.ctl.request("cancel", {}, "cancel", third)
        self.rig.h3.finish.set()
        final = self.finish()
        self.assertEqual((final["actual_mode"], final["desired_mode"]), ("video", "video"))
        self.assertTrue(final["ready"] and final["video_accepting"])
        self.assertFalse(final["video_job_auto_restore"])
        self.assertFalse(final["accepting"])
        self.assertEqual(final["queue"]["running"], 0)
        self.assertEqual(self.rig.events.count("ai.start"), 1)
        self.assertNotIn("video.stop", self.rig.events)
        self.assertEqual(self.rig.events.count(first), 1)
        self.assertLess(self.rig.events.index(first), self.rig.events.index(second))
        self.assertNotIn(third, self.rig.events)
        self.restart()
        self.assertTrue(self.ctl.status()["video_accepting"])
        self.assertEqual(self.ctl.request("video-jobs", VIDEO, "a")["artifact_ref"], "clip.mp4")
        self.assertEqual(self.ctl.resource("jobs", third)["state"], "cancelled")
        self.assertTrue(self.switch("inference")["accepting"])

    def test_queued_video_from_idle_does_not_start_inference(self):
        self.ctl.request("video-jobs", VIDEO, "only-video")
        self.assertTrue(self.finish()["video_accepting"])
        self.assertNotIn("ai.start", self.rig.events)
        self.ctl.request("video-jobs", VIDEO, "next-batch")
        self.assertEqual(self.finish()["actual_mode"], "video")
        self.assertEqual(self.rig.events.count("video.start"), 1)
        self.assertNotIn("video.stop", self.rig.events)

    def test_blocked_job_not_executed_later(self):
        self.switch("inference")
        self.rig.secondary = False
        jid = self.ctl.request("video-jobs", VIDEO, "x")["job_id"]
        self.assertTrue(self.finish()["accepting"])
        self.assertEqual(self.ctl.resource("jobs", jid)["state"], "failed")
        self.rig.secondary = True
        self.assertEqual(self.switch("video")["actual_mode"], "video")
        self.assertNotIn(jid, self.rig.events)

    def test_restart_no_replay(self):
        self.ctl.begin("video", DEFAULT)
        self.ctl.s["jobs"] = {"first": dict(state="running"), "next": dict(state="queued")}
        self.ctl.commit()
        self.restart()
        self.assertEqual(self.ctl.status()["transition_state"], "failed")
        self.switch("video")
        self.assertFalse(self.rig.h3.started.is_set())

    def test_http_token_version_idempotency_and_origin(self):
        srv = listen("127.0.0.1", 0, self.ctl, "private-test")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def api(path, body=None, auth=True, **headers):
            conn = http.client.HTTPConnection(*srv.server_address, timeout=4)
            if auth:
                headers["Authorization"] = "Bearer private-test"
            headers["Content-Type"] = "application/json"
            try:
                conn.request("GET" if body is None else "POST", "/control/v1/" + path,
                             None if body is None else json.dumps(body), headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        self.assertEqual(api("status", auth=False)[0], 401)
        self.assertEqual(api("status", Origin="http://test")[0], 403)
        code, status = api("status")
        self.assertEqual(code, 200)
        data = dict(desired_mode="game", state_version=status["state_version"])
        self.assertEqual(api("transitions", data)[0], 400)
        headers = {"Idempotency-Key": "1"}
        code, result = api("transitions", data, **headers)
        self.assertEqual(code, 202)
        self.finish()
        tid = result["transition_id"]
        self.assertEqual(api("transitions", data, **headers)[1]["transition_id"], tid)
        self.assertEqual(api("transitions", data, **{"Idempotency-Key": "2"})[0], 409)
        self.assertEqual(api("transitions/" + tid)[1]["state"], "succeeded")
        self.assertEqual(api("transitions", dict(data, desired_mode="idle"), **headers)[0], 409)
        self.assertEqual(api("exec", {"command": "ignored"})[0], 404)

    def test_wrong_gateway_node_is_not_proof(self):
        machine = Machine.__new__(Machine)
        machine._get = Mock(return_value=({"choices": [{"message": {"content": "OK"}}]}, PRIMARY))
        with self.assertRaises(RuntimeError):
            machine.backup()
