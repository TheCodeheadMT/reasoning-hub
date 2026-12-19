"""Send one synthetic chat through the hub: python ops/ask.py auto hub-reasoning gemma-4-12b

Reads HUB_URL and HUB_KEY from .env in the current folder. Needs only Python.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROMPT = "A train goes 150 km in 2 hours. Give its average speed, then explain lift in four sentences."


def ask(url: str, key: str, model: str) -> bool:
    body = {"model": model, "max_tokens": 4000, "messages": [{"role": "user", "content": PROMPT}]}
    request = urllib.request.Request(f"{url.rstrip('/')}/v1/chat/completions", json.dumps(body).encode(),
                                     {"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            reply = json.load(response)
    except urllib.error.HTTPError as problem:
        print(f"{model}: HTTP {problem.code} {problem.read().decode()[:300]}")
        return False
    except OSError as problem:
        print(f"{model}: cannot reach the hub: {problem}")
        return False
    tokens = reply["usage"]["completion_tokens"]
    text = reply["choices"][0]["message"].get("content") or ""
    print(f"{model}: answered by {reply['model']}, {tokens} tokens, {tokens / (time.perf_counter() - start):.0f} "
          f"tokens/s\n  {ascii(text[:120]) if text else 'EMPTY REPLY (the model spent its tokens thinking)'}")
    return bool(text)


if __name__ == "__main__":
    lines = Path(".env").read_text(encoding="utf-8").splitlines()
    env = dict(line.strip().split("=", 1) for line in lines if "=" in line)
    results = [ask(env["HUB_URL"], env["HUB_KEY"], model) for model in sys.argv[1:] or ["auto"]]
    sys.exit(not all(results))
