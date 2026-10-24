$ErrorActionPreference='Stop'
$root='C:\Users\moiiu\Desktop\Project\premium bot\reports\docker-repair'
$msi='C:\Users\moiiu\Desktop\Project\premium bot\.tools\wsl-repair\wsl.3.0.3.0.x64.msi'
$result=[ordered]@{Started=(Get-Date).ToString('o');Package='3.0.3.0 x64';MsiExit=$null;VersionExit=$null;DefaultVersionExit=$null;Error=$null}
Start-Transcript -Path (Join-Path $root 'admin-wsl-msi.log') -Force
try {
    $signature=Get-AuthenticodeSignature -LiteralPath $msi
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') { throw 'Invalid Microsoft signature' }
    $installer=Start-Process msiexec.exe -ArgumentList @('/i',('"'+$msi+'"'),'/qn','/norestart','REBOOT=ReallySuppress','/L*v',('"'+(Join-Path $root 'wsl-msi-install.log')+'"')) -Wait -PassThru -WindowStyle Hidden
    $result.MsiExit=$installer.ExitCode
    if ($installer.ExitCode -notin @(0,3010)) { throw ('WSL MSI returned '+$installer.ExitCode) }
    & "$env:SystemRoot\System32\wsl.exe" --version
    $result.VersionExit=$LASTEXITCODE
    if ($LASTEXITCODE -eq 0) {
        & "$env:SystemRoot\System32\wsl.exe" --set-default-version 2
        $result.DefaultVersionExit=$LASTEXITCODE
    }
} catch { $result.Error=$_.Exception.Message; Write-Output ('ERROR: '+$_.Exception.Message) }
finally {
    $result.Finished=(Get-Date).ToString('o')
    $result | ConvertTo-Json | Set-Content (Join-Path $root 'wsl-msi-result.json') -Encoding UTF8
    Stop-Transcript
}
