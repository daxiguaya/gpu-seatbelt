# Development Plan

This plan distinguishes automated/unit coverage from validation that has actually been performed against a live GPU workstation. A passing test suite does not replace the live checks.

## Milestone 0 — Repository and environment contract

- [x] Create project repository and initial architecture.
- [x] Pin the exact ComfyUI source revision used by the target installation (81ede54, v0.49.0).
- [x] Verify Open WebUI can use the local proxy endpoint without editing installed package source.
- [ ] Verify ComfyUI /view returns byte-identical output before and after /free.

The development workstation uses Strata Engine 0.1.94, ComfyUI v0.49.0, and an RTX 4080 16 GB. These are validation targets, not hard-coded product requirements.

## Milestone 1 — Read-only diagnostics

- [x] Python package and Windows-friendly CLI.
- [x] Probe Strata /v1/status and ComfyUI /queue.
- [x] No POST requests and no changes to either application.
- [ ] Expand reporting for process reachability and observed GPU telemetry.
- [ ] Add more recorded live payload fixtures.

Current implementation provides GET-only endpoint probes, basic queue/cache summaries, JSON output, and unit-test fixtures.

## Milestone 2 — Coordinator core

- [x] Explicit state machine.
- [x] OS-managed cross-process lock and single-writer ownership.
- [x] In-flight request accounting and bounded wait-queue gate.
- [x] Bounded waits, cancellation handling, and atomic ownership-state journal.
- [x] Deterministic unit tests for normal and fault transitions.

The HTTP/SSE proxy holds a request lease for the full streamed response lifetime. Interrupted or malformed persisted state fails closed.

## Milestone 3 — Strata Elastic adapter

- [x] Read-only status parser.
- [x] Yield with configurable reserve target (explicit opt-in).
- [x] Restore using reserve_mib: null.
- [x] Verify observed in-flight/cache/free-VRAM values, not HTTP status alone.
- [x] Simulated 409, 503, partial resize below the free-VRAM floor, malformed/non-finite metrics, and timeout cases.
- [x] One live Strata yield/restore cycle observed on the development workstation.
- [ ] Repeated live integration cycles across longer runs.

The live observation showed the Expert Cache decreasing from approximately 8.4 GiB to 1.5 GiB during ComfyUI ownership, then returning to approximately 8.4 GiB. The model remained loaded. This is one successful integration cycle, not a soak test.

## Milestone 4 — ComfyUI adapter and Guard

- [x] Queue inspection.
- [x] Guard announces intent by wrapping PromptExecutor.execute_async before GPU execution/model staging.
- [x] Queue drain and asynchronous /free completion polling with CUDA free-memory verification.
- [x] Version adapter for pinned ComfyUI v0.49.0 (source commit 81ede54).
- [x] Fail-closed behavior for Guard bootstrap errors and framework-level executor exceptions.
- [x] One live workflow and handoff completed on the development workstation.
- [ ] Repeated live queue-race and process-restart tests.
- [ ] Verify output image retrieval remains byte-identical after /free.

The Guard wraps v0.49.0 PromptExecutor.execute_async, PromptQueue.task_done, and PromptQueue.get. It holds one shared ownership session across running workflows and pauses new dequeues during asynchronous model release.

## Milestone 5 — Strata API Proxy

- [x] Preserve HTTP semantics and SSE streaming.
- [x] Count in-flight requests until stream completion.
- [x] Gate generation routes while ComfyUI owns GPU.
- [x] Bounded request queue and client-disconnect cleanup in unit tests.
- [x] Authenticated gate-control endpoints and durable startup gate state.
- [x] Open WebUI configured to use the local proxy on the development workstation.
- [x] Document direct-access bypass risks.
- [ ] Expand live tests for client disconnects, long-lived SSE, and concurrent clients.

The proxy is an admission-control component for clients that use it. Direct clients connecting to Strata's original endpoint bypass the proxy.

## Milestone 6 — End-to-end validation

- [x] One complete live Strata → ComfyUI → Strata cycle.
- [x] Five-minute read-only observation captured the ownership/cache/gate transition and recovery.
- [x] Open WebUI startup and HTTP health check confirmed.
- [ ] Repeated Strata → ComfyUI → Strata soak cycles.
- [ ] Concurrent and queued request tests against live services.
- [ ] ComfyUI workflow failure and coordinator restart tests.
- [ ] Verify output image delivery and byte identity after /free.
- [ ] Broader measurement of VRAM, system RAM, latency, and recovery behavior.
- [x] Document install, rollback, and emergency bypass.

No milestone should silently skip its exit criteria. Live resource-changing tests must be opt-in and clearly identified.
