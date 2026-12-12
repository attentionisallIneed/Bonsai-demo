"""Run python tests/qwen4_gateway_browser.py with aiohttp, Playwright, Edge and the local Skills UI.

The real gateway serves the chat shell on loopback. Both model servers and all keys are test fixtures.
"""
import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_qwen4_gateway import AUTO, BACKUP, CHAT, GATEWAY_KEY, PRIMARY, SKILLS, ModelServer, create_app


async def exercise(context, url, primary, backup):
    page = await context.new_page()
    page.set_default_timeout(10000)
    await page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url) else route.abort())
    await page.goto(url)
    await page.get_by_text("Enter API Key", exact=True).click()
    await page.locator("input[type=password]").last.fill(GATEWAY_KEY)
    await page.get_by_text("Save & Retry", exact=True).click()
    trigger = page.locator("#qwen-node-picker")
    await expect(trigger).to_be_in_viewport()
    await expect(trigger).to_have_attribute("data-route", AUTO)
    await expect(trigger).to_have_attribute("data-state", "online")
    await expect(trigger).to_contain_text("128K")
    await page.locator("[data-chat-skills]").click()
    await page.locator('[data-skill-name="sample"]:visible').click()

    async def chat(text, route, server):
        area = page.locator('[data-slot="input-area"]')
        await area.locator('[contenteditable="true"]').last.fill(text)
        async with page.expect_response(url.rstrip("/") + CHAT) as event:
            await area.get_by_role("button", name="Send", exact=True).last.click()
        response = await event.value
        assert response.request.headers["x-qwen-route"] == route
        assert response.headers["x-qwen-node"] == server.name
        assert SKILLS[0]["prompt"] in server.requests[-1]["messages"][0]["content"]
        await page.get_by_text(server.name, exact=True).first.wait_for()

    await chat("automatic", AUTO, primary)
    await expect(trigger).to_contain_text("5070 Ti")
    await trigger.click()
    choice = page.locator(f'#qwen-node-dialog [data-route="{BACKUP}"]')
    await expect(choice).to_contain_text("64K")
    await choice.click()
    await expect(trigger).to_contain_text("64K")
    async with page.expect_response(lambda r: "/props" in r.url and r.status == 200) as loaded:
        await page.reload()
    props = await loaded.value
    assert props.request.headers["x-qwen-route"] == BACKUP
    assert (await props.json())["default_generation_settings"]["n_ctx"] == 65536
    await expect(trigger).to_have_attribute("data-route", BACKUP)
    await chat("manual", BACKUP, backup)
    await trigger.click()
    await expect(page.locator("#qwen-node-dialog footer")).to_contain_text("RTX 3060")
    await page.locator(f'#qwen-node-dialog [data-route="{AUTO}"]').click()
    await expect(trigger).to_contain_text("128K")
    primary.chat_status = 503
    await chat("fallback", AUTO, backup)
    await expect(trigger).to_contain_text("最近 3060")
    await expect(trigger).to_contain_text("64K")
    primary.chat_status = 200
    await asyncio.sleep(3.1)  # Expire the gateway health cache without reloading the page.
    await chat("recovered", AUTO, primary)
    await expect(trigger).to_contain_text("128K")


async def main():
    ui = ROOT / "bin/qwen4-chat-ui"
    assert (ui / "skills-chat.html").is_file(), "Prepare the local Skills chat UI first"
    with TemporaryDirectory() as directory:
        catalog = Path(directory) / "catalog.json"
        catalog.write_text(json.dumps(SKILLS))
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="msedge", args=["--disable-gpu"])
            for label, profile in (("desktop", {}), ("mobile", pw.devices["iPhone 13"])):
                async with AsyncExitStack() as stack:
                    primary = ModelServer(PRIMARY, "qwen4-35b-a3b")
                    backup = ModelServer(BACKUP, "qwen4-35b-a3b-uncensored")
                    backends = {}
                    for node in (primary, backup):
                        await stack.enter_async_context(node.server)
                        node.finish_stream.set()
                        backends[node.name] = {"url": str(node.server.make_url("/")).rstrip("/"),
                                               "key": node.key, "model": node.model}
                    gateway = TestServer(create_app(backends, GATEWAY_KEY, ui, catalog))
                    await stack.enter_async_context(gateway)
                    context = await browser.new_context(**profile, service_workers="block")
                    stack.push_async_callback(context.close)
                    await exercise(context, str(gateway.make_url("/")), primary, backup)
                    print(f"{label} passed for automatic routing, saved selection, fallback and Skills")
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
