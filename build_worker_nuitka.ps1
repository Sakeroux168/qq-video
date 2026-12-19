# 使用 Nuitka 把纯后台算力子端编译为原生 C 机器码单文件 exe（通过纯英文临时目录避开 MSVC link.exe 中文路径问题）
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$srcTmp = "C:\Temp\qe_nuitka_src"
$outTmp = "C:\Temp\qe_nuitka_out"
New-Item -ItemType Directory -Force -Path $srcTmp, $outTmp | Out-Null
Copy-Item -Force (Join-Path $root "worker_node.py") (Join-Path $srcTmp "worker_node.py")
python -m nuitka --standalone --onefile --windows-console-mode=disable --output-dir=$outTmp --output-filename=qe_worker.exe --assume-yes-for-downloads (Join-Path $srcTmp "worker_node.py")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$dstDir = Join-Path $root "dist_worker"
New-Item -ItemType Directory -Force -Path $dstDir | Out-Null
Copy-Item -Force (Join-Path $outTmp "qe_worker.exe") (Join-Path $dstDir "算力子端.exe")
Write-Host "Build OK:" (Join-Path $dstDir "算力子端.exe")
