"""MCP server exposing Wuyi University (jxgl.wyu.edu.cn) academic query and optional leave tools."""

from __future__ import annotations

import argparse
import base64
import hmac
import ipaddress
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import mcp.types as types
from mcp.server.mcpserver import MCPServer

from . import get_data_dir
from .auth import PendingLoginManager, clear_dotenv_credentials
from .cache import LocalCache
from .client import (
    DEFAULT_BASE_URL,
    SessionExpiredError,
    WyuJwxtClient,
    WyuJwxtError,
    validate_base_url,
)

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUTHY_VALUES


def is_loopback_host(host: str) -> bool:
    """Return True if host refers to a local loopback interface."""
    normalized = (host or "").strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


class BearerAuthMiddleware:
    """ASGI middleware enforcing Authorization: Bearer <token> on HTTP requests."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode("utf-8")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        auth_value = next(
            (value for key, value in (scope.get("headers") or []) if key.lower() == b"authorization"),
            b"",
        )
        if not hmac.compare_digest(auth_value, self._expected):
            body = json.dumps(
                {"error": "Unauthorized: missing or invalid Bearer token."},
                ensure_ascii=False,
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)


DATA_DIR = get_data_dir()
SESSION_FILE = DATA_DIR / ".session.json"
CACHE_DB = DATA_DIR / ".cache.db"
BASE_URL = validate_base_url(os.environ.get("WYU_BASE_URL", DEFAULT_BASE_URL))
ENABLE_WRITE = _env_flag("WYU_ENABLE_WRITE", default=False)
ALLOW_SENSITIVE_INFO = _env_flag("WYU_ALLOW_SENSITIVE_INFO", default=False)

# Default cache TTLs (seconds)
SCHEDULE_TTL = 6 * 3600
GRADES_TTL = 6 * 3600
EXAMS_TTL = 3 * 3600
INFO_TTL = 24 * 3600
LEAVE_TTL = 5 * 60

mcp = MCPServer(
    "wyu-jwxt",
    instructions=(
        "五邑大学教务管理系统（https://jxgl.wyu.edu.cn/）查询与可选请假服务。"
        "首次使用或登录态过期时，可直接调用 `start_login` 获取验证码图片并在对话中引导用户输入 4 位验证码后调用 `complete_login` 完成登录"
        "（首次登录可传入学号/密码并设置 save_credentials=true 保存到 ~/.wyu-jwxt/.env，后续重登只需 4 位验证码）；"
        "在本地桌面环境也可运行 `wyu-login --web`，或从本地文件导入浏览器 Cookie（`import_session_cookie_file`）。"
    ),
)

_client = WyuJwxtClient(session_file=SESSION_FILE, base_url=BASE_URL)
_cache = LocalCache(db_path=CACHE_DB)
_login_manager = PendingLoginManager(
    data_dir=DATA_DIR,
    client=_client,
    base_url=BASE_URL,
)


def _cache_meta(res: dict[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "source": res["source"],
        "cache_age_seconds": res["cache_age_seconds"],
    }
    if "warning" in res:
        meta["warning"] = res["warning"]
    return meta


def _error_response(exc: Exception, *, include_ok: bool = False) -> dict[str, Any]:
    if isinstance(exc, ValueError):
        error_type = "invalid_arguments"
    elif isinstance(exc, SessionExpiredError):
        error_type = "session_expired"
    else:
        error_type = "request_error"
    payload: dict[str, Any] = {"error": str(exc), "error_type": error_type}
    if include_ok:
        payload = {"ok": False, **payload}
    return payload


def _session_save_response(parsed: dict[str, str], **extra: Any) -> dict[str, Any]:
    status = _client.check_session()
    return {
        "ok": bool(status.get("logged_in")),
        "saved_cookie_keys": list(parsed.keys()),
        "session_file": str(SESSION_FILE),
        **extra,
        **status,
    }


def _summarize_grades(grades: list[dict[str, Any]]) -> dict[str, Any]:
    total_credits = 0.0
    weighted_sum = 0.0
    numeric_credits = 0.0
    numeric_course_count = 0
    excluded_non_numeric_courses = 0

    for item in grades:
        credit = item.get("credit")
        if credit is not None:
            total_credits += float(credit)
        try:
            numeric_score = float(item.get("score", ""))
        except (TypeError, ValueError):
            excluded_non_numeric_courses += 1
            continue
        numeric_course_count += 1
        if credit is not None:
            weighted_sum += numeric_score * float(credit)
            numeric_credits += float(credit)

    weighted_avg = round(weighted_sum / numeric_credits, 2) if numeric_credits > 0 else None
    rounded_numeric_credits = round(numeric_credits, 2)
    note = (
        f"加权均分仅统计百分制数字成绩课程（共 {numeric_course_count} 门，"
        f"合计 {rounded_numeric_credits} 学分），已排除 {excluded_non_numeric_courses} 门"
        "等级制/通过制等非数字成绩课程；total_credits 包含全部课程学分。"
    )
    return {
        "course_count": len(grades),
        "numeric_course_count": numeric_course_count,
        "excluded_non_numeric_courses": excluded_non_numeric_courses,
        "total_credits": round(total_credits, 2),
        "numeric_graded_credits": rounded_numeric_credits,
        "weighted_average_score": weighted_avg,
        "calculation_note": note,
    }


def _fetch_with_cache(
    cache_key: str,
    ttl_seconds: int,
    force_refresh: bool,
    fetcher: Callable[[], Any],
) -> dict[str, Any]:
    cached_data, age_seconds, is_fresh = _cache.get(cache_key, ttl_seconds)
    if cached_data is not None and is_fresh and not force_refresh:
        return {
            "source": "cache",
            "cache_age_seconds": int(age_seconds or 0),
            "data": cached_data,
        }

    try:
        fresh_data = fetcher()
        _cache.set(cache_key, fresh_data)
        return {
            "source": "live",
            "cache_age_seconds": 0,
            "data": fresh_data,
        }
    except SessionExpiredError as exc:
        if cached_data is not None:
            return {
                "source": "stale_cache",
                "cache_age_seconds": int(age_seconds or 0),
                "warning": f"{exc} 当前返回的是本地历史缓存数据。",
                "data": cached_data,
            }
        return _error_response(exc)
    except WyuJwxtError as exc:
        if cached_data is not None:
            return {
                "source": "stale_cache",
                "cache_age_seconds": int(age_seconds or 0),
                "warning": f"实时查询失败（{exc}），当前返回的是本地历史缓存数据。",
                "data": cached_data,
            }
        return _error_response(exc)


@mcp.tool()
def start_login() -> list[types.TextContent | types.ImageContent]:
    """发起两步对话式登录：向教务系统申请临时会话并拉取 4 位图形验证码图片。

    适用于 Muse 等云端主机或无桌面环境（无法打开本地 Web 登录页的场景）。
    返回内容同时包含验证码图片（ImageContent）以及本地临时图片路径（供不自动渲染
    ImageContent 的客户端直接把图片发给用户查看）。临时会话有效期 3 分钟。
    """
    try:
        info = _login_manager.start_login()
    except WyuJwxtError as exc:
        return [
            types.TextContent(
                type="text",
                text=json.dumps(_error_response(exc, include_ok=True), ensure_ascii=False),
            )
        ]

    if info["has_saved_credentials"]:
        next_step = (
            f"已检测到已保存的账号（{info['saved_username']}，来源：{info['credential_source']}）。"
            "请将验证码图片展示给用户，请用户回复 4 位验证码，然后调用 "
            "complete_login(login_id=..., verify_code=...) 完成登录（无需再向用户索要学号和密码）。"
        )
    else:
        next_step = (
            "尚未检测到已保存的账号密码。请将验证码图片展示给用户，请用户提供学号、密码和 4 位验证码，"
            "然后调用 complete_login(login_id=..., verify_code=..., username=..., password=..., "
            "save_credentials=True) 完成首次登录并保存到 ~/.wyu-jwxt/.env，后续重登即可只输入 4 位验证码。"
        )

    payload = {
        "ok": True,
        "login_id": info["login_id"],
        "expires_in_seconds": info["expires_in_seconds"],
        "captcha_image_path": info["captcha_path"],
        "has_saved_credentials": info["has_saved_credentials"],
        "saved_username": info["saved_username"],
        "credential_source": info["credential_source"],
        "next_step": next_step,
    }
    encoded_image = base64.b64encode(info["image_bytes"]).decode("ascii")
    return [
        types.TextContent(
            type="text",
            text=json.dumps(payload, ensure_ascii=False),
        ),
        types.ImageContent(
            type="image",
            data=encoded_image,
            mimeType=info["mime_type"],
        ),
    ]


@mcp.tool()
def complete_login(
    login_id: str,
    verify_code: str,
    username: str | None = None,
    password: str | None = None,
    save_credentials: bool = False,
) -> dict[str, Any]:
    """提交 4 位验证码完成两步登录，并将登录态同步到本地会话文件。

    若环境变量（WYU_USERNAME / WYU_PASSWORD）或 ~/.wyu-jwxt/.env 中已保存凭据，
    则 username 和 password 可留空，仅传 login_id 和 verify_code 即可完成登录。

    Args:
        login_id: start_login 返回的临时登录会话 ID（有效期 3 分钟）。
        verify_code: 用户识别出的 4 位图形验证码。
        username: 可选，教务系统学号；留空时自动读取环境变量或 ~/.wyu-jwxt/.env。
        password: 可选，教务系统密码；留空时自动读取环境变量或 ~/.wyu-jwxt/.env。
        save_credentials: 登录成功后是否将学号和密码写入 ~/.wyu-jwxt/.env（0600 权限）以便后续免密重登，默认 False。
    """
    try:
        return _login_manager.complete_login(
            login_id=login_id,
            verify_code=verify_code,
            username=username,
            password=password,
            save_credentials=save_credentials,
        )
    except (ValueError, WyuJwxtError) as exc:
        return _error_response(exc, include_ok=True)


@mcp.tool()
def set_session_cookie(cookie: str) -> dict[str, Any]:
    """导入并验证五邑大学教务系统（jxgl.wyu.edu.cn）的浏览器 Cookie。

    安全提示：通过聊天框直接传递 Cookie 会留在对话记录中。
    更推荐使用 `wyu-login --web` 登录，或将 Cookie 写入本地临时文件后调用
    `import_session_cookie_file` 导入。

    Args:
        cookie: 完整 Cookie 字符串（如 "JSESSIONID=xxx; ..."）或单独的 JSESSIONID 值。
    """
    try:
        parsed = _client.save_cookie_string(cookie)
    except WyuJwxtError as exc:
        return {"ok": False, "error": str(exc)}

    return _session_save_response(
        parsed,
        security_note=(
            "Cookie 已保存到本地会话文件。请注意通过聊天传入的 Cookie 可能留存在对话历史中，"
            "建议下次优先使用 wyu-login --web 或 import_session_cookie_file。"
        ),
    )


@mcp.tool()
def import_session_cookie_file(file_path: str, delete_after: bool = False) -> dict[str, Any]:
    """从本地文本文件读取并导入五邑大学教务系统 Cookie（避免 Cookie 留在聊天记录中）。

    Args:
        file_path: 包含 Cookie 字符串（或 JSESSIONID）的本地文本文件路径。
        delete_after: 导入成功后是否自动删除该临时文件，默认 False。
    """
    try:
        parsed = _client.import_cookie_file(Path(file_path).expanduser(), delete_after=delete_after)
    except WyuJwxtError as exc:
        return {"ok": False, "error": str(exc)}

    return _session_save_response(parsed, deleted_source_file=delete_after)


@mcp.tool()
def check_login_status() -> dict[str, Any]:
    """检查当前保存的五邑大学教务系统会话是否仍然有效。"""
    return _client.check_session()


@mcp.tool()
def clear_session(
    also_clear_cache: bool = False,
    also_clear_saved_credentials: bool = False,
) -> dict[str, Any]:
    """清除本地保存的教务系统登录态 Cookie（退出登录）。

    Args:
        also_clear_cache: 是否同时清空本地教务数据缓存，默认 False。
        also_clear_saved_credentials: 是否同时清除 ~/.wyu-jwxt/.env 中保存的学号密码，默认 False。
    """
    try:
        removed = _client.clear_session()
    except WyuJwxtError as exc:
        return {"ok": False, "error": str(exc)}

    deleted_cache = _cache.clear() if also_clear_cache else 0
    cleared_creds = (
        clear_dotenv_credentials(DATA_DIR / ".env") if also_clear_saved_credentials else False
    )
    return {
        "ok": True,
        "session_removed": removed,
        "cache_cleared": also_clear_cache,
        "deleted_cache_entries": deleted_cache,
        "credentials_cleared": cleared_creds,
    }


@mcp.tool()
def get_schedule(
    academic_year: int,
    semester: int,
    week: int | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """获取五邑大学个人课表。

    Args:
        academic_year: 学年起始年份，例如 2025-2026 学年传 2025，2026-2027 学年传 2026。
        semester: 学期编号，1 表示第一学期（秋季），2 表示第二学期（春季）。
        week: 可选，指定第几周（如 12）；不传则返回整学期课表。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    suffix = f"w{week}" if week is not None else "all"
    cache_key = f"schedule:{academic_year}:{semester}:{suffix}"

    def _fetch() -> list[dict[str, Any]]:
        courses = _client.get_schedule(academic_year, semester, week=week)
        courses.sort(key=lambda c: (c.weekday, c.start_time, c.name))
        return [c.model_dump() for c in courses]

    res = _fetch_with_cache(cache_key, SCHEDULE_TTL, force_refresh, _fetch)
    if "error" in res:
        return res

    courses_data: list[dict[str, Any]] = res["data"]
    return {
        "term": f"{academic_year}-{academic_year + 1}-{semester}",
        "week_filter": week,
        "count": len(courses_data),
        **_cache_meta(res),
        "courses": courses_data,
    }


@mcp.tool()
def get_grades(
    academic_year: int | None = None,
    semester: int | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """获取五邑大学课程成绩及学分/加权均分统计。

    Args:
        academic_year: 可选，学年起始年份（如 2025）；与 semester 同时省略表示查询全部学期成绩。
        semester: 可选，学期编号（1 或 2）；与 academic_year 同时省略表示查询全部学期成绩。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    if (academic_year is None) != (semester is None):
        return {
            "error": "academic_year 和 semester 必须同时提供，或同时省略以查询全部学期。",
            "error_type": "invalid_arguments",
        }

    scope = f"{academic_year}:{semester}" if academic_year is not None else "all"
    cache_key = f"grades:{scope}"

    def _fetch() -> list[dict[str, Any]]:
        return [g.model_dump() for g in _client.get_grades(academic_year, semester)]

    res = _fetch_with_cache(cache_key, GRADES_TTL, force_refresh, _fetch)
    if "error" in res:
        return res

    grades_data: list[dict[str, Any]] = res["data"]
    return {
        "scope": f"{academic_year}-{academic_year + 1}-{semester}" if academic_year is not None else "全部学期",
        "summary": _summarize_grades(grades_data),
        **_cache_meta(res),
        "grades": grades_data,
    }


@mcp.tool()
def get_exams(
    academic_year: int,
    semester: int,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """获取五邑大学指定学期的考试安排。

    Args:
        academic_year: 学年起始年份，例如 2025-2026 学年传 2025，2026-2027 学年传 2026。
        semester: 学期编号，1 表示第一学期（秋季），2 表示第二学期（春季）。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    cache_key = f"exams:{academic_year}:{semester}"

    def _fetch() -> list[dict[str, Any]]:
        exams = _client.get_exams(academic_year, semester)
        exams.sort(key=lambda e: (e.date, e.time, e.course_name))
        return [e.model_dump() for e in exams]

    res = _fetch_with_cache(cache_key, EXAMS_TTL, force_refresh, _fetch)
    if "error" in res:
        return res

    exams_data: list[dict[str, Any]] = res["data"]
    return {
        "term": f"{academic_year}-{academic_year + 1}-{semester}",
        "count": len(exams_data),
        **_cache_meta(res),
        "exams": exams_data,
    }


@mcp.tool()
def get_student_info(
    include_sensitive: bool = False,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """获取五邑大学个人学籍卡片信息（默认脱敏，且本地缓存仅保存脱敏版本）。

    Args:
        include_sensitive: 是否返回未脱敏的身份证号、手机号、考生号和家庭住址。
            默认禁用；仅当服务端设置了环境变量 WYU_ALLOW_SENSITIVE_INFO=true 时才允许开启，且不会写入缓存。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    if include_sensitive:
        if not ALLOW_SENSITIVE_INFO:
            return {
                "error": (
                    "出于隐私保护，默认禁止返回未脱敏的身份证号、手机号、考生号和家庭住址。"
                    "如确需查看，请在服务端显式设置环境变量 WYU_ALLOW_SENSITIVE_INFO=true。"
                ),
                "error_type": "permission_denied",
            }
        try:
            info = _client.get_student_info()
            _cache.set("student_info_masked", info.to_output_dict(include_sensitive=False))
            return {
                "source": "live",
                "cache_age_seconds": 0,
                "student_info": info.to_output_dict(include_sensitive=True),
            }
        except (SessionExpiredError, WyuJwxtError) as exc:
            return _error_response(exc)

    def _fetch_masked() -> dict[str, Any]:
        return _client.get_student_info().to_output_dict(include_sensitive=False)

    res = _fetch_with_cache("student_info_masked", INFO_TTL, force_refresh, _fetch_masked)
    if "error" in res:
        return res

    return {
        **_cache_meta(res),
        "student_info": res["data"],
    }


@mcp.tool()
def get_leave_applications(
    page: int = 1,
    page_size: int = 20,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """查询五邑大学学生请假申请记录列表及审核状态。

    Args:
        page: 页码，从 1 开始，默认 1。
        page_size: 每页条数（1~300），默认 20。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    cache_key = f"leave:p{page}:r{page_size}"

    def _fetch() -> dict[str, Any]:
        items, total = _client.get_leave_applications(page=page, page_size=page_size)
        return {
            "total": total,
            "items": [item.model_dump() for item in items],
        }

    try:
        res = _fetch_with_cache(cache_key, LEAVE_TTL, force_refresh, _fetch)
    except ValueError as exc:
        return _error_response(exc)

    if "error" in res:
        return res

    payload: dict[str, Any] = res["data"]
    items_data: list[dict[str, Any]] = payload.get("items", [])
    return {
        "page": page,
        "page_size": page_size,
        "total": payload.get("total", len(items_data)),
        "count": len(items_data),
        **_cache_meta(res),
        "applications": items_data,
    }


@mcp.tool()
def search_leave_teachers(query: str = "") -> dict[str, Any]:
    """搜索带队教师代码与姓名（仅在申请'竞训'类型请假时需要使用）。

    Args:
        query: 可选，教师姓名或工号关键词。
    """
    try:
        teachers = _client.search_teachers(query=query)
        return {"ok": True, "count": len(teachers), "teachers": teachers}
    except (SessionExpiredError, WyuJwxtError) as exc:
        return _error_response(exc, include_ok=True)


def apply_leave(
    start_date: str,
    start_period: int,
    end_date: str,
    end_period: int,
    reason: str,
    leave_type: str = "事假",
    leave_campus: bool = False,
    off_campus_housing: bool = False,
    teacher_code: str = "",
    attachment_path: str | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    """提交五邑大学学生请假申请（对应教务系统“增加学生请假申请”表单）。

    需要设置环境变量 WYU_ENABLE_WRITE=true 才会向 MCP 客户端暴露此写工具。

    Args:
        start_date: 请假起始日期，格式 YYYY-MM-DD（如 "2026-12-16"）。
        start_period: 起始节次（包含），1 到 12 之间的整数（如 1 表示第 01 节）。
        end_date: 请假结束日期，格式 YYYY-MM-DD（如 "2026-12-16"）。
        end_period: 结束节次（包含），1 到 12 之间的整数（如 2 表示第 02 节）。
        reason: 请假原因，不能为空且最多 300 个字符。
        leave_type: 请假类型，支持 "事假"（或 "01"）、"病假"（或 "02"）、"竞训"（或 "03"），默认 "事假"。
        leave_campus: 是否离校，默认 False（否）。
        off_campus_housing: 是否校外住宿，默认 False（否）。
        teacher_code: 带队教师代码（dm），仅 leave_type 为 "竞训" 时必填，可通过 search_leave_teachers 查询。
        attachment_path: 可选，本地证明材料文件路径（支持 jpg/gif/png/bmp/jpeg/pdf/zip/rar）。
        allow_duplicate: 是否允许在相同时间段存在有效请假申请时仍强制提交，默认 False。
    """
    try:
        res = _client.apply_leave(
            start_date=start_date,
            start_period=start_period,
            end_date=end_date,
            end_period=end_period,
            reason=reason,
            leave_type=leave_type,
            leave_campus=leave_campus,
            off_campus_housing=off_campus_housing,
            teacher_code=teacher_code,
            attachment_path=attachment_path,
            allow_duplicate=allow_duplicate,
        )
        _cache.clear()
        return res
    except (ValueError, SessionExpiredError, WyuJwxtError) as exc:
        return _error_response(exc, include_ok=True)


if ENABLE_WRITE:
    mcp.tool()(apply_leave)


@mcp.tool()
def clear_cache() -> dict[str, Any]:
    """清空本地教务数据缓存（不会清除登录态 Cookie）。"""
    deleted = _cache.clear()
    return {"ok": True, "deleted_entries": deleted}


def build_http_app(host: str, token: str) -> Any:
    """Build the Streamable HTTP ASGI app with optional Bearer Token authentication."""
    if not is_loopback_host(host) and not token:
        raise ValueError(
            f"安全限制：绑定非本地地址 '{host}' 时必须设置环境变量 WYU_HTTP_TOKEN，已拒绝启动。"
        )
    app = mcp.streamable_http_app(host=host)
    if token:
        app = BearerAuthMiddleware(app, token=token)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="WYU academic system MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport mode (default: stdio for Antigravity)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host for streamable-http mode")
    parser.add_argument("--port", type=int, default=8000, help="Port for streamable-http mode")
    args = parser.parse_args()

    if args.transport == "streamable-http":
        token = os.environ.get("WYU_HTTP_TOKEN", "").strip()
        try:
            app = build_http_app(host=args.host, token=token)
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            sys.exit(1)

        import uvicorn

        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            log_level=mcp.settings.log_level.lower(),
        )
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
