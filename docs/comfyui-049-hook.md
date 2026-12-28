# ComfyUI v0.49.0 execution hook

The official v0.49.0 release tag resolves to commit
[81ede54](https://github.com/Comfy-Org/ComfyUI/commit/81ede54).

Source inspected at that exact commit:

- [execution.py](https://github.com/Comfy-Org/ComfyUI/blob/81ede54/execution.py)
  - `PromptExecutor` begins around line 714.
  - `execute_async` begins around line 825.
  - `PromptQueue` follows the executor class and exposes `get` and
    `task_done`; `task_done` removes an item from `currently_running`.
- [main.py](https://github.com/Comfy-Org/ComfyUI/blob/81ede54/main.py)
  - `prompt_worker` creates one `PromptExecutor`.
  - `prompt_worker_loop` defines `run_prompt`, awaits
    `e.execute_async(...)`, then calls `q.task_done(...)`.

## Hook decision

The Guard wraps `PromptExecutor.execute_async`, not the HTTP `/prompt`
submission handler. The submission handler only validates and enqueues work;
it is too early to take GPU ownership.

The v0.49.0 executor can have multiple workflow tasks in flight while async
nodes are pending. The Guard starts one shared ComfyUI ownership session before
the first `execute_async` call and allows ComfyUI's normal concurrency while
Strata's generation gate is closed.

Important lifecycle detail: `execute_async` returns before
`prompt_worker_loop.run_prompt` calls `q.task_done`. The Guard therefore
also wraps `PromptQueue.task_done`. When the last running item is removed, it
pauses future dequeues by making `PromptQueue.get` return `None`, then
finalizes the GPU session in a background task. This lets the worker loop see
no running tasks and process ComfyUI's asynchronous `/free` flag. Once CUDA
free-memory confirms unloading and Strata is restored, the Guard unpauses the
queue and signals `on_change`.

This avoids a deadlock: waiting for `/free` memory release inside
`execute_async` would prevent `run_prompt` from returning, so the worker
could never process its own free flag. Pending prompts remain queued while
release is in progress; they are not counted as running GPU work.

## Current code

`gpu_seatbelt.comfyui_guard.ComfyUIGuard` idempotently wraps
`PromptExecutor.execute_async`, `PromptQueue.task_done`, and
`PromptQueue.get`. The runtime builder composes Strata/ComfyUI adapters, the
split-session coordinator, and authenticated remote proxy-gate control. The
custom-node bootstrap schedules activation on ComfyUI's existing event loop
and only opens proxy admission after Strata health verification.

The hook and bootstrap have simulated tests but have not been installed or
executed in the live ComfyUI process. Actual `/system_stats` telemetry,
Open WebUI routing, and `/view` behavior after `/free` remain to be tested.
