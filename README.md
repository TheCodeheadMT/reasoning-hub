# reasoning-hub

Prototype of the Reasoning Hub: one gateway that gives apps a chat API and an MCP server, enforces a data rule, and routes each request to a local model or an external API.

**Status:** the gateway is deployed on mimir and serves the local 27B model. Open-Jev, smaller test models and external APIs are not connected yet.

- [DESIGN.md](DESIGN.md): architecture, models, security and the step-by-step build plan
- [NOTES.md](NOTES.md): decisions and progress log

## Develop

Needs Python 3.10 or newer. In PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ruff check .
```

| File | Purpose |
|---|---|
| `hub/main.py` | The chat API: auth, decisions, forwarding, logging |
| `hub/dataclass_rules.py` | The data rule |
| `hub/router.py` | Open-Jev client and the simple rule |
| `hub/external_proxy.py` | The only process with provider keys. It checks the data rule again. |
| `hub/store.py` | Usage log and spending cap |
| `hub/keys.py` | Makes app keys: `python -m hub.keys my-app` |
| `hub/profile.py` | `hub-profile`: downloads models and chooses which are loaded on the GPU |
| `ops/bench_jev.py` | Open-Jev speed test |
| `config/hub.yaml` | Models, tiers, thresholds and limits |

Kubernetes manifests live in the separate `mimir-gitops` repo. This repo holds the code, tests, CI and notes.

**Never commit** API keys, kubeconfigs, or real personal data. Use synthetic data only.
