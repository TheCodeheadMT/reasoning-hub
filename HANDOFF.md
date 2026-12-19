# Handoff

Start here to continue from another computer. Last updated 2026-12-18.

## Where things stand

Steps 0 to 3 of the plan in [DESIGN.md](DESIGN.md) are done. **Step 4, testing a real external API key, is next and has not been started.**

- The hub runs on mimir at `http://hub.lan`. It is an API only, so `/` returns "Not Found". That is normal.
- The 27B model is loaded (`solo` profile). Open WebUI and `hello-llm` depend on it.
- Open-Jev runs in shadow mode: its opinion is logged, and the simple rule decides.
- External models are off, and `external-proxy` is not deployed.
- All Argo CD apps were Synced and Healthy at the last check.

Results, measurements and known problems are in [NOTES.md](NOTES.md).

## The repos

| Repo | Visibility | Holds |
|---|---|---|
| `TheCodeheadMT/reasoning-hub` | public | Code, tests, image builds, design and notes |
| `TheCodeheadMT/mimir-gitops` | private | Everything deployed on mimir, plus `scripts/mimir-up.sh` |

**Argo CD deploys whatever is pushed to `main` in `mimir-gitops`.** Treat a push there as a deployment.

## Bring these from the first computer

They are not in Git. Copy the first two privately, such as on a USB drive. Never commit them.

| File on the first computer | Why |
|---|---|
| `C:\Users\<you>\.kube\mimir.yaml` | Full admin access to the cluster. Without it, `kubectl` and `hub-profile` do not work. |
| `D:\code\ReasoningHub\.env` | `HUB_URL` and the hub test key. If it is lost, make a new key (below). |
| `D:\code\Local_Inference\` | `IMPLEMENTATION_PLAN.md` has the GPU power fault history |
| `D:\code\USAFA_Agentic_AI\` | Proposal, white paper and `cost_model.py`, which step 7 uses |

## Set up the new computer

You need Git, Python 3.10 or newer, `kubectl`, and to be on the same network as mimir. These commands are for PowerShell.

1. Clone both repos. The second needs your GitHub sign-in.

   ```powershell
   git clone https://github.com/TheCodeheadMT/reasoning-hub.git
   git clone https://github.com/TheCodeheadMT/mimir-gitops.git
   ```

2. Put `.env` in the `reasoning-hub` folder, then install and test. Expect 97 tests to pass.

   ```powershell
   cd reasoning-hub
   python -m venv .venv
   .venv\Scripts\python -m pip install -e ".[dev]"
   .venv\Scripts\python -m pytest
   ```

3. Put `mimir.yaml` in `C:\Users\<you>\.kube\`. If that folder has no file named `config`, rename `mimir.yaml` to `config`. Otherwise set this in each new window:

   ```powershell
   $env:KUBECONFIG = "$HOME\.kube\mimir.yaml"
   ```

   `kubectl config get-contexts` must list a context named `mimir`.

4. Add this line to `C:\Windows\System32\drivers\etc\hosts`, editing as administrator. mimir's address is the `IP=` line in `mimir-gitops/scripts/mimir-up.sh`.

   ```
   <mimir address>  llm.lan chat.lan argocd.lan hello.lan hub.lan
   ```

5. Check everything. The first command only reads; the second sends one test chat.

   ```powershell
   .venv\Scripts\hub-profile status
   .venv\Scripts\python ops\ask.py auto
   ```

### If the test key is lost

1. Run `.venv\Scripts\python -m hub.keys local-test`. It prints a key and an `apps:` entry.
2. Save the entry under `apps:` in `config\apps.yaml`, which Git ignores. This file replaces the whole app list. `local-test` is the only app today.
3. Put the key in `.env` as `HUB_KEY=...`, with `HUB_URL=http://hub.lan` on its own line.
4. Load the list and restart the hub:

   ```powershell
   kubectl --context mimir -n reasoning-hub create secret generic hub-apps --from-file=apps.yaml=config/apps.yaml --dry-run=client -o yaml | kubectl --context mimir apply -f -
   kubectl --context mimir -n reasoning-hub rollout restart deploy/hub
   ```

## Everyday commands

| To | Run |
|---|---|
| See what is loaded | `.venv\Scripts\hub-profile status` |
| Load Gemma and the fast model | `.venv\Scripts\hub-profile pair gemma-4-12b` |
| Load Gemma, with Open-Jev on the GPU | `.venv\Scripts\hub-profile router gemma-4-12b` |
| Return to normal | `.venv\Scripts\hub-profile solo qwen3.8-27b` |
| Check mimir after a reboot (on mimir) | `~/bin/mimir-up.sh check` |

`pair` and `router` take Open WebUI and `hello-llm` offline until you return to `solo`.

**To release a hub change:** push to `main` here, wait for CI to build the image, then set the hub's `newTag` in `mimir-gitops/workloads/reasoning-hub/kustomization.yaml` to the full commit SHA and push.

## Next: step 4, external API key

Decide the provider first. The config already has OpenAI with `gpt-6-luna`, but its prices came from third-party lists, so confirm them.

You do:

1. Create a key used only for this test, with a low spending limit set at the provider.
2. Load it into the cluster with the command in section 6 of [DESIGN.md](DESIGN.md), on mimir. Never put it in Git or chat.

Still to build:

1. In `mimir-gitops`, an `external-proxy` Deployment and Service on port 8081. It uses the hub image and runs `hub.external_proxy:app`. Mount the provider Secret at `/secrets/providers/openai`, so the key is the file `/secrets/providers/openai/key`.
2. A Secret with a random `PROXY_TOKEN`, given to both the hub and the proxy.
3. NetworkPolicies: only the hub may call the proxy. The proxy may reach DNS and public port 443, but no LAN addresses.
4. `EXTERNAL_ENABLED=true` on both, and `external: true` for one test app.

Test apps default to `pii`, so a test must send the header `X-Data-Class: public` to reach an external model.

**Done when:** a `public` request gets a real reply and its logged cost matches the provider's usage page, a `pii` request gets 403, a $0.01 cap stops requests, and the kill switch works.

After that: step 5 compares routing and models, step 6 adds limits and MCP, and step 7 is load and failure testing.

## Rules to keep

- This repo is public. Check each commit for keys, kubeconfigs, addresses and personal data.
- Use synthetic data only.
- Only `public` data may go to an external model. The hub and the proxy each enforce this in code.
- Switch models only with `hub-profile`. GPU sharing does not limit memory, so loading models by hand can crash them.
- Leave the GPU power cap at 370 W. The history is in [NOTES.md](NOTES.md).

## Continuing with Claude

Open the `reasoning-hub` folder and say: "Read HANDOFF.md, NOTES.md and DESIGN.md, then continue with step 4." The earlier chat does not need to be copied.
