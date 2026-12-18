import os
import urllib.request
import json
import time

url = "http://127.0.0.1:8080/v1/chat/completions"
headers = {"Content-Type": "application/json", "Authorization": "Bearer " + os.environ["BONSAI_API_KEY"]}

tests = [
    ("Thinking OFF (enable_thinking: false)", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("Reasoning Low", {"reasoning_effort": "low"}),
    ("Reasoning Medium", {"reasoning_effort": "medium"}),
    ("Reasoning XHigh (Default)", {"reasoning_effort": "xhigh"}),
    ("Budget 50 tokens", {"thinking_budget_tokens": 50}),
    ("Budget 150 tokens", {"thinking_budget_tokens": 150}),
]

for name, extra in tests:
    payload = {
        "model": "bonsai",
        "messages": [{"role": "user", "content": "请用一句话解释什么是光速？"}],
        "max_tokens": 300,
        "temperature": 0.7,
        **extra
    }
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=60) as resp:
            elapsed = time.time() - t0
            data = json.loads(resp.read().decode("utf-8"))
            msg = data["choices"][0]["message"]
            timings = data.get("timings", {})
            rc = msg.get("reasoning_content", "")
            c = msg.get("content", "")
            print(f"=== {name} ===")
            print(f"  Reasoning: {len(rc)} chars | Content: {len(c)} chars | Total elapsed: {elapsed:.2f}s")
            print(f"  Predicted speed: {timings.get('predicted_per_second', 0):.2f} t/s | Prompt speed: {timings.get('prompt_per_second', 0):.2f} t/s | Tokens: {timings.get('predicted_n')}")
            if rc:
                print(f"  Thinking snippet: {rc[:60].strip()}...")
            print(f"  Answer: {c.strip()}")
            print()
    except Exception as e:
        print(f"=== {name} FAILED: {e} ===")
