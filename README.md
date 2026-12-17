# ComfyUI-Web-Terminal

Interactive web terminal, PTY/exec bridge, RunPod native Comfy Agent tunnel, and opt-in **Standalone Remote Agent** support for LAN / Tailscale ComfyUI servers.

## Standalone Remote Agent Mode (LAN / Tailscale, without RunPod-Desktop)

By default, `/api/agent/*` tunneling requires the shared `X-RP-Agent-Key` from `RunPod-Desktop` so public RunPod proxy URLs remain locked down.

When running ComfyUI on a private machine (for example, a home 4090 rig accessed via **Comfy Desktop Remote** over LAN or Tailscale) without `RunPod-Desktop`, you can enable opt-in standalone mode on the ComfyUI host:

```bash
# Option A: create the opt-in marker file inside the custom node folder
touch /path/to/ComfyUI/custom_nodes/ComfyUI-Web-Terminal/.standalone_agent

# Option B: set the environment variable when launching ComfyUI
export COMFY_REMOTE_AGENT_STANDALONE=1
```

Then restart ComfyUI.

### What standalone mode enables
- **Loopback gate for private IPs only**: allows `/api/agent/*` and `/api/workflows/*` without `X-RP-Agent-Key` strictly from trusted private addresses (`127.0.0.1`, `::1`, RFC1918 LAN, and Tailscale `100.64.0.0/10`) with no `X-Forwarded-*` headers. Public IPs continue receiving `403 Forbidden`.
- **Host-side LLM backend router**: exposes `GET /__rp_bridge/llm/providers` and `POST /__rp_bridge/llm/select`, allowing the Comfy Agent composer pill to switch between **Comfy Cloud (Native)** and backends available on the ComfyUI machine (**OpenCode**, **Ollama / LM Studio**, **Claude**, **Codex**, **Antigravity**).
- **Offline guest shim**: injects `guest_auth.js` and `agent_model_selector.js` into `GET /` for private clients so non-Comfy-Cloud sessions work cleanly without affecting logged-in Comfy Cloud accounts.
