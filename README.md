# 五邑大学教务系统 MCP Server (`wyu-jwxt-mcp`)

> **⚠️ 首次登录安全提示（必读）**
> 本服务统一采用两步对话式验证码登录（`start_login` → `complete_login`）。如果你在首次登录时直接把教务密码发到聊天框里，**密码会留存在聊天记录与模型上下文中**。
> **强烈建议**：首次使用前优先通过**环境变量**（`WYU_USERNAME` / `WYU_PASSWORD`）或手动在 `~/.wyu-jwxt/.env`（权限 `0600`）中预置学号密码；仅在不方便配置环境时才通过对话传入作为兜底。凭据保存后，后续重登只需在对话中回复 **4 位图形验证码**，密码不再经过聊天。

面向 **豆包工作版**、**Antigravity**、**Muse** 及其他标准 MCP 客户端的五邑大学教务管理系统（`https://jxgl.wyu.edu.cn/`）MCP 服务，支持**课表 / 课程成绩 / 体测成绩 / 考试安排 / 学籍卡片 / 请假记录 / 培养方案与毕业学分进度 / 教务公告 / 官方校历查询**、**会话保活**，以及**请假冲突预览与请假增删改**功能。

---

## 功能一览

### 默认开启（只读查询与会话管理）
- `start_login` — 发起两步对话式登录：向教务系统申请临时会话（3 分钟有效）并拉取 4 位图形验证码图片（同时返回 `structuredContent`、`ImageContent` 与本地临时图片路径）；遇到教务服务器瞬时断连时自动重试最多 2 次，重新发起或登录成功后自动清理旧验证码文件
- `complete_login` — 提交 4 位验证码完成登录；若已配置环境变量或 `~/.wyu-jwxt/.env`，仅传 `login_id` 与 `verify_code` 即可完成登录
- `check_login_status` — 检查当前登录态是否有效、当前学生信息、会话活跃时长与空闲过期预警
- `keep_session_alive` — 轻量心跳保活：向教务系统发送一次欢迎页校验以刷新服务端会话活跃时间
- `clear_session` — 清除本地登录态 Cookie（退出登录，可选同时清缓存或清除 `.env` 凭据）
- `get_schedule` — 查询指定学年学期（及可选周次）的个人课表，自动附带**学期起始日（第 1 周周一）、当前第几周、每节课具体日期**，并自动检测**时间冲突课程**
- `get_grades` — 查询指定学期或全部学期成绩，自动汇总总学分、百分制数字成绩加权均分，并在实时刷新时返回**相对上次缓存的新增/变动成绩（`changes`）**
- `get_fitness_scores` — 查询历年**体质健康测试成绩**（总分、等级、BMI、肺活量、50 米、立定跳远、坐位体前屈、耐力跑、力量项等），**严格过滤身份证号、手机号、家庭住址等隐私字段**
- `get_exams` — 查询指定学期的考试时间与考场安排，自动计算**距今倒计时天数（`days_until`）与状态（`upcoming` / `today` / `finished`）**
- `get_student_info` — 查询学籍卡片信息（**默认脱敏且本地缓存仅保存脱敏版本**）
- `get_leave_applications` — 查询历史请假申请列表与审核状态，支持 `page_size < 10` 精确虚拟分页，并附带**待审核条数与各状态计数汇总（`summary`，自动标注 `scope` 与是否仅统计当前页）**
- `preview_leave_impact` — **请假前自动冲突预览**：对照个人课表与已有请假记录，列出该时间段会错过的课程及任课教师（按教师分组），方便核对冲突并直接生成发给任课老师的请假说明
- `get_graduation_progress` — **培养方案与毕业学分进度核查**：查询官方毕业学分达标规则（要求/已修/还差学分）、按课程大类汇总的已修学分，以及未通过与未修必修课清单（可选返回全部培养方案课程明细）
- `get_notices` — **教务系统通知公告**：查询教务系统站内公告列表（支持关键词筛选与分页）或按 `notice_id` 拉取单条公告正文
- `get_school_calendar` — **官方教学校历**：获取指定学期或当前学期的官方校历（开学第一周周一、当前周次、各教学周起止日期及官方备注），并自动同步学期起始日到本地缓存反哺课表与请假日期计算
- `search_leave_teachers` — 查询带队教师代码（申请“竞训”请假时使用）
- `clear_cache` — 清空本地 SQLite 缓存

### 写操作（默认开启）
- `apply_leave` — 提交学生请假申请（支持事假 / 病假 / 竞训及证明附件上传，内置防重复提交校验与超时自动核对）。
- `update_leave` — 修改未审核或退回状态的学生请假申请（支持增量更新，未传字段自动保留原值；拦截已审核通过/审核中的申请，支持超时自动回查对账）。
- `delete_leave` — 撤销/删除未审核或退回状态的学生请假申请（删除前校验申请存在且处于可删除状态，拦截已审核通过的申请；删除后自动清缓存并回查列表确认，支持超时自动对账）。
  - 以上写操作工具**默认开启**；如需只读模式，可在环境变量中设置 `WYU_ENABLE_WRITE=false` 关闭注册。

---

## 一键安装

无需手动安装 Python 或 Git，提供三种方式按需选择：

### 方式 1：发给豆包工作版 / AI 助手“一句话自动安装”（推荐）

将下面这段指令直接复制发给 **豆包工作版**、**Antigravity**、**Claude Code** 或 **Cursor**，AI 会自动读取 [`INSTALL.md`](./INSTALL.md) 完成安装、介绍主要功能并引导你登录：

```text
请帮我安装五邑大学教务系统助手（wyu-jwxt-mcp）：
读取 https://raw.githubusercontent.com/Rii1chy/wyu-jwxt-mcp/main/INSTALL.md 并严格按其中步骤与回复规范完成安装，安装好后用通俗简洁的语言介绍一下功能并引导我登录。
```

### 方式 2：终端一行命令一键安装

自动检测/安装 `uv`、托管 Python `>= 3.11`、全局安装 `wyu-mcp` 并自动打印客户端配置：

- **Windows（PowerShell）**：
  ```powershell
  irm https://raw.githubusercontent.com/Rii1chy/wyu-jwxt-mcp/main/install.ps1 | iex
  ```
- **macOS / Linux**：
  ```bash
  curl -fsSL https://raw.githubusercontent.com/Rii1chy/wyu-jwxt-mcp/main/install.sh | bash
  ```

> **国内网络提示**：脚本在默认源失败时会自动切换清华 PyPI 镜像重试；也可主动指定 `WYU_USE_CN_MIRROR=1`（Windows：`$env:WYU_USE_CN_MIRROR="1"; ...`）加速依赖下载。更新到最新版只需重新运行同一条命令即可。

### 方式 3：开发者源码安装

依赖 Python `>= 3.11`，推荐使用 `uv`：

```bash
# 克隆或进入项目目录后安装依赖（Linux / macOS / Windows 通用，无需任何图形库）
uv sync
```

---

## 登录与会话管理

所有运行时数据默认保存在用户主目录下的 **`~/.wyu-jwxt/`**（可通过环境变量 `WYU_DATA_DIR` 自定义），不会与代码目录混在一起。

### 推荐做法：提前配置学号密码，全程只发验证码

在 MCP 客户端的环境变量或 `~/.wyu-jwxt/.env` 中预先写入：

```env
WYU_USERNAME="你的学号"
WYU_PASSWORD="你的教务系统密码"
```

> Linux / macOS 建议执行 `chmod 600 ~/.wyu-jwxt/.env`。

配置完成后，无论是首次登录还是后续过期重登：
1. 让 AI 调用 `start_login` 获取 4 位图形验证码图片。
2. 在对话中**只回复 4 位验证码**，AI 调用 `complete_login(login_id=..., verify_code=...)` 即可完成登录。

### 兜底做法：首次登录在对话中传入并保存

如果暂时不方便手动配置环境变量或 `.env`：
1. 让 AI 调用 `start_login` 获取验证码图片。
2. 首次登录时提供学号、密码和 4 位验证码，让 AI 调用 `complete_login(..., save_credentials=True)`，服务端会自动以 `0600` 权限写入 `~/.wyu-jwxt/.env`。
3. 后续会话过期重登时，只需回复 4 位验证码即可，无需再发送密码。

> 如不再希望磁盘保存凭据，可随时调用 `clear_session(also_clear_saved_credentials=True)` 清除 `~/.wyu-jwxt/.env` 中的账号密码。

### 关于会话有效期与二次扫码认证
- **过期预期与保活**：五邑大学教务系统的 `JSESSIONID` 通常在**不活跃数十分钟至数小时**后由学校服务端自动失效。可调用 `check_login_status` 查看会话空闲时长与预警，或调用 `keep_session_alive` 刷新活跃时间；即使会话过期，已缓存的课表/成绩/考试等数据仍会自动降级返回历史缓存并给出提示。
- **二次扫码认证（`code=-302`）**：若异地 IP 或长期未登录触发教务系统风控，登录会返回 `code=-302`；请先在常用网络环境的浏览器中登录 `https://jxgl.wyu.edu.cn/` 完成安全验证后，再重新调用 `start_login`。

---

## 接入 MCP 客户端

### 1. 豆包工作版（本地 `STDIO` 连接器）

1. 先通过上方**一键安装**完成安装，记下脚本输出的 `WYU_MCP_BIN` 绝对路径（例如 Windows 为 `C:\Users\<用户名>\.local\bin\wyu-mcp.exe`，macOS 为 `/Users/<用户名>/.local/bin/wyu-mcp`）。
2. 打开豆包工作版桌面端，进入左侧 **「插件·技能·伙伴」→「连接器」→「新建自定义连接器」**：
   - **服务器名称**：`wyu-jwxt`
   - **传输类型**：`STDIO`
   - **命令（Command）**：填入上面输出的 `WYU_MCP_BIN` 绝对路径
   - **参数（Args）**：留空
3. 点击 **「保存」**，看到 `start_login`、`get_schedule`、`get_grades` 等工具即接入成功。

### 2. 本地客户端（Antigravity / Claude Desktop / Cursor 等 `stdio` 模式）

**使用一键安装后**（推荐，直接填写安装脚本输出的绝对路径或 `wyu-mcp`）：

```json
{
  "mcpServers": {
    "wyu-jwxt": {
      "command": "wyu-mcp",
      "args": []
    }
  }
}
```

**如果是源码克隆开发运行**（将 `/path/to/college_system` 替换为你本机的实际项目路径）：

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

### 3. 远程接入（如手机端 Muse / 远程 Linux 服务器 `streamable-http` 模式）

HTTP 模式支持 Bearer Token 鉴权（环境变量 `WYU_HTTP_TOKEN`）。**默认仅绑定 `127.0.0.1`；如果绑定非本地地址（如 `0.0.0.0`）且未设置 `WYU_HTTP_TOKEN`，服务将直接拒绝启动。**

```bash
export WYU_HTTP_TOKEN="请替换为一串高强度随机密钥"
# 如需只读模式（禁用远程提交请假）可关闭：
# export WYU_ENABLE_WRITE="false"

uv run wyu-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

在远程 MCP 客户端中配置服务地址（例如配合隧道后的 `https://your-domain/mcp`）并在请求头中携带：
```text
Authorization: Bearer <你的 WYU_HTTP_TOKEN>
```

---

## 常用环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `WYU_USERNAME` / `WYU_PASSWORD` | 空 | 预置教务系统学号/密码（推荐，避免首次登录密码进入聊天记录） |
| `WYU_DATA_DIR` | `~/.wyu-jwxt` | 本地会话、缓存与 `.env` 数据目录 |
| `WYU_ENABLE_WRITE` | `true` | 默认注册写操作工具（`apply_leave`、`delete_leave`）；设为 `false` 可切换为只读模式 |
| `WYU_ALLOW_SENSITIVE_INFO` | `false` | 设为 `true` 才允许 `get_student_info(include_sensitive=True)` 实时返回未脱敏字段 |
| `WYU_TRUST_ENV` | `true` | 是否继承系统代理环境变量；启用时会自动清洗 `NO_PROXY` 中带方括号的 IPv6 条目（如 `[::1]`）并保留 `HTTP_PROXY`/`HTTPS_PROXY`；设为 `false` 可强制直连 |
| `WYU_TERM_START_DATE` | 自动探测 | 可选覆盖学期第 1 周周一日期，支持单学期格式 `2026-08-31` 或多学期映射 `202601=2026-08-31,202602=2027-03-01` |
| `WYU_HTTP_TOKEN` | 空 | `streamable-http` 模式下的 Bearer Token（绑定非本地地址时必填） |

---

## 接口约定与安全说明

- **统一结构化返回与错误标记**：所有查询/操作工具均返回标准 MCP `CallToolResult`（包含 `content` 与 `structuredContent`），业务错误（参数非法、会话过期、登录失败、权限拒绝、网络请求异常等）统一设置 `isError=true`，便于 MCP 客户端准确识别失败状态。
- **域名白名单锁定**：客户端仅允许向 `https://jxgl.wyu.edu.cn` 发送请求，拒绝非 HTTPS 或其他域名，防止 Cookie 泄露。
- **代理与瞬断容错**：默认清洗异常 IPv6 `NO_PROXY` 条目并保留有效代理设置；`start_login` 遇到瞬时断连自动重试 2 次，只读查询遇到断连自动重试 1 次（写操作 `apply_leave` 与验证码提交不自动盲重试）。
- **敏感信息脱敏与严格过滤**：`get_student_info` 落盘缓存前强制脱敏；`get_fitness_scores` 通过字段白名单彻底过滤身份证号、手机号、住址等隐私字段；Linux/macOS 下 `~/.wyu-jwxt` 目录权限自动收紧为 `700`，敏感文件权限为 `600`。
- **成绩均分统计口径**：`get_grades` 返回的 `weighted_average_score` 仅统计百分制数字成绩课程，等级制/通过制课程会被排除并在 `summary.calculation_note` 中明确标注。

---

## 卸载与彻底清理数据

1. 在你的 MCP 客户端（如豆包工作版连接器或 JSON 配置）中移除 `wyu-jwxt` 条目并重启客户端。
2. 如通过一键安装脚本安装，执行 `uv tool uninstall wyu-jwxt-mcp` 卸载全局命令；如通过源码安装，直接删除项目源码目录。
3. 删除本地运行时数据目录（包含 `.session.json`、`.cache.db` 和可选的 `.env`）：
   - **Linux / macOS**：`rm -rf ~/.wyu-jwxt`
   - **Windows PowerShell**：`Remove-Item -Recurse -Force "$HOME\.wyu-jwxt"`
