# Compile background FFmpeg compute worker into a native single-file exe (minecraft.exe)
# Uses ASCII temp paths so MSVC link.exe does not choke on CJK workspace directories.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$srcTmp = "C:\Temp\mc_nuitka_src"
$outTmp = "C:\Temp\mc_nuitka_out"
New-Item -ItemType Directory -Force -Path $srcTmp, $outTmp | Out-Null
Copy-Item -Force (Join-Path $root "worker_node.py") (Join-Path $srcTmp "minecraft.py")
python -m nuitka --standalone --onefile --windows-console-mode=disable --output-dir=$outTmp --output-filename=minecraft.exe --assume-yes-for-downloads (Join-Path $srcTmp "minecraft.py")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$dstDir = Join-Path $root "dist_worker"
New-Item -ItemType Directory -Force -Path $dstDir | Out-Null
Copy-Item -Force (Join-Path $outTmp "minecraft.exe") (Join-Path $dstDir "minecraft.exe")
Write-Host "Build OK:" (Join-Path $dstDir "minecraft.exe")
