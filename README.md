# GPU Seatbelt

**Fail-closed GPU resource orchestration for Strata + ComfyUI on Windows.**

GPU Seatbelt coordinates workloads that share one physical GPU. It lets [Strata](https://github.com/Niko1221/Strata) keep its model loaded while temporarily yielding Elastic VRAM for [ComfyUI](https://github.com/Comfy-Org/ComfyUI), then restores Strata-side capacity before generation traffic is admitted again.

[![Tests](https://github.com/daxiguaya/gpu-seatbelt/actions/workflows/tests.yml/badge.svg)](https://github.com/daxiguaya/gpu-seatbelt/actions/workflows/tests.yml)
![Platform](https://img.shields.io/badge/platform-Windows-0078D4)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)
![Status](https://img.shields.io/badge/status-early%20access-orange)

> **Project status: early access / hardware-specific integration.** The coordinator, Strata adapter, streaming proxy, ComfyUI Guard, and Windows startup flow are implemented. A live workstation test completed a full Strata → ComfyUI → Strata handoff: Expert Cache moved from approximately 8.4 GiB to 1.5 GiB while ComfyUI ran, then returned to approximately 8.4 GiB; the ownership journal returned to strata_active and the proxy gate reopened. A separate five-minute read-only observation captured the transition and recovery. Open WebUI was subsequently started and its health endpoint returned HTTP 200. This is meaningful integration evidence, **not** a claim of exhaustive reliability: repeated-cycle soak testing, queue-race testing, crash/restart testing, and output-byte verification after /free are still outstanding.

## Why it exists

Running a large language model server and image-generation UI on one GPU often means unloading/reloading models, manually juggling VRAM, or risking two workloads competing at the wrong time.

GPU Seatbelt treats this as an ownership and concurrency problem:

- Keep the Strata model loaded; resize its Elastic Expert Cache through the Strata VRAM API.
- Stop new Strata generation requests and drain active streamed responses before yielding.
- Give ComfyUI GPU access only after the Strata transition is verified.
- Wait for ComfyUI's execution queue to drain and its asynchronous /free operation to complete before restoring Strata.
- Reopen generation admission only after the restored state is observed.
- Fail closed when ownership is uncertain. No automatic journal deletion or speculative recovery.

## How a handoff works

```mermaid
flowchart TD
    A["Strata active<br/>Proxy admits generation"] --> B["ComfyUI requests GPU"]
    B --> C["Close Proxy gate<br/>Drain in-flight Strata streams"]
    C --> D["Yield Strata Expert Cache"]
    D --> E{"Observed state valid?"}
    E -- No --> F["FAULTED<br/>Keep admission closed"]
    E -- Yes --> G["ComfyUI active"]
    G --> H["Queue drains<br/>Pause new dequeues"]
    H --> I["Request ComfyUI /free"]
    I --> J["Verify CUDA memory release"]
    J --> K["Restore Strata Expert Cache"]
    K --> L{"Restore verified?"}
    L -- No --> F
    L -- Yes --> M["strata_active<br/>Open Proxy gate"]
```

## Components

| Component | Responsibility |
|---|---|
| Coordinator | Single-writer ownership state machine, process lock, journal, bounded transitions |
| Strata Elastic adapter | Yield/restore Expert Cache and verify observed engine state |
| ComfyUI adapter | Queue inspection, asynchronous /free, CUDA-memory verification |
| Strata API Proxy | OpenAI-compatible forwarding, SSE request leases, generation gate |
| ComfyUI Guard | Hooks the pinned ComfyUI execution/queue lifecycle to coordinate real workflows |
| Windows launchers | Preflight, start ComfyUI/Guard, and optionally bring up the full local stack |

Implementation details and failure semantics: [Architecture](docs/architecture.md).

## Quick start

### Requirements

- Windows 10/11
- Python 3.11 or newer
- Strata Engine with Elastic VRAM enabled
- ComfyUI (the current Guard adapter targets **v0.49.0**, source revision 81ede54)
- Open WebUI is optional; it can use the proxy as its Strata-compatible endpoint
- A GPU and enough system memory for the selected models

The RTX 4080 16 GB workstation used during development is a validation target, not a product requirement. Other GPUs and software versions require their own validation.

### Install the Python package

From the repository root:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev,proxy]"
```

### Configure

```powershell
Copy-Item .\config.example.json .\config.json
```

Edit config.json for your local Strata, ComfyUI, proxy, lock, and journal paths. Generate a unique long random proxy_control_token. Keep config.json private; it is excluded by .gitignore.

For an installation outside the example Windows paths, edit lock_path and state_path to writable absolute paths. Do not share a live journal or token in issue reports.

### Install the ComfyUI Guard

1. Install GPU Seatbelt into the Python environment used by ComfyUI, or ensure that environment can import the installed package.
2. Copy custom_nodes/gpu_seatbelt into ComfyUI's custom_nodes directory.
3. Set GPU_SEATBELT_CONFIG, GPU_SEATBELT_STATE_FILE, and GPU_SEATBELT_PROXY_TOKEN in the ComfyUI process environment.
4. Start the proxy before ComfyUI. The Guard closes admission during bootstrap and only opens it after activation checks pass.

See [Windows deployment and launchers](docs/windows-deployment.md) for the guided path and rollback.

## Open WebUI

Configure the Open WebUI Strata connection to use the proxy endpoint, normally:

    http://127.0.0.1:8096/v1

Do not point generation clients at both the proxy and the original Strata endpoint and assume both are protected. A client that connects directly to Strata bypasses proxy admission. Keep the original endpoints loopback-only where possible.

GPU Seatbelt does not modify Open WebUI's installed source or change its native ComfyUI workflow integration.

## Safety model

- **Fail closed:** uncertain ownership, failed checks, or interrupted transitions block admission.
- **Observed state beats HTTP status:** HTTP 200 from a resize or /free request is not proof that VRAM has been reclaimed.
- **No implicit recovery:** a faulted journal is diagnostic state, not a disposable cache.
- **No hidden side effects:** installation does not modify models, workflow JSON, generated images, or installed application source.
- **Not a security boundary:** local clients can bypass the proxy by connecting directly to Strata.

Read [deployment and rollback](docs/deployment.md) and [read-only diagnostics](docs/read-only-diagnostics.md) before enabling shared-GPU operation.

## Validation status

| Area | Status |
|---|---|
| Coordinator, locking, gate, state, recovery unit tests | Implemented; CI runs on Windows / Python 3.11–3.13 |
| Strata adapter simulated failure cases | Implemented |
| ComfyUI adapter and v0.49.0 Guard hooks | Implemented |
| Live Strata → ComfyUI → Strata handoff | One complete live cycle observed |
| Five-minute read-only handoff observation | Captured; state/cache/gate sequence consistent |
| Open WebUI startup and health check | Confirmed on the development workstation |
| Repeated-cycle soak / queue-race / crash-restart tests | Pending |
| Output image byte identity across /free | Pending |
| Other ComfyUI versions / other GPU configurations | Not yet validated |

Do not interpret a passing unit-test suite as proof that a different GPU, Strata build, or ComfyUI version is safe.

## Development

```powershell
python -m pytest
python -m ruff check .
python -m build --wheel
```

See [Development Plan](docs/development-plan.md).

## License

MIT. See [LICENSE](LICENSE).
