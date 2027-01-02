# Windows deployment and launchers

This guide describes a local Windows installation. The PowerShell launchers are examples that require review and path configuration for each workstation; they are not a universal installer.

## Repository layout

    gpu-seatbelt/
    ├─ config.example.json
    ├─ custom_nodes/gpu_seatbelt/
    ├─ scripts/windows/
    │  ├─ Start-ComfyUI.ps1
    │  └─ Start-OpenWebUI.ps1
    └─ src/gpu_seatbelt/

## 1. Install package and dependencies

From the repository root:

    py -3.11 -m venv .venv
    .\.venv\Scripts\Activate.ps1
    python -m pip install --upgrade pip
    python -m pip install -e ".[dev,proxy]"
    Copy-Item .\config.example.json .\config.json

Edit config.json. Use local loopback URLs unless you have a deliberate reason to expose an endpoint. Set a unique random proxy_control_token; never commit or publish the runtime config.

The same journal path must be used by the coordinator, proxy, and ComfyUI process. If you override state_path, set GPU_SEATBELT_STATE_FILE consistently in every process.

## 2. Install the ComfyUI custom node

Copy custom_nodes/gpu_seatbelt into:

    <ComfyUI>\custom_nodes\gpu_seatbelt

Install the GPU Seatbelt package into the Python environment ComfyUI actually uses. Set these process environment variables before starting ComfyUI:

- GPU_SEATBELT_CONFIG: absolute path to the private runtime config.json
- GPU_SEATBELT_STATE_FILE: same absolute journal path as the proxy
- GPU_SEATBELT_PROXY_TOKEN: same secret as the proxy control token

## 3. Start order

1. Start Strata with Elastic VRAM enabled and wait for a loaded, idle model.
2. Start GPU Seatbelt's proxy. It starts with generation admission closed.
3. Start ComfyUI with the Guard installed.
4. Wait for Guard bootstrap to verify Strata, capture its baseline, persist stable ownership, and open the proxy gate.
5. Verify the proxy health endpoint and ComfyUI queue before using Open WebUI.
6. Point Open WebUI's Strata connection to http://127.0.0.1:8096/v1.

Review launcher parameters before use:

    Get-Help .\scripts\windows\Start-ComfyUI.ps1 -Full
    Get-Help .\scripts\windows\Start-OpenWebUI.ps1 -Full

Example ComfyUI launch:

    .\scripts\windows\Start-ComfyUI.ps1 -ComfyUIPortablePath "D:\Apps\ComfyUI_windows_portable"

Example unified stack launch (provide your actual paths):

    .\scripts\windows\Start-OpenWebUI.ps1 -ComfyUIPortablePath "D:\Apps\ComfyUI_windows_portable" -OpenWebUIExecutable "D:\Apps\OpenWebUI\Scripts\open-webui.exe" -OpenWebUIDataDirectory "D:\Data\OpenWebUI" -OutputDirectory "D:\Data\ComfyUI-Output" -StrataWorkingDirectory "D:\Apps\Strata" -StrataProfile "D:\Apps\Strata\profile.json"

Add -StartStrata only when the Strata CLI is installed and the supplied working directory/profile are valid. Without it, the launcher waits for an already-running Strata instance. The unified launcher invokes the ComfyUI launcher synchronously and checks its exit code; it does not wait for the lifetime of the ComfyUI process tree.

## 4. What the launchers do

### Start-ComfyUI.ps1

- Checks required paths, config, journal, and Strata loaded/Elastic/idle status.
- Starts the proxy if it is not already listening.
- Requires the journal to be in the expected stable state.
- Closes and drains the generation gate before starting ComfyUI.
- Waits for a fresh Guard activation, a healthy/open proxy gate, and an empty ComfyUI queue.
- On startup failure, attempts to close the gate and only terminates the ComfyUI process it started.

### Start-OpenWebUI.ps1

- Optionally starts Strata when -StartStrata is supplied.
- Waits for Strata to become loaded, Elastic-enabled, and idle.
- Starts ComfyUI through the ComfyUI launcher when needed, passes through the configurable output directory (defaults to <ComfyUI portable>\output), then verifies the proxy, journal, Guard, and queue.
- Starts Open WebUI only when its health endpoint is not already healthy.
- Does not configure or start Ollama, and does not rewrite Open WebUI's model connections.

## 5. Rollback

1. Stop accepting new work and wait for active workflows to finish.
2. Stop ComfyUI and the GPU Seatbelt proxy.
3. Change Open WebUI's Strata connection back to the original Strata URL.
4. Remove the gpu_seatbelt custom-node directory from ComfyUI.
5. Keep the ownership journal for diagnosis. Do not delete or edit a faulted journal to force startup.

No workflow JSON, model files, or generated image files need to be removed for rollback.

## 6. Security and sharing

- Never publish config.json, proxy tokens, API keys, or state journals.
- Do not paste full environment dumps or command output containing credentials into issues.
- Keep Strata and ComfyUI endpoints on loopback unless remote access is intentionally secured.
- The proxy only gates clients that use it. Direct access to Strata bypasses the gate.
- Treat the launchers as local orchestration helpers, not as a Windows service manager or a security boundary.
