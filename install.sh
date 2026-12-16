#!/usr/bin/env bash
# 五邑大学教务系统 MCP Server (wyu-jwxt-mcp) macOS / Linux 一键安装脚本
# 用法: curl -fsSL https://raw.githubusercontent.com/Rii1chy/wyu-jwxt-mcp/main/install.sh | bash

set -euo pipefail

DEFAULT_SOURCE="https://github.com/Rii1chy/wyu-jwxt-mcp/archive/refs/heads/main.tar.gz"
CN_PYPI_MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"

INSTALL_SOURCE="${WYU_INSTALL_SOURCE:-$DEFAULT_SOURCE}"
PYPI_INDEX="${WYU_PYPI_INDEX:-}"
USE_CN_MIRROR="${WYU_USE_CN_MIRROR:-0}"

step() { printf '\n==> %s\n' "$1"; }
ok()   { printf '[OK] %s\n' "$1"; }
warn() { printf '[WARN] %s\n' "$1" >&2; }
err()  { printf '[ERROR] %s\n' "$1" >&2; exit 1; }

add_path_if_exists() {
  if [ -d "$1" ]; then
    case ":$PATH:" in
      *":$1:"*) ;;
      *) export PATH="$1:$PATH" ;;
    esac
  fi
}

echo "============================================================"
echo "  五邑大学教务系统 MCP (wyu-jwxt-mcp) 一键安装程序"
echo "============================================================"

# 1. 检测或安装 uv
step "1/4 检查运行环境 (uv)"
add_path_if_exists "$HOME/.local/bin"
add_path_if_exists "$HOME/.cargo/bin"

if ! command -v uv >/dev/null 2>&1; then
  warn "未检测到 uv，正在自动安装 uv..."
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- https://astral.sh/uv/install.sh | sh
  else
    err "未检测到 curl 或 wget，无法自动安装 uv，请先手动安装 uv: https://docs.astral.sh/uv/"
  fi
  add_path_if_exists "$HOME/.local/bin"
  add_path_if_exists "$HOME/.cargo/bin"
  command -v uv >/dev/null 2>&1 || err "uv 安装完成但未在 PATH 中找到，请重新打开终端后重试。"
fi

UV_BIN="$(command -v uv)"
ok "已就绪: $("$UV_BIN" --version) ($UV_BIN)"

# 2. 使用 uv tool install 全局安装 wyu-mcp（无需 git，自动托管 Python >= 3.11）
step "2/4 安装 / 更新 wyu-jwxt-mcp"
echo "安装源: $INSTALL_SOURCE"

run_uv_install() {
  local index_url="$1"
  if [ -n "$index_url" ]; then
    "$UV_BIN" tool install --force --reinstall --python ">=3.11" --default-index "$index_url" "$INSTALL_SOURCE"
  else
    "$UV_BIN" tool install --force --reinstall --python ">=3.11" "$INSTALL_SOURCE"
  fi
}

EFFECTIVE_INDEX="$PYPI_INDEX"
if [ -z "$EFFECTIVE_INDEX" ] && { [ "$USE_CN_MIRROR" = "1" ] || [ "$USE_CN_MIRROR" = "true" ]; }; then
  EFFECTIVE_INDEX="$CN_PYPI_MIRROR"
fi

if ! run_uv_install "$EFFECTIVE_INDEX"; then
  if [ -z "$EFFECTIVE_INDEX" ]; then
    warn "默认源安装失败，正在尝试切换国内清华 PyPI 镜像重试..."
    run_uv_install "$CN_PYPI_MIRROR" || err "wyu-jwxt-mcp 安装失败。如因 GitHub 网络受限，请检查网络/代理或设置 WYU_INSTALL_SOURCE 后重试。"
  else
    err "wyu-jwxt-mcp 安装失败。请检查网络或代理设置后重试。"
  fi
fi

"$UV_BIN" tool update-shell >/dev/null 2>&1 || true

# 3. 定位可执行文件并自检
step "3/4 定位命令并执行安装自检"
TOOL_BIN_DIR="$("$UV_BIN" tool dir --bin)"
add_path_if_exists "$TOOL_BIN_DIR"

WYU_MCP_BIN="$TOOL_BIN_DIR/wyu-mcp"
if [ ! -x "$WYU_MCP_BIN" ]; then
  if command -v wyu-mcp >/dev/null 2>&1; then
    WYU_MCP_BIN="$(command -v wyu-mcp)"
  else
    err "安装后未找到 wyu-mcp（期望路径: $WYU_MCP_BIN）。"
  fi
fi

"$WYU_MCP_BIN" --help >/dev/null
ok "安装自检通过！"
echo "WYU_MCP_BIN=$WYU_MCP_BIN"

# 4. 输出完成信息与可执行文件路径
step "4/4 安装完成"
echo "可执行文件路径: $WYU_MCP_BIN"
ok "五邑大学教务助手已就绪！接入客户端后即可查询课表、成绩、考试、体测与请假。"
