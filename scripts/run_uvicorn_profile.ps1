# Start local uvicorn with baseline (.env) or optimized (.env + .env.latency-rnd).
# Does NOT touch the deployed Render service. Leave git main alone for rollback.
param(
  [Parameter(Mandatory = $true)]
  [ValidateSet('baseline', 'optimized')]
  [string]$Profile,
  [int]$Port = 8001
)

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

# Load .env into process env
Get-Content .\.env | ForEach-Object {
  if ($_ -match '^\s*#' -or $_ -match '^\s*$') { return }
  $pair = $_.Split('=', 2)
  if ($pair.Length -eq 2) {
    [System.Environment]::SetEnvironmentVariable($pair[0].Trim(), $pair[1].Trim(), 'Process')
  }
}

if ($Profile -eq 'optimized') {
  Get-Content .\.env.latency-rnd | ForEach-Object {
    if ($_ -match '^\s*#' -or $_ -match '^\s*$') { return }
    $pair = $_.Split('=', 2)
    if ($pair.Length -eq 2) {
      [System.Environment]::SetEnvironmentVariable($pair[0].Trim(), $pair[1].Trim(), 'Process')
    }
  }
  Write-Host "Starting OPTIMIZED profile on :$Port (BlindView=off, select-skip-if-clear, tighter tokens)"
} else {
  Write-Host "Starting BASELINE profile on :$Port (current .env)"
}

& .\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port $Port --log-level warning
