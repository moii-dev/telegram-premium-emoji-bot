# Dedicated offline benchmark; never invokes production compose or mounts bot-data.
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$outDir = Join-Path (Get-Location) 'reports/load-test'
if (Test-Path -LiteralPath (Join-Path $outDir 'data/loadtest.sqlite3')) {
    throw 'Existing benchmark evidence found. Archive reports/load-test before a fresh run.'
}
$os = Get-CimInstance Win32_OperatingSystem
if ($os.FreePhysicalMemory / 1024 -lt 2000) {
    throw 'Need at least 2000 MiB free Windows RAM before starting.'
}
New-Item -ItemType Directory -Path (Join-Path $outDir 'models') -Force | Out-Null
$model = Join-Path (Get-Location) 'data/models/models/u2net/u2net.onnx'
if (-not (Test-Path -LiteralPath $model)) { throw 'Local u2net model missing; no downloads in offline test.' }
Copy-Item -LiteralPath $model -Destination (Join-Path $outDir 'models/u2net.onnx')
docker compose -f compose.load-test.yml up -d
if ($LASTEXITCODE -ne 0) { throw 'Benchmark startup failed' }
$memoryLog = Join-Path $outDir 'host-memory.csv'
'timestamp,free_mb' | Set-Content -LiteralPath $memoryLog
try {
    while ((docker inspect premiumbot-loadtest-bench-1 --format '{{.State.Running}}') -eq 'true') {
        $free = [math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1024)
        ((Get-Date).ToString('o') + ',' + $free) | Add-Content -LiteralPath $memoryLog
        if ($free -lt 600) { throw 'Windows free RAM below 600 MiB; stopping benchmark only.' }
        Start-Sleep -Seconds 2
    }
    docker compose -f compose.load-test.yml logs --no-color | Set-Content (Join-Path $outDir 'container.log')
    $exitCode = docker inspect premiumbot-loadtest-bench-1 --format '{{.State.ExitCode}}'
    if ($exitCode -ne '0') { throw "Benchmark exit code $exitCode; inspect container.log" }
} finally {
    if ((docker inspect premiumbot-loadtest-bench-1 --format '{{.State.Running}}') -eq 'true') {
        docker compose -f compose.load-test.yml stop -t 10 bench
    }
}
docker compose -f compose.load-test.yml run --rm --entrypoint python bench -m scripts.load_test_audit
if ($LASTEXITCODE -ne 0) { throw 'Additional offline audit failed' }
& .\.venv\Scripts\python.exe scripts/load_test_report.py
