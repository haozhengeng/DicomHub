# DicomHub 一键启动脚本（Windows PowerShell）
# 用法：powershell -ExecutionPolicy Bypass -File scripts\start.ps1 [命令与参数]
# 例如：scripts\start.ps1 all --open
# 说明：本文件以 UTF-8 BOM 保存，Windows PowerShell 5.1 才能正确显示中文。
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Host "创建虚拟环境 .venv ..."
    if (Get-Command py -ErrorAction SilentlyContinue) {
        py -3 -m venv .venv
    }
    else {
        python -m venv .venv
    }
    if ($LASTEXITCODE -ne 0) { throw "创建虚拟环境失败" }
}

# 首次运行或项目被移动后重新安装；可编辑模式安装，改代码无需重装。
& $python -c "import dicomhub" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "安装依赖（首次运行需要联网）..."
    & $python -m pip install --upgrade pip
    & $python -m pip install -e .
    if ($LASTEXITCODE -ne 0) { throw "依赖安装失败" }
}

& $python -m dicomhub @args
exit $LASTEXITCODE
