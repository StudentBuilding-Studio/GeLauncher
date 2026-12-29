param(
    [switch]$Build,
    [string]$Target = "all",
    [string]$Notes = "",
    [string]$NotesFile = "",
    [string]$TokenFile = "",
    [switch]$DryRun,
    [switch]$NoPushCnb,
    [switch]$SkipVerify
)

$ErrorActionPreference = "Stop"

function Resolve-Python {
    if ($env:GE_PYTHON) {
        if ((Test-Path -LiteralPath $env:GE_PYTHON) -or (Get-Command $env:GE_PYTHON -ErrorAction SilentlyContinue)) {
            return $env:GE_PYTHON
        }
    }
    $localPython = Join-Path $env:LOCALAPPDATA "Python\bin\python.exe"
    if ($env:LOCALAPPDATA -and (Test-Path -LiteralPath $localPython)) {
        return $localPython
    }
    foreach ($candidate in @("py", "python")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmd) {
            return $cmd.Source
        }
    }
    throw "未找到 Python 解释器。请设置 `$env:GE_PYTHON，或安装 Python 并加入 PATH。"
}

$python = Resolve-Python
$scriptPath = Join-Path $PSScriptRoot "publish_release.py"
$arguments = @($scriptPath, "--target", $Target)
if ($Build) { $arguments += "--build" }
if ($Notes) { $arguments += @("--notes", $Notes) }
if ($NotesFile) { $arguments += @("--notes-file", $NotesFile) }
if ($TokenFile) { $arguments += @("--cnb-token-file", $TokenFile) }
if ($DryRun) { $arguments += "--dry-run" }
if ($NoPushCnb) { $arguments += "--no-push-cnb" }
if ($SkipVerify) { $arguments += "--skip-verify" }

& $python @arguments
exit $LASTEXITCODE
