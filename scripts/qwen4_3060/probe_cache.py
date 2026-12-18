"""Local single-slot cache regression. Run while idle: the test displaces the live prompt.

Print JSON Lines. Exit 0 only if both new prefixes are cold, all five replies
are correct, and the immediate and both restored follow-ups meet both limits.
"""
import argparse
from contextlib import closing, contextmanager
import ctypes
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time


MODEL = "qwen4-35b-a3b-uncensored"


def report(**fields):
    print(json.dumps(fields, separators=(",", ":")), flush=True)


@contextmanager
def local(key, path, payload=None):
    # No environment proxy, redirect handling or address override for this key.
    with closing(HTTPConnection("127.0.0.1", 18081, timeout=900 if payload else 10)) as conn:
        conn.request("POST" if payload else "GET", path, json.dumps(payload) if payload else None,
                     {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"{path} HTTP {response.status}")
            yield response


class PerformanceInfo(ctypes.Structure):
    _fields_ = ([("cb", ctypes.c_ulong)] + [(name, ctypes.c_size_t) for name in
                 "total limit peak physical available cache kernel paged nonpaged page".split()] +
                [("counts", ctypes.c_ulong * 3)])


@contextmanager
def memory_lows():
    lows = {}
    if os.name != "nt":
        yield lows
        return
    stop = threading.Event()

    def monitor():
        info = PerformanceInfo(ctypes.sizeof(PerformanceInfo))
        while ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(info), info.cb):
            for field, pages in (("min_free_ram_mib", info.available),
                                 ("min_commit_headroom_mib", info.limit - info.total)):
                mib = pages * info.page // (1024 * 1024)
                lows[field] = min(lows.get(field, mib), mib)
            if stop.wait(1):
                break

    worker = threading.Thread(target=monitor, daemon=True)
    worker.start()
    try:
        yield lows
    finally:
        stop.set()
        worker.join()


def chat(key, messages):
    body = {"model": MODEL, "messages": messages, "temperature": 0, "max_tokens": 24,
            "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False},
            "stream": True, "stream_options": {"include_usage": True}}
    content, usage, timings = [], {}, {}
    first = finish = None
    start = time.perf_counter()
    with local(key, "/v1/chat/completions", body) as response:
        for line in response:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            event = json.loads(data)
            if event.get("error"):
                raise RuntimeError("SSE error")
            usage.update(event.get("usage") or {})
            timings.update(event.get("timings") or {})
            for choice in event.get("choices", []):
                text = choice.get("delta", {}).get("content") or ""
                if text.strip() and first is None:
                    first = time.perf_counter() - start
                content.append(text)
                finish = choice.get("finish_reason") or finish
        else:
            raise RuntimeError("Missing SSE [DONE]")
    if first is None or finish != "stop":
        raise RuntimeError("Missing or truncated answer")
    total = usage["prompt_tokens"]
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", timings.get("cache_n"))
    if not isinstance(cached, int) or not 0 <= cached <= total or total <= 0:
        raise RuntimeError("Missing or inconsistent cache counters")
    return "".join(content), {
        "prompt_tokens": total, "cached_tokens": cached, "hit_rate": cached / total,
        "processed_tokens": timings["prompt_n"], "prompt_ms": timings["prompt_ms"],
        "ttft_s": first, "elapsed_s": round(time.perf_counter() - start, 3),
    }


def run(args):
    path = Path(os.environ["LOCALAPPDATA"]) / "Qwen4-3060" / "api.key"
    key = path.read_text(encoding="utf-8-sig").strip()
    if not key:
        raise RuntimeError("Empty api.key")
    with local(key, "/props") as response:
        ctx = json.load(response)["default_generation_settings"]["n_ctx"]
    targets = {"A": args.a_tokens, "B": args.b_tokens}
    if min(targets.values()) < 256 or max(targets.values()) + 256 > ctx:
        raise RuntimeError(f"Use prompt targets between 256 and {ctx - 256}")
    report(event="start", n_ctx=ctx, targets=targets, min_hit=args.min_hit, max_ttft_s=args.max_ttft)
    histories = {"A": [], "B": []}
    codes = secrets.SystemRandom().sample(range(100000, 1000000), 6)
    failed = []
    for step, mode in (("A1", "cold"), ("A2", "same"), ("B1", "cold"),
                       ("A3", "restore"), ("B2", "restore")):
        with local(key, "/slots") as response:
            slots = json.load(response)
            if len(slots) != 1 or slots[0].get("is_processing") is not False:
                raise RuntimeError("Requires one idle slot. Stop other requests and retry.")
        name, turn = step[0], int(step[1]) - 1
        history = histories[name]
        numbers = codes[:3] if name == "A" else codes[3:]
        question = f"What is the {('red', 'blue', 'gold')[turn]} code? Return only the six digits."
        if not history:
            # These fillers are single tokens on Qwen4. Always report actual server counts.
            filler = (" tree" if name == "A" else " green") * (targets[name] - 74)
            question = (f"{name} ledger: red={numbers[0]}, blue={numbers[1]}, gold={numbers[2]}. "
                        f"Ignore the filler below.\n{filler}\n{question}")
        history.append({"role": "user", "content": question})
        with memory_lows() as memory:
            answer, stats = chat(key, history)
        history.append({"role": "assistant", "content": answer})
        correct = bool(re.fullmatch(rf"\s*{numbers[turn]}[.。]?\s*", answer))
        hit, ttft = stats["hit_rate"], stats["ttft_s"]
        passed = correct and (hit < .10 if mode == "cold" else hit >= args.min_hit and ttft <= args.max_ttft)
        if not passed:
            failed.append(step)
        report(event="turn", step=step, mode=mode, correct=correct, passed=passed,
               **{k: round(v, 5) for k, v in stats.items()}, **memory)
    report(event="summary", passed=not failed, failed_steps=failed)
    return int(bool(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--a-tokens", type=int, default=41000)
    parser.add_argument("--b-tokens", type=int, default=30000)
    parser.add_argument("--min-hit", type=float, default=.90, help="Minimum follow-up cache fraction")
    parser.add_argument("--max-ttft", type=float, default=15, help="Maximum follow-up TTFT in seconds")
    args = parser.parse_args()
    if not 0 < args.min_hit <= 1 or not 0 < args.max_ttft < float("inf"):
        parser.error("Expected 0 < min-hit <= 1 and positive finite max-ttft")
    try:
        raise SystemExit(run(args))
    except (OSError, HTTPException, KeyError, ValueError, TypeError, RuntimeError) as exc:
        # Never print the request headers, server error body or key file.
        report(event="summary", passed=False, error=str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)
        raise SystemExit(2)
