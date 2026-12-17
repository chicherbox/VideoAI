#Requires -Version 5.1
# MSI Center 2.0.77.0 / DCv2: UI Automation only. No EC/register writes.
param(
    [ValidateSet('Enable','Restore')][string]$Action = 'Enable',
    [string]$StatePath = (Join-Path $PSScriptRoot 'cooler_boost_state.json'),
    [int]$OwnerProcessId = 0
)
$ErrorActionPreference = 'Stop'
$script:traceFile=$null
try {
    $folder=Join-Path $PSScriptRoot 'logs\cooler'
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
    $script:traceFile=Join-Path $folder ('cooler_'+(Get-Date -Format 'yyyyMMdd_HHmmss')+'_'+$PID+'.log')
} catch {}
function Trace-UI([string]$message) {
    if ($script:traceFile) {
        try {[IO.File]::AppendAllText($script:traceFile,((Get-Date -Format o)+' '+$message+[Environment]::NewLine),[Text.Encoding]::UTF8)} catch {}
    }
}
Trace-UI ("START action=$Action state=$StatePath owner=$OwnerProcessId pid=$PID")

[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$script:scenarioIds = @('Smart_Auto1','Performance_Mode_Copy1','Balanced_Mode_Copy1','Battery_Mode1')
$script:fanIds = @('uxAutoRB','uxCoolerBoostRB','uxAdvancedRB')

function Get-ById($root, [string]$id) {
    Trace-UI "CALL Get-ById id=$id"
    $condition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $id)
    return $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
}
function Test-Selected($element) {
    Trace-UI "CALL Test-Selected"
    if ($null -eq $element) { return $false }
    $pattern = $element.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
    return $pattern.Current.IsSelected
}
function Get-SelectedId($root, $ids) {
    Trace-UI "CALL Get-SelectedId"
    foreach ($id in $ids) {
        $element = Get-ById $root $id
        if ($element -and (Test-Selected $element)) { return $id }
    }
    return $null
}
function Select-Id($root, [string]$id) {
    Trace-UI "CALL Select-Id id=$id"
    $element = Get-ById $root $id
    if ($null -eq $element) { throw ('Control not found: ' + $id) }
    if (-not $element.Current.IsEnabled) { throw ('Control disabled: ' + $id) }
    if (-not (Test-Selected $element)) {
        $pattern = $element.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
        $pattern.Select()
        Start-Sleep -Milliseconds 350
    }
    if (-not (Test-Selected $element)) { throw ('Selection was not confirmed: ' + $id) }
}
function Invoke-Id($root, [string]$id) {
    Trace-UI "CALL Invoke-Id id=$id"
    $element = Get-ById $root $id
    if ($null -eq $element -or -not $element.Current.IsEnabled) { throw ('Button unavailable: ' + $id) }
    $pattern = $element.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
    $pattern.Invoke()
    Start-Sleep -Milliseconds 400
}
function Find-MsiWindow {
    Trace-UI "CALL Find-MsiWindow"
    $desktop = [System.Windows.Automation.AutomationElement]::RootElement
    $windows = $desktop.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
    foreach ($window in $windows) {
        try {
            $item = $window.Current
            $process = Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue
            if ($item.Name -match '(?i)^MSI\s*Center$' -or ($process -and $process.ProcessName -eq 'DCv2')) { return $window }
        } catch { }
    }
    return $null
}
function Ensure-MsiWindow {
    Trace-UI "CALL Ensure-MsiWindow"
    $root = Find-MsiWindow
    if ($null -eq $root) {
        $app = Get-StartApps | Where-Object { $_.Name -eq 'MSI Center' } | Select-Object -First 1
        if ($null -eq $app) { throw 'MSI Center app was not found. Open MSI Center / User Scenario manually.' }
        Start-Process explorer.exe -ArgumentList ('shell:AppsFolder\' + $app.AppID)
        $deadline = (Get-Date).AddSeconds(15)
        do {
            Start-Sleep -Milliseconds 300
            $root = Find-MsiWindow
        } while ($null -eq $root -and (Get-Date) -lt $deadline)
    }
    if ($null -eq $root) { throw 'MSI Center window was not found.' }
    try {
        $windowPattern = $root.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern)
        if ($windowPattern.Current.WindowVisualState -eq [System.Windows.Automation.WindowVisualState]::Minimized) {
            $windowPattern.SetWindowVisualState([System.Windows.Automation.WindowVisualState]::Normal)
            Start-Sleep -Milliseconds 350
        }
    } catch { }
    return $root
}
function Ensure-ScenarioPage($root) {
    Trace-UI "CALL Ensure-ScenarioPage"
    if (Get-ById $root 'Performance_Mode_Copy1') { return }
    $features = Get-ById $root 'RadioButton_Features'
    if ($features) { Select-Id $root 'RadioButton_Features' }
    $condition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, 'User Scenario')
    $entry = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
    if ($entry) {
        for ($i = 0; $i -lt 4 -and $entry; $i++) {
            try {
                $p = $entry.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
                $p.Select(); break
            } catch { }
            try {
                $p = $entry.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
                $p.Invoke(); break
            } catch { }
            $entry = [System.Windows.Automation.TreeWalker]::ControlViewWalker.GetParent($entry)
        }
        Start-Sleep -Milliseconds 500
    }
    if (-not (Get-ById $root 'Performance_Mode_Copy1')) {
        throw 'Open the User Scenario page in MSI Center and retry.'
    }
}
function Ensure-FanPage($root) {
    Trace-UI "CALL Ensure-FanPage"
    if (Get-ById $root 'uxCoolerBoostRB') {
        if (Get-ById $root 'Fan_RB') { Select-Id $root 'Fan_RB' }
        return
    }
    Ensure-ScenarioPage $root
    Select-Id $root 'Performance_Mode_Copy1'
    $condition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, 'OC Option')
    $buttons = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $condition)
    $enabled = @()
    foreach ($button in $buttons) {
        if ($button.Current.IsEnabled -and -not $button.Current.IsOffscreen) { $enabled += $button }
    }
    if ($enabled.Count -ne 1) { throw 'Could not identify the Extreme Performance settings button. Open Fan Speed manually.' }
    $p = $enabled[0].GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
    $p.Invoke()
    $deadline = (Get-Date).AddSeconds(5)
    do {
        Start-Sleep -Milliseconds 200
        $fan = Get-ById $root 'Fan_RB'
    } while ($null -eq $fan -and (Get-Date) -lt $deadline)
    Select-Id $root 'Fan_RB'
    if (-not (Get-ById $root 'uxCoolerBoostRB')) { throw 'Cooler Boost control not found in Fan Speed settings.' }
}
function Save-State($state) {
    Trace-UI "CALL Save-State"
    $folder = Split-Path -Parent $StatePath
    if ($folder -and -not (Test-Path -LiteralPath $folder)) { [void](New-Item -ItemType Directory -Path $folder -Force) }
    $temporary = $StatePath + '.tmp'
    $state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $temporary -Encoding UTF8
    Move-Item -LiteralPath $temporary -Destination $StatePath -Force
}
function Assert-StateOwner($state) {
    Trace-UI "CALL Assert-StateOwner"
    if ($OwnerProcessId -gt 0 -and $state.owner -gt 0 -and $state.owner -ne $OwnerProcessId) {
        $other = Get-Process -Id $state.owner -ErrorAction SilentlyContinue
        # An orphaned state from a terminated Python can be recovered.
        if ($other -and $other.ProcessName -match '^(python|pythonw|python3.*)$') {
            throw ('Cooler Boost is owned by another active VideoAI process: ' + $state.owner)
        }
    }
}
function Restore-State($root, $state) {
    Trace-UI "CALL Restore-State"
    if ($state.schema -ne 1 -or $state.original_scenario -notin $script:scenarioIds) { throw 'Invalid saved Cooler Boost state.' }
    Ensure-ScenarioPage $root
    if ($state.original_fan) {
        if ($state.original_fan -notin $script:fanIds) { throw 'Unknown saved fan mode.' }
        Ensure-FanPage $root
        Select-Id $root $state.original_fan
        Invoke-Id $root 'uxSaveBtn'
        if (-not (Test-Selected (Get-ById $root $state.original_fan))) { throw 'Fan mode restoration was not confirmed.' }
    }
    if ((Get-SelectedId $root $script:scenarioIds) -ne $state.original_scenario) {
        if (Get-ById $root 'uxClose') { Invoke-Id $root 'uxClose' }
        Select-Id $root $state.original_scenario
    }
    Remove-Item -LiteralPath $StatePath -Force
}
$mutex = New-Object System.Threading.Mutex($false, 'Local\VideoAI.CoolerBoost.UI')
$locked = $false
try {
    try { $locked = $mutex.WaitOne(10000) } catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw 'Cooler Boost UI is busy.' }
    if ($Action -eq 'Restore' -and -not (Test-Path -LiteralPath $StatePath)) {
        @{ status='no_saved_state' } | ConvertTo-Json -Compress
        exit 0
    }
    $root = Ensure-MsiWindow
    if (Test-Path -LiteralPath $StatePath) {
        $saved = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json
        Assert-StateOwner $saved
        Restore-State $root $saved
        if ($Action -eq 'Restore') {
            @{ status='restored'; fan_mode=$saved.original_fan; scenario=$saved.original_scenario } | ConvertTo-Json -Compress
            exit 0
        }
    }
    Ensure-ScenarioPage $root
    $scenario = Get-SelectedId $root $script:scenarioIds
    if (-not $scenario) { throw 'The current MSI Center scenario could not be read.' }
    $state = [pscustomobject]@{ schema=1; owner=$OwnerProcessId; original_scenario=$scenario; original_fan=$null; boost_requested=$false }
    Save-State $state
    Ensure-FanPage $root
    $mode = Get-SelectedId $root $script:fanIds
    if (-not $mode) { throw 'The current fan mode could not be read. Saved state is retained for recovery.' }
    $state.original_fan = $mode
    Save-State $state
    Select-Id $root 'uxCoolerBoostRB'
    # A selected radio button may still be pending: always apply with Save.
    Invoke-Id $root 'uxSaveBtn'
    if (-not (Test-Selected (Get-ById $root 'uxCoolerBoostRB'))) { throw 'Cooler Boost selection was not confirmed.' }
    $state.boost_requested = $true
    Save-State $state
    @{ status='enabled'; previous_mode=$mode; previous_scenario=$scenario; changed=($mode -ne 'uxCoolerBoostRB' -or $scenario -ne 'Performance_Mode_Copy1') } | ConvertTo-Json -Compress
    exit 0
} catch {
    Trace-UI ('ERROR '+($_ | Out-String))
    @{ status='error'; message=$_.Exception.Message } | ConvertTo-Json -Compress
    exit 1
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
    Trace-UI "END action=$Action"
}
