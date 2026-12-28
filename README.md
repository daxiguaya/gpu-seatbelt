# GPU Seatbelt

**GPU resource orchestration for shared-GPU workloads on Windows.**

GPU Seatbelt coordinates workloads that need exclusive or carefully managed access to a single GPU. The first integration target is a Windows workstation running:

- [Strata Engine](https://github.com/buyaka/strata) with Elastic VRAM enabled
- [ComfyUI](https://github.com/comfyanonymous/ComfyUI)
- Open WebUI as the existing user-facing client

The initial goal is to let Strata retain its loaded model while temporarily yielding Expert Cache VRAM to ComfyUI, then restore the cache when GPU ownership returns to Strata.

> **Status: design / early development.** No production-ready coordinator, proxy, or ComfyUI hook is available yet. Do not point a live workload at this project until the relevant integration is implemented and tested.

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

## Planned architecture

1. **Coordinator** — owns the state machine, cross-process lock, timeouts, and transition journal.
2. **Strata API Proxy** — gates generation requests, preserves streaming responses, and tracks in-flight requests.
3. **Strata Elastic adapter** — calls `POST /v1/vram` with explicit reserve values and verifies Strata status.
4. **ComfyUI Guard / adapter** — announces jobs before GPU execution and reports queue state.
5. **ComfyUI adapter** — drains the queue, calls `POST /free`, and verifies that resources were actually released.

See [Architecture](docs/architecture.md), [Development Plan](docs/development-plan.md), and [Read-only diagnostics](docs/read-only-diagnostics.md).\n\nThe first executable command is `gpu-seatbelt status`. It performs GET-only probes of Strata and ComfyUI; see the diagnostics guide before running it.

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

The project is being bootstrapped with Python. The first milestone is a read-only diagnostic and state-observation layer. Mutating actions (VRAM yield/restore and ComfyUI free) will be added only after their preconditions, timeouts, and verification rules are covered by tests.

See `pyproject.toml` for the supported Python version and development commands.

## License

Not selected yet. The project will review the licenses of any reused components before adopting or copying implementation code.
