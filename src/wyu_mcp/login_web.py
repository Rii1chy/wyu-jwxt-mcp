"""Cross-platform lightweight Web login helper for WYU jxgl.wyu.edu.cn.

Works on headless Linux servers (e.g. remote Muse hosts), macOS, Windows, and
mobile browsers without requiring tkinter or Pillow.
"""

from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from . import get_data_dir, write_private_text
from .client import DEFAULT_BASE_URL, DEFAULT_UA, WyuJwxtClient, WyuJwxtError, validate_base_url


def _render_login_html(
    *,
    token: str,
    default_username: str,
    has_env_password: bool,
) -> str:
    safe_token = html.escape(token, quote=True)
    safe_user = html.escape(default_username, quote=True)
    pwd_placeholder = (
        "已从本地 .env 读取（留空将沿用 .env 中的密码）"
        if has_env_password
        else "请输入教务系统密码"
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>五邑大学教务系统 - 登录同步</title>
  <style>
    :root {{
      --bg: #f1f5f9;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #cbd5e1;
      --primary: #2563eb;
      --primary-hover: #1d4ed8;
      --ok: #15803d;
      --err: #dc2626;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      padding: 16px;
    }}
    .card {{
      width: 100%;
      max-width: 420px;
      background: var(--card);
      border-radius: 14px;
      box-shadow: 0 10px 30px rgba(15, 23, 42, 0.08);
      padding: 24px;
    }}
    h1 {{
      margin: 0 0 6px;
      font-size: 19px;
    }}
    .sub {{
      margin: 0 0 18px;
      font-size: 13px;
      color: var(--muted);
    }}
    .tabs {{
      display: flex;
      gap: 8px;
      margin-bottom: 18px;
    }}
    .tab {{
      flex: 1;
      padding: 8px 10px;
      border: 1px solid var(--border);
      background: #f8fafc;
      border-radius: 8px;
      cursor: pointer;
      font-size: 13px;
      font-weight: 600;
      color: var(--muted);
    }}
    .tab.active {{
      background: var(--primary);
      border-color: var(--primary);
      color: #fff;
    }}
    .field {{
      margin-bottom: 14px;
    }}
    label {{
      display: block;
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 6px;
    }}
    input, textarea {{
      width: 100%;
      padding: 10px 12px;
      border: 1px solid var(--border);
      border-radius: 8px;
      font-size: 14px;
      outline: none;
    }}
    input:focus, textarea:focus {{
      border-color: var(--primary);
    }}
    .cap-row {{
      display: flex;
      align-items: center;
      gap: 10px;
    }}
    .cap-img {{
      height: 44px;
      min-width: 110px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: #f8fafc;
      cursor: pointer;
      object-fit: contain;
    }}
    .btn {{
      width: 100%;
      padding: 11px 14px;
      border: none;
      border-radius: 8px;
      background: var(--primary);
      color: #fff;
      font-size: 15px;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn:hover {{ background: var(--primary-hover); }}
    .btn:disabled {{ opacity: 0.6; cursor: not-allowed; }}
    .btn-ghost {{
      padding: 9px 12px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: #fff;
      color: var(--text);
      font-size: 13px;
      cursor: pointer;
      white-space: nowrap;
    }}
    .status {{
      margin-top: 14px;
      font-size: 13px;
      line-height: 1.5;
      color: var(--muted);
      word-break: break-word;
    }}
    .status.ok {{ color: var(--ok); font-weight: 600; }}
    .status.err {{ color: var(--err); }}
    .hidden {{ display: none; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>五邑大学教务系统登录同步</h1>
    <p class="sub">登录态将直接写入本地会话文件，不会经过大模型对话记录。</p>

    <div class="tabs">
      <button type="button" class="tab active" id="tab-pwd" onclick="switchTab('pwd')">账号密码 + 验证码</button>
      <button type="button" class="tab" id="tab-cookie" onclick="switchTab('cookie')">直接导入 Cookie</button>
    </div>

    <form id="form-pwd" onsubmit="submitPasswordLogin(event)">
      <div class="field">
        <label for="username">学号</label>
        <input id="username" name="username" value="{safe_user}" autocomplete="username" required />
      </div>
      <div class="field">
        <label for="password">教务密码</label>
        <input id="password" name="password" type="password" placeholder="{pwd_placeholder}" autocomplete="current-password" />
      </div>
      <div class="field">
        <label for="verifycode">验证码（点击图片可刷新）</label>
        <div class="cap-row">
          <img id="cap-img" class="cap-img" alt="验证码" onclick="refreshCaptcha()" />
          <input id="verifycode" name="verifycode" maxlength="4" placeholder="4位验证码" autocomplete="off" required />
          <button type="button" class="btn-ghost" onclick="refreshCaptcha()">换一张</button>
        </div>
      </div>
      <button type="submit" class="btn" id="btn-login">登录并同步会话</button>
    </form>

    <form id="form-cookie" class="hidden" onsubmit="submitCookieImport(event)">
      <div class="field">
        <label for="cookie-text">浏览器 Cookie 或 JSESSIONID</label>
        <textarea id="cookie-text" rows="4" placeholder="粘贴 F12 Network 请求头中的 Cookie 或 JSESSIONID 值（适用于触发二次扫码认证时）" required></textarea>
      </div>
      <button type="submit" class="btn" id="btn-cookie">验证并保存 Cookie</button>
    </form>

    <div id="status" class="status">请输入验证码完成登录。</div>
  </div>

  <script>
    const TOKEN = "{safe_token}";

    function setStatus(msg, cls) {{
      const el = document.getElementById("status");
      el.textContent = msg;
      el.className = "status" + (cls ? " " + cls : "");
    }}

    function switchTab(name) {{
      document.getElementById("form-pwd").classList.toggle("hidden", name !== "pwd");
      document.getElementById("form-cookie").classList.toggle("hidden", name !== "cookie");
      document.getElementById("tab-pwd").classList.toggle("active", name === "pwd");
      document.getElementById("tab-cookie").classList.toggle("active", name === "cookie");
    }}

    function refreshCaptcha() {{
      const img = document.getElementById("cap-img");
      img.src = "/captcha?token=" + encodeURIComponent(TOKEN) + "&t=" + Date.now();
      document.getElementById("verifycode").value = "";
      document.getElementById("verifycode").focus();
    }}

    async function submitPasswordLogin(ev) {{
      ev.preventDefault();
      const btn = document.getElementById("btn-login");
      btn.disabled = true;
      setStatus("正在登录并校验会话...", "");
      try {{
        const resp = await fetch("/login?token=" + encodeURIComponent(TOKEN), {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            username: document.getElementById("username").value.trim(),
            password: document.getElementById("password").value,
            verifycode: document.getElementById("verifycode").value.trim(),
          }}),
        }});
        const data = await resp.json();
        if (data.ok) {{
          setStatus(data.message || "登录成功！会话已同步，本页面即将关闭。", "ok");
          return;
        }}
        setStatus(data.error || "登录失败", "err");
        if (data.code === -302) {{
          switchTab("cookie");
        }} else {{
          refreshCaptcha();
        }}
      }} catch (err) {{
        setStatus("请求失败：" + err, "err");
      }} finally {{
        btn.disabled = false;
      }}
    }}

    async function submitCookieImport(ev) {{
      ev.preventDefault();
      const btn = document.getElementById("btn-cookie");
      btn.disabled = true;
      setStatus("正在校验并保存 Cookie...", "");
      try {{
        const resp = await fetch("/cookie?token=" + encodeURIComponent(TOKEN), {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            cookie: document.getElementById("cookie-text").value.trim(),
          }}),
        }});
        const data = await resp.json();
        if (data.ok) {{
          setStatus(data.message || "Cookie 导入成功！本页面即将关闭。", "ok");
          return;
        }}
        setStatus(data.error || "Cookie 校验失败", "err");
      }} catch (err) {{
        setStatus("请求失败：" + err, "err");
      }} finally {{
        btn.disabled = false;
      }}
    }}

    refreshCaptcha();
  </script>
</body>
</html>
"""


def run_web_login(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    data_dir: Path | None = None,
) -> bool:
    """Start a temporary local Web login server and block until login succeeds or interrupted."""
    from .login_cli import encrypt_password, load_dotenv_file

    resolved_data_dir = data_dir or get_data_dir()
    env_file = resolved_data_dir / ".env"
    session_file = resolved_data_dir / ".session.json"

    env_vals = load_dotenv_file(env_file)
    base_url = validate_base_url(
        os.environ.get("WYU_BASE_URL")
        or env_vals.get("WYU_BASE_URL")
        or DEFAULT_BASE_URL
    )
    default_username = (
        os.environ.get("WYU_USERNAME") or env_vals.get("WYU_USERNAME") or ""
    ).strip()
    if default_username == "你的学号":
        default_username = ""

    env_password = (
        os.environ.get("WYU_PASSWORD") or env_vals.get("WYU_PASSWORD") or ""
    ).strip()
    if env_password == "你的密码":
        env_password = ""

    access_token = secrets.token_urlsafe(16)
    http_lock = threading.Lock()
    http_client = httpx.Client(
        base_url=base_url,
        headers={"User-Agent": DEFAULT_UA, "Referer": f"{base_url}/"},
        timeout=20.0,
        follow_redirects=True,
    )
    login_succeeded = threading.Event()
    initialized = False

    def _ensure_home_cookie() -> None:
        nonlocal initialized
        if not initialized:
            http_client.get("/")
            initialized = True

    class LoginHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _check_token(self) -> bool:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            provided = (qs.get("token") or [""])[0]
            if not hmac.compare_digest(provided, access_token):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "访问令牌无效或缺失。"})
                return False
            return True

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(min(length, 65536))
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}

        def _schedule_shutdown(self) -> None:
            login_succeeded.set()
            server = self.server

            def _stop() -> None:
                time.sleep(1.0)
                server.shutdown()

            threading.Thread(target=_stop, daemon=True).start()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not self._check_token():
                return

            if parsed.path in ("/", "/index.html"):
                page = _render_login_html(
                    token=access_token,
                    default_username=default_username,
                    has_env_password=bool(env_password),
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return

            if parsed.path == "/captcha":
                try:
                    with http_lock:
                        _ensure_home_cookie()
                        ts = str(int(time.time() * 1000))
                        resp = http_client.get("/yzm", params={"d": ts})
                        resp.raise_for_status()
                        content_type = resp.headers.get("content-type", "image/jpeg")
                        img_bytes = resp.content
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": f"获取验证码失败：{exc}"})
                    return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(img_bytes)))
                self.end_headers()
                self.wfile.write(img_bytes)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not Found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not self._check_token():
                return

            body = self._read_json_body()

            if parsed.path == "/login":
                username = str(body.get("username") or default_username).strip()
                password = str(body.get("password") or "") or env_password
                verifycode = str(body.get("verifycode") or "").strip()

                if not username or not password:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "学号和密码不能为空。"})
                    return
                if len(verifycode) != 4:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请输入 4 位验证码。"})
                    return

                try:
                    pwd_enc = encrypt_password(password, verifycode)
                    with http_lock:
                        _ensure_home_cookie()
                        resp = http_client.post(
                            "/new/login",
                            data={
                                "account": username,
                                "pwd": pwd_enc,
                                "verifycode": verifycode,
                            },
                        )
                        resp.raise_for_status()
                        result = resp.json()
                        cookies = dict(http_client.cookies.items())
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": f"登录请求失败：{exc}"})
                    return

                code = result.get("code")
                msg = str(result.get("message") or "")
                if code is not None and code >= 0:
                    write_private_text(
                        session_file,
                        json.dumps({"base_url": base_url, "cookies": cookies}, ensure_ascii=False, indent=2),
                    )
                    checker = WyuJwxtClient(session_file=session_file, base_url=base_url)
                    status = checker.check_session()
                    who = (
                        f"{status.get('name', '')} ({status.get('student_id', '')})"
                        if status.get("logged_in")
                        else username
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "message": f"登录成功：{who}，会话已同步至 {session_file}，可关闭此页面。",
                            "status": status,
                        },
                    )
                    print(f"\n登录成功！当前用户：{who}\n会话已同步至：{session_file}")
                    self._schedule_shutdown()
                    return

                if code == -302:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": False,
                            "code": -302,
                            "error": "教务系统触发了二次扫码认证，请先在浏览器登录 https://jxgl.wyu.edu.cn/ 后，切换到“直接导入 Cookie”标签页粘贴导入。",
                        },
                    )
                    return

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": False,
                        "code": code,
                        "error": f"登录未通过：{msg or '验证码或密码错误'} (code={code})",
                    },
                )
                return

            if parsed.path == "/cookie":
                raw_cookie = str(body.get("cookie") or "").strip()
                if not raw_cookie:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Cookie 不能为空。"})
                    return
                try:
                    checker = WyuJwxtClient(session_file=session_file, base_url=base_url)
                    checker.save_cookie_string(raw_cookie)
                    status = checker.check_session()
                except WyuJwxtError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                if not status.get("logged_in"):
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": False, "error": f"Cookie 校验未通过：{status.get('reason', '会话无效')}"},
                    )
                    return

                who = f"{status.get('name', '')} ({status.get('student_id', '')})"
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "message": f"Cookie 导入成功：{who}，会话已同步至 {session_file}，可关闭此页面。",
                        "status": status,
                    },
                )
                print(f"\nCookie 导入成功！当前用户：{who}\n会话已同步至：{session_file}")
                self._schedule_shutdown()
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not Found"})

    server = ThreadingHTTPServer((host, port), LoginHandler)
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{display_host}:{actual_port}/?token={access_token}"

    print("=" * 60)
    print("五邑大学教务系统 - 轻量 Web 登录助手已启动")
    print(f"访问地址：{url}")
    if host == "127.0.0.1":
        print("远程 Linux 提示：若在服务器/容器中运行，请通过 SSH 端口转发或端口映射访问上述地址。")
    print("登录成功后将自动同步会话并退出（按 Ctrl+C 可取消）。")
    print("=" * 60, flush=True)

    has_display = sys.platform in ("win32", "darwin") or bool(
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    if open_browser and has_display:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已取消登录。")
    finally:
        server.server_close()
        http_client.close()

    return login_succeeded.is_set()
