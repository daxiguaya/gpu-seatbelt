# Read-only diagnostics

The first executable milestone probes existing services without changing them.

## Install

Requires Python 3.11 or newer.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

## Run

```powershell
gpu-seatbelt status
```

Default endpoints:

- Strata: `http://127.0.0.1:8095/v1/status`
- ComfyUI: `http://127.0.0.1:8188/queue`

Override endpoints and timeout:

```powershell
gpu-seatbelt status --strata-url http://127.0.0.1:8095 --comfyui-url http://127.0.0.1:8188 --timeout 5
```

Machine-readable output:

```powershell
gpu-seatbelt status --json
```

Exit codes: `0` means both endpoints returned valid JSON; `2` means at least one probe failed.

## Safety

The command uses HTTP GET only. It does not call Strata `/v1/vram`, ComfyUI `/free`, queue submission, interrupt, unload, or load endpoints. It does not infer that a queue is idle if expected queue fields are missing.

Strata fields are discovered recursively instead of assuming a fixed response nesting. JSON output includes the full response for diagnostics. Unknown fields are not evidence of safe GPU ownership.
