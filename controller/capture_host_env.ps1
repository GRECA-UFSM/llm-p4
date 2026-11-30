# capture_host_env.ps1 - record the Windows inference host for environment.py
#
# Ollama runs on Windows while the controller runs in the VM, which cannot see
# the GPU. This writes host_env.json at the project root; environment.py reads
# it from inside the VM. Run again if the GPU, driver, CPU or RAM change.
#
#   powershell -ExecutionPolicy Bypass -File controller\capture_host_env.ps1

$ErrorActionPreference = 'Stop'

$query = 'name,uuid,memory.total,driver_version'
$gpu = (& nvidia-smi "--query-gpu=$query" --format=csv,noheader) -join "`n"
if ($LASTEXITCODE -ne 0 -or -not $gpu) {
    throw 'nvidia-smi did not return GPU data'
}

$banner = (& nvidia-smi) -join "`n"
$cuda = [regex]::Match($banner, 'CUDA( UMD)? Version: *[0-9.]+').Value
if (-not $cuda) { $cuda = $null }

$os = Get-CimInstance Win32_OperatingSystem
$cpu = @(Get-CimInstance Win32_Processor)[0]
$bytes = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory
$invariant = [Globalization.CultureInfo]::InvariantCulture

$data = [ordered]@{
    collected_at_utc = (Get-Date).ToUniversalTime().ToString('o')
    hostname         = $env:COMPUTERNAME
    os               = "$($os.Caption) $($os.Version)"
    cpu_model        = $cpu.Name.Trim()
    cpu_count        = [Environment]::ProcessorCount
    ram_total        = ([math]::Round($bytes / 1GB, 1)).ToString($invariant) + 'G'
    gpu              = [ordered]@{
        nvidia_smi       = $gpu
        cuda_from_driver = $cuda
    }
}

$out = Join-Path (Split-Path $PSScriptRoot -Parent) 'host_env.json'
$json = $data | ConvertTo-Json -Depth 3
[IO.File]::WriteAllText($out, $json, (New-Object Text.UTF8Encoding($false)))

Write-Output "written: $out"
Write-Output $json
