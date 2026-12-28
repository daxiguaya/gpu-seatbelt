# GPU Seatbelt

**GPU resource orchestration for shared-GPU workloads on Windows.**

GPU Seatbelt coordinates workloads that need exclusive or carefully managed access to a single GPU. The first integration target is a Windows workstation running:

- [Strata Engine](https://github.com/buyaka/strata) with Elastic VRAM enabled
- [ComfyUI](https://github.com/comfyanonymous/ComfyUI)
- Open WebUI as the existing user-facing client

The initial goal is to let Strata retain its loaded model while temporarily yielding Expert Cache VRAM to ComfyUI, then restore the cache when GPU ownership returns to Strata.

> **Status: early development.** A fail-closed coordinator core, cross-process lock, opt-in Strata VRAM adapter, and opt-in ComfyUI queue/release adapter are implemented with simulated tests. They are not yet wired into a running proxy or ComfyUI Guard. Do not use them to manage a live shared-GPU workload yet.

## Design goals

- Keep Strata loaded; use `/v1/vram` rather than routine unload/load cycles.
- Prevent new Strata generation requests from entering while ComfyUI owns the GPU.
- Drain in-flight Strata requests before yielding VRAM.
- Wait for ComfyUI's queue to become idle before freeing its models.
- Treat ComfyUI `/free` as asynchronous; HTTP 200 is not proof that memory has been reclaimed.
- Verify observed state after every resource transition.
- Preserve Open WebUI's native ComfyUI workflows and image-return behavior.
- Keep orchestration outside Open WebUI's installed package.
- Fail closed: uncertain ownership or failed verification must block the next GPU handoff.

## Architecture (implementation status)

1. **Coordinator core** — implemented state machine, OS-managed cross-process lock, atomic persisted ownership state, and a bounded Strata request gate. It faults closed after an interrupted handoff.
2. **Strata Elastic adapter** — implemented with explicit opt-in; verifies in-flight count, observed Expert Cache reduction, and free-VRAM threshold.
3. **ComfyUI adapter** — implemented with explicit opt-in; waits for empty running/pending queues, calls `POST /free`, and verifies a configured CUDA free-memory increase.
4. **Strata API Proxy** — implemented as an optional FastAPI/httpx app; forwards OpenAI-compatible traffic, gates generation endpoints, and holds a request lease until the streamed response completes. It has not yet been connected to Open WebUI.
5. **ComfyUI Guard** — not implemented; still required to announce GPU work before execution/model staging.

See [Architecture](docs/architecture.md), [Development Plan](docs/development-plan.md), and [Read-only diagnostics](docs/read-only-diagnostics.md).

The first executable command is `gpu-seatbelt status`. It performs GET-only probes of Strata and ComfyUI; see the diagnostics guide before running it.

## Safety principles

- Never infer successful release from an HTTP success code alone.
- Never restore Strata while ComfyUI is running or has pending work.
- Never admit a new Strata generation request while ComfyUI owns the GPU.
- Do not silently bypass the coordinator after an error.
- Do not delete, move, or rewrite generated images.
- Do not change a user's installed applications or configuration automatically.
- Keep direct emergency access to the original Strata and ComfyUI endpoints.

## Initial target environment

The first development target is a Windows 11 workstation with an RTX 4080 16 GB, 32 GB system RAM, Strata 0.1.94, and ComfyUI 0.49.0. These are integration-test targets, not hard-coded product requirements.

## Development

The Python package currently includes read-only diagnostics, opt-in resource adapters, a bounded request gate, and an optional streaming HTTP proxy. Resource-changing operations remain disabled by default. The proxy must be bound to loopback and still needs live Open WebUI routing, Guard compatibility, live API schema, and end-to-end image-delivery validation.

See `pyproject.toml` for the supported Python version and development commands.

## License

Not selected yet. The project will review the licenses of any reused components before adopting or copying implementation code.
