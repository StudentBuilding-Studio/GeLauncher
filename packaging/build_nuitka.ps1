# 用 Nuitka 编译成单文件绿色版 dist/GeLauncher.exe（无 _internal 目录，二次启动走本地缓存秒开）
# 用法：在仓库根目录执行  powershell -ExecutionPolicy Bypass -File packaging/build_nuitka.ps1
#
# 可选代码签名（需要自备证书）：
#   $env:GE_SIGN_PFX = "C:\path\to\cert.pfx"
#   $env:GE_SIGN_PASSWORD = "pfx 密码"

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = if ($env:GE_PYTHON) { $env:GE_PYTHON } elseif (Test-Path "C:\Users\admin\AppData\Local\Python\bin\python.exe") { "C:\Users\admin\AppData\Local\Python\bin\python.exe" } else { "python" }

# 从 gelauncher/__init__.py 读取版本号（Nuitka 4.4+ cached 模式自带逐文件 CRC32 校验，重编会自动更新变更文件）
$versionMatch = Select-String -Path (Join-Path $root "gelauncher\__init__.py") -Pattern '__version__\s*=\s*"([^"]+)"'
$version = if ($versionMatch) { $versionMatch.Matches[0].Groups[1].Value } else { "0.1.4" }
$verParts = @($version -split '\.' | Where-Object { $_ -match '^\d+$' })
while ($verParts.Count -lt 4) { $verParts += "0" }
$winVersion = ($verParts[0..3] -join '.')

$env:PYTHONPATH = "$root;$root\.deps"

$workDir = Join-Path $root "build\nuitka"
$distDir = Join-Path $root "dist"
New-Item -ItemType Directory -Force -Path $workDir, $distDir | Out-Null

$outExe = Join-Path $distDir "GeLauncher.exe"

Write-Host "正在用 Nuitka 编译 GeLauncher $version（单文件缓存模式）..."

& $python -m nuitka `
    --mode=onefile `
    --onefile-cache-mode=cached `
    --onefile-tempdir-spec="{CACHE_DIR}/GeLauncher/$version" `
    --enable-plugin=tk-inter `
    --include-package=gelauncher `
    --include-package=customtkinter `
    --include-package=darkdetect `
    --nofollow-import-to=pytest `
    --nofollow-import-to=PIL `
    --include-data-files="$root\packaging\GeLauncher.ico=packaging/GeLauncher.ico" `
    --include-data-files="$root\packaging\GeLauncher-*.png=packaging/" `
    --windows-console-mode=disable `
    --windows-icon-from-ico="$root\packaging\GeLauncher.ico" `
    --company-name="StudentBuilding Studio" `
    --product-name="Ge Launcher" `
    --file-version="$winVersion" `
    --product-version="$winVersion" `
    --file-description="Ge Launcher" `
    --copyright="MIT License" `
    --assume-yes-for-downloads `
    --output-dir="$workDir" `
    --output-filename="GeLauncher.exe" `
    (Join-Path $root "packaging\entry.py")

if ($LASTEXITCODE -ne 0) {
    throw "Nuitka 编译失败（exit $LASTEXITCODE）"
}

$builtExe = Join-Path $workDir "GeLauncher.exe"
if (-not (Test-Path $builtExe)) {
    throw "找不到编译产物：$builtExe"
}

Copy-Item -LiteralPath $builtExe -Destination $outExe -Force

if ($env:GE_SIGN_PFX -and (Test-Path $env:GE_SIGN_PFX)) {
    $signtool = (Get-Command signtool.exe -ErrorAction SilentlyContinue)
    if ($null -eq $signtool) {
        Write-Warning "找不到 signtool.exe（装 Windows SDK 后重试），跳过签名"
    } else {
        Write-Host "正在签名 $outExe ..."
        & $signtool.Path sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 `
            /f $env:GE_SIGN_PFX /p $env:GE_SIGN_PASSWORD $outExe
        Write-Host "签名完成"
    }
}

$info = Get-Item -LiteralPath $outExe
Write-Host ""
Write-Host ("打包完成：{0} ({1:N2} MB)" -f $info.FullName, ($info.Length / 1MB))
