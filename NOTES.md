# Notes

## Decisions

| Date | Decision | By |
|---|---|---|
| 2026-12-18 | Design and plan first, then build | User |
| 2026-12-18 | Run on mimir | User |
| 2026-12-18 | Use Open-Jev for routing. It only advises; plain gateway code enforces the PII rule. | User, design |
| 2026-12-18 | Qwen models are fine for the prototype. Academy use is still an open question. | User |
| 2026-12-18 | Test smaller and swappable local models on mimir (GPU profiles) | User, design |
| 2026-12-18 | Test real external APIs. Public data only, $10 monthly cap proposed. | User, design |
| 2026-12-18 | Working files, code and notes go in this repo | User |

## Progress

| Date | Step | What happened |
|---|---|---|
| 2026-12-18 | Design | Wrote revisions 1 and 2. mimir was unreachable from the PC, so its capacity is unchecked. |
| 2026-12-18 | Step 0 | Read-only check of mimir, plus one short test prompt. Healthy except for the two problems below. |
| 2026-12-18 | Step 2 | Built the gateway core and external proxy. 75 tests pass. Gate met with a fake provider: 9,408 combinations of header, model, app, content, streaming and Open-Jev state. Ten safety checks were removed one at a time and the tests caught each one. Also run as a real server against fake models. |
| 2026-12-18 | Step 3 | Image and CI done: `ghcr.io/thecodeheadmt/reasoning-hub`, tagged by commit. Manifests rehearsed on a temporary local cluster: chat, streaming, 401 on a bad key, blocked outsiders, no internet from the hub, log kept across a restart. The hub could still reach the Kubernetes API there (refused with 403); recheck on mimir. Not deployed to mimir yet. |
| 2026-12-18 | mimir | `hello-llm` is healthy again. After a restart the GPU still reports 233 W while idle at 35 C and 210 MHz, so the power fault remains. |

### Open after step 2

- Not yet run against a real model, real Open-Jev or a real provider.
- Open-Jev starts in `shadow` mode: it is logged, and the simple rule decides. Its thresholds (0.5 reasoning, 0.2 personal information) are placeholders until step 5.
- Rate limits, token budgets, the bounded queue and MCP come in step 6.

## mimir check, 2026-12-18

| Item | Result |
|---|---|
| Node | Ready, no memory or disk pressure, k3s v1.36.7 |
| RAM | 58.7 GiB usable, 27.2 GiB in use |
| GPU | 1 slot advertised, 20.8 GiB in use by the 27B |
| 27B context cache | 34,952 tokens, so only one full 32,768-token request fits at a time |
| Argo CD | 5 apps Synced at `164f4b6`; 4 Healthy, `hello-llm` Degraded |
| Web | `llm.lan` 401 without a key (correct), `chat.lan` 200, `argocd.lan` 200, `hello.lan` 503 |
| Free disk | Not measured: SSH refused this PC's key |

### Problem 1: GPU throttled to 225 MHz (open)

Under load the GPU ran at 100% use but only 225 MHz, and the driver gave the software power cap as the reason. The 27B decoded at 10.1 tokens/s.

| | Core clock | Reported power | Cap | Temperature |
|---|---|---|---|---|
| Idle | 210 MHz | 232 W | 280 W | 44 C |
| Busy | 225 MHz | 328 W | 280 W | 49-53 C |

232 W at idle and 44 C do not fit together. The likely cause is a wrong power reading, from a loose or bad PCIe power cable or a faulty sensor on the card. This is not confirmed. **Do not raise the power cap until it is.**

### Problem 2: `hello-llm` is crashing (fixed 2026-12-18)

The Secret `llm-key` in namespace `hello` exists, but its value is empty. The app exits with "Missing credentials". It needs the same value as `vllm-api-key` in `llm`.
