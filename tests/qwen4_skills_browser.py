"""Exercise the local chat UI with a fake authenticated API and no model calls.

Run on Windows with
    .cache/chat-ui-test/Scripts/python.exe tests/qwen4_skills_browser.py --url http://127.0.0.1:8081/
"""

import argparse
import json
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


KEY = "local-browser-test-only"
BASE = "Preserve my pre-existing instructions."
SKILLS = [
    {"name": "test-brief", "title": "测试简洁", "prompt": "Reply briefly."},
    {"name": "test-other", "title": "另一个", "prompt": "Only reply OK."},
]


def mock_backend(url, requests):
    """Only the chat shell and static assets can reach the local web server."""
    origin = urlsplit(url)

    def handle(route):
        req = route.request
        target = urlsplit(req.url)
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
            return route.abort()
        path = target.path
        if path in {"/props", "/models", "/v1/models", "/api/chat-skills", "/v1/chat/completions"}:
            if req.headers.get("authorization") != "Bearer " + KEY:
                return route.fulfill(status=401, json={"error": {"message": "Access denied", "code": 401}})
            if path == "/props":
                return route.fulfill(json={
                    "model_path": "demo.gguf", "total_slots": 1, "chat_template": "example",
                    "default_generation_settings": {"n_ctx": 4096, "params": {}},
                    "modalities": {"vision": False, "audio": False},
                })
            if path in {"/models", "/v1/models"}:
                return route.fulfill(json={"data": [{"id": "demo", "owned_by": "test"}]})
            if path == "/api/chat-skills":
                return route.fulfill(json=SKILLS)
            requests.append(req.post_data_json["messages"])
            delta = {"role": "assistant", "content": f"answer {len(requests)}"}
            chunk = {"id": f"test-{len(requests)}", "model": "demo",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            return route.fulfill(content_type="text/event-stream",
                                 body=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
        if req.method == "GET" and (
            path in {"/", "/index.html", "/config.json", "/build.json"}
            or path.startswith("/_app/")
            or req.resource_type in {"script", "stylesheet", "image", "font", "manifest"}
        ):
            return route.continue_()
        return route.fulfill(status=404, json={})

    return handle


def exercise(context, url, mobile):
    requests = []
    context.route("**/*", mock_backend(url, requests))
    page = context.new_page()
    page.set_default_timeout(10_000)
    page.goto(url, wait_until="domcontentloaded")
    page.get_by_text("Enter API Key", exact=True).click()
    page.locator("input[type=password]").last.fill(KEY)
    page.get_by_text("Save & Retry", exact=True).click()
    area = page.locator('[data-slot="input-area"]')
    editor = area.locator('[contenteditable="true"]').last
    send = area.get_by_role("button", name="Send", exact=True).last
    trigger = page.locator("[data-chat-skills]")
    history = []

    def press(button):
        if mobile:
            button.tap()
        else:
            button.click()

    def pick(name):
        expect(trigger).to_have_count(1)
        expect(trigger).to_be_in_viewport()
        press(trigger)
        option = page.locator(f'[data-skill-name="{name}"]:visible')
        press(option)
        expect(option).to_be_hidden()
        expect(trigger).to_have_attribute("data-active-skill", name)

    def chat(prompt, selected=None, base=BASE):
        number = len(requests) + 1
        editor.fill(prompt)
        press(send)
        answer = f"answer {number}"
        page.get_by_text(answer, exact=True).first.wait_for()
        send.wait_for()
        assert len(requests) == number, "A turn issued extra model requests"
        messages = requests[-1]
        systems = [m["content"] for m in messages if m["role"] == "system"]
        if selected is None:
            assert systems == ([base] if base else []), systems
        else:
            assert len(systems) == 1 and messages[0]["role"] == "system", systems
            if base:
                assert systems[0].startswith(base) and systems[0].count(base) == 1, systems
            for skill in SKILLS:
                assert systems[0].count(skill["prompt"]) == int(skill == selected), systems
        history.append(("user", prompt))
        turns = [(m["role"], m["content"]) for m in messages if m["role"] != "system"]
        assert turns == history, turns
        history.append(("assistant", answer))
        return systems

    # Preload a real custom system message through the native composer.
    editor.wait_for()
    area.get_by_role("button", name="Add files", exact=False).first.click()
    page.get_by_text("System Message", exact=True).last.click()
    page.get_by_text("System message...", exact=True).first.wait_for()
    editor.fill(BASE)
    press(send)
    page.get_by_text(BASE, exact=True).first.wait_for()
    assert not requests, "Saving a system message should not send a turn"

    pick("test-brief")
    initial = chat("first turn", SKILLS[0])
    saved_url = page.url
    page.reload(wait_until="domcontentloaded")
    page.get_by_text("answer 1", exact=True).first.wait_for()
    assert chat("after reload", SKILLS[0]) == initial
    pick("test-other")
    chat("switch skill", SKILLS[1])
    pick("test-brief")
    assert chat("switch back", SKILLS[0]) == initial
    pick("")
    chat("disable skill")

    # A fresh conversation must neither inherit the old text nor leave a
    # placeholder system message when its only skill is turned off.
    previous = history.copy()
    history.clear()
    page.goto(url, wait_until="domcontentloaded")
    page.get_by_text("Hello there", exact=True).first.wait_for()
    pick("test-other")
    chat("separate conversation", SKILLS[1], base="")
    pick("")
    chat("no system message", base="")
    page.goto(saved_url, wait_until="domcontentloaded")
    page.get_by_text("answer 5", exact=True).first.wait_for()
    history[:] = previous
    chat("back to original")

    # Local Markdown is only a system message, never a write to the shared catalog.
    press(trigger)
    page.locator("#chat-skills-dialog input[type=file]").set_input_files({
        "name": "SKILL.md", "mimeType": "text/markdown",
        "buffer": b'---\r\nname: "local-sample"\r\n---\r\n# Local\r\nKeep the original context.',
    })
    expect(trigger).to_have_attribute("data-active-skill", "local-sample")
    systems = chat("temporary skill", {"name": "local-sample"})
    assert systems[0].count("Keep the original context.") == 1
    pick("")
    chat("back to original after local import")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8081/")
    args = parser.parse_args()
    target = urlsplit(args.url)
    if (target.scheme not in {"http", "https"} or target.hostname not in {"127.0.0.1", "::1", "localhost"}
            or target.path not in {"", "/"} or target.username or target.query or target.fragment):
        parser.error("--url must be a local chat UI origin")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True, args=["--disable-gpu"])
        for label, profile in (("desktop", {"viewport": {"width": 1440, "height": 960}}),
                               ("mobile", pw.devices["iPhone 13"])):
            context = browser.new_context(**profile, service_workers="block")
            try:
                exercise(context, args.url, mobile=label == "mobile")
                print(f"{label}: skill selection, multi-turn messages, reload and isolation passed")
            finally:
                context.close()
        browser.close()


if __name__ == "__main__":
    main()
