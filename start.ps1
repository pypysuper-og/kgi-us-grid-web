param(
    [ValidateRange(0, 65535)][int]$Port = 0,
    [string]$Runtime = '',
    [switch]$NoBrowser,
    [switch]$Browser,
    [string]$UvPath = ''
)
$ErrorActionPreference = 'Stop'
if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') {
    $message = 'PowerShell 正處於受限語言模式，工作台無法準備環境。請保留 .bootstrap/startup-failure.json 並核對 Windows 應用程式控制事件；不要關閉防護。'
    New-Item -ItemType Directory -Path (Join-Path $PSScriptRoot '.bootstrap') -Force | Out-Null
    @{ event = 'startup_diagnostic'; stage = 'script_host'; language_mode = "$($ExecutionContext.SessionState.LanguageMode)"; sac_cause = 'NOT_ESTABLISHED' } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $PSScriptRoot '.bootstrap/startup-failure.json') -Encoding UTF8
    Write-Host $message
    if (-not $NoBrowser) { try { (New-Object -ComObject WScript.Shell).Popup($message, 0, '美股網格工作台', 16) | Out-Null } catch { } }
    exit 1
}
Set-Location -LiteralPath $PSScriptRoot
. (Join-Path $PSScriptRoot 'bootstrap.ps1')
$backend = $null
$projectGate = $null
$runtimeGate = $null
$engineSignal = $null
$script:Attention = $null
$script:AttentionName = ''
$script:StartupJoined = $false
try {
    Initialize-SetupProgress -NoUI:$NoBrowser -Runtime $Runtime
    $logDirectory = Join-Path (Split-Path -Parent (Get-GridRuntime $Runtime)) 'logs'
    New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
    $script:SetupLog = Join-Path $logDirectory 'bootstrap.jsonl'
    $script:SetupStage = 'probe_existing'
    Write-SetupEvent $script:SetupLog 'startup_started' @{ pid = $PID; port = $Port }
    $runtimeId = Get-GridRuntimeId $Runtime
    if (-not $NoBrowser) {
        $script:AttentionName = "Local\KGI.USGrid.show.$runtimeId.$Port.$([int][bool]$Browser)"
    }
    # Always acquire in project/runtime order. Both locks die with the owning process.
    $projectGate = Enter-GridStartupGate ('project.' + (Get-GridRuntimeId $PSScriptRoot))
    if (-not $script:StartupJoined) { $runtimeGate = Enter-GridStartupGate ('runtime.' + $runtimeId) }
    if ($script:StartupJoined) {
        Write-SetupEvent $script:SetupLog 'startup_joined' @{ port = $Port }
        exit 0
    }
    if ($script:AttentionName) {
        $script:Attention = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::AutoReset, $script:AttentionName)
    }
    $script:SetupStage = 'probe_existing'
    Set-SetupProgress '正在啟動；先檢查是否已有工作台，再檢查必要環境。' -NoUI:$NoBrowser
    $existing = Find-ExistingGridWorkbench -Port $Port -Runtime $Runtime
    Update-SetupProgress
    if ($script:SetupCancelRequested) {
        $script:SetupDetail = '已取消啟動；沒有啟動新的工作台。'
        throw 'Startup cancelled'
    }
    if ($existing) {
        Open-ExistingGridWorkbench $existing -Runtime $Runtime -NoBrowser:$NoBrowser -Browser:$Browser
        exit 0
    }
    $pythonWindowless = Initialize-GridEnvironment -Runtime $Runtime -NoUI:$NoBrowser -UvPath $UvPath -KeepProgress
    Update-SetupProgress
    if ($script:SetupCancelRequested) {
        $script:SetupDetail = '已取消準備，尚未啟動引擎。'
        throw 'Startup cancelled'
    }
    $script:SetupCanCancel = $false
    $script:SetupStage = 'launch_windowless'
    $entryScript = Join-Path $PSScriptRoot 'launch.pyw'
    $script:SetupExecutable = $pythonWindowless
    if (-not (Test-Path -LiteralPath $pythonWindowless)) { throw 'Windowless Python missing' }
    # The desktop host owns its native window; this launcher opens the optional browser.
    $launchId = [guid]::NewGuid().ToString('N')
    $engineSignal = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, "Local\KGI.USGrid.engine.$launchId")
    $launchArguments = @('-X', 'utf8', $entryScript, '--port', [string]$Port, '--launcher', '--launch-id', $launchId)
    if ($NoBrowser) { $launchArguments += '--no-browser' }
    if ($Browser) { $launchArguments += '--browser' }
    if ($Runtime) { $launchArguments += @('--runtime', $Runtime) }
    $quoted = ($launchArguments | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' '
    $backend = Start-Process -FilePath $pythonWindowless -ArgumentList $quoted -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
    $ready = Wait-GridWorkbench -Port $Port -Runtime $Runtime -Backend $backend -LaunchId $launchId -EngineSignal $engineSignal
    if (-not $NoBrowser) {
        $Port = ([uri]$ready.url).Port
        if ($ready.presentation_mode -eq 'desktop') {
            Set-SetupProgress '桌面工作台已就緒。'
            Write-SetupEvent $script:SetupLog 'workbench_desktop_opened' @{ port = $Port; backend_pid = $ready.backend_pid }
        } else {
        $script:SetupStage = 'open_browser'
        Set-SetupProgress '工作台已就緒；正在開啟瀏覽器。'
        try { Start-Process -FilePath $ready.url }
        catch {
            $script:SetupDetail = "工作台已就緒，但瀏覽器未能自動開啟，請手動開啟 $($ready.url)"
            Write-SetupEvent $script:SetupLog 'workbench_browser_failed' @{ port = $Port; backend_pid = $ready.backend_pid }
            throw
        }
        Write-SetupEvent $script:SetupLog 'workbench_browser_opened' @{ port = $Port; backend_pid = $ready.backend_pid }
        }
    }
} catch {
    $failure = $_
    if (-not $script:SetupDetail) { $script:SetupDetail = Protect-SetupOutput $failure.Exception.GetBaseException().Message }
    if ($script:Attention) { $script:Attention.Dispose(); $script:Attention = $null }
    Exit-GridStartupGate $runtimeGate; $runtimeGate = $null
    Exit-GridStartupGate $projectGate; $projectGate = $null
    Write-GridFailureDiagnostic $failure -File $script:SetupExecutable
    if ($script:SetupStage -in @('environment_lock', 'runtime_lock')) {
        # Another launch may have become ready after the first read-only probe.
        $existing = Find-ExistingGridWorkbench -Port $Port -Runtime $Runtime
        if ($existing) {
            try {
                Open-ExistingGridWorkbench $existing -Runtime $Runtime -NoBrowser:$NoBrowser -Browser:$Browser
                exit 0
            } catch { }
        } elseif ($script:SetupStage -eq 'environment_lock') {
            $script:SetupDetail = '環境正由其他工作台或安裝程序使用；目前未確認指定帳本與連接埠的介面已就緒。請回到既有頁面，或稍後再執行 start；不要刪除鎖檔或在使用中重裝。'
        }
    }
    Show-SetupFailure -NoUI:$NoBrowser
    exit 1
} finally {
    if ($script:Attention) { $script:Attention.Dispose() }
    Exit-GridStartupGate $runtimeGate
    Exit-GridStartupGate $projectGate
    if ($engineSignal) { $engineSignal.Dispose() }
    Close-SetupProgress
    if ($backend) { $backend.Dispose() }
}
