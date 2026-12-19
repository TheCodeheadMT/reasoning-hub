# Reasoning Hub prototype on Kubernetes: design and build plan

Status: revision 2, 2026-12-18. Steps 2 and 3 are done. Revision 2 adds swappable test models (section 5) and real external API keys (section 6). Decisions are logged in [NOTES.md](NOTES.md).

## 1. Summary

The prototype is one small gateway service on `mimir`. It gives apps a chat API and an MCP server, enforces the data rule, and sends each request to the right model. [Open-Jev](https://github.com/Zefan-Cai/Open-Jev) advises the gateway on which tier a request needs.

Three facts shape the design:

1. **Open-Jev is a decision model, not a gateway.** It takes a text and some questions and returns probabilities. It does not proxy chat, stream, hold API keys, count tokens or call other models. The hub needs its own gateway, and Open-Jev sits behind it.
2. **mimir has one 24 GB GPU, and the current 27B model fills it.** Smaller models make room for two at once, or for one model plus Open-Jev. GPU profiles switch between these setups.
3. **A probability cannot guarantee the PII rule.** Plain code enforces it. Open-Jev can make a request more restricted, never less.

**Before Academy use:** Qwen is approved for this prototype. It still needs an answer before it goes on an Academy system. See section 8.

## 2. Scope

| In the prototype | Left out, and why |
|---|---|
| OpenAI-style chat API, with streaming | USAFA SSO: needs USAFA IT. Per-app keys stand in. |
| MCP server with two tools | Knowledge Base and agent sandbox: separate projects |
| Document and reasoning tiers | A separate large reasoning model: no hardware for it on mimir |
| Data class on every request | AWS GovCloud: no account yet |
| Swappable local test models | Automatic model loading per request: swaps are a command |
| Real commercial APIs, public data only | |
| Per-app keys, token budgets, rate limits | High availability: mimir is one node |
| A usage log without prompt text | JETi traffic: see below |

JETi does not fit. It averages 172,001 tokens over 3.9 model calls, about 44,000 tokens a call, and the local models are capped at 32,768 or less.

Use only synthetic data. mimir is a lab machine with no authorization to operate (ATO), so no real cadet PII or CUI goes on it.

## 3. Architecture

```
 apps, curl, Codex/Cursor
          |  http://hub.lan   /v1/chat/completions   /v1/models   /mcp
          v
 +----------------------- namespace: reasoning-hub -----------------------+
 |  hub (FastAPI, 1 replica, no internet access)                          |
 |   1 authenticate the app key                                           |
 |   2 set the data class        (plain code)                             |
 |   3 check rate limit, budget  (SQLite on a PVC)                        |
 |   4 choose the tier  -------> jev (Open-Jev 2B, internal only)         |
 |   5 choose the supplier       (plain code)                             |
 |   6 forward, stream, log usage                                         |
 |                    |                                                   |
 |                    +--------> external-proxy  ------> paid APIs        |
 |                               holds the API keys; public data only     |
 +------------------------------------------------------------------------+
          |
          v
 namespace: llm    vllm-fast, vllm-lab-*   small test models, swappable
                   vllm-qwen               the current 27B (exists)
```

### Components

| Component | Choice | Reason |
|---|---|---|
| Gateway | Python, FastAPI, own repo | Same stack and CI pattern as `hello-llm` |
| Router model | Open-Jev 2B, pinned commit and weights, CPU or GPU by profile | The only size that fits beside other models |
| External access | `external-proxy`, a separate pod from the same image | The only pod with API keys or internet access |
| State | SQLite on a `local-path` volume | One replica and one node. Move to Postgres with a second replica. |
| Deployment | Kustomize in `mimir-gitops`, synced by Argo CD | The pattern your mimir plan already sets |
| Ingress | Traefik, `hub.lan` | Same as `llm.lan` |

### Tiers

| Tier | Served by | Thinking | Output cap | Planned share of chat (proposal) |
|---|---|---|---|---|
| `hub-document` | the fast 4B model | off | 1,000 tokens | 85% |
| `hub-reasoning` | the lab model (9-12B) | on | 4,000 tokens | 15% |

If only one model is loaded, both tiers use it with these settings. External models are used only when a request names one. `auto` and the tiers always stay local. The models stand in for the real tiers: they test routing, not the quality of a 550-675B model.

## 4. Request rules

### Data class

Four classes: `public`, `internal`, `pii`, `cui`. Each app key has a default class and a list of allowed classes.

1. Take the class from the `X-Data-Class` header, or the key's default if it is missing. A new key defaults to `pii`.
2. Pattern checks (Social Security number, email, phone, ID formats) can raise the class to `pii`.
3. Open-Jev's answer to "does this contain personal information?" can raise it to `pii`.
4. Nothing lowers the class.

| Class | Local models | External APIs |
|---|---|---|
| `public` | yes | yes, if Open-Jev answered and the key allows it |
| `internal` | yes | no |
| `pii`, `cui` | yes | **never** |

Keeping `internal` on prem is my assumption. The proposal does not define that class.

The supplier check runs last, immediately before the request is sent, so no earlier bug can skip it.

### Tier and model

- `model: "auto"`: Open-Jev is asked one yes/no question, "does this need multi-step reasoning?" Above a threshold, the request goes to `hub-reasoning`.
- A named model is honored if the data class allows it. Otherwise the hub returns 403. It never swaps models silently.
- `/v1/models` lists only the models that are loaded or enabled now. A model that is not loaded returns 503 with the command that loads it.
- For a named external model, the hub waits up to 30 s for Open-Jev's PII answer. With no answer, it returns 503.
- The log records the tier, probability, threshold and reason for every request.

### When something fails

| Failure | Behavior |
|---|---|
| Open-Jev is slow, down or returns an error | Use a simple length-and-keyword rule, and stay on prem |
| vLLM is full | Wait in a bounded queue, then 429 with `Retry-After` |
| The local model is down or not loaded | 503. Restricted requests never go external. |
| Budget is spent | 429 that names the budget |

### Handling Open-Jev's limits

| Limit, from its code and docs | What the hub does |
|---|---|
| It is slow on a CPU | In shadow mode the hub does not wait for it, except when its answer could refuse the request. The answer is logged when it arrives. |
| A lock allows one inference at a time | One call in flight. Others wait briefly, then use the simple rule. |
| A client timeout does not stop the inference | After a timeout, pause calls until Open-Jev is free |
| Input over 4,096 tokens is rejected with a 422 | For the tier question, send the system prompt and the latest message, trimmed |
| Cost grows with the number of candidates | Two yes/no questions, so two sequences per request |
| No authentication; it also serves demo pages | No Ingress. A NetworkPolicy admits only the hub. |

Because the text sent to Open-Jev may be trimmed, its PII answer covers only what it saw. **Known limit:** the pattern checks find numbers, email addresses and CUI markings. They cannot find a bare name or a description of a person. For those, the declared class and Open-Jev are the only checks, and Open-Jev can be wrong. Images and files cannot be read, so they count as `pii`.

The pattern checks scan the whole request, and a request that was trimmed is not eligible for external supply.

## 5. Models and GPU profiles

### The answer in short

Yes, a smaller Qwen frees enough room to load other models beside it. Use `pair` for most testing.

| Profile | On the GPU | GPU memory set aside | Open-Jev | Use it for |
|---|---|---|---|---|
| `pair` (default) | fast model + one lab model | 27% + 55%; 17.3 to 18.4 GiB measured | CPU | Two real tiers, comparing lab models |
| `router` | one lab model + Open-Jev | 55% + 4.4 GiB; 15.8 to 16.9 GiB measured | GPU | Testing routing at realistic speed |
| `solo` | one large model | 92% = about 22 GiB | CPU | Today's 27B, or a larger candidate |

The GPU has 24 GiB.

### Candidate models

Sizes are the weight files on Hugging Face, read 2026-12-18. All six are Apache-2.0 and need no access request.

| Model | Weights | Role | Developer |
|---|---|---|---|
| `cyankiwi/Qwen3.5-4B-AWQ-4bit` | 3.8 GiB | fast | Alibaba, community-quantized |
| `cyankiwi/Qwen3.5-9B-AWQ-4bit` | 8.4 GiB | lab, second | Alibaba, community-quantized |
| `google/gemma-4-12B-it-qat-w4a16-ct` | 9.6 GiB | lab, first | Google (US), quantized by Google for vLLM |
| `ibm-granite/granite-4.2-8b-fp8` | 9.0 GiB | lab, third | IBM (US) |
| `openai/gpt-oss-20b` | 12.8 GiB | solo | OpenAI (US) |
| `RedHatAI/Qwen3.8-27B-INT4` | 18.1 GiB | solo, already on mimir | Alibaba, quantized by Red Hat |

A lab model gets 13.2 GiB, so a 9.6 GiB model keeps about 3 GiB for context after overhead. Start at a 16,384-token context limit. Lower it if vLLM will not start, or raise it if vLLM reports room. Testing the US models now also prepares the exit described in section 8.

The fast, first two lab and 27B models total about 40 GB on disk. The 2 TB drive filled up once before, so check `df -h /models` before each download.

### How it works

1. **Share the GPU.** Turn on time-slicing in the GPU Operator so the node advertises 3 GPU slots instead of 1. This is a ConfigMap and one patch, and it needs no reboot.
2. **One Deployment per model** in `mimir-gitops/platform/`, each at `replicas: 0`, with its own pinned revision, parser flags and memory fraction. Argo CD ignores `replicas`, as it already does for vLLM and Ollama.
3. **One command to switch:** `hub-profile pair gemma-4-12b`. It scales the old models to 0, waits for GPU memory to clear, then starts the new ones **one at a time**.
4. **Adding a model** means one download, one Deployment and one entry in the hub's model list.

### Risks of sharing

- **Time-slicing does not isolate memory.** Kubernetes will no longer stop two large models from starting together, as it does today. Only `hub-profile` and the memory fractions prevent it, so always switch with the script.
- **Models slow each other down** when both are busy. Measure speed with one model active, and say which profile was used.
- **`mimir-up.sh` starts the 27B by default.** The old version would collide with `pair`. Install the updated version, which stops the other models first, before using `pair` or `router`.
- **`hello-llm` and Open WebUI expect `qwen3.8-27b`.** They fail while another profile is active, until they point at the hub.

### System memory

mimir has 58.7 GiB of usable RAM, checked live on 2026-12-18. With the 27B loaded, 27.2 GiB is in use.

| Workload | `pair` request | `solo` request |
|---|---|---|
| Models | 2 x 6 GiB | 16 GiB |
| Open-Jev 2B on CPU (limit 14 GiB) | 10 GiB | 10 GiB |
| Open WebUI, hello-llm | 1.1 GiB | 1.1 GiB |
| hub and external-proxy | 0.5 GiB | 0.5 GiB |
| **Total** | **23.6 GiB** | **27.6 GiB** |

Argo CD, the GPU Operator and k3s come on top. The 6 GiB per small model is my estimate, to check in step 1. Both profiles fit with room to spare.

**Open-Jev is slow on a CPU.** On the PC's i9-14900K, two questions took 2.6 s at 250 tokens, 10.6 s at 1,000 and 30 s at 2,900 (P50, 6 runs each). mimir's 9950X had a P95 of 1.8 s, 7.7 s and 24 s (20 runs each). Live routing therefore needs the `router` profile.

**On mimir's GPU it meets the target.** P95 with nothing else running: 0.10 s at 250 tokens, 0.30 s at 1,000 and 0.91 s at 2,900 (200 runs each). With three chats generating on Gemma: 0.26 s, 0.83 s and 2.20 s (60 runs each).

## 6. External API keys

### Setup

You create the key at the provider and put it in the cluster yourself. It never goes in Git, in chat or through me. On mimir, this prompts for the key and keeps it out of shell history:

```bash
read -rsp 'API key: ' K && printf %s "$K" | kubectl -n reasoning-hub create secret generic external-openai --from-file=key=/dev/stdin; unset K
```

Use a key made only for this test, with a low spending limit set at the provider.

### Rules

| Control | Setting |
|---|---|
| Default | Off. `EXTERNAL_ENABLED=true` turns it on, and removing it is the kill switch. |
| Data | `public` only, checked by the hub and again by `external-proxy` |
| Apps | Only app keys marked `external: true` |
| Spending | $10 a month in total and 4,000 output tokens a request, both configurable |
| Prices | Kept in config. A model with no price is refused. |
| Headers | App names and user details are not sent to the provider |

The hub reserves the worst-case cost before it sends a request and corrects it afterward, so parallel requests cannot overshoot the cap.

### Providers

One adapter covers any API that follows the OpenAI chat format: a base URL, a key and a model list. Start with one provider. Your proposal uses `gpt-6-luna`, at $0.10 per million input tokens and $0.50 output. At that price a reasoning message (3,000 tokens in, 2,000 out) costs about $0.0013, so 1,000 of them cost about $1.30. Confirm the price with the provider first.

A mock provider stays in the test suite, so CI needs no key and the PII tests never risk a real call.

## 7. Security

- Containers run as non-root, with a read-only root filesystem and no added capabilities.
- NetworkPolicies: the hub may reach only DNS, the local models, Open-Jev and `external-proxy`. Open-Jev may reach nothing. `external-proxy` may reach DNS and the public internet on port 443, but no LAN addresses. Standard policies cannot filter by hostname, so its provider list is enforced in code.
- App keys are stored as hashes. The vLLM and provider keys are Secrets created by hand and never committed.
- Logs hold app, time, data class, tier, supplier, token counts and latency. **They never hold prompt or reply text**, because no data owner has approved keeping it.
- The Open-Jev image is built from commit `bd4118882f733574a3250a4b65fe4d884130c08b` after a code review. Its Dockerfile pins the weights by revision and verifies the package checksums.
- `hub.lan` is plain HTTP, so keys cross the LAN unencrypted. Accept this for synthetic data only, and add TLS before wider use.
- **Known bypass:** `llm.lan`, Open WebUI and `hello-llm` reach vLLM directly. Until they move behind the hub, it is not the single control point.

## 8. Qwen and the FY2026 NDAA

**Decided 2026-12-18: Qwen is fine for this prototype.** The question below is only about Academy systems.

Open-Jev's 2B, 9B and 27B releases all use Qwen base models, and so does `qwen3.8-27b`. Your white paper says the hub will use models "from a U.S. or allied developer".

What I found:

- [Section 1532](https://agora.eto.tech/instrument/2694) requires DoD to remove AI from DeepSeek and High Flyer. Qwen is not in that group.
- It has a second category, "covered artificial intelligence company", which includes companies on the 1260H list or based in a covered nation. China is [a covered nation](https://www.everycrsreport.com/files/2026-07-06_IF13197_040ec0186a0ab2f122d18ba43dc6b3c14e7f285e.html). For these, the Secretary must *consider* guidance to exclude them, and contractors are bound if it is issued.
- Alibaba was [added to the 1260H list in June 2026](https://techcrunch.com/2026/06/08/pentagon-says-alibaba-baidu-byd-and-unitree-support-chinas-military/).
- I did not find out whether that guidance has been issued. This is not legal advice; ask USAFA legal or the CIO's office.

**Recommendation:** build on mimir with Qwen and synthetic data, and treat both models as replaceable. Do not put either on an Academy system until you have an answer.

The gateway reaches each model over HTTP, so replacing a chat model is a profile change, and section 5 lists US candidates. Replacing Open-Jev's base is real work: its adapter and decision head are trained for Qwen, so another base needs retraining and may need loader changes. The cheaper exit is a different classifier behind the same interface.

## 9. Build plan

Each step ends with a gate. Do not start the next step until it passes.

### Step 0: Prepare mimir
- Done 2026-12-18: the cluster is reachable and healthy, and Git matches it. Results are in [NOTES.md](NOTES.md).
- The GPU power sensor fault remains, with a 370 W cap as the workaround. 1.7 TB of disk is free.
- Run `git pull` in `D:\code\mimir-gitops`. The local clone is five commits behind GitHub and lacks the vLLM crash fix, so do not apply manifests from it. Argo CD reads GitHub, which is current.

**Gate:** all checks pass, Git matches the cluster, and at least 8 GiB of memory is free with vLLM running.

### Step 1: Shared GPU and Open-Jev speed
- The card runs slow because of a false power reading (see [NOTES.md](NOTES.md)). Speeds compare models with each other on this card. They do not show what a healthy card would do.
- Turn on time-slicing. Add the fast and first two lab models, `hub-profile`, and a profile option in `mimir-up.sh`.
- Review the Open-Jev code, then build its CPU and GPU images. Run it with no Ingress.
- Send 200 synthetic requests, two yes/no questions each, at 200, 1,000 and 3,000 tokens. Record P50, P95 and peak memory, on CPU under `pair` and on GPU under `router`.

**Gate:** each profile starts cleanly three times in a row and returns to `solo` with the 27B working. Open-Jev's P95 is 2 s or less at 1,000 tokens on at least one of CPU or GPU.
**If Open-Jev is too slow:** run it in shadow mode, where it logs its opinion and the simple rule decides. The rest of the plan still works.

### Step 2: Gateway core
- Chat API with streaming, app keys, data class, supplier check, model list, local and external adapters, usage log.
- Write the data-rule tests first.

**Gate:** tests prove that no `pii` or `cui` request reaches the mock provider for any combination of header, key, named model, Open-Jev answer and failure.

### Step 3: Deploy through GitOps
- Code and CI live in this repo, `TheCodeheadMT/reasoning-hub`. Manifests go in `mimir-gitops/workloads/reasoning-hub/`, with `apps/reasoning-hub.yaml`.
- Add NetworkPolicies, the volume, Secrets and the `hub.lan` Ingress.

**Gate:** Argo CD shows Synced and Healthy. A chat through `hub.lan` works, a bad key gets 401, and a test pod cannot reach Open-Jev.

### Step 4: Turn on the external API
- You create the provider key and the Secret. Set the $10 cap and enable one app.

**Gate:** a `public` request gets a real reply and its logged cost matches the provider's usage page. A `pii` request gets 403. With the cap set to $0.01, the hub stops at the cap. The kill switch works.

### Step 5: Turn on routing and compare models
- Write and hand-label about 300 synthetic Academy-style prompts. Use 100 to set thresholds and keep 200 for the test.
- Compare Open-Jev with the simple rule and with "always document".
- Run the same prompts through each lab model and the external model. Record quality, speed and cost in one table.

**Gate:** Open-Jev beats the simple rule on the 200 held-out prompts. If it does not, keep it in shadow mode. This is a real possibility: in its own support-routing test, the 2B model scored 64.8% and a basic keyword search scored 82.4%.

### Step 6: Limits and MCP
- Budgets, rate limits, the bounded queue, and MCP tools `ask_hub` and `list_models`.

**Gate:** Codex or Cursor gets an answer through `/mcp`. An app over budget gets 429 and other apps are unaffected.

### Step 7: Prove it
- Load test at 1, 4 and 8 users. Set each model to 6 requests at once, as the 27B is now, so 8 users also tests the queue. Stop Open-Jev, then vLLM, during traffic. Repeat the PII test on the live cluster.
- Report tokens per tier in the form `cost_model.py` uses, so measurements can replace its estimates.

**Gate:** every failure matches the table in section 4, and the `external-proxy` log holds no restricted request.

## 10. Open questions

1. Which provider will the first external key be for?
2. Should Open WebUI and `hello-llm` move behind the hub after step 6? That closes the bypass, gives real chat traffic and stops profile switches from breaking them.
3. Is `internal` meant to stay on prem, as assumed in section 4?
4. May Qwen-based models be used on Academy systems? (Section 8, not blocking)

## 11. Sources

- Local: `USAFA_Agentic_AI/proposal/` (proposal, `cost_model.py`), `USAFA_Agentic_AI/whitepaper.pdf`, `Local_Inference/IMPLEMENTATION_PLAN.md`, `Local_Inference/scripts/mimir-up.sh`, `mimir-gitops` on GitHub at `164f4b6`.
- Open-Jev at the commit above: `jev/server.py`, `jev/serving.py`, `jev/model.py`, `Dockerfile`, `docker/README.md`, `docs/support-routing.md`, `deploy/huggingface-space/README.md`.
- [GPU Operator time-slicing](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/26.7/gpu-sharing.html), and the Hugging Face pages of the models in section 5.
