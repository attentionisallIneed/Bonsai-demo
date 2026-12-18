"""Adapter for the existing Basalt /metrics, /v1/status and /sleep contract.

Transport and resource evidence are injected. This candidate ships no network,
GPU, or process implementation for them. Used only by isolated fixtures.
"""
from .control_v01 import Refused


class BasaltSleepAdapter:
    def __init__(self, transport, resources, *, simulation):
        if simulation is not True:
            raise Refused("LIVE_OPERATIONS_DISABLED")
        self.transport, self.resources = transport, resources

    async def release(self):
        before = await self.resources()
        fields = ("ram_available_mib", "sleep_state_mib", "next_workload_reserve_mib", "safety_reserve_mib")
        if any(type(before.get(k)) is not int or before[k] < 0 for k in fields):
            raise Refused("RAM_BUDGET_UNKNOWN")
        if before["ram_available_mib"] < sum(before[k] for k in fields[1:]):
            raise Refused("RAM_BUDGET_INSUFFICIENT")
        metrics = await self.transport("GET", "/metrics", None)
        live = metrics.get("live", {})
        slots = live.get("slots", {})
        if (live.get("state") not in ("idle", "asleep") or
            any(type(v) is not int or v != 0 for v in
                (slots.get("active"), slots.get("queue_depth"), live.get("queued"))) or
            live.get("queue") != []):
            raise Refused("NODE_BUSY", 409)
        reply = await self.transport("POST", "/sleep", {})
        if reply.get("status") != "asleep":
            raise Refused("SLEEP_REFUSED")
        after_status = await self.transport("GET", "/v1/status", None)
        after = await self.resources()
        # A successful HTTP reply alone is not GPU-release evidence.
        if (after_status.get("external_sleep") is not True or after_status.get("asleep") is not True
            or after_status.get("auto_load") is not False or after.get("vram_released") is not True):
            raise Refused("RESOURCE_RELEASE_UNCONFIRMED")
        return {"idle": True, "released": True, "vram_released": True, "strategy": "sleep",
                "simulation": True}

    async def wake(self):
        reply = await self.transport("POST", "/wake", {})
        if reply.get("status") != "awake":
            raise Refused("WAKE_REFUSED")
        # The controller must still require a verified inference receipt before admission.
        return {"ready": False, "inference_verified": False, "simulation": True}
