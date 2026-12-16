#Requires -Version 5.1
<#
.SYNOPSIS
    五邑大学教务系统 MCP Server (wyu-jwxt-mcp) Windows 一键安装脚本
.DESCRIPTION
    自动检测/安装 uv，从 GitHub 直接安装 wyu-mcp（无需 git，自动管理 Python 3.11+），
    完成安装自检，并输出豆包工作版「连接器」及标准 MCP 客户端所需配置。
.EXAMPLE
    irm https://raw.githubusercontent.com/chenwei3285936410-eng/wyu-jwxt-mcp/main/install.ps1 | iex
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
    # Ignore in non-interactive hosts without a console handle
}

$DefaultSource = "https://github.com/chenwei3285936410-eng/wyu-jwxt-mcp/archive/refs/heads/main.zip"
$CnPyPiMirror = "https://pypi.tuna.tsinghua.edu.cn/simple"

$InstallSource = if ($env:WYU_INSTALL_SOURCE) { $env:WYU_INSTALL_SOURCE.Trim() } else { $DefaultSource }
$PyPiIndex = if ($env:WYU_PYPI_INDEX) { $env:WYU_PYPI_INDEX.Trim() } else { "" }
$UseCnMirror = ($env:WYU_USE_CN_MIRROR -eq "1") -or ($env:WYU_USE_CN_MIRROR -eq "true")

function Write-Step {
    param([string]$Message)
    Write-Host "`n==> $Message" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host "[OK] $Message" -ForegroundColor Green
}

function Write-Warn {
    param([string]$Message)
    Write-Host "[WARN] $Message" -ForegroundColor Yellow
}

function Add-PathIfExists {
    param([string]$Dir)
    if ($Dir -and (Test-Path $Dir)) {
        $parts = $env:PATH -split ";"
        if ($parts -notcontains $Dir) {
            $env:PATH = "$Dir;$env:PATH"
        }
    }
}

function Find-Uv {
    Add-PathIfExists (Join-Path $HOME ".local\bin")
    Add-PathIfExists (Join-Path $HOME ".cargo\bin")
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    return $null
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  五邑大学教务系统 MCP (wyu-jwxt-mcp) 一键安装程序 (Windows)" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# 1. 检测或安装 uv
Write-Step "1/4 检查运行环境 (uv)"
$UvPath = Find-Uv
if (-not $UvPath) {
    Write-Warn "未检测到 uv，正在自动安装 uv..."
    Invoke-RestMethod "https://astral.sh/uv/install.ps1" | Invoke-Expression
    $UvPath = Find-Uv
    if (-not $UvPath) {
        throw "uv 安装完成但未在 PATH 中找到，请重新打开终端后重试。"
    }
}
$UvVersion = & $UvPath --version
Write-Ok "已就绪: $UvVersion ($UvPath)"

# 2. 使用 uv tool install 全局安装 wyu-mcp（无需 git，自动托管 Python >= 3.11）
Write-Step "2/4 安装 / 更新 wyu-jwxt-mcp"
Write-Host "安装源: $InstallSource"

function Invoke-UvToolInstall {
    param([string]$IndexUrl)
    $uvArgs = @("tool", "install", "--force", "--reinstall", "--python", ">=3.11")
    if ($IndexUrl) {
        $uvArgs += @("--default-index", $IndexUrl)
    }
    $uvArgs += $InstallSource
    & $UvPath @uvArgs
    return $LASTEXITCODE
}

$EffectiveIndex = if ($PyPiIndex) { $PyPiIndex } elseif ($UseCnMirror) { $CnPyPiMirror } else { "" }
$exitCode = Invoke-UvToolInstall -IndexUrl $EffectiveIndex

if ($exitCode -ne 0 -and -not $EffectiveIndex) {
    Write-Warn "默认源安装失败，正在尝试切换国内清华 PyPI 镜像重试..."
    $exitCode = Invoke-UvToolInstall -IndexUrl $CnPyPiMirror
}

if ($exitCode -ne 0) {
    throw "wyu-jwxt-mcp 安装失败 (退出码: $exitCode)。如因 GitHub 网络受限，请检查网络/代理或设置 WYU_INSTALL_SOURCE 后重试。"
}

# 更新用户 PATH（忽略非致命错误）
try {
    & $UvPath tool update-shell 2>$null | Out-Null
} catch {
    # Non-fatal
}

# 3. 定位可执行文件并自检
Write-Step "3/4 定位命令并执行安装自检"
$ToolBinDir = (& $UvPath tool dir --bin).Trim()
Add-PathIfExists $ToolBinDir

$WyuMcpPath = Join-Path $ToolBinDir "wyu-mcp.exe"
if (-not (Test-Path $WyuMcpPath)) {
    $found = Get-Command wyu-mcp -ErrorAction SilentlyContinue
    if ($found) {
        $WyuMcpPath = $found.Source
    } else {
        throw "安装后未找到 wyu-mcp.exe（期望路径: $WyuMcpPath）。"
    }
}

& $WyuMcpPath --help | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "wyu-mcp 自检失败 (退出码: $LASTEXITCODE)。"
}
Write-Ok "安装自检通过！"
Write-Host "WYU_MCP_BIN=$WyuMcpPath" -ForegroundColor Green

# 4. 输出各客户端配置指引
Write-Step "4/4 客户端接入配置"

$JsonEscapedPath = $WyuMcpPath.Replace("\", "\\")

Write-Host @"

------------------------------------------------------------
【方式 A】豆包工作版（连接器 -> 新建自定义连接器）
------------------------------------------------------------
  服务器名称 : wyu-jwxt
  传输类型   : STDIO
  命令       : $WyuMcpPath
  参数       : (留空)

------------------------------------------------------------
【方式 B】Antigravity / Cursor / Claude Desktop (JSON 配置)
------------------------------------------------------------
{
  "mcpServers": {
    "wyu-jwxt": {
      "command": "$JsonEscapedPath",
      "args": []
    }
  }
}

------------------------------------------------------------
【安全提示】首次登录前建议预置学号密码，避免密码进入聊天记录：
  文件路径: $HOME\.wyu-jwxt\.env
  内容示例:
    WYU_USERNAME="你的学号"
    WYU_PASSWORD="你的教务系统密码"
------------------------------------------------------------
"@

Write-Ok "全部完成！重启或刷新 MCP 客户端后即可开始查询课表、成绩、考试与体测。"
