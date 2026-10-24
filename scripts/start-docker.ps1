# Preserve orphaned Docker runtime endpoints before starting Desktop on Windows.
# No persistent Docker storage, images, containers or volumes are modified.
$ErrorActionPreference = 'Stop'
$desktopExe = Join-Path $env:LOCALAPPDATA 'Programs\DockerDesktop\Docker Desktop.exe'
if (-not (Test-Path -LiteralPath $desktopExe)) { throw 'Per-user Docker Desktop executable not found.' }
if (Get-Process -Name 'com.docker.backend' -ErrorAction SilentlyContinue) {
    Write-Output 'Docker backend is already running. Runtime directories left unchanged.'
    exit 0
}
$base = [IO.Path]::GetFullPath($env:LOCALAPPDATA)
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
$runtimeFolders = @((Join-Path $base 'Docker\run'), (Join-Path $base 'docker-secrets-engine'))
# Validate both directories before moving either. Refuse unexpected real files.
foreach ($folder in $runtimeFolders) {
    if (-not [IO.Path]::GetFullPath($folder).StartsWith($base + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Invalid runtime path.' }
    if (Test-Path -LiteralPath $folder) {
        $dir = Get-Item -LiteralPath $folder -Force
        if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Runtime directory itself is a reparse point.' }
        foreach ($entry in Get-ChildItem -LiteralPath $folder -Force) {
            if ($entry.PSIsContainer -or $entry.Length -ne 0 -or -not ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw ('Unexpected runtime content; no directory moved: ' + $entry.FullName)
            }
        }
    }
}
foreach ($folder in $runtimeFolders) {
    if (Test-Path -LiteralPath $folder) {
        $preserved = $folder + '.preserved-' + $stamp
        if (-not $preserved.StartsWith($base + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Invalid preservation path.' }
        Move-Item -LiteralPath $folder -Destination $preserved
        Write-Output ('Preserved runtime endpoints: ' + $preserved)
    }
    New-Item -ItemType Directory -Path $folder -Force | Out-Null
}
Start-Process -FilePath $desktopExe -WindowStyle Hidden
Write-Output 'Docker Desktop started. Wait for docker info to succeed before starting containers.'
