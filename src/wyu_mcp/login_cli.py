"""Interactive local login helper for Wuyi University (jxgl.wyu.edu.cn).

Defaults to launching a lightweight cross-platform Web login page (`--web`)
that works on headless Linux servers (e.g. Muse remote hosts), macOS, and
Windows without requiring tkinter or Pillow. Also supports pure terminal mode
(`--cli`) and direct cookie-file import (`--cookie-file`).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import get_data_dir, write_private_text
from .client import DEFAULT_BASE_URL, DEFAULT_UA, WyuJwxtClient, WyuJwxtError, validate_base_url

DATA_DIR = get_data_dir()
ENV_FILE = DATA_DIR / ".env"
SESSION_FILE = DATA_DIR / ".session.json"
CAPTCHA_FILE = DATA_DIR / ".captcha.jpg"


def load_dotenv_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def encrypt_password(password: str, verifycode: str) -> str:
    """Encrypt password using WYU login page algorithm (AES-128-ECB + PKCS7 -> hex)."""
    if len(verifycode) != 4:
        raise ValueError(f"验证码应为 4 位，实际收到 {len(verifycode)} 位")
    key = (verifycode * 4).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(password.encode("utf-8")) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return encrypted.hex()


def open_image(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            os.system(f'open "{path}"')
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            os.system(f'xdg-open "{path}"')
    except Exception:
        pass


def _run_cli_login() -> None:
    data_dir = get_data_dir()
    env_file = data_dir / ".env"
    session_file = data_dir / ".session.json"
    captcha_file = data_dir / ".captcha.jpg"

    env_vals = load_dotenv_file(env_file)
    base_url = validate_base_url(
        os.environ.get("WYU_BASE_URL")
        or env_vals.get("WYU_BASE_URL")
        or DEFAULT_BASE_URL
    )

    username = (os.environ.get("WYU_USERNAME") or env_vals.get("WYU_USERNAME") or "").strip()
    password = (os.environ.get("WYU_PASSWORD") or env_vals.get("WYU_PASSWORD") or "").strip()

    if not username or username == "你的学号":
        username = input("请输入学号: ").strip()
    else:
        print(f"已从本机 .env 读取学号: {username}")

    if not password or password == "你的密码":
        password = getpass.getpass("请输入教务密码（输入时不显示）: ").strip()
    else:
        print("已从本机 .env 读取密码: ********")

    if not username or not password:
        print("错误：学号或密码为空，已退出。")
        sys.exit(1)

    try:
        with httpx.Client(
            base_url=base_url,
            headers={"User-Agent": DEFAULT_UA, "Referer": f"{base_url}/"},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            print(f"正在连接 {base_url} ...")
            client.get("/")

            while True:
                ts = str(int(time.time() * 1000))
                cap_resp = client.get("/yzm", params={"d": ts})
                cap_resp.raise_for_status()
                captcha_file.write_bytes(cap_resp.content)
                print(f"\n验证码图片已保存到: {captcha_file}")
                print("请查看验证码图片后在下方输入 4 位验证码（输入 r 刷新，输入 q 退出）...")
                open_image(captcha_file)

                code_input = input("请输入验证码: ").strip()
                if code_input.lower() == "q":
                    print("已取消登录。")
                    return
                if code_input.lower() == "r" or not code_input:
                    continue
                if len(code_input) != 4:
                    print("提示：验证码通常是 4 位字符，请重新输入（输入 r 刷新图片）。")
                    continue

                pwd_enc = encrypt_password(password, code_input)
                login_resp = client.post(
                    "/new/login",
                    data={
                        "account": username,
                        "pwd": pwd_enc,
                        "verifycode": code_input,
                    },
                )
                login_resp.raise_for_status()
                try:
                    result = login_resp.json()
                except ValueError:
                    print(f"登录响应异常（非 JSON）: {login_resp.text[:200]}")
                    return

                code = result.get("code")
                msg = result.get("message", "")
                if code is not None and code >= 0:
                    cookies = dict(client.cookies.items())
                    write_private_text(
                        session_file,
                        json.dumps(
                            {"base_url": base_url, "cookies": cookies},
                            ensure_ascii=False,
                            indent=2,
                        ),
                    )
                    checker = WyuJwxtClient(session_file=session_file, base_url=base_url)
                    status = checker.check_session()
                    if status.get("logged_in"):
                        print(
                            f"\n登录成功！当前用户: {status.get('name')} ({status.get('student_id')})"
                        )
                    else:
                        print("\n登录成功！Cookie 已写入本地会话文件。")
                    print(f"会话已同步至: {session_file}")
                    return

                if code == -302:
                    print(
                        "提示：教务系统触发了二次扫码认证，请先在浏览器登录 https://jxgl.wyu.edu.cn/ "
                        "后使用 wyu-login --web（选择导入 Cookie）或 wyu-login --cookie-file 导入。"
                    )
                    return

                print(f"登录未通过：{msg or '未知错误'} (code={code})")
                if "密码" in msg or "账号" in msg or "用户" in msg:
                    print("请检查学号和密码是否正确。")
                    return
                print("正在自动获取新的验证码图片重试...")
    finally:
        if captcha_file.exists():
            try:
                captcha_file.unlink()
            except OSError:
                pass


def _run_cookie_file_import(file_path: Path, delete_after: bool) -> None:
    data_dir = get_data_dir()
    session_file = data_dir / ".session.json"
    base_url = validate_base_url(os.environ.get("WYU_BASE_URL") or DEFAULT_BASE_URL)
    client = WyuJwxtClient(session_file=session_file, base_url=base_url)
    try:
        client.import_cookie_file(file_path.expanduser(), delete_after=delete_after)
    except WyuJwxtError as exc:
        print(f"导入失败：{exc}", file=sys.stderr)
        sys.exit(1)

    status = client.check_session()
    if status.get("logged_in"):
        print(f"Cookie 导入成功！当前用户：{status.get('name')} ({status.get('student_id')})")
        print(f"会话已同步至：{session_file}")
    else:
        print(f"Cookie 已保存，但校验未通过：{status.get('reason')}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="五邑大学教务系统登录助手（默认启动跨平台轻量 Web 登录页）"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--web",
        action="store_true",
        help="启动跨平台轻量 Web 登录页（默认模式，兼容远程 Linux / macOS / Windows）",
    )
    mode_group.add_argument(
        "--cli",
        action="store_true",
        help="使用纯终端交互登录模式",
    )
    mode_group.add_argument(
        "--cookie-file",
        type=Path,
        help="直接从本地文件导入浏览器 Cookie 并校验",
    )
    parser.add_argument(
        "--delete-after",
        action="store_true",
        help="配合 --cookie-file 使用：导入后自动删除源 Cookie 文件",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Web 登录页监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="Web 登录页监听端口（默认 8765）")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Web 登录页启动时不自动打开本机浏览器",
    )
    args = parser.parse_args()

    if args.cookie_file is not None:
        _run_cookie_file_import(args.cookie_file, delete_after=args.delete_after)
        return

    if args.cli:
        _run_cli_login()
        return

    from .login_web import run_web_login

    run_web_login(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    main()
