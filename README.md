# 五邑大学教务系统 MCP Server (`wyu-jwxt-mcp`)

面向 **Antigravity**、**Muse** 及其他标准 MCP 客户端的五邑大学教务管理系统（`https://jxgl.wyu.edu.cn/`）MCP 服务，支持**课表/成绩/考试/学籍/请假记录查询**，以及**可选的请假申请提交**功能。

## 功能一览

### 默认开启（只读查询与会话管理）
- `start_login` — 发起两步对话式登录：向教务系统申请临时会话（3 分钟有效）并返回 4 位图形验证码图片（支持 `ImageContent` + 本地临时图片路径双兜底），适合 Muse 等云端主机直接在对话中登录
- `complete_login` — 提交 4 位验证码完成两步登录；首次可传入学号/密码并设置 `save_credentials=true` 保存到 `~/.wyu-jwxt/.env`（权限 `0600`），后续重登只需回复 4 位验证码
- `check_login_status` — 检查当前登录态是否有效及当前学生信息
- `import_session_cookie_file` — 从本地文件导入浏览器 Cookie（避免 Cookie 留在聊天记录中）
- `set_session_cookie` — 直接传入浏览器 Cookie / `JSESSIONID`（兜底方式，注意留痕风险）
- `clear_session` — 清除本地登录态 Cookie（退出登录，可选同时清缓存或清除 `.env` 凭据）
- `get_schedule` — 查询指定学年学期（及可选周次）的个人课表
- `get_grades` — 查询指定学期或全部学期成绩，自动汇总总学分、数字成绩加权均分，并注明已排除的等级制课程数
- `get_exams` — 查询指定学期的考试时间与考场安排
- `get_student_info` — 查询学籍卡片信息（**默认脱敏且本地缓存仅保存脱敏版本**）
- `get_leave_applications` — 查询历史请假申请列表与审核状态
- `search_leave_teachers` — 查询带队教师代码（申请“竞训”请假时使用）
- `clear_cache` — 清空本地 SQLite 缓存

### 可选开启（写操作）
- `apply_leave` — 提交学生请假申请（支持事假/病假/竞训及证明附件上传，内置防重复提交校验与超时自动核对）。
  - **默认关闭**，需要在环境变量中显式设置 `WYU_ENABLE_WRITE=true` 才会向 MCP 客户端注册此工具。

---

## 安装

依赖 Python `>= 3.11`，推荐使用 `uv`：

```bash
# 克隆或进入项目目录后安装核心依赖（Linux / macOS / Windows 通用，无需图形库）
uv sync

# 仅在 Windows/桌面环境需要使用 Tkinter 弹窗登录器时，才需安装可选 gui 依赖
uv sync --extra gui
```

---

## 登录与会话同步

所有运行时数据默认保存在用户主目录下的 **`~/.wyu-jwxt/`**（可通过环境变量 `WYU_DATA_DIR` 自定义），不会与代码目录混在一起。

### 方式一：MCP 对话式两步验证码登录（推荐，Muse 等云端主机直接可用）

在 Muse 等隔离云端主机上，本地监听的 Web 页面无法被外部浏览器打开，可直接在对话中完成两步登录：

1. **首次登录**：
   - 让 AI 调用 `start_login`，服务端会向教务系统申请 3 分钟有效的临时会话并把 **4 位图形验证码图片** 返回到对话中。
   - 在对话中提供学号、密码和 4 位验证码，让 AI 调用 `complete_login(login_id=..., verify_code=..., username=..., password=..., save_credentials=True)`（或提前在 Muse 环境变量中配置 `WYU_USERNAME` / `WYU_PASSWORD`，连首次都无需在对话中发送密码）。
   - 登录成功后，账号密码会以 `0600` 权限保存到 `~/.wyu-jwxt/.env`，临时验证码图片与临时会话会自动清理。
2. **后续会话过期重登**：
   - 只需让 AI 调用 `start_login` 获取新验证码图，你在对话框里**只回复 4 位验证码**即可完成重登，学号密码不再经过对话。

### 方式二：跨平台轻量 Web 登录页（适合本机桌面或支持 SSH 端口转发的服务器）

```bash
uv run wyu-login
# 或显式指定地址和端口（例如远程 Linux 配合 SSH 端口转发）
uv run wyu-login --web --host 127.0.0.1 --port 8765 --no-browser
```

- 启动后会打印一个带一次性随机 Token 的登录链接（如 `http://127.0.0.1:8765/?token=...`）。
- 在本地或手机浏览器打开后，可输入学号、密码和 4 位图形验证码完成登录，或直接切到**“直接导入 Cookie”**标签页粘贴浏览器 Cookie。
- 不依赖 `tkinter` / `Pillow` / 桌面环境，但在 Muse 等无端口映射的云端沙箱中无法从外部打开，请改用方式一或方式三。

> **关于 `.env` 快捷凭据**：`~/.wyu-jwxt/.env` 中的 `WYU_USERNAME` 和 `WYU_PASSWORD` 本质上属于宿主磁盘上的明文存储（Linux/macOS 自动设为 `0600` 权限）。如不希望在磁盘保存密码，可使用环境变量注入，或随时调用 `clear_session(also_clear_saved_credentials=True)` 清除。

### 方式三：从本地文件导入浏览器 Cookie（无聊天留痕）

1. 在浏览器登录 [https://jxgl.wyu.edu.cn/](https://jxgl.wyu.edu.cn/)。
2. 按 `F12` 打开开发者工具 → **Network（网络）** → 刷新页面 → 复制任意同域请求头中的 `Cookie`（或 `JSESSIONID=...`）保存到临时文本文件（例如 `~/.wyu-jwxt/cookie.txt`）。
3. 通过命令行或 MCP 工具导入（导入后可自动删除临时文件）：
   ```bash
   uv run wyu-login --cookie-file ~/.wyu-jwxt/cookie.txt --delete-after
   ```
   或在对话中调用 `import_session_cookie_file` 工具传入文件路径。

> **安全提醒**：`set_session_cookie` 仍作为兜底保留，但直接在聊天框粘贴 Cookie 会留存在对话历史和大模型上下文中，请优先使用上述两种方式。

### 关于 Cookie 有效期与二次扫码认证
- **过期预期**：五邑大学教务系统的 `JSESSIONID` 通常在**不活跃数十分钟至数小时**后由学校服务端自动失效（具体时长取决于教务系统会话策略）。登录态过期后，已缓存的课表/成绩仍会自动降级返回历史缓存并给出提醒，需要实时查询时重新运行 `wyu-login` 即可。
- **二次扫码认证（`code=-302`）**：若异地登录或长期未登录触发教务系统二次扫码认证，脚本登录会提示 `code=-302`；此时请直接在浏览器完成扫码登录，再复制浏览器 Cookie 到 Web 登录页的“直接导入 Cookie”标签页或 `--cookie-file` 导入。

---

## 接入 MCP 客户端

### 1. 本地客户端（Antigravity / Claude Desktop / Cursor 等 `stdio` 模式）

在客户端的 MCP 配置文件中加入以下条目（将 `/path/to/college_system` 替换为你本机的实际项目路径）：

```json
{
  "mcpServers": {
    "wyu-jwxt": {
      "command": "uv",
      "args": ["--directory", "/path/to/college_system", "run", "wyu-mcp"],
      "env": {
        "WYU_ENABLE_WRITE": "false"
      }
    }
  }
}
```

- 如需启用请假提交功能，将 `WYU_ENABLE_WRITE` 改为 `"true"`。
- 如确需允许 `get_student_info(include_sensitive=True)` 实时返回未脱敏身份证/手机号/住址，可额外设置 `"WYU_ALLOW_SENSITIVE_INFO": "true"`（默认禁用，且未脱敏信息永不写入本地缓存）。

### 2. 远程接入（如手机端 Muse / 远程 Linux 服务器 `streamable-http` 模式）

HTTP 模式支持 Bearer Token 鉴权（环境变量 `WYU_HTTP_TOKEN`）。**默认仅绑定 `127.0.0.1`；如果绑定非本地地址（如 `0.0.0.0`）且未设置 `WYU_HTTP_TOKEN`，服务将直接拒绝启动。**

```bash
export WYU_HTTP_TOKEN="请替换为一串高强度随机密钥"
# 如需允许远程提交请假再开启：
# export WYU_ENABLE_WRITE="true"

uv run wyu-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

在远程 MCP 客户端中配置服务地址（例如配合隧道后的 `https://your-domain/mcp`）并在请求头中携带：
```text
Authorization: Bearer <你的 WYU_HTTP_TOKEN>
```

---

## 安全与隐私说明

- **域名白名单锁定**：客户端仅允许向 `https://jxgl.wyu.edu.cn` 发送请求，拒绝非 HTTPS 或其他域名，防止 Cookie 被导向第三方服务器。
- **云端代理环境兼容**：HTTP 客户端默认关闭环境代理自动解析（`trust_env=False`），避免部分云端容器 `NO_PROXY` 含方括号 IPv6 条目导致 `httpx` 初始化崩溃；如需通过系统代理访问，可设置 `WYU_TRUST_ENV=true`（遇到异常代理配置时仍会自动安全回退）。
- **敏感信息脱敏落地**：学籍信息在写入本地 `.cache.db` 前已完成脱敏；Linux/macOS 下 `~/.wyu-jwxt` 目录权限自动收紧为 `700`，会话和缓存文件权限收紧为 `600`。
- **成绩均分统计口径**：`get_grades` 返回的 `weighted_average_score` 仅统计百分制数字成绩课程，等级制/通过制课程会被排除并在 `summary.calculation_note` 与 `summary.excluded_non_numeric_courses` 中明确标注。

---

## 卸载与彻底清理数据

1. 在你的 MCP 客户端配置中移除 `wyu-jwxt` 条目并重启客户端。
2. 删除本地运行时数据目录（包含 `.session.json`、`.cache.db` 和可选的 `.env`）：
   - **Linux / macOS**：`rm -rf ~/.wyu-jwxt`
   - **Windows PowerShell**：`Remove-Item -Recurse -Force "$HOME\.wyu-jwxt"`
3. 删除项目源码目录即可彻底清理。
