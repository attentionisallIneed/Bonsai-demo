import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from xml.etree import ElementTree as ET

import test_mode_control as fixtures

from scripts.mode_control.control import Controller, Refused
from scripts.mode_control.music import check_music_gpu_processes, desktop_paths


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


class MusicGpuTests(unittest.TestCase):
    def entry(self, path, kind="C+G"):
        root = ET.Element("processes")
        proc = ET.SubElement(root, "process_info")
        for key, value in (("process_name", path), ("type", kind), ("pid", "1234")):
            ET.SubElement(proc, key).text = value
        return root

    def test_installed_desktop_clients(self):
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        self.assertEqual(desktop_paths(config), set())
        config.write_text(json.dumps({"desktop_paths": [r"C:\Example\Desktop.exe"]}))
        allowed = desktop_paths(config)
        for path in (r"c:\EXAMPLE\desktop.EXE", r"C:\Windows\explorer.exe"):
            with self.subTest(path=path):
                check_music_gpu_processes(self.entry(path), allowed)
                with self.assertRaises(RuntimeError):
                    check_music_gpu_processes(self.entry(path, "C"), allowed)
        with self.assertRaises(RuntimeError):
            check_music_gpu_processes(self.entry(r"C:\Temp\Desktop.exe"), allowed)

    def test_invalid_exception_paths_block_start(self):
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        for entries in (None, [1], ["Desktop.exe"], [r"C:\*\Desktop.exe"], [r"C:\Test\..\Desktop.exe"]):
            config.write_text(json.dumps({"desktop_paths": entries}))
            with self.assertRaises(RuntimeError):
                desktop_paths(config)

    def test_unknown_or_missing_still_blocks(self):
        for path in (r"C:\Temp\Desktop.exe", "python.exe", ""):
            with self.assertRaises(RuntimeError):
                check_music_gpu_processes(self.entry(path))
        for missing in (None, ET.fromstring("<processes>N/A</processes>"), ET.fromstring("<processes><error/></processes>")):
            with self.assertRaises(RuntimeError):
                check_music_gpu_processes(missing)
        check_music_gpu_processes(ET.Element("processes"))

    def test_report_only_blockers(self):
        root = self.entry(r"C:\Windows\explorer.exe")
        root.extend(self.entry("python.exe", "C"))
        with self.assertRaisesRegex(RuntimeError, "1 个") as error:
            check_music_gpu_processes(root)
        self.assertNotIn(".exe", str(error.exception))
        self.assertNotIn("1234", str(error.exception))
