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
from datetime import date, timedelta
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
    build_term_code,
    calculate_leave_duration,
    infer_term_for_date,
    resolve_env_term_start_date,
    validate_base_url,
)

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_PENDING_LEAVE_STATUS_CODES = frozenset({"0", "1"})
_PENDING_LEAVE_STATUS_NAMES = frozenset({"未审核", "审核中"})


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
ENABLE_WRITE = _env_flag("WYU_ENABLE_WRITE", default=True)
ALLOW_SENSITIVE_INFO = _env_flag("WYU_ALLOW_SENSITIVE_INFO", default=False)

# Default cache TTLs (seconds)
SCHEDULE_TTL = 6 * 3600
TERM_START_TTL = 30 * 24 * 3600
GRADES_TTL = 6 * 3600
FITNESS_TTL = 6 * 3600
EXAMS_TTL = 3 * 3600
INFO_TTL = 24 * 3600
LEAVE_TTL = 5 * 60
NOTICES_TTL = 3600
CALENDAR_TTL = 7 * 24 * 3600
GRADUATION_TTL = 24 * 3600

# Standard Wuyi University 12-period daily timetable (HH:MM) for leave-vs-course matching
_WYU_PERIOD_TIMES: dict[int, tuple[str, str]] = {
    1: ("08:30", "09:15"),
    2: ("09:20", "10:05"),
    3: ("10:25", "11:10"),
    4: ("11:15", "12:00"),
    5: ("14:40", "15:25"),
    6: ("15:30", "16:15"),
    7: ("16:30", "17:15"),
    8: ("17:20", "18:05"),
    9: ("19:30", "20:15"),
    10: ("20:20", "21:05"),
    11: ("21:15", "22:00"),
    12: ("22:05", "22:50"),
}

mcp = MCPServer(
    "wyu-jwxt",
    instructions=(
        "五邑大学教务管理系统（https://jxgl.wyu.edu.cn/）查询与可选请假服务。"
        "支持课表（含学期起始日/当前周次/课程日期与时间冲突检测）、课程成绩（含变动检测）、"
        "体测成绩、考试安排（含倒计时）、学籍信息（默认脱敏）、请假记录（含待审核汇总）、"
        "请假冲突预览、请假提交/修改/撤销、教务公告、官方校历、培养方案与毕业学分进度核查及会话保活。"
        "登录统一采用两步对话式登录：先调用 `start_login` 获取 4 位图形验证码图片，引导用户回复验证码后"
        "调用 `complete_login` 完成登录（首次登录可传入学号/密码并设置 save_credentials=true 保存凭据，"
        "后续重登只需 4 位验证码）。"
        "【请假工作流指引】提交请假前优先调用 `preview_leave_impact` 帮用户核对受影响课程和任课教师，"
        "确认后再调用 `apply_leave`，并主动为受影响的任课教师生成简洁礼貌的请假说明文案供用户直接发送。"
        "【对外回复规范】面向普通大学生用户，回复必须通俗、简短、友好；严禁向用户暴露内部工具/函数名、"
        "本地文件路径（如 .env）、文件权限（如 600）或环境变量名，也不要主动讲解手动编辑本地文件"
        "（仅在用户主动询问密码安全或本地配置方式时再说明）。"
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


def _error_payload(exc: Exception, *, include_ok: bool = False) -> dict[str, Any]:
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


def _tool_ok_result(
    payload: dict[str, Any],
    *,
    extra_content: list[types.ContentBlock] | None = None,
) -> types.CallToolResult:
    """Wrap a structured success payload into an MCP CallToolResult with is_error=False."""
    content: list[types.ContentBlock] = [
        types.TextContent(
            type="text",
            text=json.dumps(payload, ensure_ascii=False),
        )
    ]
    if extra_content:
        content.extend(extra_content)
    return types.CallToolResult(
        content=content,
        structured_content=payload,
        is_error=False,
    )


def _tool_error_result(payload: dict[str, Any]) -> types.CallToolResult:
    """Wrap a structured business error into an MCP CallToolResult with is_error=True."""
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False),
            )
        ],
        structured_content=payload,
        is_error=True,
    )


def _error_tool_result(exc: Exception, *, include_ok: bool = False) -> types.CallToolResult:
    return _tool_error_result(_error_payload(exc, include_ok=include_ok))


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


def _grade_identity(item: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(item.get("term") or "").strip(),
        str(item.get("course_code") or "").strip(),
        str(item.get("course_name") or "").strip(),
    )


def _diff_grades(
    previous: list[dict[str, Any]],
    current: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare a newly fetched grade list against a previous cached snapshot."""
    prev_map: dict[tuple[str, str, str], dict[str, Any]] = {
        _grade_identity(item): item for item in previous if isinstance(item, dict)
    }
    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []

    for item in current:
        if not isinstance(item, dict):
            continue
        key = _grade_identity(item)
        old = prev_map.get(key)
        if old is None:
            added.append(item)
            continue
        changed_fields = [
            field
            for field in ("score", "gpa", "credit", "exam_type")
            if old.get(field) != item.get(field)
        ]
        if changed_fields:
            updated.append(
                {
                    "term": item.get("term", ""),
                    "course_code": item.get("course_code", ""),
                    "course_name": item.get("course_name", ""),
                    "changed_fields": changed_fields,
                    "previous": {f: old.get(f) for f in changed_fields},
                    "current": {f: item.get(f) for f in changed_fields},
                }
            )

    return {
        "has_changes": bool(added or updated),
        "added_count": len(added),
        "updated_count": len(updated),
        "added": added,
        "updated": updated,
    }


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def _compute_current_week(term_start_date: str | None, today_date: date) -> int | None:
    start = _parse_iso_date(term_start_date)
    if start is None:
        return None
    delta_days = (today_date - start).days
    if delta_days < 0:
        return None
    return delta_days // 7 + 1


def _attach_course_dates(
    courses: list[dict[str, Any]],
    term_start_date: str | None,
    week_filter: int | None,
) -> list[dict[str, Any]]:
    start = _parse_iso_date(term_start_date)
    enriched: list[dict[str, Any]] = []
    for raw_course in courses:
        item = dict(raw_course)
        weekday = int(item.get("weekday") or 0)
        if start is not None and 1 <= weekday <= 7:
            if week_filter is not None and week_filter >= 1:
                course_date = start + timedelta(days=(week_filter - 1) * 7 + (weekday - 1))
                item["date"] = course_date.isoformat()
            else:
                weeks = [int(w) for w in (item.get("weeks") or []) if int(w) >= 1]
                dates = [
                    (start + timedelta(days=(w - 1) * 7 + (weekday - 1))).isoformat()
                    for w in weeks
                ]
                item["dates"] = dates
                if len(dates) == 1 and not item.get("date"):
                    item["date"] = dates[0]
        enriched.append(item)
    return enriched


def _parse_hhmm(raw: str | None) -> int | None:
    if not raw or ":" not in raw:
        return None
    try:
        hh, mm = raw.strip().split(":")[:2]
        return int(hh) * 60 + int(mm)
    except ValueError:
        return None


def _detect_schedule_conflicts(
    courses: list[dict[str, Any]],
    week_filter: int | None,
) -> list[dict[str, Any]]:
    """Detect courses with overlapping weekday, weeks, and time/section ranges."""
    conflicts: list[dict[str, Any]] = []
    n = len(courses)
    for i in range(n):
        c1 = courses[i]
        wd1 = int(c1.get("weekday") or 0)
        if wd1 <= 0:
            continue
        w1 = set(int(w) for w in (c1.get("weeks") or []))
        s1, e1 = _parse_hhmm(c1.get("start_time")), _parse_hhmm(c1.get("end_time"))
        sec1 = set(int(s) for s in (c1.get("sections") or []))

        for j in range(i + 1, n):
            c2 = courses[j]
            if int(c2.get("weekday") or 0) != wd1:
                continue
            w2 = set(int(w) for w in (c2.get("weeks") or []))
            if week_filter is not None:
                overlap_weeks = [week_filter]
            else:
                overlap_weeks = sorted(w1 & w2)
                if not overlap_weeks:
                    continue

            s2, e2 = _parse_hhmm(c2.get("start_time")), _parse_hhmm(c2.get("end_time"))
            sec2 = set(int(s) for s in (c2.get("sections") or []))

            if s1 is not None and e1 is not None and s2 is not None and e2 is not None:
                overlaps = s1 < e2 and s2 < e1
                overlap_range = (
                    f"{max(s1, s2) // 60:02d}:{max(s1, s2) % 60:02d}-"
                    f"{min(e1, e2) // 60:02d}:{min(e1, e2) % 60:02d}"
                    if overlaps
                    else ""
                )
            else:
                overlaps = bool(sec1 & sec2)
                overlap_range = ""

            if not overlaps:
                continue

            conflicts.append(
                {
                    "weekday": wd1,
                    "weekday_name": str(c1.get("weekday_name") or ""),
                    "overlap_weeks": overlap_weeks,
                    "overlap_time": overlap_range,
                    "courses": [
                        {
                            "name": str(c1.get("name") or ""),
                            "sections": c1.get("sections") or [],
                            "time": f"{c1.get('start_time') or ''}-{c1.get('end_time') or ''}",
                            "classroom": str(c1.get("classroom") or ""),
                            "teacher": str(c1.get("teacher") or ""),
                        },
                        {
                            "name": str(c2.get("name") or ""),
                            "sections": c2.get("sections") or [],
                            "time": f"{c2.get('start_time') or ''}-{c2.get('end_time') or ''}",
                            "classroom": str(c2.get("classroom") or ""),
                            "teacher": str(c2.get("teacher") or ""),
                        },
                    ],
                }
            )
    return conflicts


def _enrich_exams_with_countdown(
    exams: list[dict[str, Any]],
    today_date: date,
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for raw_exam in exams:
        item = dict(raw_exam)
        exam_date = _parse_iso_date(item.get("date"))
        if exam_date is not None:
            delta = (exam_date - today_date).days
            item["days_until"] = delta
            if delta > 0:
                item["status"] = "upcoming"
            elif delta == 0:
                item["status"] = "today"
            else:
                item["status"] = "finished"
        else:
            item["days_until"] = None
            item["status"] = "unknown"
        enriched.append(item)
    return enriched


def _summarize_leaves(
    items: list[dict[str, Any]],
    total: int | None = None,
) -> dict[str, Any]:
    status_counts: dict[str, int] = {}
    pending_count = 0
    for item in items:
        status_name = str(item.get("audit_status") or "未知").strip() or "未知"
        status_code = str(item.get("audit_status_code") or "").strip()
        status_counts[status_name] = status_counts.get(status_name, 0) + 1
        if status_code in _PENDING_LEAVE_STATUS_CODES or status_name in _PENDING_LEAVE_STATUS_NAMES:
            pending_count += 1
    sampled_count = len(items)
    total_records = total if total is not None else sampled_count
    is_partial = total is not None and sampled_count < total
    scope = "current_page" if is_partial else "all"
    note = (
        f"仅统计当前页返回的 {sampled_count} 条记录（共 {total_records} 条），不代表全部记录；如需全量汇总请调大 page_size。"
        if is_partial
        else f"已统计全部 {sampled_count} 条记录。"
    )
    return {
        "scope": scope,
        "sampled_count": sampled_count,
        "total_records": total_records,
        "is_partial": is_partial,
        "pending_count": pending_count,
        "status_counts": status_counts,
        "note": note,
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
        return _error_payload(exc)
    except WyuJwxtError as exc:
        if cached_data is not None:
            return {
                "source": "stale_cache",
                "cache_age_seconds": int(age_seconds or 0),
                "warning": f"实时查询失败（{exc}），当前返回的是本地历史缓存数据。",
                "data": cached_data,
            }
        return _error_payload(exc)


@mcp.tool()
def start_login() -> types.CallToolResult:
    """发起两步对话式登录：向教务系统申请临时会话并拉取 4 位图形验证码图片。

    适用于云端主机与本地桌面环境。返回结果同时包含结构化字段（structuredContent）、
    验证码图片（ImageContent）以及本地临时图片路径（供不自动渲染 ImageContent 的客户端展示）。
    临时会话有效期 3 分钟；重新发起登录或登录成功后会自动清理旧的临时验证码文件。
    """
    try:
        info = _login_manager.start_login()
    except WyuJwxtError as exc:
        return _error_tool_result(exc, include_ok=True)

    if info["has_saved_credentials"]:
        next_step = (
            f"内部执行指引：已检测到已保存的账号（{info['saved_username']}）。"
            "请向用户展示验证码图片，用简短通俗的话请用户回复 4 位验证码（3 分钟内有效），然后调用 "
            "complete_login(login_id=..., verify_code=...) 完成登录（无需索要学号和密码）。"
            "注意：回复用户时不要提及工具名、.env 路径、权限或环境变量等技术细节。"
        )
    else:
        next_step = (
            "内部执行指引：尚未检测到已保存的账号密码。请向用户展示验证码图片，用简短通俗的话请用户回复"
            "「学号、教务系统密码、图片里的 4 位验证码」（可顺带说明首次登录会自动记住账号，以后只需发验证码，验证码 3 分钟内有效）。"
            "收到后调用 complete_login(login_id=..., verify_code=..., username=..., password=..., "
            "save_credentials=True) 完成登录。"
            "注意：面向用户回复时严禁提及 complete_login、~/.wyu-jwxt/.env、权限 600 或 WYU_USERNAME/WYU_PASSWORD，"
            "也不要主动讲解手动编辑本地文件（除非用户主动询问）。"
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
    return _tool_ok_result(
        payload,
        extra_content=[
            types.ImageContent(
                type="image",
                data=encoded_image,
                mimeType=info["mime_type"],
            )
        ],
    )


@mcp.tool()
def complete_login(
    login_id: str,
    verify_code: str,
    username: str | None = None,
    password: str | None = None,
    save_credentials: bool = False,
) -> types.CallToolResult:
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
        result = _login_manager.complete_login(
            login_id=login_id,
            verify_code=verify_code,
            username=username,
            password=password,
            save_credentials=save_credentials,
        )
    except (ValueError, WyuJwxtError) as exc:
        return _error_tool_result(exc, include_ok=True)

    if not result.get("ok"):
        return _tool_error_result(result)
    return _tool_ok_result(result)


@mcp.tool()
def check_login_status() -> dict[str, Any]:
    """检查当前保存的五邑大学教务系统会话是否仍然有效，并返回会话活跃时长与过期预警信息。"""
    return _client.check_session()


@mcp.tool()
def keep_session_alive() -> types.CallToolResult:
    """轻量心跳保活：向教务系统发送一次欢迎页验证请求以刷新服务端会话活跃时间。"""
    status = _client.check_session()
    if not status.get("logged_in"):
        return _tool_error_result(
            {
                "ok": False,
                "error": status.get("reason") or "教务系统登录态已失效，请重新登录。",
                "error_type": "session_expired",
                **status,
            }
        )
    return _tool_ok_result({"ok": True, **status})


@mcp.tool()
def clear_session(
    also_clear_cache: bool = False,
    also_clear_saved_credentials: bool = False,
) -> types.CallToolResult:
    """清除本地保存的教务系统登录态 Cookie（退出登录）。

    Args:
        also_clear_cache: 是否同时清空本地教务数据缓存，默认 False。
        also_clear_saved_credentials: 是否同时清除 ~/.wyu-jwxt/.env 中保存的学号密码，默认 False。
    """
    try:
        removed = _client.clear_session()
    except WyuJwxtError as exc:
        return _error_tool_result(exc, include_ok=True)

    deleted_cache = _cache.clear() if also_clear_cache else 0
    cleared_creds = (
        clear_dotenv_credentials(DATA_DIR / ".env") if also_clear_saved_credentials else False
    )
    return _tool_ok_result(
        {
            "ok": True,
            "session_removed": removed,
            "cache_cleared": also_clear_cache,
            "deleted_cache_entries": deleted_cache,
            "credentials_cleared": cleared_creds,
        }
    )


@mcp.tool()
def get_schedule(
    academic_year: int,
    semester: int,
    week: int | None = None,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """获取五邑大学个人课表（含学期起始日、当前周次、具体上课日期与时间冲突检测）。

    Args:
        academic_year: 学年起始年份，例如 2025-2026 学年传 2025，2026-2027 学年传 2026。
        semester: 学期编号，1 表示第一学期（秋季），2 表示第二学期（春季）。
        week: 可选，指定第几周（如 12）；不传则返回整学期课表。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    try:
        xnxqdm = build_term_code(academic_year, semester)
    except ValueError as exc:
        return _error_tool_result(exc)

    suffix = f"w{week}" if week is not None else "all"
    cache_key = f"schedule:{academic_year}:{semester}:{suffix}"
    term_start_cache_key = f"term_start_date:{xnxqdm}"

    cached_term_start, _, _ = _cache.get(term_start_cache_key, TERM_START_TTL)
    env_term_start = resolve_env_term_start_date(xnxqdm)
    effective_cached_start = env_term_start or (
        str(cached_term_start) if isinstance(cached_term_start, str) and cached_term_start else None
    )

    def _fetch() -> list[dict[str, Any]]:
        courses, detected_start = _client.get_schedule_with_meta(
            academic_year,
            semester,
            week=week,
            cached_term_start_date=effective_cached_start,
        )
        if detected_start:
            _cache.set(term_start_cache_key, detected_start)
        courses.sort(key=lambda c: (c.weekday, c.start_time, c.name))
        return [c.model_dump() for c in courses]

    res = _fetch_with_cache(cache_key, SCHEDULE_TTL, force_refresh, _fetch)
    if "error" in res:
        return _tool_error_result(res)

    latest_cached_start, _, _ = _cache.get(term_start_cache_key, TERM_START_TTL)
    term_start_date = env_term_start or (
        str(latest_cached_start)
        if isinstance(latest_cached_start, str) and latest_cached_start
        else effective_cached_start
    )

    today_date = date.today()
    courses_data = _attach_course_dates(res["data"], term_start_date, week)
    conflicts = _detect_schedule_conflicts(courses_data, week)
    return _tool_ok_result(
        {
            "term": f"{academic_year}-{academic_year + 1}-{semester}",
            "term_start_date": term_start_date,
            "today": today_date.isoformat(),
            "current_week": _compute_current_week(term_start_date, today_date),
            "week_filter": week,
            "count": len(courses_data),
            "conflict_count": len(conflicts),
            "conflicts": conflicts,
            **_cache_meta(res),
            "courses": courses_data,
        }
    )


@mcp.tool()
def get_grades(
    academic_year: int | None = None,
    semester: int | None = None,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """获取五邑大学课程成绩、学分/加权均分统计，以及相对上次缓存的新增/变动成绩。

    Args:
        academic_year: 可选，学年起始年份（如 2025）；与 semester 同时省略表示查询全部学期成绩。
        semester: 可选，学期编号（1 或 2）；与 academic_year 同时省略表示查询全部学期成绩。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    if (academic_year is None) != (semester is None):
        return _tool_error_result(
            {
                "error": "academic_year 和 semester 必须同时提供，或同时省略以查询全部学期。",
                "error_type": "invalid_arguments",
            }
        )

    scope = f"{academic_year}:{semester}" if academic_year is not None else "all"
    cache_key = f"grades:{scope}"
    prev_cached, _, _ = _cache.get(cache_key, GRADES_TTL)

    def _fetch() -> list[dict[str, Any]]:
        return [g.model_dump() for g in _client.get_grades(academic_year, semester)]

    res = _fetch_with_cache(cache_key, GRADES_TTL, force_refresh, _fetch)
    if "error" in res:
        return _tool_error_result(res)

    grades_data: list[dict[str, Any]] = res["data"]
    changes = (
        _diff_grades(prev_cached, grades_data)
        if res["source"] == "live" and isinstance(prev_cached, list)
        else None
    )
    return _tool_ok_result(
        {
            "scope": f"{academic_year}-{academic_year + 1}-{semester}" if academic_year is not None else "全部学期",
            "summary": _summarize_grades(grades_data),
            "changes": changes,
            **_cache_meta(res),
            "grades": grades_data,
        }
    )


@mcp.tool()
def get_fitness_scores(force_refresh: bool = False) -> types.CallToolResult:
    """获取五邑大学学生体质健康测试成绩（已严格过滤身份证号、手机号、家庭住址等隐私字段）。

    Args:
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    cache_key = "fitness_scores"

    def _fetch() -> list[dict[str, Any]]:
        return [item.model_dump() for item in _client.get_fitness_scores()]

    res = _fetch_with_cache(cache_key, FITNESS_TTL, force_refresh, _fetch)
    if "error" in res:
        return _tool_error_result(res)

    records: list[dict[str, Any]] = res["data"]
    return _tool_ok_result(
        {
            "count": len(records),
            **_cache_meta(res),
            "records": records,
        }
    )


@mcp.tool()
def get_exams(
    academic_year: int,
    semester: int,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """获取五邑大学指定学期的考试安排（自动附带距今倒计时天数 days_until 与状态）。

    Args:
        academic_year: 学年起始年份，例如 2025-2026 学年传 2025，2026-2027 学年传 2026。
        semester: 学期编号，1 表示第一学期（秋季），2 表示第二学期（春季）。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    try:
        build_term_code(academic_year, semester)
    except ValueError as exc:
        return _error_tool_result(exc)

    cache_key = f"exams:{academic_year}:{semester}"

    def _fetch() -> list[dict[str, Any]]:
        exams = _client.get_exams(academic_year, semester)
        exams.sort(key=lambda e: (e.date, e.time, e.course_name))
        return [e.model_dump() for e in exams]

    res = _fetch_with_cache(cache_key, EXAMS_TTL, force_refresh, _fetch)
    if "error" in res:
        return _tool_error_result(res)

    today_date = date.today()
    exams_data = _enrich_exams_with_countdown(res["data"], today_date)
    return _tool_ok_result(
        {
            "term": f"{academic_year}-{academic_year + 1}-{semester}",
            "today": today_date.isoformat(),
            "count": len(exams_data),
            **_cache_meta(res),
            "exams": exams_data,
        }
    )


@mcp.tool()
def get_student_info(
    include_sensitive: bool = False,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """获取五邑大学个人学籍卡片信息（默认脱敏，且本地缓存仅保存脱敏版本）。

    Args:
        include_sensitive: 是否返回未脱敏的身份证号、手机号、考生号和家庭住址。
            默认禁用；仅当服务端设置了环境变量 WYU_ALLOW_SENSITIVE_INFO=true 时才允许开启，且不会写入缓存。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    if include_sensitive:
        if not ALLOW_SENSITIVE_INFO:
            return _tool_error_result(
                {
                    "error": (
                        "出于隐私保护，默认禁止返回未脱敏的身份证号、手机号、考生号和家庭住址。"
                        "如确需查看，请在服务端显式设置环境变量 WYU_ALLOW_SENSITIVE_INFO=true。"
                    ),
                    "error_type": "permission_denied",
                }
            )
        try:
            info = _client.get_student_info()
            _cache.set("student_info_masked", info.to_output_dict(include_sensitive=False))
            return _tool_ok_result(
                {
                    "source": "live",
                    "cache_age_seconds": 0,
                    "student_info": info.to_output_dict(include_sensitive=True),
                }
            )
        except (SessionExpiredError, WyuJwxtError) as exc:
            return _error_tool_result(exc)

    def _fetch_masked() -> dict[str, Any]:
        return _client.get_student_info().to_output_dict(include_sensitive=False)

    res = _fetch_with_cache("student_info_masked", INFO_TTL, force_refresh, _fetch_masked)
    if "error" in res:
        return _tool_error_result(res)

    return _tool_ok_result(
        {
            **_cache_meta(res),
            "student_info": res["data"],
        }
    )


@mcp.tool()
def get_leave_applications(
    page: int = 1,
    page_size: int = 20,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """查询五邑大学学生请假申请记录列表及审核状态汇总。

    Args:
        page: 页码，从 1 开始，默认 1。
        page_size: 每页条数（1~300），默认 20；小于 10 时自动执行精确虚拟分页。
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
        return _error_tool_result(exc)

    if "error" in res:
        return _tool_error_result(res)

    payload: dict[str, Any] = res["data"]
    items_data: list[dict[str, Any]] = payload.get("items", [])
    total_records = int(payload.get("total", len(items_data)))
    return _tool_ok_result(
        {
            "page": page,
            "page_size": page_size,
            "total": total_records,
            "count": len(items_data),
            "summary": _summarize_leaves(items_data, total=total_records),
            **_cache_meta(res),
            "applications": items_data,
        }
    )


@mcp.tool()
def search_leave_teachers(query: str = "") -> types.CallToolResult:
    """搜索带队教师代码与姓名（仅在申请'竞训'类型请假时需要使用）。

    Args:
        query: 可选，教师姓名或工号关键词。
    """
    try:
        teachers = _client.search_teachers(query=query)
        return _tool_ok_result({"ok": True, "count": len(teachers), "teachers": teachers})
    except (SessionExpiredError, WyuJwxtError) as exc:
        return _error_tool_result(exc, include_ok=True)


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
) -> types.CallToolResult:
    """提交五邑大学学生请假申请（对应教务系统“增加学生请假申请”表单）。

    默认已启用此写工具；如需只读模式，可设置环境变量 WYU_ENABLE_WRITE=false 关闭。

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
        return _tool_ok_result(res)
    except (ValueError, SessionExpiredError, WyuJwxtError) as exc:
        return _error_tool_result(exc, include_ok=True)


def _period_window_minutes(start_period: int, end_period: int) -> tuple[int, int]:
    """Convert inclusive period numbers (1..12) to (start_min, end_min) in minutes since midnight."""
    s_hhmm = _WYU_PERIOD_TIMES.get(start_period, ("08:00", "08:45"))[0]
    e_hhmm = _WYU_PERIOD_TIMES.get(end_period, ("22:05", "22:50"))[1]
    s_min = _parse_hhmm(s_hhmm)
    e_min = _parse_hhmm(e_hhmm)
    return (s_min if s_min is not None else 8 * 60, e_min if e_min is not None else 23 * 60)


def _leave_slot_for_day(
    target_day: date,
    d_start: date,
    start_period: int,
    d_end: date,
    end_period: int,
) -> tuple[int, int]:
    """Return inclusive (p_start, p_end) covered by the leave on target_day."""
    p_start = start_period if target_day == d_start else 1
    p_end = end_period if target_day == d_end else 12
    return p_start, p_end


def _find_overlapping_leaves(
    applications: list[dict[str, Any]],
    d_start: date,
    start_period: int,
    d_end: date,
    end_period: int,
) -> list[dict[str, Any]]:
    """Return active (non-rejected/non-returned) leaves that overlap the requested period window."""
    req_start_key = (d_start.isoformat(), start_period)
    req_end_key = (d_end.isoformat(), end_period)
    conflicts: list[dict[str, Any]] = []
    for app in applications:
        status_code = str(app.get("audit_status_code") or "").strip()
        status_name = str(app.get("audit_status") or "").strip()
        if status_code in {"0", "4"} or status_name in {"退回", "审核不通过"}:
            continue
        a_start = str(app.get("start_date") or "").strip()[:10]
        a_end = str(app.get("end_date") or "").strip()[:10]
        if not a_start or not a_end:
            continue
        try:
            a_sp = int(str(app.get("start_period") or "1").strip())
            a_ep = int(str(app.get("end_period") or "12").strip())
        except ValueError:
            a_sp, a_ep = 1, 12
        if (a_start, a_sp) <= req_end_key and req_start_key <= (a_end, a_ep):
            conflicts.append(
                {
                    "application_id": app.get("application_id", ""),
                    "leave_type": app.get("leave_type", ""),
                    "start_date": a_start,
                    "start_period": f"{a_sp:02d}",
                    "end_date": a_end,
                    "end_period": f"{a_ep:02d}",
                    "audit_status": status_name or status_code,
                    "reason": app.get("reason", ""),
                }
            )
    return conflicts


@mcp.tool()
def preview_leave_impact(
    start_date: str,
    start_period: int,
    end_date: str,
    end_period: int,
    academic_year: int | None = None,
    semester: int | None = None,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """请假前自动冲突预览：对照个人课表与已有请假记录，列出受影响的课程和任课教师。

    建议在调用 apply_leave 提交请假前先调用此工具，向学生展示会错过哪几节课、任课老师是谁，
    并可直接据此为对应任课老师生成礼貌的请假说明文案。

    Args:
        start_date: 请假起始日期，格式 YYYY-MM-DD（如 "2026-12-18"）。
        start_period: 起始节次（包含），1 到 12 之间的整数。
        end_date: 请假结束日期，格式 YYYY-MM-DD（如 "2026-12-18"）。
        end_period: 结束节次（包含），1 到 12 之间的整数。
        academic_year: 可选，学年起始年份；与 semester 同时省略时根据 start_date 自动推断。
        semester: 可选，学期编号（1 或 2）；与 academic_year 同时省略时根据 start_date 自动推断。
        force_refresh: 是否跳过本地缓存强制刷新课表与请假列表，默认 False。
    """
    if (academic_year is None) != (semester is None):
        return _tool_error_result(
            {
                "error": "academic_year 和 semester 必须同时提供，或同时省略以自动推断当前学期。",
                "error_type": "invalid_arguments",
            }
        )

    try:
        ts_str, qjxss = calculate_leave_duration(
            start_date=start_date,
            start_period=start_period,
            end_date=end_date,
            end_period=end_period,
        )
        d_start = date.fromisoformat(start_date.strip())
        d_end = date.fromisoformat(end_date.strip())
    except ValueError as exc:
        return _error_tool_result(exc)

    if academic_year is None or semester is None:
        academic_year, semester = infer_term_for_date(d_start)
    try:
        xnxqdm = build_term_code(academic_year, semester)
    except ValueError as exc:
        return _error_tool_result(exc)

    # 1. Fetch full-term schedule (prefer cache)
    schedule_cache_key = f"schedule:{academic_year}:{semester}:all"
    term_start_cache_key = f"term_start_date:{xnxqdm}"
    cached_term_start, _, _ = _cache.get(term_start_cache_key, TERM_START_TTL)
    env_term_start = resolve_env_term_start_date(xnxqdm)
    effective_cached_start = env_term_start or (
        str(cached_term_start) if isinstance(cached_term_start, str) and cached_term_start else None
    )

    def _fetch_schedule() -> list[dict[str, Any]]:
        courses, detected_start = _client.get_schedule_with_meta(
            academic_year,
            semester,
            week=None,
            cached_term_start_date=effective_cached_start,
        )
        if detected_start:
            _cache.set(term_start_cache_key, detected_start)
        courses.sort(key=lambda c: (c.weekday, c.start_time, c.name))
        return [c.model_dump() for c in courses]

    sched_res = _fetch_with_cache(schedule_cache_key, SCHEDULE_TTL, force_refresh, _fetch_schedule)
    if "error" in sched_res:
        return _tool_error_result(sched_res)

    latest_cached_start, _, _ = _cache.get(term_start_cache_key, TERM_START_TTL)
    term_start_date = env_term_start or (
        str(latest_cached_start)
        if isinstance(latest_cached_start, str) and latest_cached_start
        else effective_cached_start
    )

    # Fallback: try official school calendar if term_start_date is still unknown
    if term_start_date is None:
        try:
            cal = _client.get_school_calendar(academic_year, semester)
            if cal.term_start_date:
                term_start_date = cal.term_start_date
                _cache.set(term_start_cache_key, term_start_date)
        except WyuJwxtError:
            pass

    courses_with_dates = _attach_course_dates(sched_res["data"], term_start_date, week_filter=None)

    # Build day-by-day leave window map
    affected_courses: list[dict[str, Any]] = []
    cur = d_start
    leave_windows: dict[str, tuple[int, int, int, int]] = {}
    while cur <= d_end:
        ps, pe = _leave_slot_for_day(cur, d_start, start_period, d_end, end_period)
        s_min, e_min = _period_window_minutes(ps, pe)
        leave_windows[cur.isoformat()] = (ps, pe, s_min, e_min)
        cur += timedelta(days=1)

    for course in courses_with_dates:
        c_dates = course.get("dates") or ([course["date"]] if course.get("date") else [])
        c_start_min = _parse_hhmm(course.get("start_time"))
        c_end_min = _parse_hhmm(course.get("end_time"))
        for c_date in c_dates:
            if c_date not in leave_windows:
                continue
            ps, pe, l_start_min, l_end_min = leave_windows[c_date]
            if c_start_min is not None and c_end_min is not None:
                if not (c_start_min < l_end_min and l_start_min < c_end_min):
                    continue
            affected_courses.append(
                {
                    "date": c_date,
                    "weekday": course.get("weekday"),
                    "weekday_name": course.get("weekday_name", ""),
                    "course_name": course.get("name", ""),
                    "teacher": course.get("teacher", ""),
                    "classroom": course.get("classroom", ""),
                    "start_time": course.get("start_time", ""),
                    "end_time": course.get("end_time", ""),
                    "leave_periods_covered": f"{ps:02d}-{pe:02d}",
                }
            )

    affected_courses.sort(key=lambda x: (x["date"], x["start_time"], x["course_name"]))

    # Group by teacher for easy notification drafting
    teachers_map: dict[str, list[dict[str, Any]]] = {}
    for item in affected_courses:
        raw_teacher = str(item.get("teacher") or "").strip() or "未标注教师"
        for t_name in [t.strip() for t in raw_teacher.replace("，", ",").split(",") if t.strip()]:
            teachers_map.setdefault(t_name, []).append(
                {
                    "date": item["date"],
                    "weekday_name": item["weekday_name"],
                    "course_name": item["course_name"],
                    "time": f"{item['start_time']}-{item['end_time']}".strip("-"),
                    "classroom": item["classroom"],
                }
            )

    teachers_to_notify = [
        {"teacher": t_name, "affected_course_count": len(c_list), "courses": c_list}
        for t_name, c_list in teachers_map.items()
    ]

    # 2. Check existing leave conflicts (best effort; do not fail whole preview if leave list unavailable)
    leave_conflicts: list[dict[str, Any]] = []
    leave_check_warning: str | None = None
    leave_res = _fetch_with_cache(
        "leave:p1:r50",
        LEAVE_TTL,
        force_refresh,
        lambda: {
            "total": (res_pair := _client.get_leave_applications(page=1, page_size=50))[1],
            "items": [it.model_dump() for it in res_pair[0]],
        },
    )
    if "error" not in leave_res:
        leave_conflicts = _find_overlapping_leaves(
            leave_res["data"].get("items", []),
            d_start,
            start_period,
            d_end,
            end_period,
        )
    else:
        leave_check_warning = f"未能核对已有请假冲突：{leave_res['error']}"

    warnings: list[str] = []
    if term_start_date is None:
        warnings.append("未能确定本学期开学第一周周一日期，无法将课表精确映射到具体日期。")
    if leave_check_warning:
        warnings.append(leave_check_warning)

    return _tool_ok_result(
        {
            "term": f"{academic_year}-{academic_year + 1}-{semester}",
            "term_start_date": term_start_date,
            "leave_window": {
                "start_date": d_start.isoformat(),
                "start_period": f"{start_period:02d}",
                "end_date": d_end.isoformat(),
                "end_period": f"{end_period:02d}",
                "days": float(ts_str),
                "hours": qjxss,
            },
            "affected_course_count": len(affected_courses),
            "affected_courses": affected_courses,
            "teachers_to_notify": teachers_to_notify,
            "existing_leave_conflict_count": len(leave_conflicts),
            "existing_leave_conflicts": leave_conflicts,
            **({"warnings": warnings} if warnings else {}),
            **_cache_meta(sched_res),
        }
    )


def update_leave(
    application_id: str,
    start_date: str | None = None,
    start_period: int | None = None,
    end_date: str | None = None,
    end_period: int | None = None,
    reason: str | None = None,
    leave_type: str | None = None,
    leave_campus: bool | None = None,
    off_campus_housing: bool | None = None,
    teacher_code: str | None = None,
    attachment_path: str | None = None,
    clear_attachment: bool = False,
) -> types.CallToolResult:
    """修改一条未审核或退回状态的学生请假申请（支持增量更新，未传字段自动保留原值）。

    默认已启用此写工具；如需只读模式，可设置环境变量 WYU_ENABLE_WRITE=false 关闭。
    修改前会自动核验申请是否存在且处于可修改状态（未审核/退回），拦截已审核通过/审核中的申请。

    Args:
        application_id: 请假申请单号（即 get_leave_applications 返回的 application_id / sqdm）。
        start_date: 可选，新的请假起始日期（YYYY-MM-DD）；不传保留原值。
        start_period: 可选，新的起始节次（1~12）；不传保留原值。
        end_date: 可选，新的请假结束日期（YYYY-MM-DD）；不传保留原值。
        end_period: 可选，新的结束节次（1~12）；不传保留原值。
        reason: 可选，新的请假原因（最多 300 字）；不传保留原值。
        leave_type: 可选，新的请假类型（"事假"/"病假"/"竞训" 或 "01"/"02"/"03"）；不传保留原值。
        leave_campus: 可选，是否离校；不传保留原值。
        off_campus_housing: 可选，是否校外住宿；不传保留原值。
        teacher_code: 可选，带队教师代码（竞训类型必填）；不传保留原值。
        attachment_path: 可选，新上传的证明材料本地路径；不传则保留原附件。
        clear_attachment: 是否清除原有附件，默认 False。
    """
    try:
        res = _client.update_leave(
            application_id=application_id,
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
            clear_attachment=clear_attachment,
        )
        _cache.clear()
        return _tool_ok_result(res)
    except (ValueError, SessionExpiredError, WyuJwxtError) as exc:
        return _error_tool_result(exc, include_ok=True)


def delete_leave(application_id: str) -> types.CallToolResult:
    """撤销/删除一条未审核或退回状态的学生请假申请。

    默认已启用此写工具；如需只读模式，可设置环境变量 WYU_ENABLE_WRITE=false 关闭。
    删除前会自动核验申请是否存在且处于可删除状态（未审核/退回），删除后自动清空缓存并回查确认。

    Args:
        application_id: 请假申请单号（即 get_leave_applications 返回的 application_id / sqdm）。
    """
    try:
        res = _client.delete_leave(application_id=application_id)
        _cache.clear()
        return _tool_ok_result(res)
    except (ValueError, SessionExpiredError, WyuJwxtError) as exc:
        return _error_tool_result(exc, include_ok=True)


if ENABLE_WRITE:
    mcp.tool()(apply_leave)
    mcp.tool()(update_leave)
    mcp.tool()(delete_leave)


@mcp.tool()
def get_notices(
    keyword: str = "",
    notice_id: str | None = None,
    page: int = 1,
    page_size: int = 10,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """查询五邑大学教务系统通知公告列表或单条公告正文。

    Args:
        keyword: 可选，按标题关键词筛选公告（如 "补考"、"选课"、"放假"）。
        notice_id: 可选，传入某条公告的 notice_id（ggtzdm）时直接拉取该公告的完整正文内容。
        page: 列表页码，从 1 开始，默认 1（仅在未传 notice_id 时生效）。
        page_size: 每页返回条数（1~50），默认 10（仅在未传 notice_id 时生效）。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    if notice_id is not None and notice_id.strip():
        cleaned_id = notice_id.strip()
        cache_key = f"notice_detail:{cleaned_id}"
        res = _fetch_with_cache(
            cache_key,
            NOTICES_TTL,
            force_refresh,
            lambda: _client.get_notice_detail(cleaned_id).model_dump(),
        )
        if "error" in res:
            return _tool_error_result(res)
        return _tool_ok_result(
            {
                "mode": "detail",
                **_cache_meta(res),
                "notice": res["data"],
            }
        )

    if page < 1:
        return _error_tool_result(ValueError("page 必须 >= 1"))
    if page_size < 1 or page_size > 50:
        return _error_tool_result(ValueError("page_size 必须在 1 到 50 之间"))

    cleaned_kw = keyword.strip()
    cache_key = f"notices:kw:{cleaned_kw}"
    res = _fetch_with_cache(
        cache_key,
        NOTICES_TTL,
        force_refresh,
        lambda: [n.model_dump() for n in _client.get_notices(keyword=cleaned_kw)],
    )
    if "error" in res:
        return _tool_error_result(res)

    all_notices: list[dict[str, Any]] = res["data"]
    start_idx = (page - 1) * page_size
    sliced = all_notices[start_idx : start_idx + page_size]
    return _tool_ok_result(
        {
            "mode": "list",
            "keyword": cleaned_kw,
            "page": page,
            "page_size": page_size,
            "total": len(all_notices),
            "count": len(sliced),
            **_cache_meta(res),
            "notices": sliced,
        }
    )


@mcp.tool()
def get_school_calendar(
    academic_year: int | None = None,
    semester: int | None = None,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """获取五邑大学官方教学校历（含开学第一周周一、当前周次、各周起止日期与特殊日程备注）。

    获取成功后会自动同步学期起始日（term_start_date）到本地缓存，提升课表与请假冲突预览的日期精度。

    Args:
        academic_year: 可选，学年起始年份（如 2026）；与 semester 同时省略时默认查询教务系统当前学期。
        semester: 可选，学期编号（1 或 2）；与 academic_year 同时省略时默认查询教务系统当前学期。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    if (academic_year is None) != (semester is None):
        return _tool_error_result(
            {
                "error": "academic_year 和 semester 必须同时提供，或同时省略以查询当前学期校历。",
                "error_type": "invalid_arguments",
            }
        )

    if academic_year is not None and semester is not None:
        try:
            xnxqdm = build_term_code(academic_year, semester)
        except ValueError as exc:
            return _error_tool_result(exc)
        cache_key = f"school_calendar:{xnxqdm}"
    else:
        cache_key = "school_calendar:current"

    def _fetch() -> dict[str, Any]:
        cal = _client.get_school_calendar(academic_year=academic_year, semester=semester)
        if cal.term_start_date and cal.term_code:
            _cache.set(f"term_start_date:{cal.term_code}", cal.term_start_date)
        return cal.model_dump()

    res = _fetch_with_cache(cache_key, CALENDAR_TTL, force_refresh, _fetch)
    if "error" in res:
        return _tool_error_result(res)

    cal_data: dict[str, Any] = res["data"]
    if cal_data.get("term_start_date") and cal_data.get("term_code"):
        _cache.set(f"term_start_date:{cal_data['term_code']}", cal_data["term_start_date"])

    today_date = date.today()
    return _tool_ok_result(
        {
            "today": today_date.isoformat(),
            "current_week": _compute_current_week(cal_data.get("term_start_date"), today_date),
            **_cache_meta(res),
            **cal_data,
        }
    )


@mcp.tool()
def get_graduation_progress(
    include_course_details: bool = False,
    force_refresh: bool = False,
) -> types.CallToolResult:
    """核查五邑大学个人培养方案与毕业学分进度（官方达标规则、分类学分汇总、未通过/未修必修课清单）。

    Args:
        include_course_details: 是否返回全部培养方案课程明细（默认 False，仅返回学分规则汇总及未通过/未修必修课清单以保持精简）。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    cache_key = "graduation_progress"
    res = _fetch_with_cache(
        cache_key,
        GRADUATION_TTL,
        force_refresh,
        lambda: _client.get_graduation_progress().model_dump(),
    )
    if "error" in res:
        return _tool_error_result(res)

    data: dict[str, Any] = res["data"]
    requirements: list[dict[str, Any]] = data.get("requirements") or []
    unmet_requirements = [r for r in requirements if not r.get("is_met")]
    all_courses: list[dict[str, Any]] = data.get("courses") or []

    passed_courses = [c for c in all_courses if c.get("status") == "passed"]
    failed_courses = [c for c in all_courses if c.get("status") == "failed"]
    unstudied_courses = [c for c in all_courses if c.get("status") == "unstudied"]
    unstudied_required = [
        c for c in unstudied_courses if "必修" in str(c.get("nature") or "")
    ]

    payload: dict[str, Any] = {
        "plan_id": data.get("plan_id", ""),
        "plan_type": data.get("plan_type", "培养方案"),
        "major": data.get("major", ""),
        "updated_at": data.get("updated_at", ""),
        "summary": {
            "total_earned_credits": data.get("total_earned_credits", 0.0),
            "in_plan_earned_credits": data.get("in_plan_earned_credits", 0.0),
            "out_of_plan_earned_credits": data.get("out_of_plan_earned_credits", 0.0),
            "requirements_total": len(requirements),
            "requirements_met": len(requirements) - len(unmet_requirements),
            "requirements_unmet": len(unmet_requirements),
            "plan_course_total": len(all_courses),
            "passed_course_count": len(passed_courses),
            "failed_course_count": len(failed_courses),
            "unstudied_course_count": len(unstudied_courses),
            "unstudied_required_count": len(unstudied_required),
        },
        "requirements": requirements,
        "unmet_requirements": unmet_requirements,
        "credit_categories": data.get("credit_categories") or [],
        "failed_courses": failed_courses,
        "unstudied_required_courses": unstudied_required,
        **_cache_meta(res),
    }
    if include_course_details:
        payload["courses"] = all_courses

    return _tool_ok_result(payload)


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
