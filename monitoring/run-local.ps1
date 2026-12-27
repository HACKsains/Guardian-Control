$ErrorActionPreference = "Stop"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $dir

if (-not (Test-Path "$dir\.env")) {
    Copy-Item "$dir\.env.example" "$dir\.env"
    Write-Host "[INFO] File .env dibuat dari .env.example. Isi GC_METRICS_TOKEN di .env untuk menarik metrik Guardian Control." -ForegroundColor Yellow
}

Write-Host "[START] Menjalankan Guardian Dome Real-Time Python Exporter..." -ForegroundColor Cyan
python -u "$dir\guardian_exporter.py"
