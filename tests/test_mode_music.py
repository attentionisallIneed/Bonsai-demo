from contextlib import nullcontext
import unittest
import test_mode_control as fixtures
from scripts.mode_control.control import Controller, Refused


class MusicTests(unittest.TestCase):
    def setUp(self):
        self.rig = fixtures.Rig()
        self.rig.music = fixtures.Worker("image", self.rig.events)
        self.rig.music.video_guard = nullcontext
        self.ctl = Controller(self.rig, ":memory:", drain_seconds=0)
        self.addCleanup(self.ctl.db.close)

    switch = fixtures.ModeTests.switch
    finish = fixtures.ModeTests.finish

    def test_offline_warning_preserves_drain(self):
        from unittest.mock import Mock
        from scripts.mode_control.machine import ServiceUnavailable
        self.switch("inference")
        self.rig.backup = Mock(side_effect=ServiceUnavailable("HTTP 503"))
        self.rig.ai.in_flight = 1
        self.assertEqual(self.switch("music")["transition_state"], "failed")
        self.assertTrue(self.rig.ai.accepting)
        self.assertNotIn("ai.stop", self.rig.events)
        self.rig.ai.in_flight = 0
        state = self.switch("music")
        self.assertIn("公网", state["warning"])
        self.assertTrue(state["music_accepting"])

    def test_cycle(self):
        for mode in (
            "music",
            "idle",
            "inference",
            "music",
            "music",
            "inference",
            "image",
            "music",
            "video",
            "music",
            "idle",
        ):
            state = self.switch(mode)
            self.assertEqual(state["actual_mode"], mode)
            self.assertEqual(state["music_accepting"], mode == "music")
            self.assertLessEqual(sum(w.running for w in self.ctl.workers.values()), 1)

    def test_busy_game_and_video(self):
        self.switch("game")
        with self.assertRaises(Refused):
            self.switch("music")
        self.switch("idle")
        self.switch("music")
        with self.assertRaises(Refused):
            self.ctl.request("video-jobs", fixtures.VIDEO, "conflict")
        self.rig.music.in_flight = 2
        with self.assertRaises(Refused):
            self.switch("idle")

    def test_race_and_crash(self):
        self.switch("music")

        def racing():
            self.rig.music.in_flight = 1
            self.rig.music.accepting = False

        self.rig.music.freeze = racing
        self.assertEqual(self.switch("video")["transition_state"], "failed")
        self.assertTrue(self.rig.music.accepting)
        self.rig.music.running = False
        self.assertTrue(self.ctl.status()["last_error"])
        self.assertTrue(self.switch("music")["music_accepting"])
