# Architecture

## Problem

Strata and ComfyUI share one physical GPU. Strata's model can remain loaded while its Expert Cache is resized through the Strata Elastic VRAM API. ComfyUI needs a larger contiguous share of GPU memory for image generation.

A correct handoff is not a pair of HTTP calls. It is a concurrency-control problem involving in-flight inference, queued ComfyUI jobs, asynchronous memory reclamation, and failures during transitions.

## Components

### Coordinator

The coordinator is the single authority for GPU ownership. It serializes transitions and maintains an explicit state machine. All adapters must be called through this authority; a driver must not independently decide that it owns the GPU.

Responsibilities:

- serialize ownership transitions with a process-wide lock;
- reject or queue conflicting acquisition requests;
- track transition IDs, timestamps, outcomes, and observed state;
- apply bounded timeouts;
- fail closed when state cannot be verified;
- expose read-only health and status.

### Strata API Proxy

The proxy sits between Open WebUI and Strata for generation traffic.

Responsibilities:

- preserve request and response semantics, including SSE streaming;
- count a request as in-flight until its response body has completed or failed;
- stop forwarding new generation requests while ComfyUI owns the GPU;
- queue waiting requests with bounded wait time and cancellation handling;
- allow explicitly approved read-only health/status routes;
- never buffer an entire streaming response merely to count it.

The proxy must not assume that changing an Open WebUI model URL is sufficient until the exact Open WebUI configuration path is verified. Direct clients that bypass the proxy remain outside its protection and must be documented. Before enabling shared-GPU handoffs, Open WebUI's Strata connection must target the proxy (default `http://127.0.0.1:8096/v1`), not the Strata server directly (default `http://127.0.0.1:8095/v1`). The proxy is the only component that can hold a request lease for the entire streamed response.

### Strata Elastic adapter

Yield operation:

1. Verify that Strata is loaded and not processing requests.
2. POST `/v1/vram` with a configured `reserve_mib` target (initial test target: 8000 MiB).
3. Read Strata status and verify the model is still loaded, Elastic is still enabled, the request count is zero, the Expert Cache has shrunk, and free VRAM exceeds the configured minimum.
4. Report `YIELDED` only after verification.

Strata documents that a successful HTTP 200 can still represent a partial resize: `status: "ok"` does not guarantee the requested `reserve_mib` was reached. GPU Seatbelt therefore treats `reserve_mib` as the requested target but separately enforces the configured `min_free_vram_mib` fail-closed floor (4096 MiB in the target configuration). A partial resize below that floor is not a valid handoff.

Strata also documents two HTTP 400 Expert Cache failures that can leave its residency table untrustworthy: the driver refusing to release a segment, or refilling a cache slot failing. The adapter preserves these error bodies with the `STRATA_CACHE_STATE_UNTRUSTED` marker, and the coordinator persists the fault reason. Automatic `reserve_mib: null` recovery is blocked for these faults. Recovery first requires ComfyUI stopped and Strata idle; the operator must also stop direct Strata clients (they can bypass the proxy), unload and reload the Strata model, then explicitly confirm that action with `gpu-seatbelt recover --engine-reloaded`.

Restore operation:

1. Verify ComfyUI is idle and has released its models.
2. POST `/v1/vram` with `reserve_mib: null`.
3. Poll status until the Expert Cache reaches its expected full size, within a bounded timeout.
4. Report `RESTORED` only after verification.

An HTTP 200 response is not sufficient evidence of a completed resize. Handle 409 (busy), 503, malformed status, partial resize, and timeout explicitly. If the engine reports an uncertain or inconsistent cache state, block normal handoff and require a documented recovery procedure.

### ComfyUI Guard and adapter

The Guard wraps the pinned `PromptExecutor.execute_async` method to begin a shared GPU session, and `PromptQueue.task_done/get` to detect the last running workflow and pause new dequeues while ComfyUI processes its asynchronous `/free` flag.

In standalone mode the adapter observes `/queue` and waits for an empty queue. In Guard mode the PromptExecutor hook starts one shared ComfyUI ownership session. PromptQueue.task_done detects when no workflow is running; PromptQueue.get then pauses new dequeues while the worker processes /free. This avoids waiting for ComfyUI to unload models from inside the task that prevents its worker from processing the free flag.

Important: ComfyUI `/free` is asynchronous. A successful HTTP response means the request was accepted, not that models have finished unloading or GPU memory has been reclaimed. The adapter must poll observable state and use a timeout. A new job must not race with the release operation.

If the custom-node config is missing or Guard bootstrap fails, the bootstrap installs a deny-all `PromptQueue.get` fallback. Pending prompts remain queued and no workflow starts until ComfyUI is restarted with a valid configuration. This prevents a broken integration from silently becoming a fail-open ComfyUI instance.

ComfyUI internal APIs used by a Guard are version-sensitive. The first implementation targets ComfyUI v0.49.0 (source revision `81ede54`). Its `/system_stats` response puts the primary device first; release verification must use that device's free-VRAM metric rather than summing memory across unrelated GPUs. Keep compatibility code isolated and failure-path tests in place.

## Ownership state machine

The first implementation uses these logical states:

- `STRATA_ACTIVE`: Strata may accept generation requests; ComfyUI must not execute GPU work.
- `STRATA_DRAINING`: new Strata requests are gated; existing requests are finishing.
- `STRATA_YIELDING`: Expert Cache resize is in progress and being verified.
- `COMFYUI_ACTIVE`: ComfyUI may execute; Strata generation requests remain queued.
- `COMFYUI_DRAINING`: all running ComfyUI tasks have completed; new dequeues are paused while pending prompts remain queued.
- `COMFYUI_RELEASING`: `/free` has been requested; asynchronous release is being verified.
- `STRATA_RESTORING`: Strata Expert Cache is being restored and verified.
- `FAULTED`: ownership is uncertain; no new workload may be admitted until explicit recovery.

Only the coordinator may change ownership state. State transitions must be journaled.

## Normal handoff

### Strata to ComfyUI

1. Guard intercepts `PromptExecutor.execute_async` and begins a shared ComfyUI ownership session.
2. Coordinator closes the Strata generation gate.
3. Wait for the Strata proxy's in-flight count to reach zero.
4. Request Expert Cache yield from Strata.
5. Verify Strata's observed cache and free-VRAM state.
6. Grant ComfyUI ownership and allow the job to proceed.

### ComfyUI to Strata

1. The last `PromptQueue.task_done` removes the final running item; Guard pauses `PromptQueue.get` so pending jobs cannot start during release.
2. Prevent new ComfyUI jobs from entering the execution phase.
3. Request `/free`.
4. Poll until ComfyUI release is observed; do not treat HTTP 200 as completion.
5. Restore the Expert Cache before reopening the Strata generation gate.
6. Verify the restored cache.
7. Open the Strata gate and forward waiting requests.

Generated image files are not part of the model-memory lifecycle. ComfyUI's `/view` endpoint reads output files; release must not delete or modify them. This behavior will be covered by an integration test against the pinned ComfyUI version.

## Race conditions to test

- A ComfyUI job arrives while a Strata response is streaming.
- Several Strata requests arrive while ComfyUI owns the GPU.
- Multiple ComfyUI jobs are queued.
- A new ComfyUI job arrives while `/free` is pending.
- Strata returns 409 or 503 during yield/restore.
- A resize returns success but observed cache values do not reach the target.
- ComfyUI accepts `/free` but memory does not return before timeout.
- Guard crashes while a job is waiting or executing.
- Proxy or coordinator restarts while ownership is not `STRATA_ACTIVE`.
- A client disconnects during a streamed Strata response.
- An unexpected direct request bypasses the proxy.

## Fail-safe behavior

When ownership cannot be proven, transition to `FAULTED`. Do not automatically give either workload permission to proceed. Preserve diagnostic data and require a deliberate recovery action. Engine unload/reload is a possible recovery path for an inconsistent Strata cache, not part of normal handoff.
