# 五邑大学教务系统 MCP Server (`wyu-jwxt-mcp`)

面向 **Antigravity**（及未来可扩展至手机端 Muse）的五邑大学教务管理系统（`https://jxgl.wyu.edu.cn/`）只读 MCP 服务。

## 特性

- **安全免密**：不保存教务密码，不破解验证码；直接使用你在浏览器登录后的 `Cookie` / `JSESSIONID`。
- **只读工具**：
  - `set_session_cookie` — 导入并校验浏览器登录态 Cookie
  - `check_login_status` — 检查当前会话是否有效及登录学生信息
  - `get_schedule` — 查询指定学年学期（及可选周次）的个人课表
  - `get_grades` — 查询指定学期或全部学期成绩，自动汇总总学分与加权均分
  - `get_exams` — 查询指定学期的考试时间与考场安排
  - `get_student_info` — 查询学籍卡片信息（默认对身份证号、手机号、住址脱敏）
  - `clear_cache` — 清空本地缓存
- **本地 SQLite 缓存**：自动缓存查询结果（默认 3–24 小时），减少重复请求，且登录态过期时可自动降级查看历史缓存。
- **双传输模式**：默认 `stdio` 供 Antigravity 本地直连；也支持 `--transport streamable-http` 供远程 Agent（如手机端 Muse）接入。

---

## 使用步骤

### 1. 获取教务系统 Cookie

1. 在浏览器打开并正常登录 [https://jxgl.wyu.edu.cn/](https://jxgl.wyu.edu.cn/)。
2. 按 `F12` 打开开发者工具 → 切到 **Network（网络）** 面板 → 刷新页面。
3. 点击任意发往 `jxgl.wyu.edu.cn` 的请求（例如 `welcome.page`），在 **Request Headers** 中复制 `Cookie` 整行的值（或者只复制 `JSESSIONID=...` 的值）。

### 2. 在 Antigravity 中直接使用

本服务已注册在 `~/.gemini/config/mcp_config.json` 中（server 名称：`wyu-jwxt`）。

重载/重启 Antigravity 后，直接在对话中说：
> “帮我导入五邑大学教务系统 Cookie：`JSESSIONID=xxxx...`”

导入成功后即可直接提问，例如：
- “帮我查一下 2026-2027 第一学期第 15 周的课表”
- “查一下我全部学期的成绩和加权均分”
- “这学期有哪些考试安排？”

### 3. 手动启动（调试或未来接手机端 Muse）

```powershell
# 本地 stdio 模式（Antigravity 默认调用方式）
uv run wyu-mcp

# 远程 Streamable HTTP 模式（未来配合 Cloudflare Tunnel 接手机端 Muse）
uv run wyu-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```
