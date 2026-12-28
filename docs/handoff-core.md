# Handoff core and safety boundaries

The coordinator and runtime adapters are implemented as an integration prototype, but have not been enabled against the live GPU.

## Implemented

- `InterProcessLock` uses OS advisory locking (`msvcrt.locking` on Windows,
  `fcntl.flock` elsewhere). The operating system releases the lock when the
  owning process exits, so there is no stale PID-file cleanup race.
- The coordinator serializes calls in-process with an asyncio lock and across
  processes with the OS lock.
- Handoff steps are injected async callables. Each must return `True` only
  after its external postcondition has been independently verified.
- The state machine records the sequence and rejects unverified GPU ownership
  boundaries.
- Any failed handoff step or cancellation during ownership transition faults the state machine. A ComfyUI workload exception is propagated only after verified model release and Strata restoration; an executor-level exception that prevents queue completion faults the session and keeps admission closed. The
  process lock is released in all normal exception/cancellation paths.

## Required runtime adapter behavior

The Strata adapter must:

1. Prevent new generation requests at the proxy gate before draining.
2. Wait until all in-flight Strata responses, including SSE streams, finish.
3. Call `POST /v1/vram` with the configured yield reserve.
4. Poll `GET /v1/status` and independently verify the observed Expert Cache
   reduction and required free-VRAM margin. An HTTP 200 alone is insufficient.

The ComfyUI adapter must:

1. In standalone mode, confirm the ComfyUI queue is empty before releasing models.
2. In Guard mode, wait for the final `PromptQueue.task_done`; the Guard pauses `PromptQueue.get` so the worker can process asynchronous `/free` while pending prompts remain queued.
3. Call `POST /free` only after execution is complete.
4. Poll CUDA free-memory telemetry until release is verified. An HTTP 200
   from `/free` is not proof that asynchronous unloading has completed.

The Strata restore adapter must verify the expected reserve/cache state and
that the engine is healthy before the state machine returns to
`strata_active`.

## Not yet validated

- Resource-changing operations are implemented but are not enabled by default in the adapters. The runtime opts in only when a configured Guard is loaded.
- The proxy, remote gate-control channel, runtime builder, and ComfyUI custom-node bootstrap are implemented but have not been run on the target workstation.
- The Open WebUI connection has not yet been changed to point at the proxy.
- The Guard has not been installed into the user's ComfyUI 0.49.0 process.
- No automatic recovery from `faulted` is attempted. Recovery must be a separate operator-controlled procedure with fresh external verification.

Do not enable live sharing until the workstation's actual status payloads, ComfyUI CUDA telemetry, image `/view` behavior, and full handoff/recovery cycles have been verified.
