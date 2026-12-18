# reasoning-hub

Prototype of the Reasoning Hub: one gateway that gives apps a chat API and an MCP server, enforces a data rule, and routes each request to a local model or an external API.

**Status:** design only. Nothing is built or deployed yet.

- [DESIGN.md](DESIGN.md): architecture, models, security and the step-by-step build plan
- [NOTES.md](NOTES.md): decisions and progress log

Kubernetes manifests live in the separate `mimir-gitops` repo. This repo holds the code, tests, CI and notes.

**Never commit** API keys, kubeconfigs, or real personal data. Use synthetic data only.
