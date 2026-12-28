# ComfyUI v0.49.0 execution hook

The official v0.49.0 release tag resolves to commit
[81ede54](https://github.com/Comfy-Org/ComfyUI/commit/81ede54).

Source inspected at that exact commit:

- [execution.py](https://github.com/Comfy-Org/ComfyUI/blob/81ede54/execution.py)
  - `PromptExecutor` begins around line 714.
  - `execute_async` begins around line 825.
  - The executor appends a `PromptRun` before execution and removes it in
    `finally`, then releases its scheduling turn and returns the `PromptRun`.
- [main.py](https://github.com/Comfy-Org/ComfyUI/blob/81ede54/main.py)
  - `prompt_worker` creates one `PromptExecutor`.
  - `prompt_worker_loop` defines `run_prompt`, awaits
    `e.execute_async(...)`, then calls `q.task_done(...)`.

## Hook decision

The Guard wraps `PromptExecutor.execute_async`, not the HTTP `/prompt`
submission handler. The submission handler only validates and enqueues work;
it is too early to take GPU ownership.

The v0.49.0 executor can have multiple workflow tasks in flight while async
nodes are pending. The Guard therefore serializes calls to the original
`execute_async` with an executor-local asyncio lock. This reduces ComfyUI
workflow concurrency but prevents overlapping model execution while Strata
owns the same GPU.

Important lifecycle detail: `execute_async` returns before
`prompt_worker_loop.run_prompt` calls `q.task_done`. At Guard teardown the
current item can still appear in `/queue` as running. The Guard's own
execution-idle signal, while it still holds its serialization lock, is the
proof used for the release adapter; the ordinary empty-queue check must not be
used from inside this hook or it can wait on the current item forever.

## Current code

`gpu_seatbelt.comfyui_guard.ComfyUIGuard` implements an idempotent wrapper
around the exact method name, serializes executions, and preserves the original
return value. The runtime builder composes Strata/ComfyUI adapters, the
coordinator, and authenticated remote proxy-gate control. The custom-node
bootstrap schedules activation on ComfyUI's existing event loop and only opens
proxy admission after Strata health verification.

The hook and bootstrap have simulated tests but have not been installed or
executed in the live ComfyUI process. Actual `/system_stats` telemetry,
Open WebUI routing, and `/view` behavior after `/free` remain to be tested.
