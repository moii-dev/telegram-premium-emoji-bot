$ErrorActionPreference = 'Stop'
$root = 'C:\Users\moiiu\Desktop\Project\premium bot\reports\docker-repair'
Start-Transcript -Path (Join-Path $root 'admin-components.log') -Force
$summary = [ordered]@{Started=(Get-Date).ToString('o'); Features=@(); BootChanged=$false; RestartRequired=$false; Error=$null}
try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not ([Security.Principal.WindowsPrincipal]::new($identity)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Administrative token required' }
    $boot = & bcdedit.exe /enum '{current}' 2>&1
    $boot | Out-String | Write-Output
    if ($LASTEXITCODE -ne 0) { throw 'Could not read BCD; no BCD modification attempted' }
    if (($boot | Out-String) -match '(?im)^\s*hypervisorlaunchtype\s+Off\s*$') {
        & bcdedit.exe /set '{current}' hypervisorlaunchtype Auto
        if ($LASTEXITCODE -ne 0) { throw 'BCD update failed' }
        $summary.BootChanged = $true
        $summary.RestartRequired = $true
    }
    foreach ($name in @('VirtualMachinePlatform','Microsoft-Windows-Subsystem-Linux')) {
        $feature = Get-WindowsOptionalFeature -Online -FeatureName $name
        $entry = [ordered]@{Name=$name; Before=[string]$feature.State; After=[string]$feature.State; RestartNeeded=$false}
        if ($feature.State -eq 'EnablePending') {
            $entry.RestartNeeded = $true
            $summary.RestartRequired = $true
        } elseif ($feature.State -ne 'Enabled') {
            $result = Enable-WindowsOptionalFeature -Online -FeatureName $name -All -NoRestart
            $entry.After = [string](Get-WindowsOptionalFeature -Online -FeatureName $name).State
            $entry.RestartNeeded = [bool]$result.RestartNeeded
            if ($result.RestartNeeded) { $summary.RestartRequired=$true }
        }
        $summary.Features += $entry
        [pscustomobject]$entry | Format-List | Out-String | Write-Output
    }
    Get-Service vmcompute,WslService,LxssManager,com.docker.service,HvHost -ErrorAction SilentlyContinue | Format-Table Name,Status,StartType
} catch {
    $summary.Error = $_.Exception.Message
    Write-Output ('ERROR: ' + $_.Exception.Message)
} finally {
    $summary.Finished = (Get-Date).ToString('o')
    $summary | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $root 'components-result.json') -Encoding UTF8
    Stop-Transcript
}
