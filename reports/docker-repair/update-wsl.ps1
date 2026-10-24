$ErrorActionPreference = 'Stop'
$root = 'C:\Users\moiiu\Desktop\Project\premium bot\reports\docker-repair'
$summary = [ordered]@{Started=(Get-Date).ToString('o');UpdateExit=$null;VersionExit=$null;DefaultVersionExit=$null;Error=$null}
Start-Transcript -Path (Join-Path $root 'admin-wsl.log') -Force
try {
    Write-Output 'Updating WSL via official web-download mechanism'
    & "$env:SystemRoot\System32\wsl.exe" --update --web-download
    $summary.UpdateExit=$LASTEXITCODE
    if ($LASTEXITCODE -ne 0) { throw ('WSL update returned ' + $LASTEXITCODE) }
    & "$env:SystemRoot\System32\wsl.exe" --version
    $summary.VersionExit=$LASTEXITCODE
    if ($LASTEXITCODE -ne 0) { throw ('WSL version returned ' + $LASTEXITCODE) }
    & "$env:SystemRoot\System32\wsl.exe" --set-default-version 2
    $summary.DefaultVersionExit=$LASTEXITCODE
} catch { $summary.Error=$_.Exception.Message; Write-Output ('ERROR: ' + $_.Exception.Message) }
finally {
    $summary.Finished=(Get-Date).ToString('o')
    $summary | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'wsl-result.json') -Encoding UTF8
    Stop-Transcript
}
