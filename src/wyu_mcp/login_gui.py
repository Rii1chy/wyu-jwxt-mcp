"""Minimal Windows GUI popup for manual CAPTCHA login to WYU jxgl.wyu.edu.cn.

Reads credentials from local .env, displays the CAPTCHA image directly in a
clean popup window for the user to type manually, and writes the resulting
session cookies to .session.json for the MCP server.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import httpx

try:
    import tkinter as tk
    from tkinter import ttk
    from PIL import Image, ImageTk
except ImportError as exc:
    raise SystemExit(
        f"图形弹窗登录器缺少可选依赖（{exc}）。\n"
        "请改用跨平台 Web 登录页：uv run wyu-login --web\n"
        "或安装可选 GUI 依赖：uv sync --extra gui"
    ) from exc

from . import write_private_text
from .client import DEFAULT_BASE_URL, DEFAULT_UA, WyuJwxtClient, validate_base_url
from .login_cli import ENV_FILE, SESSION_FILE, encrypt_password, load_dotenv_file


class WyuLoginWindow:
    def __init__(self) -> None:
        env_vals = load_dotenv_file(ENV_FILE)
        self.base_url = validate_base_url(
            os.environ.get("WYU_BASE_URL")
            or env_vals.get("WYU_BASE_URL")
            or DEFAULT_BASE_URL
        )
        self.username = (
            os.environ.get("WYU_USERNAME") or env_vals.get("WYU_USERNAME") or ""
        ).strip()
        self.password = (
            os.environ.get("WYU_PASSWORD") or env_vals.get("WYU_PASSWORD") or ""
        ).strip()

        self.http = httpx.Client(
            base_url=self.base_url,
            headers={"User-Agent": DEFAULT_UA, "Referer": f"{self.base_url}/"},
            timeout=20.0,
            follow_redirects=True,
        )
        self._photo: ImageTk.PhotoImage | None = None
        self._busy = False

        self.root = tk.Tk()
        self.root.title("五邑大学教务系统 - 验证码登录")
        self.root.resizable(False, False)
        self.root.configure(bg="#f8fafc")
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._center_window(340, 270)
        self._init_session_and_captcha()

    def _center_window(self, width: int, height: int) -> None:
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - width) // 2)
        y = max(0, (sh - height) // 3)
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _build_ui(self) -> None:
        frame = ttk.Frame(self.root, padding=18)
        frame.pack(fill="both", expand=True)

        header = f"当前学号：{self.username}" if self.username and self.username != "你的学号" else "请先在 .env 中填写学号和密码"
        ttk.Label(frame, text=header, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")

        cap_row = ttk.Frame(frame)
        cap_row.pack(fill="x", pady=(12, 8))

        self.cap_label = tk.Label(
            cap_row,
            text="正在加载验证码...",
            bg="#ffffff",
            relief="solid",
            bd=1,
            width=22,
            height=4,
            cursor="hand2",
        )
        self.cap_label.pack(side="left")
        self.cap_label.bind("<Button-1>", lambda _e: self._refresh_captcha())

        self.refresh_btn = ttk.Button(cap_row, text="换一张", command=self._refresh_captcha, width=9)
        self.refresh_btn.pack(side="right", padx=(10, 0))

        input_row = ttk.Frame(frame)
        input_row.pack(fill="x", pady=(6, 8))

        ttk.Label(input_row, text="验证码：", font=("Microsoft YaHei UI", 10)).pack(side="left")
        self.code_var = tk.StringVar()
        self.code_entry = ttk.Entry(
            input_row,
            textvariable=self.code_var,
            font=("Consolas", 13),
            width=12,
        )
        self.code_entry.pack(side="left", padx=(6, 8))
        self.code_entry.bind("<Return>", lambda _e: self._submit())

        self.login_btn = ttk.Button(input_row, text="登录同步", command=self._submit)
        self.login_btn.pack(side="right")

        self.status_label = tk.Label(
            frame,
            text="输入 4 位验证码后按回车即可自动同步 Cookie",
            bg="#f8fafc",
            fg="#475569",
            font=("Microsoft YaHei UI", 9),
            wraplength=300,
            justify="left",
        )
        self.status_label.pack(anchor="w", pady=(6, 0))

    def _set_status(self, text: str, color: str = "#475569") -> None:
        self.status_label.config(text=text, fg=color)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.login_btn.config(state=state)
        self.refresh_btn.config(state=state)

    def _init_session_and_captcha(self) -> None:
        if not self.username or self.username == "你的学号" or not self.password or self.password == "你的密码":
            self._set_status("请先打开 .env 填写学号和密码，再重新打开此窗口。", "#dc2626")
            self._set_busy(True)
            return

        def _worker() -> None:
            try:
                self.http.get("/")
                self._fetch_captcha_sync()
            except Exception as exc:
                self.root.after(0, lambda: self._set_status(f"连接教务系统失败：{exc}", "#dc2626"))

        threading.Thread(target=_worker, daemon=True).start()

    def _fetch_captcha_sync(self) -> None:
        ts = str(int(time.time() * 1000))
        resp = self.http.get("/yzm", params={"d": ts})
        resp.raise_for_status()
        img = Image.open(io.BytesIO(resp.content))
        # Scale up 2x for comfortable reading
        img = img.resize((img.width * 2, img.height * 2), Image.Resampling.LANCZOS)

        def _apply() -> None:
            self._photo = ImageTk.PhotoImage(img)
            self.cap_label.config(image=self._photo, text="", width=img.width, height=img.height)
            self.code_var.set("")
            self.code_entry.focus_set()
            self._set_busy(False)

        self.root.after(0, _apply)

    def _refresh_captcha(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self._set_status("正在刷新验证码...", "#475569")

        def _worker() -> None:
            try:
                self._fetch_captcha_sync()
                self.root.after(0, lambda: self._set_status("已刷新，请输入 4 位验证码后回车", "#475569"))
            except Exception as exc:
                self.root.after(0, lambda: (self._set_busy(False), self._set_status(f"刷新失败：{exc}", "#dc2626")))

        threading.Thread(target=_worker, daemon=True).start()

    def _submit(self) -> None:
        if self._busy:
            return
        code_input = self.code_var.get().strip()
        if len(code_input) != 4:
            self._set_status("请输入 4 位验证码。", "#dc2626")
            self.code_entry.focus_set()
            return

        self._set_busy(True)
        self._set_status("正在登录并同步 Cookie...", "#2563eb")

        def _worker() -> None:
            try:
                pwd_enc = encrypt_password(self.password, code_input)
                resp = self.http.post(
                    "/new/login",
                    data={
                        "account": self.username,
                        "pwd": pwd_enc,
                        "verifycode": code_input,
                    },
                )
                resp.raise_for_status()
                result = resp.json()
                code = result.get("code")
                msg = str(result.get("message") or "")
                if code is not None and code >= 0:
                    cookies = dict(self.http.cookies.items())
                    write_private_text(
                        SESSION_FILE,
                        json.dumps(
                            {"base_url": self.base_url, "cookies": cookies},
                            ensure_ascii=False,
                            indent=2,
                        ),
                    )
                    checker = WyuJwxtClient(session_file=SESSION_FILE, base_url=self.base_url)
                    status = checker.check_session()
                    who = f"{status.get('name', '')} ({status.get('student_id', '')})" if status.get("logged_in") else self.username

                    def _ok() -> None:
                        self._set_status(f"登录成功：{who}，已同步至 MCP！窗口即将关闭...", "#16a34a")
                        self.root.after(900, self._on_close)

                    self.root.after(0, _ok)
                    return

                if code == -302:
                    self.root.after(
                        0,
                        lambda: (
                            self._set_busy(False),
                            self._set_status("触发二次扫码认证，请使用浏览器登录后复制 Cookie。", "#dc2626"),
                        ),
                    )
                    return

                self.root.after(0, lambda: self._set_status(f"登录失败：{msg or '验证码错误'}，正在刷新...", "#dc2626"))
                self._fetch_captcha_sync()
            except Exception as exc:
                self.root.after(
                    0,
                    lambda: (self._set_busy(False), self._set_status(f"请求出错：{exc}", "#dc2626")),
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _on_close(self) -> None:
        try:
            self.http.close()
        except Exception:
            pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    app = WyuLoginWindow()
    app.run()


if __name__ == "__main__":
    main()
