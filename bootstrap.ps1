# Shared setup for both install and start. Windows PowerShell 5.1 or later.
$ErrorActionPreference = 'Stop'

function Get-GridRuntime([string]$Runtime) {
    if ($Runtime) { return [IO.Path]::GetFullPath($Runtime) }
    if ($env:KGI_GRID_RUNTIME) { return [IO.Path]::GetFullPath($env:KGI_GRID_RUNTIME) }
    return Join-Path $env:LOCALAPPDATA 'KGI_US_Grid_Trading_Web\runtime'
}

function Get-GridRuntimeId([string]$Runtime) {
    $normalized = (Get-GridRuntime $Runtime).Replace('/', '\')
    if ($normalized.Length -gt 3) { $normalized = $normalized.TrimEnd('\') }
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($normalized.ToLowerInvariant())
        return ([BitConverter]::ToString($hash.ComputeHash($bytes))).Replace('-', '').ToLowerInvariant()
    } finally { $hash.Dispose() }
}

function Enter-GridStartupGate([string]$Name, [switch]$Immediate) {
    $gate = [Threading.Mutex]::new($false, "Local\KGI.USGrid.$Name")
    try {
        try { $owned = $gate.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
        if ($owned) { return $gate }
        $script:SetupStage = 'wait_startup'
        if ($Immediate) {
            $script:SetupDetail = '已有啟動或安裝程序正在準備環境。請等候完成後再執行安裝。'
            throw 'Preparation already in progress'
        }
        $elapsed = [Diagnostics.Stopwatch]::StartNew()
        $announced = $false
        while ($elapsed.Elapsed.TotalMinutes -lt 25) {
            $active = $null
            if ($script:AttentionName -and [Threading.EventWaitHandle]::TryOpenExisting($script:AttentionName, [ref]$active)) {
                try { $null = $active.Set() } finally { $active.Dispose() }
                $script:StartupJoined = $true
                $gate.Dispose()
                return
            }
            if (-not $announced -and $elapsed.ElapsedMilliseconds -ge 500) {
                Set-SetupProgress '另一個啟動或安裝程序正在準備。完成後會自動核對並開啟工作台。'
                $announced = $true
            }
            Update-SetupProgress
            if ($script:SetupCancelRequested) {
                $script:SetupDetail = '已取消這一次等待。原來的準備程序會繼續執行。'
                throw 'Wait cancelled'
            }
            try { $owned = $gate.WaitOne(250) } catch [Threading.AbandonedMutexException] { $owned = $true }
            if ($owned) { return $gate }
        }
        $script:SetupDetail = '等候啟動或安裝已達 25 分鐘。請查看原來的準備視窗與紀錄。'
        throw 'Preparation wait timed out'
    } catch { $gate.Dispose(); throw }
}

function Exit-GridStartupGate($Gate) {
    if ($Gate) { $Gate.ReleaseMutex(); $Gate.Dispose() }
}

function Invoke-GridStartupProbe([string]$Url) {
    # A bounded, read-only loopback request; never follow a redirect or a proxy.
    Add-Type -AssemblyName System.Net.Http
    $handler = New-Object Net.Http.HttpClientHandler
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $client = New-Object Net.Http.HttpClient($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(2)
    $client.MaxResponseContentBufferSize = 65536
    try {
        $request = $client.GetStringAsync($Url)
        while (($script:SetupForm -or $script:NativeProgress) -and -not $request.IsCompleted) {
            Update-SetupProgress
            if ($script:SetupCanCancel -and $script:SetupCancelRequested) { return $null }
            [Threading.Thread]::Sleep(50)
        }
        return $request.GetAwaiter().GetResult()
    }
    catch {
        # A refused TCP connection cannot be a legacy HTTP server either.
        $cause = $_.Exception.GetBaseException()
        $script:GridConnectionRefused = $cause -is [Net.Sockets.SocketException] -and $cause.SocketErrorCode -eq 'ConnectionRefused'
        return $null
    }
    finally { $client.Dispose() }
}

function Get-GridHealthWorkbench([object]$Health, [int]$Port, [string]$Runtime) {
    try {
        if (-not $Health -or $Health.product -ne 'kgi-us-grid-web' -or $Health.protocol -ne 1 -or
            $Health.ready -ne $true -or $Health.runtime_id -ne (Get-GridRuntimeId $Runtime) -or
            [string]$Health.instance -notmatch '^[a-f0-9]{32}$' -or [int]$Health.pid -le 0) { return $null }
        return @{ url = "http://127.0.0.1:$Port/"; backend_pid = [int]$Health.pid; instance = [string]$Health.instance; identity = 'health'; presentation_mode = [string]$Health.presentation_mode; desktop_ready = [bool]$Health.desktop_ready }
    } catch { return $null }
}

function Get-GridLegacyListenerOwners([int]$Port) {
    # Legacy HTTP servers have no health identity. Read the OS listener-owner table
    # when the NetTCPIP provider cannot identify a live loopback listener.
    # Modern health discovery bypasses this helper; retire it with legacy support.
    $connections = @(Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    if ($connections.Count) { return @($connections | ForEach-Object { [int]$_.OwningProcess }) }
    if (-not ('GridStartupTcpOwner' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class GridStartupTcpOwner {
    [DllImport("iphlpapi.dll")]
    private static extern uint GetExtendedTcpTable(IntPtr table, ref uint size, bool order, uint family, uint kind, uint reserved);
    public static int[] LoopbackListeners(int port) {
        uint size = 0;
        uint status = GetExtendedTcpTable(IntPtr.Zero, ref size, false, 2, 3, 0);
        if (status != 122 || size < 4) return new int[0];
        for (int attempt = 0; attempt < 2; attempt++) {
            IntPtr table = Marshal.AllocHGlobal(checked((int)size));
            try {
                status = GetExtendedTcpTable(table, ref size, false, 2, 3, 0);
                if (status == 122) continue;
                if (status != 0) return new int[0];
                int count = Marshal.ReadInt32(table);
                if (count < 0 || count > (size - 4) / 24) return new int[0];
                var owners = new List<int>();
                for (int i = 0; i < count; i++) {
                    int offset = 4 + i * 24;
                    int address = Marshal.ReadInt32(table, offset + 4);
                    int rawPort = Marshal.ReadInt32(table, offset + 8);
                    int localPort = ((rawPort & 255) << 8) | ((rawPort >> 8) & 255);
                    if (address == 0x0100007f && localPort == port)
                        owners.Add(Marshal.ReadInt32(table, offset + 20));
                }
                return owners.ToArray();
            } finally { Marshal.FreeHGlobal(table); }
        }
        return new int[0];
    }
}
'@
    }
    return [GridStartupTcpOwner]::LoopbackListeners($Port)
}

function Read-GridEndpoint([string]$Runtime) {
    try {
        $path = Join-Path (Get-GridRuntime $Runtime) 'endpoint.json'
        if (-not (Test-Path -LiteralPath $path) -or (Get-Item -LiteralPath $path).Length -gt 4096) { return $null }
        $endpoint = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($endpoint.product -ne 'kgi-us-grid-web' -or $endpoint.protocol -ne 1 -or
            $endpoint.runtime_id -ne (Get-GridRuntimeId $Runtime) -or
            [string]$endpoint.instance -notmatch '^[a-f0-9]{32}$' -or
            [int]$endpoint.pid -le 0 -or [int]$endpoint.port -lt 1 -or [int]$endpoint.port -gt 65535) { return $null }
        return $endpoint
    } catch { return $null }
}

function Find-ExistingGridWorkbench([int]$Port, [string]$Runtime = '', [object]$Expected = $null) {
    if ($Port -eq 0) {
        $endpoint = Read-GridEndpoint $Runtime
        if ($endpoint) {
            $existing = Find-ExistingGridWorkbench -Port ([int]$endpoint.port) -Runtime $Runtime -Expected $endpoint
            if ($existing) { return $existing }
        }
        # Allow the user's already-running fixed-port release to finish normally.
        return Find-ExistingGridWorkbench -Port 8765 -Runtime $Runtime
    }
    $url = "http://127.0.0.1:$Port/"
    try {
        # A cold Windows loopback HTTP connect can spend seconds on an empty port.
        # This snapshot is only a negative hint; a positive still requires live identity.
        try {
            $ports = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port
            if ($ports -notcontains $Port) { return $null }
        } catch { }
        $script:GridConnectionRefused = $false
        $healthText = Invoke-GridStartupProbe ($url + 'api/health')
        if (-not $healthText -and $script:GridConnectionRefused) { return $null }
        $health = if ($healthText) { $healthText | ConvertFrom-Json } else { $null }
        if ($health -and $health.product) {
            # A modern identity mismatch is conclusive; do not downgrade to legacy matching.
            $existing = Get-GridHealthWorkbench -Health $health -Port $Port -Runtime $Runtime
            if ($Expected -and (-not $existing -or $existing.instance -ne $Expected.instance -or
                $existing.backend_pid -ne [int]$Expected.pid)) { return $null }
            return $existing
        }
        if ($Expected) { return $null }
        # Older running releases cannot acquire a new endpoint without a restart.
        # Bind their HTTP surface to this launch.pyw and the selected runtime's
        # own startup record, including process creation time to reject stale PIDs.
        $sessionText = Invoke-GridStartupProbe ($url + 'api/session')
        if (-not $sessionText) { return $null }
        $session = $sessionText | ConvertFrom-Json
        if (-not $session -or [string]$session.instance -notmatch '^[a-f0-9]{32}$' -or
            [string]$session.version -notmatch '^\d+\.\d+\.\d+') { return $null }
        $page = Invoke-GridStartupProbe $url
        if (-not $page -or $page -notmatch '<title>(?:KGI )?美股網格工作台</title>') { return $null }
        $listeners = @(Get-GridLegacyListenerOwners -Port $Port)
        if ($listeners.Count -ne 1) { return $null }
        $backendPid = [int]$listeners[0]
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$backendPid" -OperationTimeoutSec 2
        $entry = [regex]::Escape((Join-Path $PSScriptRoot 'launch.pyw'))
        if (-not $process -or $process.CommandLine -notmatch ($entry + '(?="|\s|$)')) { return $null }
        $runtimeArgument = [regex]::Match($process.CommandLine, '(?:^|\s)"?--runtime"?\s+(?:"([^"]+)"|(\S+))')
        if ($runtimeArgument.Success) {
            $argument = $runtimeArgument.Groups[1].Value
            if (-not $argument) { $argument = $runtimeArgument.Groups[2].Value }
            if ((Get-GridRuntimeId $argument) -ne (Get-GridRuntimeId $Runtime)) { return $null }
        }
        $log = Join-Path (Split-Path -Parent (Get-GridRuntime $Runtime)) 'logs\bootstrap.jsonl'
        if (-not (Test-Path -LiteralPath $log)) { return $null }
        $started = $process.CreationDate.ToUniversalTime()
        foreach ($line in (Get-Content -LiteralPath $log -Encoding UTF8 -Tail 120)) {
            try { $record = $line.TrimStart([char]0xfeff) | ConvertFrom-Json } catch { continue }
            if ($record.event -ne 'launcher_started' -or [int]$record.pid -ne $backendPid) { continue }
            $at = [DateTimeOffset]::Parse([string]$record.at).UtcDateTime
            if ($at -lt $started -or ($at - $started).TotalSeconds -gt 120) { continue }
            return @{ url = $url; backend_pid = $backendPid; instance = [string]$session.instance; identity = 'legacy_process' }
        }
    } catch { return $null }
    return $null
}

function Open-ExistingGridWorkbench([hashtable]$Existing, [string]$Runtime = '', [switch]$NoBrowser, [switch]$Browser) {
    $logs = Join-Path (Split-Path -Parent (Get-GridRuntime $Runtime)) 'logs'
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $script:SetupLog = Join-Path $logs 'bootstrap.jsonl'
    $script:SetupStage = 'open_existing'
    $script:SetupCanCancel = $false
    try {
        if (-not $NoBrowser) {
            Set-SetupProgress '已找到同一份帳本，正在開啟既有工作台。'
            if ($Existing.presentation_mode -eq 'desktop' -and -not $Browser) {
                $deadline = [DateTime]::UtcNow.AddSeconds(60)
                while (-not $Existing.desktop_ready -and [DateTime]::UtcNow -lt $deadline) {
                    Set-SetupProgress '桌面視窗仍在載入，正在等待既有視窗。'
                    [Threading.Thread]::Sleep(200)
                    $current = Find-ExistingGridWorkbench -Port ([uri]$Existing.url).Port -Runtime $Runtime
                    if (-not $current -or $current.instance -ne $Existing.instance) { throw 'Existing instance changed' }
                    $Existing = $current
                }
                if (-not $Existing.desktop_ready) { throw 'Desktop readiness timeout' }
                Add-Type -AssemblyName System.Net.Http
                $handler = New-Object Net.Http.HttpClientHandler
                $handler.UseProxy = $false; $handler.AllowAutoRedirect = $false
                $client = New-Object Net.Http.HttpClient($handler)
                $client.Timeout = [TimeSpan]::FromSeconds(5)
                try {
                    $session = $client.GetStringAsync($Existing.url + 'api/session').GetAwaiter().GetResult() | ConvertFrom-Json
                    if ($session.instance -ne $Existing.instance) { throw 'Existing instance changed' }
                    $client.DefaultRequestHeaders.Add('X-Grid-Token', [string]$session.token)
                    $content = New-Object Net.Http.StringContent('{}', [Text.Encoding]::UTF8, 'application/json')
                    $response = $client.PostAsync($Existing.url + 'api/desktop/activate', $content).GetAwaiter().GetResult()
                    $response.EnsureSuccessStatusCode() | Out-Null
                } finally { $client.Dispose() }
            } else { Start-Process -FilePath $Existing.url }
        }
    } catch {
        $script:SetupDetail = "工作台仍在運行；介面未能自動開啟，請稍後再試，或使用 --browser 開啟 $($Existing.url)"
        Write-SetupEvent $script:SetupLog 'workbench_browser_failed' @{ port = ([uri]$Existing.url).Port; backend_pid = $Existing.backend_pid }
        throw
    }
    Write-SetupEvent $script:SetupLog 'workbench_reused' @{
        port = ([uri]$Existing.url).Port; backend_pid = $Existing.backend_pid
        instance = $Existing.instance; identity = $Existing.identity; browser_opened = (-not [bool]$NoBrowser)
    }
    if ($NoBrowser) { Write-Host "工作台已在運行：$($Existing.url)" }
}

function Write-SetupEvent([string]$Log, [string]$Event, [hashtable]$Fields = @{}) {
    $record = @{ at = (Get-Date).ToUniversalTime().ToString('o'); event = $Event }
    foreach ($key in $Fields.Keys) { $record[$key] = $Fields[$key] }
    # Multiple shortcuts can reach the same diagnostic log. Logging must never abort startup.
    $bytes = [Text.Encoding]::UTF8.GetBytes(($record | ConvertTo-Json -Depth 6 -Compress) + [Environment]::NewLine)
    try {
        $stream = [IO.File]::Open($Log, 'Append', 'Write', 'ReadWrite')
        try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
    } catch [System.IO.IOException] { Write-Verbose "Unable to append startup event: $Event" }
}

function Get-GridFileSha256([string]$Path) {
    # Windows PowerShell can inherit a module path without Get-FileHash.
    $algorithm = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try { return ([BitConverter]::ToString($algorithm.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
        finally { $stream.Dispose() }
    } finally { $algorithm.Dispose() }
}

function Expand-GridUvArchive([string]$Archive, [string]$Destination) {
    $expected = 'd63f8e59cf76bcce9cb8a3eac6c1a89adce0f89a29bacca978c9bf842f419277'
    if ((Get-GridFileSha256 -Path $Archive) -ne $expected) {
        throw 'uv archive checksum mismatch'
    }
    Expand-Archive -LiteralPath $Archive -DestinationPath $Destination -Force
}

function Get-GridFailureDiagnostic($Failure, [string]$File = '', $ExitCode = $null) {
    $facts = @{ sac_cause = 'NOT_ESTABLISHED'; language_mode = [string]$ExecutionContext.SessionState.LanguageMode }
    if ($null -ne $ExitCode) { $facts.process_exit_code = [int]$ExitCode }
    $exception = if ($Failure) { $Failure.Exception } else { $null }
    for ($depth = 0; $depth -lt 4 -and $exception; $depth++) {
        if (-not $facts.error_type) { $facts.error_type = $exception.GetType().Name }
        if ($exception.PSObject.Properties['NativeErrorCode']) { $facts.winerror = [int]$exception.NativeErrorCode }
        if ($exception.PSObject.Properties['HResult']) { $facts.hresult = ('0x{0:X8}' -f ([long]$exception.HResult -band 0xffffffffL)) }
        $exception = $exception.InnerException
    }
    if ($File) {
        try {
            $path = [IO.Path]::GetFullPath($File)
            $root = $PSScriptRoot.TrimEnd('\') + '\'
            $facts.file = if ($path.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
                'project/' + $path.Substring($root.Length).Replace('\', '/')
            } else { 'external/' + [IO.Path]::GetFileName($path) }
            if (Test-Path -LiteralPath $path -PathType Leaf) {
                $facts.sha256 = Get-GridFileSha256 -Path $path
            }
            $facts.file_evidence = 'selected_executable'
        } catch { $facts.file_evidence = 'UNAVAILABLE'; $facts.file_error_type = $_.Exception.GetType().Name }
    }
    try {
        $facts.sac_registry_hint = (Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -Name VerifiedAndReputablePolicyState -ErrorAction Stop).VerifiedAndReputablePolicyState
    } catch { $facts.sac_registry_hint = 'UNAVAILABLE' }
    $facts.active_policy = 'NOT_VERIFIED'
    return $facts
}

function Write-GridFailureDiagnostic($Failure, [string]$File = '', $ExitCode = $null) {
    $changed = $false
    if (-not $script:SetupDiagnostic) {
        $script:SetupDiagnostic = Get-GridFailureDiagnostic $Failure -File $File -ExitCode $ExitCode
        $changed = $true
    }
    if ($null -ne $ExitCode) {
        $script:SetupDiagnostic.process_exit_code = [int]$ExitCode
        $changed = $true
    }
    if ($changed -and $script:SetupLog) {
        try { Write-SetupEvent $script:SetupLog 'startup_diagnostic' @{ stage = $script:SetupStage; diagnostic = $script:SetupDiagnostic } } catch { }
    }
}

function Protect-GridDiagnostic($Diagnostic) {
    $safe = @{ sac_cause = 'NOT_ESTABLISHED'; active_policy = 'NOT_VERIFIED' }
    foreach ($key in @('error_type', 'module', 'file_evidence', 'windows_build')) {
        $value = [string]$Diagnostic.$key
        if ($value -match '^[a-zA-Z0-9_.-]{1,100}$') { $safe[$key] = $value }
    }
    foreach ($key in @('winerror', 'errno')) {
        $value = [string]$Diagnostic.$key
        if ($value -match '^-?[0-9]{1,12}$') { $safe[$key] = [long]$value }
    }
    if ([string]$Diagnostic.hresult -match '^(?:-?[0-9]{1,12}|0x[0-9a-fA-F]{8})$') { $safe.hresult = $Diagnostic.hresult }
    if ([string]$Diagnostic.sha256 -match '^[a-fA-F0-9]{64}$') { $safe.sha256 = [string]$Diagnostic.sha256 }
    $file = [string]$Diagnostic.file
    if ($file -match '^(project|python)/[a-zA-Z0-9_./ -]+$' -and $file -notmatch '\.\.') { $safe.file = $file }
    if ([string]$Diagnostic.sac_registry_hint -match '^[012]$') { $safe.sac_registry_hint = [int]$Diagnostic.sac_registry_hint }
    return $safe
}

function ConvertTo-NativeArgument([string]$Value) {
    # Windows CommandLineToArgvW escaping; no cmd.exe or string evaluation.
    return '"' + ($Value -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}

function Protect-SetupOutput([string]$Text) {
    $Text = $Text -replace '\x1b\[[0-?]*[ -/]*[@-~]', ''
    if ($Text -match '(?i)password|secret|token|api[_-]?key|credential|authorization') {
        return '[已遮蔽含敏感欄位的安裝訊息]'
    }
    # Only uv setup output is displayed. SDK import output remains suppressed.
    $Text = [regex]::Replace($Text, 'https?://[^\s<>"'']+', {
        param($match)
        try { return ([uri]$match.Value).GetLeftPart([UriPartial]::Authority) -replace '//[^/@]+@', '//' }
        catch { return '[下載網址]' }
    })
    foreach ($path in @($PSScriptRoot, $env:USERPROFILE)) {
        if ($path) { $Text = [regex]::Replace($Text, [regex]::Escape($path), '[本機路徑]', 'IgnoreCase') }
    }
    $Text = $Text -replace '(?i)([''"])(?:[a-z]:[\\/]|\\\\).*?\1', '[本機路徑]'
    $Text = $Text -replace '(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\)[^\s''"]+', '[本機路徑]'
    return $Text.Substring(0, [Math]::Min($Text.Length, 1200))
}

function Close-GridPreview {
    if (-not $script:PreviewId) { return }
    # An early frame is optional. Never wait for it or depend on it for startup.
    try {
        $signal = [Threading.EventWaitHandle]::OpenExisting("Local\KGI.USGrid.preview.$script:PreviewId")
        try { [void]$signal.Set() } finally { $signal.Dispose() }
    } catch { }
    $script:PreviewId = $null
}

function Start-GridProgressHost {
    $script:NativeAttempted = $true
    $bin = Join-Path $PSScriptRoot 'desktop\bin'
    try {
        # Source-only distributions and older hosts use the existing native fallback.
        $receipt = Get-Content -LiteralPath (Join-Path $bin 'BUILD.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($receipt.startup_protocol -ne 1) { return }
        $info = New-Object Diagnostics.ProcessStartInfo
        $info.FileName = Join-Path $bin 'us-grid-desktop.exe'
        # Match TauriHost's data directory so WebView2 can reuse the browser
        # process at handoff. Each top-level window keeps its own origin and IPC scope.
        $profile = Join-Path (Get-GridRuntime $script:ProgressRuntime) 'tauri-webview'
        $info.Arguments = '--startup-progress ' + (ConvertTo-NativeArgument $profile)
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardInput = $true
        $info.RedirectStandardOutput = $true
        if ($script:PreviewId) { $info.EnvironmentVariables['KGI_GRID_PREVIEW'] = $script:PreviewId }
        $info.StandardOutputEncoding = [Text.Encoding]::UTF8
        $script:NativeProgress = [Diagnostics.Process]::Start($info)
        $script:ProgressWriter = New-Object IO.StreamWriter($script:NativeProgress.StandardInput.BaseStream, (New-Object Text.UTF8Encoding($false)))
        $script:ProgressWriter.AutoFlush = $true
        $script:NativeRead = $script:NativeProgress.StandardOutput.ReadLineAsync()
    } catch { Close-GridProgressHost }
}

function Close-GridProgressHost {
    if ($script:NativeProgress) {
        try { $script:NativeProgress.StandardInput.Close() } catch { }
        $script:NativeProgress.Dispose()
        $script:NativeProgress = $null
    }
    $script:ProgressWriter = $null
}

function Send-GridProgress([string]$Phase, [string]$Message, [string]$Detail = '', [switch]$Terminal) {
    if (-not $script:NativeProgress) { return }
    try {
        if ($script:NativeProgress.HasExited) { throw 'Progress host exited' }
        $snapshot = @{ phase = $Phase; message = $Message; detail = $Detail; terminal = [bool]$Terminal
            canCancel = [bool]$script:SetupCanCancel; elapsed = [int]([DateTime]::UtcNow - $script:SetupStarted).TotalSeconds }
        $script:ProgressWriter.WriteLine(($snapshot | ConvertTo-Json -Compress))
    } catch { Close-GridProgressHost }
}

function Add-SetupMessage([string]$Text) {
    $script:SetupLastActivity = [DateTime]::UtcNow
    $script:SetupMessages = @($script:SetupMessages + $Text | Select-Object -Last 120)
    if ($script:SetupNoUI) { Write-Host $Text }
    elseif ($script:NativeProgress) {
        Send-GridProgress $script:ProgressPhase $script:ProgressTitle ($script:SetupMessages | Select-Object -Last 1)
    }
    elseif ($script:SetupOutput) {
        $script:SetupOutput.Lines = [string[]]$script:SetupMessages
        $script:SetupOutput.SelectionStart = $script:SetupOutput.TextLength
        $script:SetupOutput.ScrollToCaret()
    }
}

function Update-SetupProgress {
    if ($script:Attention -and $script:Attention.WaitOne(0)) {
        if ($script:NativeProgress) {
            try { $script:ProgressWriter.WriteLine('"activate"') } catch { Close-GridProgressHost }
        } elseif ($script:SetupForm) { $script:SetupForm.Show(); $script:SetupForm.Activate() }
    }
    if ($script:NativeProgress) {
        while ($script:NativeRead.IsCompleted) {
            try { $line = $script:NativeRead.GetAwaiter().GetResult() } catch { $line = $null }
            if ($null -eq $line) {
                Close-GridProgressHost
                Set-SetupProgress $script:ProgressTitle
                break
            }
            if ($line -eq '{"event":"loaded"}') { Close-GridPreview }
            if ($line -eq '{"event":"cancel"}' -and $script:SetupCanCancel) { $script:SetupCancelRequested = $true }
            $script:NativeRead = $script:NativeProgress.StandardOutput.ReadLineAsync()
        }
    }
    if ($script:SetupStatus) {
        $elapsed = [DateTime]::UtcNow - $script:SetupStarted
        $idle = [int]([DateTime]::UtcNow - $script:SetupLastActivity).TotalSeconds
        $script:SetupStatus.Text = ('已經過 {0} 分 {1} 秒；最近訊息：{2} 秒前。' -f $elapsed.Minutes, $elapsed.Seconds, $idle)
        if ($idle -ge 30) {
            if ($script:SetupCanCancel) { $script:SetupStatus.Text += '  正在等待下載或檢查；可取消後重試。' }
            else { $script:SetupStatus.Text += '  仍在等待工作台就緒；請保留此視窗。' }
        }
    }
    if ($script:SetupForm) { [Windows.Forms.Application]::DoEvents() }
}

function Receive-SetupLine([string]$Text, [string]$Log, [string]$Stage, [switch]$ShowOutput) {
    if ($ShowOutput) {
        $safe = Protect-SetupOutput $Text
        if (-not $safe.Trim()) { return }
        Add-SetupMessage $safe
        $script:SetupDetail = $safe
        Write-SetupEvent $Log 'setup_output' @{ stage = $Stage; message = $safe }
    } else {
        # The checker emits an allowlisted reason, never its native SDK exception.
        try { $probe = $Text | ConvertFrom-Json } catch { return }
        if ($probe.inventory_written -or $probe.inventory_unavailable) {
            $written = [bool]$probe.inventory_written
            Write-SetupEvent $Log 'native_inventory' @{ stage = $Stage; report_written = $written; scan_complete = [bool]$probe.scan_complete; known_native_inventory_complete = [bool]$probe.known_native_inventory_complete; sac_compatibility = 'NOT_TESTED'; report = $(if ($written) { '.bootstrap/windows-native-inventory.json' } else { '' }) }
            if (-not $written) {
                Add-SetupMessage '原生相依盤點未能寫入；請保留安裝紀錄協助查核。'
            } elseif (-not $probe.scan_complete -and $probe.known_native_inventory_complete) {
                Add-SetupMessage '已盤點已辨識的原生與啟動檔；其他副檔名的延伸搜尋達時間預算，詳見報告。'
            } elseif (-not $probe.scan_complete) {
                Add-SetupMessage '原生相依盤點有未完成項目；已保留報告，不等於安裝失敗或 SAC 驗收。'
            }
        }
        if ($probe.diagnostic) {
            $script:SetupDiagnostic = Protect-GridDiagnostic $probe.diagnostic
            Write-SetupEvent $Log 'startup_diagnostic' @{ stage = $Stage; diagnostic = $script:SetupDiagnostic }
        }
        $reasons = @{
            receipt_missing = '既有環境缺少安裝收據；將核對套件，保留相容的 Python。'
            receipt_invalid = '安裝收據不完整；將重新核對環境。'
            environment_changed = '環境或套件需求已變更；將核對鎖定版本。'
            python_version_or_architecture = '現有 Python 不符合 3.12 x64；將準備相容版本。'
            wrong_virtual_environment = 'Python 不屬於本專案環境。'
            windowless_python_missing = '缺少隱藏啟動用的 pythonw.exe。'
            broker_version = 'SuperPy 版本不符合鎖定需求。'
            dependency_check_failed = '必要套件檢查失敗；請使用修復安裝，或查看安裝錯誤。'
        }
        if ($probe.reason -and $reasons.ContainsKey([string]$probe.reason)) {
            $script:SetupDetail = $reasons[[string]$probe.reason]
            Add-SetupMessage $script:SetupDetail
            Write-SetupEvent $Log 'environment_check_reason' @{ stage = $Stage; reason = [string]$probe.reason }
        }
    }
}

function Invoke-SetupProcess([string]$File, [string[]]$Arguments, [string]$Log,
                             [string]$Stage, [switch]$AllowFailure, [int]$Timeout = 900,
                             [switch]$ShowOutput) {
    $script:SetupDiagnostic = $null
    $script:SetupExecutable = $File
    $script:SetupStage = $Stage
    Write-SetupEvent $Log 'setup_call' @{ stage = $Stage }
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $File
    $info.Arguments = (($Arguments | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' ')
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $process = New-Object Diagnostics.Process
    $process.StartInfo = $info
    try {
        $started = [DateTime]::UtcNow
        if (-not $process.Start()) { throw 'Unable to launch setup process' }
        $readers = @($process.StandardOutput, $process.StandardError)
        $pending = @($readers[0].ReadLineAsync(), $readers[1].ReadLineAsync())
        $closed = @($false, $false)
        $deadline = [DateTime]::UtcNow.AddSeconds($Timeout)
        while ($true) {
            for ($i = 0; $i -lt 2; $i++) {
                while (-not $closed[$i] -and $pending[$i].IsCompleted) {
                    $line = $pending[$i].GetAwaiter().GetResult()
                    if ($null -eq $line) { $closed[$i] = $true; break }
                    Receive-SetupLine $line $Log $Stage -ShowOutput:$ShowOutput
                    $pending[$i] = $readers[$i].ReadLineAsync()
                }
            }
            Update-SetupProgress
            if ($script:SetupCancelRequested) {
                if (-not $process.HasExited) { $process.Kill(); $null = $process.WaitForExit(5000) }
                $script:SetupDetail = '已取消環境準備；沒有啟動工作台。重新執行 start 可接續檢查。'
                Write-SetupEvent $Log 'setup_cancelled' @{ stage = $Stage }
                throw 'Setup cancelled'
            }
            if ([DateTime]::UtcNow -gt $deadline) {
                if (-not $process.HasExited) { $process.Kill(); $null = $process.WaitForExit(5000) }
                $script:SetupDetail = "此階段超過 $Timeout 秒；請確認下載網路後重試。"
                Write-SetupEvent $Log 'setup_timeout' @{ stage = $Stage; timeout_seconds = $Timeout }
                throw "Setup timeout at $Stage"
            }
            if ($process.HasExited -and $closed[0] -and $closed[1]) { break }
            [Threading.Thread]::Sleep(100)
        }
        $code = $process.ExitCode
        Write-SetupEvent $Log 'setup_result' @{
            stage = $Stage; exit_code = $code
            elapsed_seconds = [Math]::Round(([DateTime]::UtcNow - $started).TotalSeconds, 3)
        }
        if ($code -ne 0) { Write-GridFailureDiagnostic $null -File $File -ExitCode $code }
        if ($code -ne 0 -and -not $AllowFailure) { throw "Setup failed at $Stage (exit $code)" }
        return $code
    } catch {
        Write-GridFailureDiagnostic $_ -File $File
        throw
    } finally { $process.Dispose() }
}

function Initialize-SetupProgress([switch]$NoUI, [string]$Runtime = '') {
    $script:PreviewId = $null
    if ($env:KGI_GRID_PREVIEW -match '^[a-zA-Z0-9]{8,32}$') {
        $script:PreviewId = $env:KGI_GRID_PREVIEW
        $env:KGI_GRID_PREVIEW = $null
    }
    $script:ProgressRuntime = $Runtime
    $script:NativeAttempted = $false
    $script:NativeProgress = $null
    $script:ProgressPhase = 'probe'
    $script:ProgressTitle = '正在尋找工作台'
    $script:SetupForm = $null
    $script:SetupLabel = $null
    $script:SetupOutput = $null
    $script:SetupStatus = $null
    $script:SetupCancel = $null
    $script:SetupNote = $null
    $script:SetupNoUI = [bool]$NoUI
    $script:SetupStarted = [DateTime]::UtcNow
    $script:SetupLastActivity = $script:SetupStarted
    $script:SetupMessages = @()
    $script:SetupCancelRequested = $false
    $script:SetupCanCancel = $true
    $script:SetupDetail = ''
    $script:SetupDiagnostic = $null
    $script:SetupExecutable = ''
}

function Close-SetupProgress {
    Close-GridPreview
    Close-GridProgressHost
    if ($script:SetupForm) {
        $script:SetupForm.Close()
        $script:SetupForm.Dispose()
        $script:SetupForm = $null
    }
    $script:SetupLabel = $null
    $script:SetupOutput = $null
    $script:SetupStatus = $null
    $script:SetupCancel = $null
    $script:SetupNote = $null
}

function Set-SetupProgress([string]$Text, [switch]$NoUI) {
    if ($NoUI -or $script:SetupNoUI) { Write-Host $Text; return }
    $script:ProgressTitle = $Text
    $script:ProgressPhase = switch ($script:SetupStage) {
        'probe_existing' { 'probe' }
        'wait_startup' { 'wait' }
        'server_startup' { 'engine' }
        'desktop_startup' { 'desktop' }
        'open_existing' { 'desktop' }
        'open_browser' { 'desktop' }
        default { 'environment' }
    }
    if (-not $script:NativeAttempted) { Start-GridProgressHost }
    if ($script:NativeProgress) {
        Send-GridProgress $script:ProgressPhase $Text
        if ($script:NativeProgress) { return }
    }
    if (-not $script:SetupForm) {
        Add-Type -AssemblyName System.Windows.Forms
        $script:SetupForm = New-Object Windows.Forms.Form
        $script:SetupForm.Text = '美股網格工作台：正在啟動'
        $script:SetupForm.ClientSize = New-Object Drawing.Size(720, 390)
        $script:SetupForm.StartPosition = 'CenterScreen'
        $script:SetupForm.FormBorderStyle = 'FixedDialog'
        $script:SetupForm.ControlBox = $false
        $script:SetupLabel = New-Object Windows.Forms.Label
        $script:SetupLabel.Location = New-Object Drawing.Point(20, 20)
        $script:SetupLabel.Size = New-Object Drawing.Size(680, 45)
        $script:SetupStatus = New-Object Windows.Forms.Label
        $script:SetupStatus.Location = New-Object Drawing.Point(20, 65)
        $script:SetupStatus.Size = New-Object Drawing.Size(680, 32)
        $script:SetupOutput = New-Object Windows.Forms.TextBox
        $script:SetupOutput.Location = New-Object Drawing.Point(20, 105)
        $script:SetupOutput.Size = New-Object Drawing.Size(680, 200)
        $script:SetupOutput.Multiline = $true
        $script:SetupOutput.ReadOnly = $true
        $script:SetupOutput.ScrollBars = 'Vertical'
        $bar = New-Object Windows.Forms.ProgressBar
        $bar.Location = New-Object Drawing.Point(20, 315)
        $bar.Size = New-Object Drawing.Size(680, 18)
        $bar.Style = 'Marquee'
        $cancel = New-Object Windows.Forms.Button
        $cancel.Text = '取消準備'
        $cancel.Location = New-Object Drawing.Point(595, 345)
        $cancel.Size = New-Object Drawing.Size(105, 28)
        $cancel.Add_Click({
            if ($script:SetupCanCancel) { $script:SetupCancelRequested = $true }
            else { $script:SetupForm.Hide() }
        })
        $script:SetupCancel = $cancel
        $note = New-Object Windows.Forms.Label
        $note.Text = '首次下載可能需數分鐘；套件安裝最多等待 15 分鐘。不會登入券商。'
        $note.Location = New-Object Drawing.Point(20, 350)
        $note.Size = New-Object Drawing.Size(570, 30)
        $script:SetupNote = $note
        $script:SetupForm.Controls.AddRange(@($script:SetupLabel, $script:SetupStatus, $script:SetupOutput, $bar, $cancel, $note))
        $script:SetupForm.Show()
        Close-GridPreview
    }
    $script:SetupLabel.Text = $Text
    Add-SetupMessage $Text
    Update-SetupProgress
}

# Allow the actor's 300s total budget plus Python startup/cleanup. The initial
# fallback also covers imports if the launch-specific engine signal is unavailable.
function Wait-GridWorkbench([int]$Port, [string]$Runtime, [Diagnostics.Process]$Backend,
                             [int]$Timeout = 360, [string]$LaunchId = '', $EngineSignal = $null,
                             [int]$EngineTimeout = 330, [int]$DesktopTimeout = 60) {
    $script:SetupStage = 'server_startup'
    $script:SetupCanCancel = $false
    if ($script:SetupCancel) { $script:SetupCancel.Text = '隱藏提示' }
    if ($script:SetupNote) { $script:SetupNote.Text = '完成後自動開啟桌面工作台或所選瀏覽器；隱藏提示只收起此視窗，程式繼續啟動。' }
    Set-SetupProgress '環境已就緒，正在載入 Python 引擎與必要元件。'
    $started = [DateTime]::UtcNow
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $limit = $Timeout
    $engineSeen = $false
    $desktopSeen = $false
    while ($true) {
        Update-SetupProgress
        if ($EngineSignal -and -not $engineSeen -and $EngineSignal.WaitOne(0)) {
            $engineSeen = $true
            if (-not $desktopSeen) {
                $limit = $EngineTimeout
                $clock.Restart()
                Set-SetupProgress '正在開啟帳本並準備市場日曆。第一次建立帳本索引可能需要較多時間。'
                Write-SetupEvent $script:SetupLog 'workbench_engine_initializing' @{ timeout_seconds = $limit }
            }
        }
        if ($Backend.HasExited) {
            $script:SetupDetail = "後端未完成啟動（退出碼：$($Backend.ExitCode)）。請保留紀錄並重新檢查環境。"
            if ($LaunchId) {
                foreach ($line in (Get-Content -LiteralPath $script:SetupLog -Encoding UTF8 -Tail 40 -ErrorAction SilentlyContinue)) {
                    try { $failure = $line | ConvertFrom-Json } catch { continue }
                    if ($failure.event -ne 'launcher_failed' -or $failure.launch_id -ne $LaunchId) { continue }
                    if ($failure.detail.reason -eq 'webview2_runtime_missing') {
                        $script:SetupDetail = '找不到 WebView2 Runtime。可使用 start.vbs --browser 開啟瀏覽器介面，或安裝 Microsoft WebView2 Evergreen Runtime。'
                    } elseif ($failure.detail.reason -eq 'tauri_desktop_missing') {
                        $script:SetupDetail = '找不到桌面執行檔。請使用 Windows 執行包，或以 start.vbs --browser 開啟瀏覽器。'
                    } elseif ($failure.detail.stage -eq 'actor_initialization' -and $failure.detail.reason -eq 'timeout') {
                        $stepName = switch ($failure.detail.phase) {
                            'database' { '開啟資料庫' }
                            'snapshot_index' { '建立帳本索引' }
                            'market_calendar' { '準備市場日曆' }
                            'restore_books' { '還原模擬帳本' }
                            'books_restored' { '整理工作台資料' }
                            default { '初始化引擎' }
                        }
                        $scope = if ($failure.detail.limit -eq 'total') { '引擎初始化已達時間上限' } else { '這個步驟沒有進展' }
                        $script:SetupDetail = "啟動停在「$($stepName)」。$($scope)（$($failure.detail.timeout_seconds) 秒），請查看啟動紀錄。"
                    } else {
                        $script:SetupDetail = "引擎在 $($failure.detail.stage) 階段結束（$($failure.detail.reason)）。請查看啟動紀錄。"
                    }
                    break
                }
            }
            Write-SetupEvent $script:SetupLog 'workbench_startup_failed' @{ exit_code = $Backend.ExitCode }
            Write-GridFailureDiagnostic $null -File $script:SetupExecutable -ExitCode $Backend.ExitCode
            throw 'Workbench exited before readiness'
        }
        # This newly launched source supports health identity. Legacy discovery can
        # fall through to slow CIM initialization while the new server becomes ready.
        $currentPort = $Port
        $endpoint = $null
        $canProbe = $true
        if ($Port -eq 0 -or $LaunchId) {
            $endpoint = Read-GridEndpoint $Runtime
            # Windows venv redirectors have a different PID from the interpreter.
            # Bind this launch by its nonce, then validate the engine's own identity.
            if (-not $endpoint -or ($LaunchId -and $endpoint.launch_id -ne $LaunchId) -or
                ($Port -ne 0 -and [int]$endpoint.port -ne $Port)) {
                $canProbe = $false
            } else { $currentPort = [int]$endpoint.port }
        }
        $healthText = if ($canProbe) { Invoke-GridStartupProbe "http://127.0.0.1:$currentPort/api/health" }
        $health = $null
        if ($healthText) { try { $health = $healthText | ConvertFrom-Json } catch { } }
        $ready = Get-GridHealthWorkbench -Health $health -Port $currentPort -Runtime $Runtime
        if ($ready -and (-not $endpoint -or ($ready.instance -eq $endpoint.instance -and $ready.backend_pid -eq [int]$endpoint.pid))) {
            if ($ready.presentation_mode -eq 'desktop' -and -not $ready.desktop_ready) {
                if (-not $desktopSeen) {
                    $desktopSeen = $true
                    $script:SetupStage = 'desktop_startup'
                    $limit = $DesktopTimeout
                    $clock.Restart()
                    Set-SetupProgress '帳本與引擎已就緒，正在開啟桌面視窗。'
                }
            } else {
                Write-SetupEvent $script:SetupLog 'workbench_ready' @{
                    backend_pid = $ready.backend_pid; port = $currentPort
                    elapsed_seconds = [Math]::Round(([DateTime]::UtcNow - $started).TotalSeconds, 3)
                }
                return $ready
            }
        }
        if ($clock.Elapsed.TotalSeconds -ge $limit) { break }
        [Threading.Thread]::Sleep(350)
    }
    $hint = '若稍後完成，可重新執行 start 喚回既有工作台。'
    if ($desktopSeen) { $hint = '已確認引擎就緒，桌面尚未回報完成。可使用 start.vbs --browser 開啟同一個工作台。' }
    $script:SetupDetail = "目前階段已等候 $limit 秒；沒有重啟或強制停止。$hint"
    Write-SetupEvent $script:SetupLog 'workbench_startup_timeout' @{ stage = $script:SetupStage; timeout_seconds = $limit; port = $Port }
    throw 'Workbench readiness timeout'
}

function Initialize-GridEnvironment([string]$Runtime = '', [switch]$NoUI, [switch]$Repair,
                                     [string]$UvPath = '', [switch]$KeepProgress) {
    if (-not [Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
        throw 'Windows x64 is required'
    }
    $directory = Join-Path $PSScriptRoot '.bootstrap'
    $logDirectory = Join-Path (Split-Path -Parent (Get-GridRuntime $Runtime)) 'logs'
    New-Item -ItemType Directory -Path $directory, $logDirectory -Force | Out-Null
    $log = Join-Path $logDirectory 'bootstrap.jsonl'
    $script:SetupLog = $log
    if (-not $script:SetupStarted) { Initialize-SetupProgress -NoUI:$NoUI -Runtime $Runtime }
    $script:SetupStage = 'environment_lock'
    $environmentLock = $null
    $runtimeLock = $null
    try {
        # Serializes environment mutation and check-to-launch handoff in this source copy.
        $environmentLock = [IO.File]::Open((Join-Path $directory 'install.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
        $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
        $checker = Join-Path $PSScriptRoot 'tools\check_environment.py'
        $env:PYTHONIOENCODING = 'utf-8'
        $env:PYTHONNOUSERSITE = '1'
        Set-SetupProgress '正在檢查既有環境；已準備完整就直接啟動。' -NoUI:$NoUI
        if (-not $Repair -and (Test-Path -LiteralPath $python)) {
            $script:SetupStage = 'environment_check'
            $check = Invoke-SetupProcess $python @('-X', 'utf8', $checker) $log $script:SetupStage -AllowFailure -Timeout 45
            if ($check -eq 0) {
                Write-SetupEvent $log 'environment_ready' @{ installed = $false }
                return Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
            }
        }
        # Refuse to mutate this environment while its selected runtime is active.
        $script:SetupStage = 'runtime_lock'
        $runtimeDirectory = Get-GridRuntime $Runtime
        New-Item -ItemType Directory -Path $runtimeDirectory -Force | Out-Null
        $runtimeLock = [IO.File]::Open((Join-Path $runtimeDirectory 'instance.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
        Set-SetupProgress '正在檢查 uv；首次準備需要網路，通常需數分鐘。' -NoUI:$NoUI
        $script:SetupStage = 'uv_prepare'
        if (-not $UvPath) {
            $localUv = Join-Path $directory 'uv-0.9.25\uv.exe'
            $existing = Get-Command uv.exe -ErrorAction SilentlyContinue
            if (Test-Path -LiteralPath $localUv) { $UvPath = $localUv }
            elseif ($existing) { $UvPath = $existing.Source }
            else {
                Set-SetupProgress '正在從 Astral 官方發佈下載 uv，並核對 SHA-256。' -NoUI:$NoUI
                [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
                $archive = Join-Path $directory 'uv-0.9.25.zip'
                $client = New-Object Net.WebClient
                try {
                    $download = $client.DownloadFileTaskAsync([uri]'https://github.com/astral-sh/uv/releases/download/0.9.25/uv-x86_64-pc-windows-msvc.zip', $archive)
                    $deadline = [DateTime]::UtcNow.AddSeconds(120)
                    while (-not $download.IsCompleted) {
                        Update-SetupProgress
                        if ($script:SetupCancelRequested -or [DateTime]::UtcNow -gt $deadline) {
                            $client.CancelAsync()
                            throw 'uv download cancelled or timed out'
                        }
                        [Threading.Thread]::Sleep(200)
                    }
                    $null = $download.GetAwaiter().GetResult()
                } finally { $client.Dispose() }
                Expand-GridUvArchive -Archive $archive -Destination (Split-Path -Parent $localUv)
                $UvPath = $localUv
            }
        }
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $directory 'python'
        $env:UV_PROJECT_ENVIRONMENT = Join-Path $PSScriptRoot '.venv'
        $env:UV_PYTHON_DOWNLOADS = 'automatic'
        $pythonRequest = '3.12'
        $reusedPython = $false
        if (Test-Path -LiteralPath $python) {
            $script:SetupStage = 'python_check'
            $probe = Invoke-SetupProcess $python @('-X', 'utf8', $checker, '--python-only') $log $script:SetupStage -AllowFailure -Timeout 30
            if ($probe -eq 0) { $pythonRequest = $python; $reusedPython = $true }
        }
        $arguments = @('sync', '--locked', '--extra', 'broker', '--no-dev', '--python', $pythonRequest, '--no-progress')
        $needsSync = $true
        if ($reusedPython -and -not $Repair) {
            $script:SetupStage = 'environment_lock_check'
            Set-SetupProgress '已找到相容的 Python 3.12；正在核對鎖定套件，無須重新下載 Python。' -NoUI:$NoUI
            $needsSync = (Invoke-SetupProcess $UvPath ($arguments + '--check') $log $script:SetupStage -AllowFailure -ShowOutput -Timeout 90) -ne 0
        }
        if ($Repair) { $arguments += '--reinstall' }
        if ($needsSync) {
            $script:SetupStage = 'environment_sync'
            Set-SetupProgress '正在準備 Python 3.12 與鎖定套件（含券商 SDK）；以下顯示即時安裝訊息。' -NoUI:$NoUI
            $script:SetupDetail = ''
            $null = Invoke-SetupProcess $UvPath $arguments $log $script:SetupStage -ShowOutput
        }
        $script:SetupStage = 'environment_verify'
        Set-SetupProgress '正在驗證 Python、套件與隱藏啟動元件；不會登入券商。' -NoUI:$NoUI
        $null = Invoke-SetupProcess $python @('-X', 'utf8', $checker, '--verify', '--write-marker', '--uv-path', $UvPath) $log $script:SetupStage -Timeout 180
        Write-SetupEvent $log 'environment_ready' @{ installed = $needsSync; reused_python = $reusedPython }
        return Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
    } catch {
        Write-GridFailureDiagnostic $_ -File $script:SetupExecutable
        if (-not $script:SetupDetail) { $script:SetupDetail = Protect-SetupOutput $_.Exception.Message }
        Write-SetupEvent $log 'bootstrap_failed' @{ stage = $script:SetupStage; error_type = $_.Exception.GetType().Name; message = $script:SetupDetail }
        throw
    } finally {
        if ($runtimeLock) { $runtimeLock.Dispose() }
        if ($environmentLock) { $environmentLock.Dispose() }
        if (-not $KeepProgress) { Close-SetupProgress }
    }
}

function Show-SetupFailure([switch]$NoUI) {
    Close-GridPreview
    $message = "環境準備或啟動未完成（階段：$script:SetupStage）。`n$script:SetupDetail`n可執行 start 重新檢查；需要重裝套件時用 install.vbs -Repair。`n紀錄：$script:SetupLog"
    if ($script:SetupStage -in @('open_existing','environment_lock','runtime_lock','wait_startup','server_startup','desktop_startup')) {
        $message = "$script:SetupDetail`n紀錄：$script:SetupLog"
    }
    if ($script:SetupDiagnostic -and $script:SetupStage -notin @('environment_lock','runtime_lock','wait_startup')) {
        $facts = $script:SetupDiagnostic
        foreach ($field in @('file','sha256','winerror','hresult','process_exit_code')) {
            if ($null -ne $facts[$field] -and [string]$facts[$field] -ne '') { $message += "`n${field} = $($facts[$field])" }
        }
    }
    if ($NoUI) { Write-Host $message; return }
    if ($script:NativeProgress) {
        $summary = if ($script:SetupDetail) { $script:SetupDetail } else { '請展開啟動詳情，查看目前階段與紀錄位置。' }
        Send-GridProgress 'failed' $summary $message -Terminal
        if ($script:NativeProgress) { return }
    }
    try {
        Add-Type -AssemblyName System.Windows.Forms
        [Windows.Forms.MessageBox]::Show($message, '美股網格工作台', 'OK', 'Error') | Out-Null
    } catch {
        Write-Host $message
        try { (New-Object -ComObject WScript.Shell).Popup($message, 0, '美股網格工作台', 16) | Out-Null } catch { }
    }
}
