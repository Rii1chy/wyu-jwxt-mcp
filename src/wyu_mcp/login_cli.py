"""Interactive local login helper for Wuyi University (jxgl.wyu.edu.cn).

Reads credentials from the local .env file, downloads the CAPTCHA image for
the user to inspect visually and type manually, then saves the resulting
session cookies into .session.json so the MCP server can use them immediately.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import get_data_dir
from .client import DEFAULT_BASE_URL, DEFAULT_UA, WyuJwxtClient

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
        else:
            os.system(f'xdg-open "{path}"')
    except Exception:
        pass


def main() -> None:
    env_vals = load_dotenv_file(ENV_FILE)
    base_url = (
        os.environ.get("WYU_BASE_URL")
        or env_vals.get("WYU_BASE_URL")
        or DEFAULT_BASE_URL
    ).rstrip("/")

    username = (os.environ.get("WYU_USERNAME") or env_vals.get("WYU_USERNAME") or "").strip()
    password = (os.environ.get("WYU_PASSWORD") or env_vals.get("WYU_PASSWORD") or "").strip()

    if not username or username == "你的学号":
        username = input("请输入学号: ").strip()
    else:
        print(f"已从 .env 读取学号: {username}")

    if not password or password == "你的密码":
        password = getpass.getpass("请输入教务密码（输入时不显示）: ").strip()
    else:
        print("已从 .env 读取密码: ********")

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
                CAPTCHA_FILE.write_bytes(cap_resp.content)
                print(f"\n验证码图片已保存到: {CAPTCHA_FILE}")
                print("正在打开验证码图片，请查看后在下方输入 4 位验证码（输入 r 刷新，输入 q 退出）...")
                open_image(CAPTCHA_FILE)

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
                    SESSION_FILE.write_text(
                        json.dumps(
                            {"base_url": base_url, "cookies": cookies},
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    checker = WyuJwxtClient(session_file=SESSION_FILE, base_url=base_url)
                    status = checker.check_session()
                    if status.get("logged_in"):
                        print(
                            f"\n登录成功！当前用户: {status.get('name')} ({status.get('student_id')})"
                        )
                    else:
                        print("\n登录成功！Cookie 已写入本地会话文件。")
                    print(f"会话已同步至: {SESSION_FILE}")
                    print("现在可以直接在 Antigravity 中查询课表、成绩和考试安排了！")
                    return

                if code == -302:
                    print("提示：教务系统触发了二次扫码认证，请直接在浏览器登录后复制 Cookie 导入。")
                    return

                print(f"登录未通过：{msg or '未知错误'} (code={code})")
                if "密码" in msg or "账号" in msg or "用户" in msg:
                    print("请检查 .env 中的学号和密码是否正确。")
                    return
                print("正在自动获取新的验证码图片重试...")
    finally:
        if CAPTCHA_FILE.exists():
            try:
                CAPTCHA_FILE.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()
