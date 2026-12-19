"""Measure Open-Jev's speed with synthetic requests. Needs only Python.

On mimir only the hub's pod may call Open-Jev, so run it from there:

    kubectl --context mimir -n reasoning-hub exec -i deploy/hub -- python - < ops/bench_jev.py
"""

import json
import os
import random
import sys
import time
import urllib.request

URL = os.environ.get("JEV_URL", "http://jev.reasoning-hub.svc.cluster.local:8791/v1/systemone")
COUNT = int(os.environ.get("BENCH_COUNT", "200"))
WORDS = ("aircraft wing lift drag thrust syllabus lesson essay physics chemistry history schedule squadron "
         "problem answer explain method result energy force design review outline summary deadline").split()

try:
    from hub.router import QUESTIONS
except ImportError:
    sys.path.insert(0, os.getcwd())
    from hub.router import QUESTIONS


def ask(words: int, rng: random.Random) -> tuple[float, int]:
    text = "user: " + " ".join(rng.choice(WORDS) for _ in range(words))
    data = json.dumps({"state": text, "questions": QUESTIONS}).encode()
    request = urllib.request.Request(URL, data, {"Content-Type": "application/json"})
    start = time.perf_counter()
    with urllib.request.urlopen(request, timeout=300) as reply:
        body = json.load(reply)
    # The server counts both questions, so one sequence is half of the total.
    return time.perf_counter() - start, body["usage"]["input_tokens"] // 2


rng = random.Random(1)
ask(50, rng)
for target in (200, 1000, 3000):
    runs = [ask(int(target * 0.9), rng) for _ in range(COUNT)]
    seconds = sorted(r[0] for r in runs)
    print(f"{target:>5} tokens (measured about {sum(r[1] for r in runs) // COUNT}): "
          f"P50 {seconds[COUNT // 2]:.2f} s  P95 {seconds[int(COUNT * 0.95) - 1]:.2f} s  n={COUNT}", flush=True)
