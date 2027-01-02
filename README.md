# GPU Seatbelt

**GPU resource orchestration for shared-GPU workloads on Windows.**

GPU Seatbelt coordinates workloads that need exclusive or carefully managed access to a single GPU. The first integration target is a Windows workstation running:

- [Strata Engine](https://github.com/Niko1221/Strata) with Elastic VRAM enabled
- [ComfyUI](https://github.com/Comfy-Org/ComfyUI)
- Open WebUI as the existing user-facing client

The initial goal is to let Strata retain its loaded model while temporarily yielding Expert Cache VRAM to ComfyUI, then restore the cache when GPU ownership returns to Strata.

> **Status: integration prototype with one live smoke test.** A ComfyUI workflow completed on the target workstation (8/8 steps). Its first cleanup handoff exposed a false-negative VRAM check: the adapter read PyTorch allocator cache instead of total reclaimable VRAM. That metric fix is now merged. Repeated full handoffs, `/view` output verification after `/free`, and routing Open WebUI through the proxy are still pending. Do not treat the single successful generation as proof of reliable repeated handoffs.

## Design goals

- Keep Strata loaded; use `/v1/vram` rather than routine unload/load cycles.
- Prevent new Strata generation requests from entering while ComfyUI owns the GPU.
- Drain in-flight Strata requests before yielding VRAM.
- In standalone adapter mode, wait for ComfyUI's queue to become idle before freeing its models. In Guard mode, wait for the final PromptQueue.task_done and temporarily pause PromptQueue.get so the worker can process the asynchronous /free flag without starting another job.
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
5. **ComfyUI Guard** — implemented for the pinned v0.49.0 PromptExecutor hook and installed for one live workflow smoke test. Bootstrap failures now block PromptQueue dequeue rather than silently allowing unguarded workflows. Repeated end-to-end handoffs remain unvalidated.

See [Architecture](docs/architecture.md), [Development Plan](docs/development-plan.md), and [Read-only diagnostics](docs/read-only-diagnostics.md).

The read-only diagnostic command is `gpu-seatbelt status`. The optional `gpu-seatbelt proxy` command starts the loopback HTTP proxy. Every proxy process starts with generation admission closed, regardless of the persisted journal; only the live ComfyUI Guard startup sequence opens admission after verifying Strata health and capturing its baseline. Start the proxy before ComfyUI so Guard can authenticate and manage the gate. Without a successfully activated Guard, Open WebUI requests through the proxy remain blocked.

Fault recovery is explicit and requires ComfyUI to be stopped. If the fault journal contains `STRATA_CACHE_STATE_UNTRUSTED`, stop direct Strata clients as well, wait for Strata to become idle, unload and reload the model in Strata, then run `gpu-seatbelt recover --config <config.json> --engine-reloaded`. The flag confirms a manual reload; it does not perform one.

## Safety principles

- Never infer successful release from an HTTP success code alone.
- Never restore Strata while ComfyUI is running or has pending work.
- Never admit a new Strata generation request while ComfyUI owns the GPU.
- Do not silently bypass the coordinator after an error.
- Do not delete, move, or rewrite generated images.
- Do not change a user's installed applications or configuration automatically.
- Keep direct emergency access to the original Strata and ComfyUI endpoints.

## Initial target environment

The first development target is a Windows workstation with an RTX 4080 16 GB, 32 GB system RAM, Strata Engine 0.1.94 from [Niko1221/Strata](https://github.com/Niko1221/Strata), and ComfyUI 0.49.0 from [Comfy-Org/ComfyUI](https://github.com/Comfy-Org/ComfyUI). These are integration-test targets, not hard-coded product requirements.

## Development

The Python package includes read-only diagnostics, opt-in resource adapters, a bounded request gate, an optional streaming HTTP proxy, a remote gate-control client, and a ComfyUI Guard runtime. The proxy binds to IPv4 loopback only. The Guard has completed one live workflow smoke test; Open WebUI proxy routing, before/after `/view` SHA-256 verification, and repeated GPU handoffs remain unvalidated.

See `pyproject.toml` for the supported Python version and development commands.

## License

Not selected yet. The project will review the licenses of any reused components before adopting or copying implementation code.


## Configuration

Copy `config.example.json` to the runtime config path and set a unique `proxy_control_token`. The optional `strata_api_key` is sent as a Bearer token to Strata control/status endpoints when API-key protection is enabled; protect the config file accordingly. The read-only `status` command can use `--strata-api-key-env` to read the key from an environment variable.

If you override `state_path`, also set `GPU_SEATBELT_STATE_FILE` to the same absolute path in both the ComfyUI and proxy processes (or pass the same path with the proxy's `--state-file`). Mismatched journals can make the proxy's startup gate state disagree with the coordinator.
