import urllib.request
import json
import time

url = "http://localhost:8080/v1/chat/completions"
headers = {"Content-Type": "application/json"}
payload = {
    "messages": [
        {"role": "user", "content": "请用中文写一首四句的秋天短诗。"}
    ],
    "max_tokens": 200,
    "temperature": 0.7,
}

data_bytes = json.dumps(payload).encode("utf-8")
req = urllib.request.Request(url, data=data_bytes, headers=headers)

t0 = time.time()
try:
    with urllib.request.urlopen(req, timeout=60) as response:
        res_bytes = response.read()
        dt = time.time() - t0
        data = json.loads(res_bytes.decode("utf-8"))
        choice = data["choices"][0]
        msg = choice["message"]
        print("=== 思维链 (Thinking) ===")
        print(msg.get("reasoning_content", "").strip())
        print("\n=== 正式回答 (Answer) ===")
        print(msg.get("content", "").strip())
        print("\n=== 耗时与吞吐 (Timings) ===")
        timings = data.get("timings", {})
        print(f"总耗时: {dt:.2f} 秒")
        print(f"提示词处理 (Prompt Tokens/s): {timings.get('prompt_per_second', 'N/A')}")
        print(f"生成速度 (Predicted Tokens/s): {timings.get('predicted_per_second', 'N/A')}")
        print(f"生成 Token 数: {timings.get('predicted_n', 'N/A')}")
except Exception as e:
    print(f"Error: {e}")
