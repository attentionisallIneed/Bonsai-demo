"""Check the optional local Imagen integration without touching a running service."""
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

BRIDGE = Path(__file__).resolve().parents[2] / "imagen/inference/comfy_control.py"


@skipUnless(BRIDGE.is_file() and find_spec("filelock"), "local Imagen checkout and filelock are required")
class ImagenBridgeTests(TestCase):
    @classmethod
    def setUpClass(cls):
        spec = spec_from_file_location("local_imagen_control", BRIDGE)
        cls.bridge = module_from_spec(spec)
        spec.loader.exec_module(cls.bridge)

    def state(self, mode, count=0):
        return dict(role="living-controller", simulation=False, supported_modes=["inference", "image"],
                    actual_mode=mode, in_flight=dict(known=count is not None, count=count, uncertain=int(count is None)),
                    queue=dict(queued=0, running=0), transition_state="succeeded",
                    state_version=17, gateway_epoch="fixture")

    def test_web_shutdown_does_not_stop_llm_or_video(self):
        for other in ("inference", "game", "video", "music", "idle"):
            with patch.object(self.bridge, "mode_request", return_value=self.state(other)) as call:
                result = self.bridge.managed_action("stop")
                self.assertEqual(result, {"state": "stopped"})
                call.assert_called_once_with("status")

    def test_busy_or_unknown_image_not_interrupted(self):
        for pending in (2, None):
            with patch.object(self.bridge, "mode_request", return_value=self.state("image", pending)) as call:
                with self.assertRaises(RuntimeError):
                    self.bridge.managed_action("stop")
                call.assert_called_once_with("status")

    def test_no_cross_workload_start(self):
        for mode in ("game", "inference", "video", "music", "unknown"):
            with patch.object(self.bridge, "mode_request", return_value=self.state(mode)) as call:
                with self.assertRaises(RuntimeError):
                    self.bridge.managed_action("start")
                call.assert_called_once_with("status")

    def test_web_start_stop_submit_versioned_commands(self):
        for source, action, target in [("idle", "start", "image"), ("image", "stop", "idle")]:
            with patch.object(self.bridge, "mode_request", side_effect=[
                    self.state(source), {"transition_id": "op"}, {"state": "succeeded"}]) as call, \
                    patch.object(self.bridge, "status", return_value={"state": target}):
                self.assertEqual(self.bridge.managed_action(action), {"state": target})
                self.assertEqual(call.call_args_list[1].args, ("transitions", dict(
                    desired_mode=target, state_version=17, gateway_epoch="fixture")))
                self.assertEqual(call.call_args_list[2].args, ("transitions/op",))
