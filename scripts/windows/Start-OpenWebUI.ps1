[CmdletBinding()]
param(
    [string]$ConfigPath = (Join-Path (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path 'config.json'),
    [Parameter(Mandatory = $true)][string]$ComfyUIPortablePath,
    [Parameter(Mandatory = $true)][string]$OpenWebUIExecutable,
    [Parameter(Mandatory = $true)][string]$OpenWebUIDataDirectory,
    [string]$OutputDirectory,
    [string]$StrataWorkingDirectory,
    [string]$StrataProfile,
    [string]$ComfyLauncherPath = (Join-Path $PSScriptRoot 'Start-ComfyUI.ps1'),
    [string]$OpenWebUIUrl = 'http://127.0.0.1:8080',
    [switch]$StartStrata
)
$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($OutputDirectory)) { $OutputDirectory = Join-Path $ComfyUIPortablePath 'output' }

function Get-ValuesByKey {
    param($Node, [string]$Name, $List = $null)
    if ($null -eq $List) { $List = [System.Collections.Generic.List[object]]::new() }
    if ($null -eq $Node) { return $List.ToArray() }
    if ($Node -is [System.Collections.IDictionary]) {
        foreach ($Key in $Node.Keys) {
            if ([string]$Key -ieq $Name) { $List.Add($Node[$Key]) }
            Get-ValuesByKey $Node[$Key] $Name $List | Out-Null
        }
    } elseif ($Node -is [System.Management.Automation.PSCustomObject]) {
        foreach ($P in $Node.PSObject.Properties) {
            if ($P.Name -ieq $Name) { $List.Add($P.Value) }
            Get-ValuesByKey $P.Value $Name $List | Out-Null
        }
    } elseif ($Node -is [array]) {
        foreach ($Item in $Node) { Get-ValuesByKey $Item $Name $List | Out-Null }
    }
    return $List.ToArray()
}
function Test-StrataReady($S) {
    $l = @(Get-ValuesByKey $S 'loaded')
    $e = @(Get-ValuesByKey $S 'elastic')
    $f = @(Get-ValuesByKey $S 'in_flight')
    if ($l.Count -ne 1 -or $l[0] -isnot [bool] -or !$l[0]) { return $false }
    if ($e.Count -ne 1 -or $e[0] -isnot [bool] -or !$e[0]) { return $false }
    if ($f.Count -ne 1 -or $f[0] -is [bool]) { return $false }
    $n = 0.0
    if (![double]::TryParse([string]$f[0], [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$n)) { return $false }
    return ($n -eq 0)
}
function Test-ProxyReady($H) {
    return ($H.ok -eq $true -and $H.accepting_generations -eq $true -and $null -ne $H.in_flight -and [int]$H.in_flight -eq 0 -and $null -ne $H.waiters -and [int]$H.waiters -eq 0)
}
function Test-QueueEmpty($Q) {
    return (($Q.PSObject.Properties.Name -contains 'queue_running') -and ($Q.PSObject.Properties.Name -contains 'queue_pending') -and @($Q.queue_running).Count -eq 0 -and @($Q.queue_pending).Count -eq 0)
}

try {
    foreach ($P in @($ConfigPath, $ComfyLauncherPath, $OpenWebUIExecutable, (Join-Path $ComfyUIPortablePath 'ComfyUI\main.py'))) {
        if (!(Test-Path $P)) { throw "Required path missing: $P" }
    }
    if ($StartStrata) {
        foreach ($P in @($StrataWorkingDirectory, $StrataProfile)) {
            if ([string]::IsNullOrWhiteSpace($P) -or !(Test-Path $P)) { throw "StartStrata requires a valid path: $P" }
        }
    }
    $Cfg = Get-Content $ConfigPath -Raw | ConvertFrom-Json
    $StrataUrl = $Cfg.strata_url.TrimEnd('/')
    $ProxyUri = [uri]$Cfg.proxy_control_url
    $ProxyBase = $ProxyUri.GetLeftPart([System.UriPartial]::Authority)
    $ProxyPort = $ProxyUri.Port
    $HealthUrl = "$ProxyBase/__seatbelt/health"
    $ComfyBase = $Cfg.comfyui_url.TrimEnd('/')
    $ComfyPort = ([uri]$Cfg.comfyui_url).Port
    $StatePath = [string]$Cfg.state_path
    if (!$StatePath) {
        $Lock = [IO.Path]::GetFullPath($Cfg.lock_path)
        $StatePath = Join-Path (Split-Path $Lock -Parent) ((Split-Path $Lock -Leaf) + '.state.json')
    }
    $StrataPort = ([uri]$StrataUrl).Port
    $WebUIHealthUrl = "$($OpenWebUIUrl.TrimEnd('/'))/health"
    $WebUIPort = ([uri]$OpenWebUIUrl).Port

    if ($StartStrata -and @(Get-NetTCPConnection -State Listen -LocalPort $StrataPort -ErrorAction SilentlyContinue).Count -eq 0) {
        $Command = "Set-Location '$StrataWorkingDirectory'; strata serve --profile '$StrataProfile'"
        $Encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Command))
        Start-Process powershell.exe -ArgumentList @('-NoExit', '-EncodedCommand', $Encoded) -WindowStyle Minimized | Out-Null
    }
    $StrataHeaders = @{}
    if ($Cfg.strata_api_key) { $StrataHeaders.Authorization = "Bearer $($Cfg.strata_api_key)" }
    $StrataReady = $false
    $Until = (Get-Date).AddSeconds(360)
    while ((Get-Date) -lt $Until) {
        try {
            $S = Invoke-RestMethod -Uri "$StrataUrl/v1/status" -Headers $StrataHeaders -TimeoutSec 5
            if (Test-StrataReady $S) { $StrataReady = $true; break }
        } catch {}
        Start-Sleep 2
    }
    if (!$StrataReady) { throw 'Strata did not become loaded, Elastic-enabled, and idle within 360 seconds.' }

    $ProxyListeners = @(Get-NetTCPConnection -State Listen -LocalPort $ProxyPort -ErrorAction SilentlyContinue)
    $ComfyListeners = @(Get-NetTCPConnection -State Listen -LocalPort $ComfyPort -ErrorAction SilentlyContinue)
    if ($ComfyListeners.Count -gt 0 -and $ProxyListeners.Count -eq 0) { throw 'ComfyUI is listening but the proxy is absent. Refusing automatic recovery.' }
    if ($ComfyListeners.Count -eq 0) {
        $ChildArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $ComfyLauncherPath, '-ComfyUIPortablePath', $ComfyUIPortablePath, '-ConfigPath', $ConfigPath, '-OutputDirectory', $OutputDirectory, '-NoBrowser')
        & powershell.exe @ChildArgs
        if ($LASTEXITCODE -ne 0) { throw "ComfyUI launcher failed with exit code $LASTEXITCODE." }
    } else {
        if (!(Test-Path $StatePath)) { throw 'GPU Seatbelt journal is missing.' }
        $J = Get-Content $StatePath -Raw | ConvertFrom-Json
        if ($J.version -ne 1 -or $J.state -ne 'strata_active') { throw 'Ownership journal is not strata_active.' }
        $H = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 3
        if (!(Test-ProxyReady $H)) { throw 'Existing proxy gate is not open, healthy, and drained.' }
        $Q = Invoke-RestMethod -Uri "$ComfyBase/queue" -TimeoutSec 3
        if (!(Test-QueueEmpty $Q)) { throw 'ComfyUI queue is not empty or response is incomplete.' }
    }

    $StackReady = $false
    $Until = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $Until) {
        try {
            $S = Invoke-RestMethod -Uri "$StrataUrl/v1/status" -Headers $StrataHeaders -TimeoutSec 4
            $H = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 3
            $Q = Invoke-RestMethod -Uri "$ComfyBase/queue" -TimeoutSec 3
            $J = Get-Content $StatePath -Raw | ConvertFrom-Json
            if ((Test-StrataReady $S) -and (Test-ProxyReady $H) -and $J.version -eq 1 -and $J.state -eq 'strata_active' -and (Test-QueueEmpty $Q)) {
                $StackReady = $true; break
            }
        } catch {}
        Start-Sleep 2
    }
    if (!$StackReady) { throw 'Final Strata / Proxy / Guard / ComfyUI verification failed.' }

    $env:DATA_DIR = $OpenWebUIDataDirectory
    $env:HF_HOME = Join-Path $OpenWebUIDataDirectory 'huggingface'
    New-Item -ItemType Directory -Force -Path $OpenWebUIDataDirectory | Out-Null
    if (@(Get-NetTCPConnection -State Listen -LocalPort $WebUIPort -ErrorAction SilentlyContinue).Count -eq 0) {
        Start-Process -FilePath $OpenWebUIExecutable -ArgumentList 'serve' -WorkingDirectory $OpenWebUIDataDirectory -WindowStyle Minimized | Out-Null
        $Ready = $false
        $Until = (Get-Date).AddSeconds(120)
        while ((Get-Date) -lt $Until) {
            try {
                $R = Invoke-WebRequest -Uri $WebUIHealthUrl -TimeoutSec 3 -UseBasicParsing
                if ($R.StatusCode -eq 200) { $Ready = $true; break }
            } catch {}
            Start-Sleep 2
        }
        if (!$Ready) { throw 'Open WebUI did not become healthy within 120 seconds.' }
    } else {
        $R = Invoke-WebRequest -Uri $WebUIHealthUrl -TimeoutSec 3 -UseBasicParsing
        if ($R.StatusCode -ne 200) { throw 'Open WebUI port is occupied but its health check failed.' }
    }
    Write-Host '[SUCCESS] Strata -> Proxy -> ComfyUI Guard -> Open WebUI ready.' -ForegroundColor Green
    Start-Process $OpenWebUIUrl
}
catch {
    Write-Host "[FAILED] $($_.Exception.Message)" -ForegroundColor Red
    Write-Host 'No journal recovery or unrelated process termination was performed.' -ForegroundColor Yellow
    exit 1
}
