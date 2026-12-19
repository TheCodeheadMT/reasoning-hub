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
| 2026-12-18 | Step 3 | **Deployed to mimir** through Argo CD (`mimir-gitops` at `685f6ba`). Synced and Healthy. Real chats through the 27B work: `auto`, both tiers, named model and streaming. The thinking switch works on Qwen3.8. Bad key 401, external 403, disallowed class 403, unloaded model 503. The hub reaches vLLM but not the internet, the LAN, Argo CD or the Kubernetes API. Another app's pod cannot reach the hub directly. |
| 2026-12-18 | mimir | The GPU power cap is now 370 W, not 280 W. The 27B decodes at 26.4 tokens/s, up from 10.1, but the GPU still throttles to 525-660 MHz while reporting 350-369 W at 43-45 C. |
| 2026-12-18 | Step 1 | Prepared, not deployed. Added `hub-profile`, three model Deployments, GPU sharing, Open-Jev for CPU and GPU, and the `mimir-up.sh` change. Reviewed the Open-Jev code at the pinned commit: no unsafe loading, no network use at run time. 96 tests pass; six breakages of `hub-profile` were all caught. |
| 2026-12-18 | Step 1 | Ran the real Open-Jev on the PC's CPU with the hub. Scores look sensible on 7 hand-written prompts. It is too slow on a CPU to route live (see DESIGN.md section 5), so shadow mode no longer makes chats wait for it. |
| 2026-12-18 | PC | PyTorch crashes at random on the PC's RTX 5090 in Docker, even on a basic comparison, with CUDA 12.8 and 13.2 builds. The GPU version of Open-Jev is therefore untested until it runs on mimir. |
| 2026-12-18 | Step 1 | **Rolled out to mimir** (`mimir-gitops` at `1e7c74b`). Switched profiles 12 times in three rounds (`pair` x6, `router` x3, `solo` x3) with no failed load, ending on the 27B. `pair` takes about 2.5 min to load, `router` 1.2 to 1.5, `solo` 1.75. Only the hub can reach Open-Jev, checked from pods in `llm` and `reasoning-hub`; Open-Jev can reach nothing. |
| 2026-12-18 | Step 1 | Open-Jev on the GPU first returned 500 for every request while its health check passed. PyTorch 2.14 compiles a Triton kernel at run time, which needs a C compiler and a writable home. Fixed with `TORCH_DISABLE_NATIVE_JIT=1`. P95 is now 0.30 s at 1,000 tokens, so the gate is met. |

### Open after step 1

- **The small Qwen models often think until they hit the token limit and return an empty reply.** With thinking on and 4,000 tokens, one easy prompt ran out 6 of 6 times on `qwen3.5-4b`, 4 of 5 on `qwen3.5-9b` called by name, and 1 of 5 on `qwen3.5-9b` through `hub-reasoning`. Gemma 4 12B never did (about 560 tokens). `hub-document` turns thinking off and is not affected. `hub-reasoning` now prefers Gemma, but only one lab model is loaded at a time, so load Gemma (`hub-profile pair gemma-4-12b`) to avoid this. If the 9B is the one loaded, it still answers.
- `hub-profile` trusts the health check, so it would not notice a model that is healthy but fails every request, as Open-Jev did.
- The updated `mimir-up.sh` still has to be copied to mimir by hand.

### Open after step 3

- New images are not deployed automatically. Change `newTag` in `mimir-gitops` to release one.

### Open after step 2

- Not yet run against a real provider.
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

### Problem 1: GPU throttled by a false power reading (open, worked around)

**Superseded:** the live diagnosis is in `Local_Inference/IMPLEMENTATION_PLAN.md`. A new power supply, new cables and the second BIOS did not help, so the card's own power sensor is the main suspect. The cap is deliberately 370 W and must not go higher. The first findings below are kept as a record.

Under load the GPU ran at 100% use but only 225 MHz, and the driver gave the software power cap as the reason. The 27B decoded at 10.1 tokens/s.

| | Core clock | Reported power | Cap | Temperature |
|---|---|---|---|---|
| Idle | 210 MHz | 232 W | 280 W | 44 C |
| Busy | 225 MHz | 328 W | 280 W | 49-53 C |

232 W at idle and 44 C do not fit together. The likely cause is a wrong power reading, from a loose or bad PCIe power cable or a faulty sensor on the card. This was not confirmed.

### Problem 2: `hello-llm` is crashing (fixed 2026-12-18)

The Secret `llm-key` in namespace `hello` exists, but its value is empty. The app exits with "Missing credentials". It needs the same value as `vllm-api-key` in `llm`.
