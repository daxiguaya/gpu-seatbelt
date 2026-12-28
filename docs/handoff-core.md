# Handoff core and safety boundaries

The current coordinator is an orchestration core, not yet the live GPU controller.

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
- Any exception, failed check, or cancellation faults the state machine. The
  process lock is released in all normal exception/cancellation paths.

## Required runtime adapter behavior

The future Strata adapter must:

1. Prevent new generation requests at the proxy gate before draining.
2. Wait until all in-flight Strata responses, including SSE streams, finish.
3. Call `POST /v1/vram` with the configured yield reserve.
4. Poll `GET /v1/status` and independently verify the observed Expert Cache
   reduction and required free-VRAM margin. An HTTP 200 alone is insufficient.

The future ComfyUI adapter must:

1. Confirm every ComfyUI queue is empty before releasing models.
2. Call `POST /free` only after execution is complete.
3. Poll queue and memory/model state until release is verified. An HTTP 200
   from `/free` is not proof that asynchronous unloading has completed.

The Strata restore adapter must verify the expected reserve/cache state and
that the engine is healthy before the state machine returns to
`strata_active`.

## Not enabled yet

- No adapter in this repository currently sends mutating requests to Strata
  or ComfyUI.
- The coordinator does not itself implement the Strata proxy gate. The caller
  must close that gate before invoking `run_comfyui_window`.
- No ComfyUI Guard is installed or injected into the user's ComfyUI process.
- No automatic recovery from `faulted` is attempted. Recovery must be a
  separate operator-controlled procedure with fresh external verification.

Until the runtime adapters and proxy gate are implemented and tested against
simulators, this core must not be used to share the live GPU.
