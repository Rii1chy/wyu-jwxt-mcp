"""Shared authentication helpers and two-step interactive login manager.

Supports:
- Reading/saving local credentials in ``~/.wyu-jwxt/.env`` (0600 on POSIX)
- AES-128-ECB + PKCS7 password encryption matching WYU jxgl login page
- Two-step chat-based CAPTCHA login (``start_login`` -> ``complete_login``)
  for headless/cloud MCP hosts such as Muse where a local Web page cannot be
  opened directly by the user.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import ensure_private_file, write_private_text
from .client import (
    DEFAULT_BASE_URL,
    WyuJwxtClient,
    WyuJwxtError,
    create_http_client,
    validate_base_url,
)

DEFAULT_PENDING_LOGIN_TTL = 180  # 3 minutes
_MAX_PENDING_LOGINS = 5
_START_LOGIN_MAX_ATTEMPTS = 3  # 1 initial attempt + 2 retries
_START_LOGIN_BACKOFFS = (0.3, 0.8)
_START_LOGIN_RETRY_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
)
_PLACEHOLDER_USERNAMES = frozenset({"你的学号", "your_student_id"})
_PLACEHOLDER_PASSWORDS = frozenset({"你的密码", "your_password"})


def load_dotenv_file(path: Path) -> dict[str, str]:
    """Parse key=value pairs from a local .env file."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return values

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            if val[0] == '"':
                try:
                    val = json.loads(val)
                except json.JSONDecodeError:
                    val = val[1:-1]
            else:
                val = val[1:-1]
        if key:
            values[key] = val
    return values


def _format_dotenv_value(value: str) -> str:
    """Safely encode a .env value so special characters round-trip losslessly."""
    return json.dumps(value, ensure_ascii=False)


def save_dotenv_credentials(path: Path, username: str, password: str) -> None:
    """Save WYU_USERNAME and WYU_PASSWORD into a private .env file, preserving other keys."""
    existing_lines: list[str] = []
    if path.exists():
        try:
            existing_lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            existing_lines = []

    updates = {
        "WYU_USERNAME": username.strip(),
        "WYU_PASSWORD": password,
    }
    written_keys: set[str] = set()
    new_lines: list[str] = []

    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={_format_dotenv_value(updates[key])}")
                written_keys.add(key)
                continue
        new_lines.append(line)

    for key, val in updates.items():
        if key not in written_keys:
            new_lines.append(f"{key}={_format_dotenv_value(val)}")

    write_private_text(path, "\n".join(new_lines).rstrip("\n") + "\n")


def clear_dotenv_credentials(path: Path) -> bool:
    """Remove WYU_USERNAME and WYU_PASSWORD from .env (deletes file if no other keys remain)."""
    if not path.exists():
        return False
    try:
        existing_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False

    kept_lines: list[str] = []
    removed = False
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in ("WYU_USERNAME", "WYU_PASSWORD"):
                removed = True
                continue
        kept_lines.append(line)

    if not removed:
        return False

    meaningful = [ln for ln in kept_lines if ln.strip() and not ln.strip().startswith("#")]
    if not meaningful:
        try:
            path.unlink()
        except OSError:
            pass
    else:
        write_private_text(path, "\n".join(kept_lines).rstrip("\n") + "\n")
    return True


def _clean_username(raw: str | None) -> str:
    val = (raw or "").strip()
    return "" if val in _PLACEHOLDER_USERNAMES else val


def _clean_password(raw: str | None) -> str:
    val = (raw or "").strip()
    return "" if val in _PLACEHOLDER_PASSWORDS else val


def resolve_credentials(
    env_file: Path,
    *,
    username: str | None = None,
    password: str | None = None,
) -> tuple[str, str, str]:
    """Resolve (username, password, source) with priority: argument > os.environ > .env."""
    dotenv = load_dotenv_file(env_file)

    arg_user = _clean_username(username)
    arg_pwd = _clean_password(password)
    env_user = _clean_username(os.environ.get("WYU_USERNAME"))
    env_pwd = _clean_password(os.environ.get("WYU_PASSWORD"))
    file_user = _clean_username(dotenv.get("WYU_USERNAME"))
    file_pwd = _clean_password(dotenv.get("WYU_PASSWORD"))

    final_user = arg_user or env_user or file_user
    final_pwd = arg_pwd or env_pwd or file_pwd

    if arg_user or arg_pwd:
        source = "argument"
    elif env_user and env_pwd:
        source = "env"
    elif file_user and file_pwd:
        source = "dotenv"
    elif final_user and final_pwd:
        source = "mixed"
    else:
        source = "missing"

    return final_user, final_pwd, source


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


def _extract_cookie_dict(cookies: httpx.Cookies) -> dict[str, str]:
    """Safely extract cookies from an httpx jar without raising CookieConflict."""
    extracted: dict[str, str] = {}
    for cookie in cookies.jar:
        if cookie.name and cookie.value is not None:
            extracted[cookie.name] = cookie.value
    return extracted


def _detect_image_mime_and_ext(content_type: str | None, data: bytes) -> tuple[str, str]:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct == "image/png" or data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if ct == "image/gif" or data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    return "image/jpeg", "jpg"


class PendingLoginManager:
    """Manage short-lived two-step CAPTCHA login sessions for MCP tools."""

    def __init__(
        self,
        *,
        data_dir: Path,
        client: WyuJwxtClient,
        base_url: str = DEFAULT_BASE_URL,
        ttl_seconds: int = DEFAULT_PENDING_LOGIN_TTL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.env_file = data_dir / ".env"
        self.pending_file = data_dir / ".pending_login.json"
        self.client = client
        self.base_url = validate_base_url(base_url)
        self.ttl_seconds = ttl_seconds
        self._transport = transport

    def _load_pending(self) -> dict[str, dict[str, Any]]:
        if not self.pending_file.exists():
            return {}
        try:
            raw = json.loads(self.pending_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_pending(self, store: dict[str, dict[str, Any]]) -> None:
        if not store:
            if self.pending_file.exists():
                try:
                    self.pending_file.unlink()
                except OSError:
                    pass
            return
        write_private_text(
            self.pending_file,
            json.dumps(store, ensure_ascii=False, indent=2),
        )

    @staticmethod
    def _delete_captcha_file(entry: dict[str, Any]) -> None:
        cap_path = entry.get("captcha_path")
        if cap_path:
            try:
                Path(str(cap_path)).unlink(missing_ok=True)
            except OSError:
                pass

    def _clear_all_pending(self, store: dict[str, dict[str, Any]] | None = None) -> None:
        """Delete all pending login records and any leftover temporary CAPTCHA images."""
        current = store if store is not None else self._load_pending()
        for entry in current.values():
            self._delete_captcha_file(entry)
        if self.data_dir.exists():
            for cap_file in self.data_dir.glob(".captcha_*"):
                try:
                    if cap_file.is_file():
                        cap_file.unlink(missing_ok=True)
                except OSError:
                    pass
        self._save_pending({})

    def _prune_expired(self, store: dict[str, dict[str, Any]], now: float) -> dict[str, dict[str, Any]]:
        active: dict[str, dict[str, Any]] = {}
        for login_id, entry in store.items():
            expires_at = float(entry.get("expires_at") or 0)
            if expires_at > now:
                active[login_id] = entry
            else:
                self._delete_captcha_file(entry)

        # Keep only the newest _MAX_PENDING_LOGINS entries
        if len(active) > _MAX_PENDING_LOGINS:
            ordered = sorted(
                active.items(),
                key=lambda item: float(item[1].get("created_at") or 0),
                reverse=True,
            )
            for _, dropped in ordered[_MAX_PENDING_LOGINS:]:
                self._delete_captcha_file(dropped)
            active = dict(ordered[:_MAX_PENDING_LOGINS])
        return active

    def start_login(self) -> dict[str, Any]:
        """Initiate a pre-login session and fetch a fresh 4-char CAPTCHA image."""
        now = time.time()
        img_bytes = b""
        cookies: dict[str, str] = {}
        mime_type = "image/jpeg"
        ext = "jpg"

        last_exc: Exception | None = None
        for attempt in range(_START_LOGIN_MAX_ATTEMPTS):
            try:
                with create_http_client(
                    base_url=self.base_url,
                    timeout=20.0,
                    transport=self._transport,
                ) as http:
                    http.get("/")
                    ts = str(int(time.time() * 1000))
                    cap_resp = http.get("/yzm", params={"d": ts})
                    cap_resp.raise_for_status()
                    img_bytes = cap_resp.content
                    if not img_bytes:
                        raise WyuJwxtError("教务系统返回了空的验证码图片，请稍后重试。")
                    cookies = _extract_cookie_dict(http.cookies)
                    mime_type, ext = _detect_image_mime_and_ext(
                        cap_resp.headers.get("content-type"), img_bytes
                    )
                last_exc = None
                break
            except _START_LOGIN_RETRY_ERRORS as exc:
                last_exc = exc
                if attempt + 1 < _START_LOGIN_MAX_ATTEMPTS:
                    time.sleep(_START_LOGIN_BACKOFFS[min(attempt, len(_START_LOGIN_BACKOFFS) - 1)])
                    continue
                raise WyuJwxtError(f"获取教务系统验证码失败（已重试 {_START_LOGIN_MAX_ATTEMPTS - 1} 次）：{exc}") from exc
            except httpx.HTTPError as exc:
                raise WyuJwxtError(f"获取教务系统验证码失败：{exc}") from exc

        if last_exc is not None:
            raise WyuJwxtError(f"获取教务系统验证码失败：{last_exc}") from last_exc

        # Starting/refreshing login immediately clears any previous pending CAPTCHA files
        self._clear_all_pending()

        login_id = secrets.token_urlsafe(12)
        captcha_path = self.data_dir / f".captcha_{login_id}.{ext}"
        captcha_path.parent.mkdir(parents=True, exist_ok=True)
        captcha_path.write_bytes(img_bytes)
        ensure_private_file(captcha_path)

        store = {
            login_id: {
                "cookies": cookies,
                "created_at": now,
                "expires_at": now + self.ttl_seconds,
                "captcha_path": str(captcha_path),
            }
        }
        self._save_pending(store)

        saved_user, saved_pwd, cred_source = resolve_credentials(self.env_file)
        has_saved_credentials = bool(saved_user and saved_pwd)

        return {
            "login_id": login_id,
            "expires_in_seconds": self.ttl_seconds,
            "mime_type": mime_type,
            "image_bytes": img_bytes,
            "captcha_path": str(captcha_path),
            "has_saved_credentials": has_saved_credentials,
            "saved_username": saved_user or None,
            "credential_source": cred_source,
        }

    def complete_login(
        self,
        *,
        login_id: str,
        verify_code: str,
        username: str | None = None,
        password: str | None = None,
        save_credentials: bool = False,
    ) -> dict[str, Any]:
        """Complete a pending two-step CAPTCHA login and persist the resulting session."""
        cleaned_id = (login_id or "").strip()
        cleaned_code = (verify_code or "").strip()
        if not cleaned_id:
            raise ValueError("login_id 不能为空，请先调用 start_login 获取验证码。")
        if len(cleaned_code) != 4:
            raise ValueError(f"verify_code 必须为 4 位验证码，实际收到 {len(cleaned_code)} 位。")

        now = time.time()
        store = self._prune_expired(self._load_pending(), now)
        entry = store.get(cleaned_id)
        if entry is None:
            self._save_pending(store)
            raise WyuJwxtError(
                "登录会话不存在或已过期（超过 3 分钟），请重新调用 start_login 获取新的验证码。"
            )

        resolved_user, resolved_pwd, cred_source = resolve_credentials(
            self.env_file,
            username=username,
            password=password,
        )
        if not resolved_user or not resolved_pwd:
            self._save_pending(store)
            raise ValueError(
                "尚未配置教务系统学号或密码。首次登录请提供 username 和 password"
                "（可同时传 save_credentials=true 保存到 ~/.wyu-jwxt/.env，后续重登只需提供 4 位验证码），"
                "或提前在运行环境配置 WYU_USERNAME / WYU_PASSWORD 环境变量。"
            )

        # Consume pending session (WYU invalidates CAPTCHA after a single submission)
        store.pop(cleaned_id, None)
        self._delete_captcha_file(entry)
        self._save_pending(store)

        pending_cookies = {
            str(k): str(v) for k, v in (entry.get("cookies") or {}).items()
        }
        pwd_enc = encrypt_password(resolved_pwd, cleaned_code)

        try:
            with create_http_client(
                base_url=self.base_url,
                cookies=pending_cookies,
                timeout=20.0,
                transport=self._transport,
            ) as http:
                resp = http.post(
                    "/new/login",
                    data={
                        "account": resolved_user,
                        "pwd": pwd_enc,
                        "verifycode": cleaned_code,
                    },
                )
                resp.raise_for_status()
                try:
                    result = resp.json()
                except ValueError as exc:
                    raise WyuJwxtError(
                        f"教务系统登录响应异常（非 JSON）：{resp.text[:200]}"
                    ) from exc
                result_cookies = _extract_cookie_dict(http.cookies)
        except httpx.HTTPError as exc:
            raise WyuJwxtError(f"提交教务系统登录请求失败：{exc}") from exc

        code = result.get("code")
        msg = str(result.get("message") or "")

        if code is not None and code >= 0:
            self._clear_all_pending()
            merged_cookies = {**pending_cookies, **result_cookies}
            saved_cookies = self.client.save_cookie_dict(merged_cookies)
            credentials_saved = False
            if save_credentials:
                save_dotenv_credentials(self.env_file, resolved_user, resolved_pwd)
                credentials_saved = True

            status = self.client.check_session()
            return {
                "ok": bool(status.get("logged_in")),
                "saved_cookie_keys": list(saved_cookies.keys()),
                "session_file": str(self.client.session_file),
                "credential_source": cred_source,
                "credentials_saved_to_dotenv": credentials_saved,
                "dotenv_file": str(self.env_file) if credentials_saved else None,
                **status,
            }

        if code == -302:
            return {
                "ok": False,
                "code": -302,
                "error_type": "secondary_auth_required",
                "error": (
                    "教务系统触发了二次扫码认证（code=-302），通常是因为云端/异地 IP 触发风控。"
                    "请先在常用网络环境的浏览器中登录 https://jxgl.wyu.edu.cn/ 完成安全验证后，"
                    "再重新调用 start_login 获取验证码登录。"
                ),
            }

        return {
            "ok": False,
            "code": code,
            "error_type": "login_rejected",
            "error": f"登录未通过：{msg or '验证码或密码错误'} (code={code})",
            "hint": "验证码提交一次后即失效，请重新调用 start_login 获取新的验证码图片后再试。",
        }
