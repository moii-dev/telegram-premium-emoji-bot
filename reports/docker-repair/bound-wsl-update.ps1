$ErrorActionPreference='Stop'
$root='C:\Users\moiiu\Desktop\Project\premium bot\reports\docker-repair'
$target=Get-Process -Id 4272 -ErrorAction SilentlyContinue
if ($target) { [void]$target.WaitForExit(45000) }
$parent=Get-CimInstance Win32_Process -Filter 'ProcessId=15020'
$launcher=Get-CimInstance Win32_Process -Filter 'ProcessId=4272'
$child=Get-CimInstance Win32_Process -Filter 'ProcessId=2284'
if ($launcher -and $parent -and $launcher.ParentProcessId -eq 15020 -and $launcher.Name -eq 'wsl.exe' -and $parent.CommandLine -like '*update-wsl.ps1*') {
    if (Get-Process msiexec -ErrorAction SilentlyContinue) { 'MSI installer detected; update left running' | Set-Content (Join-Path $root 'update-timeout.txt'); exit }
    'Update did not finish in observation interval; no msiexec process. Cancelling only our two wsl launcher processes before reboot planning.' | Set-Content (Join-Path $root 'update-timeout.txt')
    if ($child -and $child.ParentProcessId -eq 4272 -and $child.Name -eq 'wsl.exe') { Stop-Process -Id 2284 -Force }
    if (Get-Process -Id 4272 -ErrorAction SilentlyContinue) { Stop-Process -Id 4272 -Force }
}
