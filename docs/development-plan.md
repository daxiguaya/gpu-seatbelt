# Development Plan

## Milestone 0 — Repository and environment contract

- [x] Create project repository and initial architecture.
- [ ] Record exact Strata and ComfyUI API/status payloads from the target workstation.
- [ ] Verify the Open WebUI model connection can be pointed at a local proxy without editing installed package files.
- [ ] Verify ComfyUI `/view` returns the same bytes before and after `/free`.
- [x] Pin the exact ComfyUI source revision used by the target installation (`81ede54`, v0.49.0).

## Milestone 1 — Read-only diagnostics

- [x] Python package and Windows-friendly CLI.
- [x] Probe Strata `/v1/status` and ComfyUI `/queue`.
- [ ] Report process/API reachability, queue state, and observed GPU memory.
- [x] No POST requests and no changes to either application.
- [ ] Unit tests using recorded fixture payloads.

Current implementation: GET-only endpoint probes, basic queue/cache field summaries, JSON output, and unit-test fixtures are committed. The live workstation payloads and GPU telemetry are not yet validated.\n\nExit criteria: diagnostics are safe to run against the live workstation and do not mutate application state.

## Milestone 2 — Coordinator core

- [x] Explicit state machine.
- [x] OS-managed cross-process lock and single-writer ownership.
- [x] In-flight request accounting and bounded wait-queue gate (SSE lifetime integration still depends on the API proxy).
- [x] Bounded waits, cancellation handling, atomic ownership-state journal.
- [x] Deterministic unit tests for normal and fault transitions.

Current implementation: injectable async coordinator, process lock, durable state file, restart-to-FAULTED behavior for interrupted or malformed state, and a bounded async request gate with drain/backpressure tests. The HTTP/SSE proxy now holds a lease for the full streamed response lifetime.

Exit criteria: all transition logic is testable without a GPU or running Strata/ComfyUI.

## Milestone 3 — Strata Elastic adapter

- [x] Read-only status parser.
- [x] Yield with configurable reserve target (explicit opt-in).
- [x] Restore using `reserve_mib: null`.
- [x] Verify observed in-flight/cache/free-VRAM values, not HTTP status alone.
- [x] Test 409, 503, partial resize below the free-VRAM floor, malformed/non-finite metrics, and timeout.
- [ ] Integration test with explicit manual approval.

Current implementation: `StrataElasticAdapter` is implemented with injectable transport and simulated tests for documented 409/503 errors, partial resize below the configured minimum, stale/unloaded status, and non-finite metrics. Live target-machine payload capture and an explicit manual approval/integration test remain pending.

Exit criteria: repeated yield/restore cycles complete without unloading the Strata model and without corrupting cache state.

## Milestone 4 — ComfyUI adapter and Guard

- [x] Queue inspection.
- [x] Guard announces intent by wrapping PromptExecutor.execute_async before GPU execution/model staging.
- [x] Queue drain and asynchronous `/free` completion polling with CUDA free-memory verification.
- [x] Version adapter for the pinned ComfyUI v0.49.0 release (source commit 81ede54).
- [x] Coordinator helper restores Strata after a workload exception; the live Guard deliberately faults closed on a framework-level executor exception because ComfyUI queue cleanup may be incomplete.
- [ ] Repeated live queue-race and process-restart tests.
- [ ] Verify output image retrieval remains byte-identical after `/free`.

Current implementation: `ComfyUIGuard` wraps v0.49.0 `PromptExecutor.execute_async`, `PromptQueue.task_done`, and `PromptQueue.get`. It holds one shared ownership session across running workflows, pauses new dequeues during asynchronous model release, then restores Strata. One live workflow completed (8/8 steps); the finalization check exposed the ComfyUI VRAM metric-selection bug, now fixed in the merged main branch. Repeated full handoffs and post-`/free` output-byte validation remain pending.

Exit criteria: ComfyUI cannot execute GPU work without a coordinator grant.

## Milestone 5 — Strata API Proxy

- [x] Preserve HTTP semantics and SSE streaming.
- [x] Count in-flight requests until stream completion.
- [x] Gate generation routes while ComfyUI owns GPU.
- [x] Bounded request queue and client-disconnect cleanup.
- [ ] Verify Open WebUI integration without editing its installed source.
- [ ] Document direct-access bypass risks.

Current implementation: optional FastAPI/httpx reverse proxy, authenticated gate-control endpoints, remote gate client, and durable proxy startup state. Simulated tests verify SSE bytes, generation blocking, read-only status passthrough, and lease release. Open WebUI has not yet been pointed at the proxy; actual client disconnect and long-lived SSE behavior still require live validation.

Exit criteria: all Strata generation requests from Open WebUI pass through the gate.

## Milestone 6 — End-to-end validation

- [ ] Repeated Strata → ComfyUI → Strata cycles.
- [ ] Concurrent and queued request tests.
- [ ] ComfyUI workflow failure and coordinator restart tests.
- [ ] Verify output image delivery to Open WebUI.
- [ ] Measure VRAM, system RAM, latency, and recovery behavior.
- [ ] Document install, rollback, and emergency bypass.

No milestone should silently skip its exit criteria. Live resource-changing tests must be opt-in and clearly identified.
