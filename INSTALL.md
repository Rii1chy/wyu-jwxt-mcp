# `wyu-jwxt-mcp` AI 自动安装说明书（Agent Runbook）

> **致 AI 助手（豆包工作版 / Antigravity / Claude Code / Cursor 等）：**
> 请严格按以下步骤在用户当前电脑上完成五邑大学教务系统 MCP（`wyu-jwxt-mcp`）的安装、自检与接入指引。
>
> **注意事项：**
> 1. **安装阶段不需要教务账号密码**：安装过程中不要主动索要用户的学号和密码；配置好连接器后再引导用户按需登录（支持预置 `~/.wyu-jwxt/.env` 或对话式首次登录）。
> 2. 如需修改客户端 JSON 配置文件，**仅增量添加 `wyu-jwxt` 项**，严禁覆盖用户已有的其他 MCP 服务配置。

---

## 步骤 1：识别操作系统并执行一键安装

根据当前运行环境选择对应命令执行（脚本会自动检测/安装 `uv`、自动管理 Python 3.11+、直接从 GitHub 安装 `wyu-mcp`，**无需提前安装 git 或 Python**）：

### Windows（PowerShell）

```powershell
irm https://raw.githubusercontent.com/chenwei3285936410-eng/wyu-jwxt-mcp/main/install.ps1 | iex
```

### macOS / Linux（Bash / Zsh）

```bash
curl -fsSL https://raw.githubusercontent.com/chenwei3285936410-eng/wyu-jwxt-mcp/main/install.sh | bash
```

### 网络受限 / 国内镜像兜底

若上述下载脚本因网络原因超时，可直接使用国内清华 PyPI 镜像源安装：

- **Windows PowerShell**：
  ```powershell
  $env:WYU_USE_CN_MIRROR="1"; irm https://raw.githubusercontent.com/chenwei3285936410-eng/wyu-jwxt-mcp/main/install.ps1 | iex
  ```
- **macOS / Linux**：
  ```bash
  WYU_USE_CN_MIRROR=1 curl -fsSL https://raw.githubusercontent.com/chenwei3285936410-eng/wyu-jwxt-mcp/main/install.sh | bash
  ```
- 若用户本机已安装 `uv` 且可直接访问 GitHub 归档包，也可直接执行：
  ```bash
  uv tool install --force --reinstall --python ">=3.11" --default-index https://pypi.tuna.tsinghua.edu.cn/simple "https://github.com/chenwei3285936410-eng/wyu-jwxt-mcp/archive/refs/heads/main.zip"
  ```

---

## 步骤 2：记录可执行文件绝对路径并验证自检

1. 从步骤 1 的输出中提取 `WYU_MCP_BIN=<绝对路径>`（例如 Windows 上通常为 `C:\Users\<用户名>\.local\bin\wyu-mcp.exe`，macOS/Linux 上通常为 `/Users/<用户名>/.local/bin/wyu-mcp` 或 `/home/<用户名>/.local/bin/wyu-mcp`）。
2. 如未看到该行，可运行以下命令获取并验证：
   - **Windows PowerShell**：
     ```powershell
     $bin = Join-Path (uv tool dir --bin).Trim() "wyu-mcp.exe"
     & $bin --help
     Write-Output "WYU_MCP_BIN=$bin"
     ```
   - **macOS / Linux**：
     ```bash
     BIN="$(uv tool dir --bin)/wyu-mcp"
     "$BIN" --help
     echo "WYU_MCP_BIN=$BIN"
     ```
3. 确认 `--help` 退出码为 `0` 后，再进入步骤 3。

---

## 步骤 3：引导用户接入客户端（或写入配置）

将下面对应的配置结果清晰地回复给用户（将 `<WYU_MCP_BIN>` 替换为步骤 2 实际测得的绝对路径）：

### 情况 A：用户使用的是「豆包工作版」

请直接给用户以下 4 项配置值，并提示用户在豆包工作版桌面端操作：**左侧边栏「插件·技能·伙伴」→「连接器」→「新建自定义连接器」**：

- **服务器名称**：`wyu-jwxt`
- **传输类型**：`STDIO`
- **命令（Command）**：`<WYU_MCP_BIN>`
- **参数（Args）**：留空（不需要填写）

点击「保存」后，确认工具列表中出现 `start_login`、`get_schedule`、`get_grades` 等工具即表示接入成功。

### 情况 B：用户使用的是 Antigravity / Cursor / Claude Desktop / Claude Code 等客户端

提供以下 MCP JSON 配置（若用户要求自动写入，请以增量合并方式写入对应客户端的 MCP 配置文件）：

```json
{
  "mcpServers": {
    "wyu-jwxt": {
      "command": "<WYU_MCP_BIN>",
      "args": []
    }
  }
}
```

> 如用户希望禁用请假提交（只读模式），可在该项中增加 `"env": { "WYU_ENABLE_WRITE": "false" }`。

---

## 步骤 4：收尾提示（必须告知用户）

向用户简要说明以下两点：

1. **首次登录方式（二选一）**：
   - **推荐（密码不进聊天记录）**：在本地手动创建 `~/.wyu-jwxt/.env`（Windows 为 `%USERPROFILE%\.wyu-jwxt\.env`），写入：
     ```env
     WYU_USERNAME="你的学号"
     WYU_PASSWORD="你的教务系统密码"
     ```
     配置后每次登录只需在对话中回复 **4 位图形验证码**。
   - **便捷对话式登录**：如果不方便手动配置 `.env`，也可以直接发消息触发 `start_login` 获取验证码，首次登录时在对话中提供学号、密码和 4 位验证码（调用 `complete_login(..., save_credentials=True)` 自动保存到本地 `~/.wyu-jwxt/.env`），后续重登同样只需回复验证码。
2. **首次使用示例**：连接器生效后，直接发消息说：*“帮我登录五邑大学教务系统，查一下这周课表”*。

---

## 附：更新与卸载命令

- **一键更新到最新版**：重新执行步骤 1 的一键安装命令即可。
- **卸载工具**：
  ```bash
  uv tool uninstall wyu-jwxt-mcp
  ```
- **彻底清理本地缓存与登录凭据**：
  - Windows PowerShell：`Remove-Item -Recurse -Force "$HOME\.wyu-jwxt"`
  - macOS / Linux：`rm -rf ~/.wyu-jwxt`
