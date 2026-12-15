"""FastMCP server exposing Wuyi University (jxgl.wyu.edu.cn) tools."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from . import get_data_dir
from .cache import LocalCache
from .client import DEFAULT_BASE_URL, SessionExpiredError, WyuJwxtClient, WyuJwxtError

DATA_DIR = get_data_dir()
SESSION_FILE = DATA_DIR / ".session.json"
CACHE_DB = DATA_DIR / ".cache.db"
BASE_URL = os.environ.get("WYU_BASE_URL", DEFAULT_BASE_URL)

# Default cache TTLs (seconds)
SCHEDULE_TTL = 6 * 3600
GRADES_TTL = 6 * 3600
EXAMS_TTL = 3 * 3600
INFO_TTL = 24 * 3600
LEAVE_TTL = 5 * 60

mcp = MCPServer(
    "wyu-jwxt",
    instructions=(
        "五邑大学教务管理系统（https://jxgl.wyu.edu.cn/）查询与请假服务。"
        "首次使用或登录态过期时，请引导用户在浏览器登录教务系统并复制 Cookie，"
        "然后调用 set_session_cookie 工具导入。"
    ),
)

_client = WyuJwxtClient(session_file=SESSION_FILE, base_url=BASE_URL)
_cache = LocalCache(db_path=CACHE_DB)


def _summarize_grades(grades: list[dict[str, Any]]) -> dict[str, Any]:
    total_credits = 0.0
    weighted_sum = 0.0
    numeric_credits = 0.0
    for item in grades:
        credit = item.get("credit")
        if credit is None:
            continue
        total_credits += float(credit)
        try:
            numeric_score = float(item.get("score", ""))
        except (TypeError, ValueError):
            continue
        weighted_sum += numeric_score * float(credit)
        numeric_credits += float(credit)

    weighted_avg = round(weighted_sum / numeric_credits, 2) if numeric_credits > 0 else None
    return {
        "course_count": len(grades),
        "total_credits": round(total_credits, 2),
        "numeric_graded_credits": round(numeric_credits, 2),
        "weighted_average_score": weighted_avg,
    }


def _fetch_with_cache(
    cache_key: str,
    ttl_seconds: int,
    force_refresh: bool,
    fetcher: Any,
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
        return {"error": str(exc), "error_type": "session_expired"}
    except WyuJwxtError as exc:
        if cached_data is not None:
            return {
                "source": "stale_cache",
                "cache_age_seconds": int(age_seconds or 0),
                "warning": f"实时查询失败（{exc}），当前返回的是本地历史缓存数据。",
                "data": cached_data,
            }
        return {"error": str(exc), "error_type": "request_error"}


@mcp.tool()
def set_session_cookie(cookie: str) -> dict[str, Any]:
    """导入并验证五邑大学教务系统（jxgl.wyu.edu.cn）的浏览器 Cookie。

    用户在浏览器手动登录 https://jxgl.wyu.edu.cn/ 后，按 F12 -> Network ->
    任选一个同域请求的 Request Headers 中的 Cookie（或仅复制 JSESSIONID 的值），
    传给本工具即可完成本地会话持久化，无需提供账号密码。

    Args:
        cookie: 完整 Cookie 字符串（如 "JSESSIONID=xxx; ..."）或单独的 JSESSIONID 值。
    """
    try:
        parsed = _client.save_cookie_string(cookie)
    except WyuJwxtError as exc:
        return {"ok": False, "error": str(exc)}

    status = _client.check_session()
    return {
        "ok": bool(status.get("logged_in")),
        "saved_cookie_keys": list(parsed.keys()),
        "session_file": str(SESSION_FILE),
        **status,
    }


@mcp.tool()
def check_login_status() -> dict[str, Any]:
    """检查当前保存的五邑大学教务系统会话是否仍然有效。"""
    return _client.check_session()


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
    cache_key = f"schedule:{academic_year}:{semester}:w{week}" if week is not None else f"schedule:{academic_year}:{semester}:all"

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
        "source": res["source"],
        "cache_age_seconds": res["cache_age_seconds"],
        **({"warning": res["warning"]} if "warning" in res else {}),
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
        grades = _client.get_grades(academic_year, semester)
        return [g.model_dump() for g in grades]

    res = _fetch_with_cache(cache_key, GRADES_TTL, force_refresh, _fetch)
    if "error" in res:
        return res

    grades_data: list[dict[str, Any]] = res["data"]
    return {
        "scope": f"{academic_year}-{academic_year + 1}-{semester}" if academic_year is not None else "全部学期",
        "summary": _summarize_grades(grades_data),
        "source": res["source"],
        "cache_age_seconds": res["cache_age_seconds"],
        **({"warning": res["warning"]} if "warning" in res else {}),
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
        "source": res["source"],
        "cache_age_seconds": res["cache_age_seconds"],
        **({"warning": res["warning"]} if "warning" in res else {}),
        "exams": exams_data,
    }


@mcp.tool()
def get_student_info(
    include_sensitive: bool = False,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """获取五邑大学个人学籍卡片信息（默认对身份证、手机号、住址等敏感信息脱敏）。

    Args:
        include_sensitive: 是否返回未脱敏的身份证号、手机号、考生号和家庭住址，默认 False。
        force_refresh: 是否跳过本地缓存强制从教务系统刷新，默认 False。
    """
    cache_key = "student_info"

    def _fetch() -> dict[str, Any]:
        info = _client.get_student_info()
        return info.model_dump()

    res = _fetch_with_cache(cache_key, INFO_TTL, force_refresh, _fetch)
    if "error" in res:
        return res

    from .models import StudentInfo

    info_obj = StudentInfo(**res["data"])
    return {
        "source": res["source"],
        "cache_age_seconds": res["cache_age_seconds"],
        **({"warning": res["warning"]} if "warning" in res else {}),
        "student_info": info_obj.to_output_dict(include_sensitive=include_sensitive),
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
        return {"error": str(exc), "error_type": "invalid_arguments"}

    if "error" in res:
        return res

    payload: dict[str, Any] = res["data"]
    items_data: list[dict[str, Any]] = payload.get("items", [])
    return {
        "page": page,
        "page_size": page_size,
        "total": payload.get("total", len(items_data)),
        "count": len(items_data),
        "source": res["source"],
        "cache_age_seconds": res["cache_age_seconds"],
        **({"warning": res["warning"]} if "warning" in res else {}),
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
    except SessionExpiredError as exc:
        return {"ok": False, "error": str(exc), "error_type": "session_expired"}
    except WyuJwxtError as exc:
        return {"ok": False, "error": str(exc), "error_type": "request_error"}


@mcp.tool()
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
) -> dict[str, Any]:
    """提交五邑大学学生请假申请（对应教务系统“增加学生请假申请”表单）。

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
        )
        _cache.clear()
        return res
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "error_type": "invalid_arguments"}
    except SessionExpiredError as exc:
        return {"ok": False, "error": str(exc), "error_type": "session_expired"}
    except WyuJwxtError as exc:
        return {"ok": False, "error": str(exc), "error_type": "request_error"}


@mcp.tool()
def clear_cache() -> dict[str, Any]:
    """清空本地教务数据缓存（不会清除登录态 Cookie）。"""
    deleted = _cache.clear()
    return {"ok": True, "deleted_entries": deleted}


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
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
