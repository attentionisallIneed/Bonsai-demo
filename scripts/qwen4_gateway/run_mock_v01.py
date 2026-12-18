"""Start disposable mock API entrypoints only; stop with Ctrl+C or --seconds."""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile
import uuid
from aiohttp import ClientSession, web
from .candidate_v01 import CandidateGateway, public_app, control_app
from .control_v01 import Control, PRIMARY, SECONDARY
from .mock_v01 import MockCounter, MockModel, MockRuntime, H3FixtureReceipts


async def serve(app):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, "http://127.0.0.1:" + str(port)


async def main(args):
    if not args.mock_only:
        raise SystemExit("--mock-only is required; no production adapter is installed")
    with tempfile.TemporaryDirectory(prefix="qwen-v01-mock-") as temporary:
        root = Path(temporary)
        (root / "index.html").write_text("<!doctype html><title>Mock API only</title><p>Simulation only. Use the control contract; no GPU operations.</p>")
        (root / "catalog.json").write_text("[]")
        runtime = MockRuntime(root / "work")
        runtime.adapter = H3FixtureReceipts(root / "receipts")
        control = Control(root / "state.sqlite", runtime, ttl_ms=600000)
        runners = []
        client = ClientSession()
        try:
            backends = {}
            for name in (PRIMARY, SECONDARY):
                runner, url = await serve(MockModel(name).app())
                runners.append(runner)
                backends[name] = {"url": url, "model": "fixture-" + name, "key": "fixture"}
            counter = MockCounter()
            gateway = CandidateGateway(backends, "fixture-public", root, root / "catalog.json",
                                       control, counter, counter.fingerprint)
            runner, public_url = await serve(public_app(gateway))
            runners.append(runner)
            runner, control_url = await serve(control_app(control, "fixture-control", principal="fixture-owner"))
            runners.append(runner)
            for node, instance in ((PRIMARY, "fixture-primary"), (SECONDARY, "fixture-secondary")):
                await control.reconcile(node, instance=instance, ready=True, idle=True,
                                        actual_mode="inference" if node == PRIMARY else None)
                state = await control.node_status(node)
                await control.admission(node, {"accepting": True, "state_version": state["state_version"]}, "setup-" + node)

            async def proof():
                rid = "fixture-proof-" + str(uuid.uuid4())
                async with client.post(public_url + "/v1/chat/completions", json={
                    "model": "qwen4-auto", "messages": [{"role": "user", "content": "fixture only"}], "max_tokens": 8},
                    headers={"Authorization": "Bearer fixture-public", "X-Request-ID": rid}) as response:
                    await response.read()
                    if response.status != 200 or response.headers.get("X-Qwen-Node") != SECONDARY:
                        raise RuntimeError("Mock failover refused")
                for _ in range(100):
                    if control.state["requests"][rid]["state"] == "complete":
                        return rid
                    await asyncio.sleep(0.002)
                raise RuntimeError("Mock completion not reconciled")
            runtime.proof = proof
            info = {"simulation": True, "public_base": public_url, "control_base": control_url,
                    "public_fixture_token": "fixture-public", "control_fixture_token": "fixture-control",
                    "tokens_are_public_mock_constants_not_credentials": True, "expires_after_seconds": args.seconds,
                    "state": await control.status()}
            if args.connection_file:
                Path(args.connection_file).write_text(json.dumps(info, indent=2), encoding="utf-8")
            print(json.dumps(info), flush=True)
            if args.seconds:
                await asyncio.sleep(args.seconds)
            else:
                await asyncio.Event().wait()
        finally:
            await client.close()
            for runner in reversed(runners):
                await runner.cleanup()
            await control.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mock-only", action="store_true")
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--connection-file")
    asyncio.run(main(parser.parse_args()))
