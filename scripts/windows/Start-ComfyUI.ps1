[CmdletBinding()]
param(
    [string]$ConfigPath = (Join-Path (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path 'config.json'),
    [Parameter(Mandatory = $true)][string]$ComfyUIPortablePath,
    [string]$PythonPath,
    [string]$OutputDirectory,
    [switch]$CheckOnly,
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (!$PythonPath) { $PythonPath = Join-Path $ComfyUIPortablePath 'python_embeded\python.exe' }
if (!$OutputDirectory) { $OutputDirectory = Join-Path $ComfyUIPortablePath 'output' }
$Cli = Join-Path $ProjectRoot '.venv\Scripts\gpu-seatbelt.exe'
$Token = $null
$ComfyProcess = $null
$ComfyStartedByUs = $false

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
function Get-Health { Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 3 }
function Test-GateClosed($H) {
    return ($H.ok -eq $true -and $H.accepting_generations -eq $false -and $null -ne $H.in_flight -and [int]$H.in_flight -eq 0)
}
function Test-GateOpenAndDrained($H) {
    return ($H.ok -eq $true -and $H.accepting_generations -eq $true -and $null -ne $H.in_flight -and [int]$H.in_flight -eq 0 -and $null -ne $H.waiters -and [int]$H.waiters -eq 0)
}
function Close-Gate {
    $Headers = @{ Authorization = "Bearer $Token" }
    Invoke-RestMethod -Uri "$ProxyBase/__seatbelt/gate/close" -Method Post -Headers $Headers -ContentType 'application/json' -Body '{"timeout":120}' -TimeoutSec 135 | Out-Null
    $Until = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $Until) {
        if (Test-GateClosed (Get-Health)) { return }
        Start-Sleep 1
    }
    throw 'Proxy Gate did not close and drain.'
}
function Test-QueueEmpty($Q) {
    return (($Q.PSObject.Properties.Name -contains 'queue_running') -and ($Q.PSObject.Properties.Name -contains 'queue_pending') -and @($Q.queue_running).Count -eq 0 -and @($Q.queue_pending).Count -eq 0)
}
try {
    foreach ($P in @($ConfigPath, $Cli, $PythonPath, (Join-Path $ComfyUIPortablePath 'ComfyUI\main.py'))) {
        if (!(Test-Path $P)) { throw "Required path missing: $P" }
    }
    $Cfg = Get-Content $ConfigPath -Raw | ConvertFrom-Json
    if ([string]::IsNullOrWhiteSpace($Cfg.proxy_control_token)) { throw 'proxy_control_token is missing.' }
    $Token = [string]$Cfg.proxy_control_token
    $StatePath = [string]$Cfg.state_path
    if (!$StatePath) {
        $Lock = [IO.Path]::GetFullPath($Cfg.lock_path)
        $StatePath = Join-Path (Split-Path $Lock -Parent) ((Split-Path $Lock -Leaf) + '.state.json')
    }
    $ProxyUri = [uri]$Cfg.proxy_control_url
    $ProxyBase = $ProxyUri.GetLeftPart([System.UriPartial]::Authority)
    $ProxyPort = $ProxyUri.Port
    $HealthUrl = "$ProxyBase/__seatbelt/health"
    $ComfyBase = $Cfg.comfyui_url.TrimEnd('/')
    $ComfyPort = ([uri]$Cfg.comfyui_url).Port
    $env:GPU_SEATBELT_CONFIG = [IO.Path]::GetFullPath($ConfigPath)
    $env:GPU_SEATBELT_STATE_FILE = $StatePath
    $env:GPU_SEATBELT_PROXY_TOKEN = $Token
    if (Test-Path $StatePath) {
        $Journal = Get-Content $StatePath -Raw | ConvertFrom-Json
        if ($Journal.version -ne 1 -or $Journal.state -ne 'strata_active') { throw 'Ownership journal is not strata_active. Manual diagnosis is required.' }
    } else {
        Write-Host '[INFO] First Guard bootstrap: the ComfyUI Guard will create the initial ownership journal.'
    }
    $StrataHeaders = @{}
    if ($Cfg.strata_api_key) { $StrataHeaders.Authorization = "Bearer $($Cfg.strata_api_key)" }
    $Strata = Invoke-RestMethod -Uri "$($Cfg.strata_url.TrimEnd('/'))/v1/status" -Headers $StrataHeaders -TimeoutSec 5
    if (!(Test-StrataReady $Strata)) { throw 'Strata must be loaded, Elastic-enabled, and idle.' }

    $ProxyListeners = @(Get-NetTCPConnection -State Listen -LocalPort $ProxyPort -ErrorAction SilentlyContinue)
    if ($ProxyListeners.Count -gt 0) {
        $Health = Get-Health
        if ($Health.ok -ne $true) { throw 'Existing proxy health check failed.' }
    } else {
        if ($CheckOnly) { throw 'Proxy is stopped; CheckOnly will not start it.' }
        $ProxyArgs = @('proxy', '--strata-url', $Cfg.strata_url, '--port', [string]$ProxyPort, '--state-file', $StatePath, '--token-env', 'GPU_SEATBELT_PROXY_TOKEN')
        Start-Process -FilePath $Cli -ArgumentList $ProxyArgs -WorkingDirectory $ProjectRoot | Out-Null
        $Until = (Get-Date).AddSeconds(30)
        $Health = $null
        while ((Get-Date) -lt $Until) {
            try { $Health = Get-Health; if ($Health.ok -eq $true) { break } } catch {}
            Start-Sleep 1
        }
        if ($null -eq $Health -or $Health.ok -ne $true) { throw 'Proxy startup timed out.' }
    }
    $ComfyListeners = @(Get-NetTCPConnection -State Listen -LocalPort $ComfyPort -ErrorAction SilentlyContinue)
    if ($CheckOnly) {
        if (!(Test-GateOpenAndDrained $Health)) { throw 'Preflight requires a healthy, open, and drained proxy gate.' }
        if ($ComfyListeners.Count -gt 0) {
            $Q = Invoke-RestMethod -Uri "$ComfyBase/queue" -TimeoutSec 3
            if (!(Test-QueueEmpty $Q)) { throw 'ComfyUI is already running but its queue is not empty or response is incomplete.' }
            if (!(Test-Path $StatePath)) { throw 'ComfyUI is running but the ownership journal is missing.' }
            $J = Get-Content $StatePath -Raw | ConvertFrom-Json
            if ($J.version -ne 1 -or $J.state -ne 'strata_active') { throw 'ComfyUI is running but the ownership journal is not strata_active.' }
            Write-Host '[PASS] Existing ComfyUI / Guard stack is healthy, stable, and idle; no changes made.' -ForegroundColor Green
        } else {
            Write-Host '[PASS] Startup prerequisites are healthy; ComfyUI is stopped and the gate remains open. No changes made.' -ForegroundColor Green
        }
        exit 0
    }
    if ($ComfyListeners.Count -gt 0) { throw 'ComfyUI is already listening; refusing duplicate startup.' }
    Close-Gate
    $JournalTimeBefore = [datetime]::MinValue
    if (Test-Path $StatePath) { $JournalTimeBefore = (Get-Item $StatePath).LastWriteTimeUtc }
    New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
    $ComfyArgs = @('-s', 'ComfyUI\main.py', '--windows-standalone-build', '--output-directory', $OutputDirectory, '--disable-auto-launch')
    $ComfyProcess = Start-Process -FilePath $PythonPath -ArgumentList $ComfyArgs -WorkingDirectory $ComfyUIPortablePath -PassThru
    $ComfyStartedByUs = $true
    $Ready = $false
    $Until = (Get-Date).AddSeconds(180)
    while ((Get-Date) -lt $Until) {
        if ($ComfyProcess.HasExited) { throw 'ComfyUI exited during startup; inspect its console.' }
        if (Test-Path $StatePath) {
            $J = Get-Content $StatePath -Raw | ConvertFrom-Json
            if ($J.state -eq 'faulted') { throw "Guard startup faulted: $($J.reason)" }
            if ($J.state -eq 'strata_active' -and (Get-Item $StatePath).LastWriteTimeUtc -gt $JournalTimeBefore) {
                try {
                    $H = Get-Health
                    $Q = Invoke-RestMethod -Uri "$ComfyBase/queue" -TimeoutSec 3
                    if ($H.ok -eq $true -and $H.accepting_generations -eq $true -and [int]$H.in_flight -eq 0 -and [int]$H.waiters -eq 0 -and (Test-QueueEmpty $Q)) { $Ready = $true; break }
                } catch {}
            }
        }
        Start-Sleep 2
    }
    if (!$Ready) { throw 'Fresh Guard activation, open gate, and empty queue were not verified within 180 seconds.' }
    Write-Host '[SUCCESS] ComfyUI HTTP and fresh Guard activation verified.' -ForegroundColor Green
    if (!$NoBrowser) { Start-Process $ComfyBase }
}
catch {
    Write-Host "[FAILED] $($_.Exception.Message)" -ForegroundColor Red
    if (!$CheckOnly -and $Token -and $HealthUrl) {
        try {
            if (@(Get-NetTCPConnection -State Listen -LocalPort $ProxyPort -ErrorAction SilentlyContinue).Count -gt 0) { Close-Gate; Write-Host '[SAFE] Proxy gate closed and drained.' -ForegroundColor Yellow }
        } catch { Write-Host '[WARNING] Could not verify proxy gate closure.' -ForegroundColor Yellow }
    }
    if ($ComfyStartedByUs -and $ComfyProcess -and !$ComfyProcess.HasExited) {
        Stop-Process -Id $ComfyProcess.Id -Force -ErrorAction SilentlyContinue
        Write-Host '[CLEANUP] Stopped only the ComfyUI process started by this launcher.'
    }
    Write-Host 'Do not submit ComfyUI workflows until the issue is resolved.' -ForegroundColor Yellow
    exit 1
}
