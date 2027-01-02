# Deployment and rollback

GPU Seatbelt has completed one live Strata → ComfyUI → Strata handoff and a five-minute read-only observation on its development workstation. It remains early access: repeat-cycle, queue-race, crash/restart, and output-byte checks are still pending. Review [Windows deployment and launchers](windows-deployment.md) for configurable PowerShell startup scripts.

## Components and ports

| Component | Address | Purpose |
|---|---|---|
| Strata | `127.0.0.1:8095` | Original OpenAI-compatible API and Elastic VRAM control |
| GPU Seatbelt proxy | `127.0.0.1:8096` | OpenAI route allowlist, SSE streaming, generation gate |
| ComfyUI | `127.0.0.1:8188` | Existing native image workflow |

The proxy forwards only approved OpenAI generation routes and read-only
model/status routes. It rejects direct calls such as `POST /v1/vram`. The
authenticated control API is separate from the OpenAI route allowlist.

## Installation layout

Recommended paths:

- Repository/package: `E:\AI\Applications\GPUSeatbelt`
- Runtime config: `E:\AI\Applications\GPUSeatbelt\config.json`
- State journal: `E:\AI\Data\GPUSeatbelt\gpu-seatbelt.lock.state.json`
- Lock file: `E:\AI\Data\GPUSeatbelt\gpu-seatbelt.lock`
- ComfyUI custom node: `ComfyUI\custom_nodes\gpu_seatbelt`

Copy `config.example.json` to `config.json`, then replace
`proxy_control_token` with a long random secret. Do not commit the runtime
config or token. The same secret must be present in the proxy process
environment as `GPU_SEATBELT_PROXY_TOKEN`.

## Startup order

1. Start Strata and verify its original API is healthy.
2. Start the proxy using the package's optional proxy dependencies:
   `python -m pip install -e ".[proxy]"`, then set
   `GPU_SEATBELT_PROXY_TOKEN` and
   `GPU_SEATBELT_STATE_FILE`, and run `gpu-seatbelt proxy`.
3. Install the package into the Python environment used by ComfyUI. Copy
   `custom_nodes/gpu_seatbelt` from this repository into ComfyUI's
   `custom_nodes` directory.
4. Set `GPU_SEATBELT_CONFIG` and the same
   `GPU_SEATBELT_PROXY_TOKEN` in the ComfyUI process environment, then start
   ComfyUI.
5. The custom-node bootstrap closes proxy admission, installs the pinned
   PromptExecutor and PromptQueue hooks, verifies Strata health, writes the
   stable state journal, and only then opens proxy admission. During a workflow
   batch, ComfyUI keeps GPU ownership until its final running queue item is
   removed; the Guard pauses new dequeues while the worker processes /free. If bootstrap or health
   verification fails, the proxy should remain closed.
6. Only after live validation, change the Open WebUI Strata connection's Base
   URL from the original Strata endpoint to
   `http://127.0.0.1:8096/v1`. Keep the native ComfyUI workflow unchanged.

Start the proxy before ComfyUI. If the proxy is unavailable during custom-node
bootstrap, ComfyUI Guard initialization fails and the state journal is marked
faulted; restart in the correct order after reviewing the failure.

## Validation before normal use

- `GET http://127.0.0.1:8096/__seatbelt/health` reports
  `accepting_generations: true` only after Guard activation.
- Read-only diagnostics show Strata and ComfyUI reachable.
- A test request through the proxy preserves streamed response bytes.
- Use `ComfyUIAdapter.verify_view_survives_free` to compare output size and
  SHA-256 before/after `/free`, then verify the same output through the native
  Open WebUI image flow.
- A complete Strata → ComfyUI → Strata cycle verifies actual Expert Cache,
  ComfyUI CUDA free-memory, and Strata readiness values.
- Repeat the cycle, then test an execution exception and process restart.

Do not use the proxy as a security boundary against hostile local processes.
Any client that talks directly to Strata on port 8095 bypasses proxy admission.
Keep the original endpoints local and restrict which applications can access
them.

## Rollback

1. Stop ComfyUI and the GPU Seatbelt proxy.
2. Restore the Open WebUI Strata Base URL to its original
   `http://127.0.0.1:8095/v1` value.
3. Remove the `gpu_seatbelt` custom-node directory from ComfyUI.
4. Leave the state journal in place for diagnosis. Do not delete a
   `faulted` journal to force startup; recovery must verify actual Strata and
   ComfyUI state first.

No workflow JSON, Open WebUI installed source, generated image files, or model
files need to be changed by this installation.


## Recovering a faulted ownership journal

A `faulted` journal must never be deleted or edited manually. With ComfyUI
stopped, Strata still loaded and Elastic-enabled, and the proxy running with
its control token, use the explicit recovery command from the installed
GPU Seatbelt package:

```powershell
gpu-seatbelt recover --config "E:\AI\Applications\GPUSeatbelt\config.json"
```

Recovery acquires the shared GPU lock, closes and drains proxy admission,
requires ComfyUI's local queue API to refuse connections, verifies Strata is
loaded and idle, restores Expert Cache against Strata's reported full capacity,
and opens the proxy only after observing the configured restore ratio. Any
failed check leaves the journal faulted and proxy admission closed. Do not
start ComfyUI until the command reports `strata_active` and the health
endpoint confirms admission is open.
