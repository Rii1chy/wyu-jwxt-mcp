"""HTTP client for Wuyi University (jxgl.wyu.edu.cn) academic system.

Supports academic queries (schedule, grades, fitness scores, exams, student
profile, leave records) and optional leave application submission.
Authentication uses the two-step conversational CAPTCHA login flow.
"""

from __future__ import annotations

import html as html_lib
import json
import mimetypes
import os
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from . import write_private_text
from .models import (
    CalendarSpecialDay,
    CalendarWeek,
    Course,
    CreditCategorySummary,
    Exam,
    FitnessScore,
    Grade,
    GraduationProgress,
    GraduationRequirement,
    LeaveApplication,
    Notice,
    PlanCourseStatus,
    SchoolCalendar,
    StudentInfo,
)

DEFAULT_BASE_URL = "https://jxgl.wyu.edu.cn"
ALLOWED_HOST = "jxgl.wyu.edu.cn"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ALLOWED_LEAVE_UPLOAD_EXTS = ("jpg", "gif", "png", "bmp", "jpeg", "pdf", "zip", "rar")

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_VALUES = frozenset({"0", "false", "no", "off"})
_ENV_PROXY_LOCK = threading.Lock()
_READ_RETRY_ERRORS = (httpx.RemoteProtocolError, httpx.ConnectError)
_RECONCILE_BACKOFFS: tuple[float, ...] = (2.0, 5.0)
_SESSION_IDLE_WARNING_SECONDS = 25 * 60

_SESSION_EXPIRED_MSG = (
    "教务系统登录态已过期（通常不活跃数十分钟至数小时后失效）。"
    "请调用 start_login 获取验证码图片，引导用户回复 4 位验证码后调用 complete_login 重新登录。"
)
_GRADES_PAGE_SIZE = 200
_MIN_LEAVE_SERVER_PAGE_SIZE = 10
_MAX_LEAVE_PAGE_SIZE = 300
_FITNESS_PAGE_SIZE = 50
_MAX_LEAVE_REASON_LEN = 300
_DEFAULT_TOTAL_PERIODS = 12
_INACTIVE_LEAVE_STATUS_CODES = frozenset({"0", "4"})  # 0=退回, 4=审核不通过
_DELETABLE_LEAVE_STATUS_CODES = frozenset({"0", "1"})  # 0=退回, 1=未审核
_DELETABLE_LEAVE_STATUS_NAMES = frozenset({"退回", "未审核"})

_D1_RE = re.compile(r"""['"]?d1['"]?\s*[:=]\s*['"](\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}:\d{2})?)['"]""")
_D2_RE = re.compile(r"""['"]?d2['"]?\s*[:=]\s*['"](\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}:\d{2})?)['"]""")
_USER_ID_RE = re.compile(r"""data-userbh=["']([^"']+)["']""")
_USER_NAME_RE = re.compile(r"""data-userxm=["']([^"']+)["']""")
_XQJCS_EMPTY_RE = re.compile(r"var\s+xqjcsEmpty\s*=\s*'true'\s*===\s*'true'")
_XQJCDM_RE = re.compile(r"var\s+xqjcdm\s*=\s*'([^']+)'")
_MAXTS_RE = re.compile(r'var\s+maxts\s*=\s*parseInt\("(\d+)"\)')
_USED_TS_RE = re.compile(r'parseInt\("(\d+)"\);\s*\n\s*var\s+maxts')

_LEAVE_TYPE_ALIASES: dict[str, str] = {
    "01": "01",
    "1": "01",
    "事假": "01",
    "02": "02",
    "2": "02",
    "病假": "02",
    "03": "03",
    "3": "03",
    "竞训": "03",
}


class WyuJwxtError(Exception):
    """Base error for WYU academic system client."""


class SessionExpiredError(WyuJwxtError):
    """Raised when the user's browser session cookie is missing or expired."""


def sanitize_no_proxy(raw: str) -> str:
    """Remove bracketed IPv6 entries from NO_PROXY that crash httpx proxy parsing."""
    cleaned_entries: list[str] = []
    for item in (raw or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        if "[" in entry or "]" in entry:
            continue
        cleaned_entries.append(entry)
    return ",".join(cleaned_entries)


def create_http_client(
    base_url: str = DEFAULT_BASE_URL,
    *,
    cookies: dict[str, str] | None = None,
    timeout: float = 20.0,
    transport: httpx.BaseTransport | None = None,
    trust_env: bool | None = None,
) -> httpx.Client:
    """Create an httpx.Client that respects system/cloud proxies while sanitizing NO_PROXY.

    By default ``trust_env=True`` so cloud sandboxes (e.g. Muse) and proxied
    environments work out of the box. Any bracketed IPv6 entries in ``NO_PROXY``
    / ``no_proxy`` (which cause httpx to raise ``ValueError``) are temporarily
    stripped while constructing the client without dropping ``HTTP_PROXY`` /
    ``HTTPS_PROXY``. Set ``WYU_TRUST_ENV=false`` to force direct connections.
    """
    validated_url = validate_base_url(base_url)
    if trust_env is None:
        raw_flag = os.environ.get("WYU_TRUST_ENV")
        if raw_flag is None or not raw_flag.strip():
            use_trust_env = True
        else:
            use_trust_env = raw_flag.strip().lower() not in _FALSY_VALUES
    else:
        use_trust_env = trust_env

    kwargs: dict[str, Any] = {
        "base_url": validated_url,
        "headers": {
            "User-Agent": DEFAULT_UA,
            "Referer": f"{validated_url}/",
        },
        "timeout": timeout,
        "follow_redirects": True,
        "trust_env": use_trust_env,
    }
    if cookies is not None:
        kwargs["cookies"] = cookies
    if transport is not None:
        kwargs["transport"] = transport

    if not use_trust_env:
        return httpx.Client(**kwargs)

    with _ENV_PROXY_LOCK:
        saved_env: dict[str, str] = {}
        try:
            for key in ("NO_PROXY", "no_proxy"):
                raw_val = os.environ.get(key)
                if raw_val is not None and ("[" in raw_val or "]" in raw_val):
                    saved_env[key] = raw_val
                    os.environ[key] = sanitize_no_proxy(raw_val)
            try:
                return httpx.Client(**kwargs)
            except (ValueError, httpx.InvalidURL):
                kwargs["trust_env"] = False
                return httpx.Client(**kwargs)
        finally:
            for key, original in saved_env.items():
                os.environ[key] = original


def validate_base_url(url: str) -> str:
    """Validate that base_url strictly points to https://jxgl.wyu.edu.cn."""
    cleaned = (url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() != ALLOWED_HOST
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            f"不允许的教务系统地址 '{url}'：出于防 Cookie 泄露考虑，仅允许 https://{ALLOWED_HOST}。"
        )
    return f"https://{ALLOWED_HOST}"


def parse_cookie_string(raw_cookie: str) -> dict[str, str]:
    """Parse a Cookie header string (or bare JSESSIONID value) into a dict."""
    cleaned = raw_cookie.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    if not cleaned:
        return {}
    if "=" not in cleaned:
        return {"JSESSIONID": cleaned}

    cookies: dict[str, str] = {}
    for segment in cleaned.split(";"):
        segment = segment.strip()
        if not segment or "=" not in segment:
            continue
        name, value = segment.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def build_term_code(academic_year: int, semester: int) -> str:
    if semester not in (1, 2):
        raise ValueError("semester 必须为 1（秋季第一学期）或 2（春季第二学期）")
    return f"{academic_year}{semester:02d}"


def parse_term_code(term_code: str) -> tuple[int, int]:
    """Parse a 6-digit WYU term code like '202601' into (2026, 1)."""
    cleaned = str(term_code or "").strip()
    if len(cleaned) != 6 or not cleaned.isdigit():
        raise ValueError(f"无效的学年学期代码 '{term_code}'")
    year = int(cleaned[:4])
    semester = int(cleaned[4:])
    if semester not in (1, 2):
        raise ValueError(f"无效的学期编号 '{term_code}'")
    return year, semester


def infer_term_for_date(target_date: date | None = None) -> tuple[int, int]:
    """Infer (academic_year, semester) for a calendar date.

    WYU Semester 1 (Autumn) runs roughly Aug..Jan; Semester 2 (Spring) runs Feb..Jul.
    """
    d = target_date or date.today()
    if 2 <= d.month <= 7:
        return d.year - 1, 2
    if d.month == 1:
        return d.year - 1, 1
    return d.year, 1


def _build_schedule_date_range(academic_year: int, semester: int) -> tuple[str, str]:
    """Build the anchor week window required by getCalendarWeekDatas.

    WYU's calendar API requires a d1/d2 window around semester start (late Aug
    for semester 1, late Feb for semester 2) even when fetching full-term data.
    """
    year, month = (academic_year, 8) if semester == 1 else (academic_year + 1, 2)
    return (
        f"{year}-{month:02d}-22 00:00:00",
        f"{year}-{month:02d}-28 23:59:59",
    )


def _extract_schedule_date_range_from_html(html: str) -> tuple[str, str] | None:
    """Attempt to extract d1/d2 date bounds from the schedule page if present."""
    d1_match = _D1_RE.search(html)
    d2_match = _D2_RE.search(html)
    if not (d1_match and d2_match):
        return None
    d1, d2 = d1_match.group(1), d2_match.group(1)
    if len(d1) == 10:
        d1 = f"{d1} 00:00:00"
    if len(d2) == 10:
        d2 = f"{d2} 23:59:59"
    return d1, d2


def _extract_welcome_user(html: str) -> tuple[str, str] | None:
    user_id_match = _USER_ID_RE.search(html)
    user_name_match = _USER_NAME_RE.search(html)
    if not (user_id_match and user_name_match):
        return None
    return user_id_match.group(1), user_name_match.group(1)


def resolve_env_term_start_date(term_code: str) -> str | None:
    """Resolve optional semester week-1 Monday date from WYU_TERM_START_DATE.

    Supports either a single ISO date (e.g. ``2026-08-31``) or term-keyed pairs
    (e.g. ``202601=2026-08-31,202502=2026-02-23``).
    """
    raw = os.environ.get("WYU_TERM_START_DATE", "").strip()
    if not raw:
        return None
    if "=" not in raw:
        try:
            return date.fromisoformat(raw).isoformat()
        except ValueError:
            return None
    for part in raw.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        key, val = part.split("=", 1)
        if key.strip() == term_code:
            try:
                return date.fromisoformat(val.strip()).isoformat()
            except ValueError:
                return None
    return None


def _infer_term_start_date(courses: list[Course], week: int | None = None) -> str | None:
    """Infer Week-1 Monday ISO date from any course carrying an exact class date (qsrq)."""
    for course in courses:
        if not course.date or not (1 <= course.weekday <= 7):
            continue
        target_week = week if week is not None else (course.weeks[0] if len(course.weeks) == 1 else None)
        if target_week is None or target_week < 1:
            continue
        try:
            class_day = date.fromisoformat(course.date[:10])
        except ValueError:
            continue
        monday_week1 = class_day - timedelta(days=(target_week - 1) * 7 + (course.weekday - 1))
        return monday_week1.isoformat()
    return None


def normalize_leave_type(leave_type: str) -> str:
    """Normalize leave type name or code to '01' (事假), '02' (病假), or '03' (竞训)."""
    key = str(leave_type or "").strip()
    if key not in _LEAVE_TYPE_ALIASES:
        raise ValueError("leave_type 必须为 '事假'('01')、'病假'('02') 或 '竞训'('03')")
    return _LEAVE_TYPE_ALIASES[key]


def calculate_leave_duration(
    start_date: str,
    start_period: int,
    end_date: str,
    end_period: int,
    total_periods_per_day: int = _DEFAULT_TOTAL_PERIODS,
) -> tuple[str, int]:
    """Compute (days_str, total_periods) matching refreshTs() on add.page."""
    try:
        d_start = date.fromisoformat(start_date.strip())
        d_end = date.fromisoformat(end_date.strip())
    except ValueError as exc:
        raise ValueError("日期格式必须为 YYYY-MM-DD") from exc

    if total_periods_per_day <= 0:
        raise ValueError("每日总节次数必须大于 0")
    if not (1 <= start_period <= total_periods_per_day):
        raise ValueError(f"start_period 必须在 1 到 {total_periods_per_day} 之间")
    if not (1 <= end_period <= total_periods_per_day):
        raise ValueError(f"end_period 必须在 1 到 {total_periods_per_day} 之间")

    days = (d_end - d_start).days
    if days < 0:
        raise ValueError("请假结束日期不能早于起始日期")
    if days == 0 and start_period > end_period:
        raise ValueError("同一天请假时，结束节次不能早于起始节次")

    if days == 0:
        qjxss = end_period - start_period + 1
        allts = round(qjxss / total_periods_per_day, 2)
        return f"{allts:.2f}", qjxss

    qsts = round((total_periods_per_day - start_period + 1) / total_periods_per_day, 2)
    jsts = round(end_period / total_periods_per_day, 2)
    allts = qsts + days + jsts - 1
    qjxss = (days * total_periods_per_day + end_period - start_period) + 1
    return f"{allts:.2f}", qjxss


class WyuJwxtClient:
    """HTTP client backed by the locally persisted academic system session."""

    SCHEDULE_PAGE = "/new/student/xsgrkb/main.page"
    SCHEDULE_DATA = "/new/student/xsgrkb/getCalendarWeekDatas"
    GRADES_PAGE = "/new/student/xskccj/main.page"
    GRADES_LIST = "/new/student/xskccj/kccjList.page"
    GRADES_DATA = "/new/student/xskccj/kccjDatas"
    FITNESS_PAGE = "/new/student/xstccj"
    FITNESS_DATA = "/new/student/xstccj/datas"
    EXAMS_PAGE = "/new/student/xsksrw/list.page"
    EXAMS_DATA = "/new/student/xsksrw/paginateXsksrw"
    STUDENT_INFO_PAGE = "/new/student/xjkpxx/edit.page"
    LEAVE_PAGE = "/new/student/xsqjsq"
    LEAVE_DATA = "/new/student/xsqjsq/datas"
    LEAVE_ADD_PAGE = "/new/student/xsqjsq/add.page"
    LEAVE_ADD = "/new/student/xsqjsq/add"
    LEAVE_UPDATE_PAGE = "/new/student/xsqjsq/update.page"
    LEAVE_UPDATE = "/new/student/xsqjsq/update"
    LEAVE_DELETE = "/new/student/xsqjsq/delete"
    TEACHER_COMBO = "/new/combo/teaCombo"
    UPLOAD_FILE = "/new/upload/upload"
    WELCOME_PAGE = "/new/welcome.page"
    DESKTOP_PAGE = "/new/desktop"
    DESKTOP_NEWS_PAGE = "/new/desktop/news"
    DESKTOP_NEWS_DATA = "/new/desktop/newsData"
    DESKTOP_NOTICE_DETAIL = "/new/desktop/ggtzview.page"
    DESKTOP_STUDY_PROGRESS = "/new/desktop/xsxxqk"
    CALENDAR_PAGE = "/new/student/xlxx/xlxxlist.page"
    CALENDAR_DATA = "/new/xlxx/data"
    PLAN_PAGE = "/new/student/xsjxjh/main.page"
    PLAN_LIST_DATA = "/new/student/xsjxjh/xsjxjhDatas"
    PLAN_AUDIT_PAGE = "/new/student/xsjxjh/xsbysh.page"
    PLAN_CREDITS_DATA = "/new/student/xsjxjh/xsxfDatas"
    PLAN_COURSES_DATA = "/new/student/xsjxjh/xscjDatas"

    def __init__(
        self,
        session_file: Path,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = validate_base_url(base_url)
        self.session_file = session_file
        self.timeout = timeout
        self._transport = transport
        self._cookies: dict[str, str] = {}
        self._session_meta: dict[str, Any] = {}
        self._load_cookies()

    def _load_cookies(self) -> None:
        env_cookie = os.environ.get("WYU_COOKIE", "").strip()
        if env_cookie:
            self._cookies = parse_cookie_string(env_cookie)
            self._session_meta = {}
            return
        if not self.session_file.exists():
            self._cookies = {}
            self._session_meta = {}
            return
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
            cookies = data.get("cookies")
            if isinstance(cookies, dict):
                self._cookies = {str(k): str(v) for k, v in cookies.items()}
            self._session_meta = {
                "saved_at": data.get("saved_at"),
                "last_verified_at": data.get("last_verified_at"),
            }
        except (OSError, json.JSONDecodeError):
            self._cookies = {}
            self._session_meta = {}

    def _persist_session(self) -> None:
        payload: dict[str, Any] = {
            "base_url": self.base_url,
            "cookies": self._cookies,
        }
        if self._session_meta.get("saved_at") is not None:
            payload["saved_at"] = self._session_meta["saved_at"]
        if self._session_meta.get("last_verified_at") is not None:
            payload["last_verified_at"] = self._session_meta["last_verified_at"]
        write_private_text(
            self.session_file,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    def _touch_session_verified(self) -> None:
        now = time.time()
        self._session_meta["last_verified_at"] = now
        if self._session_meta.get("saved_at") is None:
            self._session_meta["saved_at"] = now
        if self._cookies and not os.environ.get("WYU_COOKIE", "").strip():
            try:
                self._persist_session()
            except OSError:
                pass

    def save_cookie_dict(self, cookies: dict[str, str]) -> dict[str, str]:
        cleaned = {str(k).strip(): str(v).strip() for k, v in cookies.items() if str(k).strip()}
        if not cleaned:
            raise WyuJwxtError("未能获取到有效 Cookie。")
        now = time.time()
        self._cookies = cleaned
        self._session_meta = {"saved_at": now, "last_verified_at": now}
        self._persist_session()
        return cleaned

    def save_cookie_string(self, raw_cookie: str) -> dict[str, str]:
        parsed = parse_cookie_string(raw_cookie)
        if not parsed:
            raise WyuJwxtError("未能从输入中解析出有效 Cookie。")
        return self.save_cookie_dict(parsed)

    def clear_session(self) -> bool:
        """Delete the local session file and clear in-memory cookies."""
        self._cookies = {}
        self._session_meta = {}
        if not self.session_file.exists():
            return False
        try:
            self.session_file.unlink()
            return True
        except OSError as exc:
            raise WyuJwxtError(f"删除本地会话文件失败：{exc}") from exc

    def _make_client(self) -> httpx.Client:
        if not self._cookies:
            raise SessionExpiredError(
                "尚未登录教务系统。请调用 start_login 获取验证码图片，"
                "引导用户回复 4 位验证码后调用 complete_login 完成登录。"
            )
        return create_http_client(
            base_url=self.base_url,
            cookies=self._cookies,
            timeout=self.timeout,
            transport=self._transport,
        )

    @staticmethod
    def _looks_like_login_page(resp: httpx.Response) -> bool:
        if resp.url.path in ("", "/", "/new/login"):
            return True
        text = resp.text[:1500]
        return 'id="login-form"' in text or ("五邑大学教务管理系统" in text and "verifycode" in text)

    def _ensure_not_login_page(self, resp: httpx.Response) -> None:
        if self._looks_like_login_page(resp):
            raise SessionExpiredError(_SESSION_EXPIRED_MSG)

    @staticmethod
    def _check_api_error(payload: Any, fallback_prefix: str) -> None:
        if isinstance(payload, dict) and isinstance(payload.get("code"), int) and payload["code"] < 0:
            raise WyuJwxtError(str(payload.get("message") or f"{fallback_prefix} code={payload['code']}"))

    def _get_text(
        self,
        client: httpx.Client,
        path: str,
        params: dict[str, Any] | None = None,
        referer: str | None = None,
        *,
        retry: bool = True,
    ) -> str:
        headers = {"Referer": referer} if referer else {}
        max_attempts = 2 if retry else 1
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                resp = client.get(path, params=params, headers=headers)
                resp.raise_for_status()
                self._ensure_not_login_page(resp)
                return resp.text
            except _READ_RETRY_ERRORS as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    time.sleep(0.3)
                    continue
                raise WyuJwxtError(f"请求 {path} 失败: {exc}") from exc
            except httpx.HTTPError as exc:
                raise WyuJwxtError(f"请求 {path} 失败: {exc}") from exc
        raise WyuJwxtError(f"请求 {path} 失败: {last_exc}")

    def _post_json(
        self,
        client: httpx.Client,
        path: str,
        data: dict[str, Any],
        referer: str,
        *,
        retry: bool = True,
    ) -> dict[str, Any]:
        headers = {
            "Referer": referer,
            "X-Requested-With": "XMLHttpRequest",
        }
        max_attempts = 2 if retry else 1
        last_exc: Exception | None = None
        resp: httpx.Response | None = None
        for attempt in range(max_attempts):
            try:
                resp = client.post(path, data=data, headers=headers)
                resp.raise_for_status()
                break
            except _READ_RETRY_ERRORS as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    time.sleep(0.3)
                    continue
                raise WyuJwxtError(f"请求 {path} 失败: {exc}") from exc
            except httpx.HTTPError as exc:
                raise WyuJwxtError(f"请求 {path} 失败: {exc}") from exc

        assert resp is not None
        self._ensure_not_login_page(resp)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise SessionExpiredError(
                "教务系统未返回 JSON 数据（通常是登录态已失效或被重定向到登录页）。"
            ) from exc

        self._check_api_error(payload, "教务系统返回错误")
        return payload

    def check_session(self) -> dict[str, Any]:
        """Verify whether the stored session is currently valid and report activity metrics."""
        self._load_cookies()
        if not self._cookies:
            return {
                "logged_in": False,
                "reason": (
                    "尚未登录教务系统。请调用 start_login 获取验证码图片，"
                    "引导用户回复 4 位验证码后调用 complete_login 完成登录。"
                ),
            }
        prev_verified = self._session_meta.get("last_verified_at")
        saved_at = self._session_meta.get("saved_at")
        now = time.time()
        idle_before_check = int(max(0.0, now - float(prev_verified))) if prev_verified else None

        try:
            with self._make_client() as client:
                html = self._get_text(client, self.WELCOME_PAGE)
        except WyuJwxtError as exc:
            return {"logged_in": False, "reason": str(exc)}

        user = _extract_welcome_user(html)
        if user is None:
            return {
                "logged_in": False,
                "reason": (
                    "教务系统登录态可能已过期，未能从欢迎页识别到当前登录用户信息。"
                    "请调用 start_login 重新获取验证码登录。"
                ),
            }

        self._touch_session_verified()
        student_id, name = user
        session_age = int(max(0.0, time.time() - float(saved_at))) if saved_at else None
        expiry_warning = (
            f"距离上次活跃已过去 {idle_before_check // 60} 分钟，教务系统会话可能随时过期，建议保持活跃或随时准备重登。"
            if idle_before_check is not None and idle_before_check >= _SESSION_IDLE_WARNING_SECONDS
            else None
        )
        return {
            "logged_in": True,
            "student_id": student_id,
            "name": name,
            "base_url": self.base_url,
            "session_age_seconds": session_age,
            "idle_seconds_before_check": idle_before_check,
            "expiry_warning": expiry_warning,
        }

    def get_schedule_with_meta(
        self,
        academic_year: int,
        semester: int,
        week: int | None = None,
        cached_term_start_date: str | None = None,
    ) -> tuple[list[Course], str | None]:
        """Fetch course timetable and resolve the term's Week-1 Monday date (YYYY-MM-DD)."""
        self._load_cookies()
        xnxqdm = build_term_code(academic_year, semester)
        d1, d2 = _build_schedule_date_range(academic_year, semester)
        referer = f"{self.base_url}{self.SCHEDULE_PAGE}"

        with self._make_client() as client:
            schedule_html = self._get_text(client, self.SCHEDULE_PAGE, params={"xnxqdm": xnxqdm})
            if extracted := _extract_schedule_date_range_from_html(schedule_html):
                d1, d2 = extracted
            result = self._post_json(
                client,
                self.SCHEDULE_DATA,
                data={
                    "xnxqdm": xnxqdm,
                    "zc": str(week) if week is not None else "",
                    "d1": d1,
                    "d2": d2,
                },
                referer=referer,
            )

            courses = [Course.from_raw(row) for row in (result.get("data") or []) if isinstance(row, dict)]
            if week is not None:
                courses = [c for c in courses if not c.weeks or week in c.weeks]

            term_start_date = (
                resolve_env_term_start_date(xnxqdm)
                or _infer_term_start_date(courses, week=week)
                or cached_term_start_date
            )

            if term_start_date is None and week is None and courses:
                all_weeks = [w for c in courses for w in c.weeks if w >= 1]
                probe_week = min(all_weeks) if all_weeks else 1
                try:
                    probe_result = self._post_json(
                        client,
                        self.SCHEDULE_DATA,
                        data={
                            "xnxqdm": xnxqdm,
                            "zc": str(probe_week),
                            "d1": d1,
                            "d2": d2,
                        },
                        referer=referer,
                    )
                    probe_courses = [
                        Course.from_raw(row)
                        for row in (probe_result.get("data") or [])
                        if isinstance(row, dict)
                    ]
                    term_start_date = _infer_term_start_date(probe_courses, week=probe_week)
                except WyuJwxtError:
                    term_start_date = None

        self._touch_session_verified()
        return courses, term_start_date

    def get_schedule(
        self,
        academic_year: int,
        semester: int,
        week: int | None = None,
    ) -> list[Course]:
        """Fetch course timetable for the specified term (and optional week)."""
        courses, _ = self.get_schedule_with_meta(academic_year, semester, week=week)
        return courses

    def get_grades(
        self,
        academic_year: int | None = None,
        semester: int | None = None,
    ) -> list[Grade]:
        """Fetch course grades (all terms if both academic_year and semester are None)."""
        if (academic_year is None) != (semester is None):
            raise ValueError("academic_year 和 semester 必须同时传入，或者同时省略（查询全部学期）")
        self._load_cookies()
        xnxqdm = (
            build_term_code(academic_year, semester)
            if academic_year is not None and semester is not None
            else ""
        )

        page = 1
        grades: list[Grade] = []
        referer = f"{self.base_url}{self.GRADES_PAGE}"

        with self._make_client() as client:
            self._get_text(client, self.GRADES_PAGE)
            try:
                resp = client.post(
                    self.GRADES_LIST,
                    data={"xnxqdm": xnxqdm},
                    headers={"Referer": referer, "X-Requested-With": "XMLHttpRequest"},
                )
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise WyuJwxtError(f"初始化成绩列表失败: {exc}") from exc

            while True:
                result = self._post_json(
                    client,
                    self.GRADES_DATA,
                    data={
                        "xnxqdm": xnxqdm,
                        "source": "kccjlist",
                        "page": str(page),
                        "rows": str(_GRADES_PAGE_SIZE),
                        "sort": "cjdm",
                        "order": "desc",
                    },
                    referer=referer,
                )
                rows = result.get("rows") or []
                grades.extend(Grade.from_raw(row) for row in rows if isinstance(row, dict))
                total = int(result.get("total") or 0)
                if not rows or page * _GRADES_PAGE_SIZE >= total:
                    break
                page += 1
        self._touch_session_verified()
        return grades

    def get_fitness_scores(self) -> list[FitnessScore]:
        """Fetch student physical fitness test scores (PII strictly filtered out)."""
        self._load_cookies()
        referer = f"{self.base_url}{self.FITNESS_PAGE}"
        page = 1
        records: list[FitnessScore] = []

        with self._make_client() as client:
            self._get_text(client, self.FITNESS_PAGE)
            while True:
                result = self._post_json(
                    client,
                    self.FITNESS_DATA,
                    data={
                        "page": str(page),
                        "rows": str(_FITNESS_PAGE_SIZE),
                        "sort": "xnxqdm",
                        "order": "desc",
                    },
                    referer=referer,
                )
                rows = result.get("rows") or []
                records.extend(FitnessScore.from_raw(row) for row in rows if isinstance(row, dict))
                total = int(result.get("total") or 0)
                if not rows or page * _FITNESS_PAGE_SIZE >= total:
                    break
                page += 1

        self._touch_session_verified()
        return records

    def get_exams(self, academic_year: int, semester: int) -> list[Exam]:
        """Fetch exam schedule for the specified term."""
        self._load_cookies()
        xnxqdm = build_term_code(academic_year, semester)
        referer = f"{self.base_url}{self.EXAMS_PAGE}"

        with self._make_client() as client:
            self._get_text(client, self.EXAMS_PAGE)
            result = self._post_json(
                client,
                self.EXAMS_DATA,
                data={"xnxqdm": xnxqdm},
                referer=referer,
            )

        self._touch_session_verified()
        return [Exam.from_raw(row) for row in (result.get("rows") or []) if isinstance(row, dict)]

    def get_student_info(self) -> StudentInfo:
        """Fetch student profile card."""
        self._load_cookies()
        with self._make_client() as client:
            welcome_html = self._get_text(client, self.WELCOME_PAGE)
            user = _extract_welcome_user(welcome_html)
            if user is None:
                raise SessionExpiredError("无法从欢迎页获取学号/姓名，请检查 Cookie 是否有效。")
            edit_html = self._get_text(client, self.STUDENT_INFO_PAGE)

        soup = BeautifulSoup(edit_html, "html.parser")
        fields: dict[str, str] = {}
        for tag in soup.find_all(["input", "select", "textarea"]):
            name = tag.get("name")
            if not name:
                continue
            value = str(tag.get("value") or "")
            if value == "":
                if tag.name == "select":
                    selected = tag.find("option", selected=True)
                    if selected:
                        value = str(selected.get("value") or "")
                elif tag.name == "textarea":
                    value = tag.get_text(strip=True)
            fields[str(name)] = value

        if not fields:
            raise WyuJwxtError("未能从学籍卡片页面解析出任何字段，教务系统页面结构可能已变更。")

        self._touch_session_verified()
        student_id, name = user
        return StudentInfo.from_welcome_and_form(student_id, name, fields)

    def get_leave_applications(
        self,
        page: int = 1,
        page_size: int = 100,
    ) -> tuple[list[LeaveApplication], int]:
        """Fetch student leave application records.

        WYU's EasyUI datagrid enforces a minimum page size of 10 rows. When the
        caller requests ``page_size < 10``, this method performs virtual
        pagination over backend 10-row pages and returns the exact slice.
        """
        if page < 1:
            raise ValueError("page 必须 >= 1")
        if page_size < 1 or page_size > _MAX_LEAVE_PAGE_SIZE:
            raise ValueError(f"page_size 必须在 1 到 {_MAX_LEAVE_PAGE_SIZE} 之间")
        self._load_cookies()
        referer = f"{self.base_url}{self.LEAVE_PAGE}"

        with self._make_client() as client:
            self._get_text(client, self.LEAVE_PAGE)
            if page_size >= _MIN_LEAVE_SERVER_PAGE_SIZE:
                result = self._post_json(
                    client,
                    self.LEAVE_DATA,
                    data={
                        "page": str(page),
                        "rows": str(page_size),
                        "sort": "k501.cjsj",
                        "order": "desc",
                    },
                    referer=referer,
                )
                rows = result.get("rows") or []
                applications = [LeaveApplication.from_raw(row) for row in rows if isinstance(row, dict)]
                total = int(result.get("total") or len(applications))
            else:
                srv_size = _MIN_LEAVE_SERVER_PAGE_SIZE
                start_idx = (page - 1) * page_size
                end_idx = start_idx + page_size
                first_srv_page = start_idx // srv_size + 1
                last_srv_page = (end_idx - 1) // srv_size + 1

                combined_rows: list[dict[str, Any]] = []
                total = 0
                for srv_page in range(first_srv_page, last_srv_page + 1):
                    result = self._post_json(
                        client,
                        self.LEAVE_DATA,
                        data={
                            "page": str(srv_page),
                            "rows": str(srv_size),
                            "sort": "k501.cjsj",
                            "order": "desc",
                        },
                        referer=referer,
                    )
                    total = int(result.get("total") or total)
                    page_rows = [row for row in (result.get("rows") or []) if isinstance(row, dict)]
                    combined_rows.extend(page_rows)
                    if len(page_rows) < srv_size:
                        break

                base_offset = (first_srv_page - 1) * srv_size
                slice_start = start_idx - base_offset
                slice_end = end_idx - base_offset
                applications = [
                    LeaveApplication.from_raw(row) for row in combined_rows[slice_start:slice_end]
                ]
                if total == 0:
                    total = len(applications)

        self._touch_session_verified()
        return applications, total

    def search_teachers(self, query: str = "") -> list[dict[str, str]]:
        """Search teachers via /new/combo/teaCombo (for 竞训 leave applications)."""
        self._load_cookies()
        referer = f"{self.base_url}{self.LEAVE_ADD_PAGE}?action=0"
        cleaned_query = query.strip()
        with self._make_client() as client:
            payload = self._post_json(
                client,
                self.TEACHER_COMBO,
                data={"q": cleaned_query} if cleaned_query else {},
                referer=referer,
            )
        self._touch_session_verified()
        rows = payload if isinstance(payload, list) else payload.get("rows") or payload.get("data") or []
        return [
            {
                "code": str(row.get("dm") or "").strip(),
                "name": str(row.get("mc") or "").strip(),
                "teacher_no": str(row.get("teabh") or "").strip(),
            }
            for row in rows
            if isinstance(row, dict)
        ]

    def _upload_leave_attachment(
        self,
        client: httpx.Client,
        file_path: Path,
        referer: str,
    ) -> tuple[str, str]:
        if not file_path.is_file():
            raise WyuJwxtError(f"附件文件不存在：{file_path}")
        ext = file_path.suffix.lstrip(".").lower()
        if ext not in ALLOWED_LEAVE_UPLOAD_EXTS:
            raise WyuJwxtError(
                f"不支持的附件格式 '{ext}'，允许格式为：{', '.join(ALLOWED_LEAVE_UPLOAD_EXTS)}"
            )
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        ext_param = ",".join(ALLOWED_LEAVE_UPLOAD_EXTS)
        try:
            with file_path.open("rb") as fh:
                resp = client.post(
                    self.UPLOAD_FILE,
                    params={"ext": ext_param},
                    files={"file": (file_path.name, fh, mime_type)},
                    headers={"Referer": referer, "X-Requested-With": "XMLHttpRequest"},
                )
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise WyuJwxtError(f"上传附件失败: {exc}") from exc

        self._ensure_not_login_page(resp)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise WyuJwxtError("上传附件接口未返回有效 JSON。") from exc
        self._check_api_error(payload, "上传附件失败")

        remote_path = str(payload.get("data") or "").strip() if isinstance(payload, dict) else ""
        if not remote_path:
            raise WyuJwxtError(f"上传附件未返回文件路径: {payload}")
        return file_path.name, remote_path

    def _find_matching_active_leave(
        self,
        start_date: str,
        start_period: int,
        end_date: str,
        end_period: int,
    ) -> LeaveApplication | None:
        """Look up an existing non-rejected leave application for the exact same slot."""
        try:
            apps, _ = self.get_leave_applications(page=1, page_size=20)
        except WyuJwxtError:
            return None
        s_date, e_date = start_date.strip(), end_date.strip()
        s_period, e_period = f"{start_period:02d}", f"{end_period:02d}"
        for app in apps:
            if app.audit_status_code in _INACTIVE_LEAVE_STATUS_CODES:
                continue
            if (
                app.start_date == s_date
                and app.end_date == e_date
                and app.start_period.zfill(2) == s_period
                and app.end_period.zfill(2) == e_period
            ):
                return app
        return None

    @staticmethod
    def _validate_leave_inputs(reason: str, leave_type: str, teacher_code: str) -> tuple[str, str]:
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValueError("请假原因不能为空")
        if len(cleaned_reason) > _MAX_LEAVE_REASON_LEN:
            raise ValueError(f"请假原因最多输入 {_MAX_LEAVE_REASON_LEN} 个字符")
        qjlxdm = normalize_leave_type(leave_type)
        if qjlxdm == "03" and not teacher_code.strip():
            raise ValueError("请假类型为'竞训'(03)时，必须提供带队教师代码 teacher_code")
        return cleaned_reason, qjlxdm

    @staticmethod
    def _parse_leave_form_constraints(add_html: str) -> tuple[int, int | None, int | None, list[str]]:
        if _XQJCS_EMPTY_RE.search(add_html):
            raise WyuJwxtError("校区未设置节次时间，教务系统当前禁止提交请假申请。")

        warnings: list[str] = []
        xqjcdm_match = _XQJCDM_RE.search(add_html)
        if xqjcdm_match:
            total_periods = len([p for p in xqjcdm_match.group(1).split(",") if p.strip()])
        else:
            if "qsrq" not in add_html and "qjlxdm" not in add_html:
                raise WyuJwxtError("未能识别请假申请表单页面，教务系统页面结构可能已变更。")
            total_periods = _DEFAULT_TOTAL_PERIODS
            warnings.append("未能从表单页面解析每日节次配置 xqjcdm，已回退使用默认 12 节。")

        maxts: int | None = None
        used_ts: int | None = None
        maxts_match = _MAXTS_RE.search(add_html)
        if maxts_match:
            maxts = int(maxts_match.group(1))
            used_match = _USED_TS_RE.search(add_html)
            if used_match:
                used_ts = int(used_match.group(1))
            else:
                used_ts = 0
                warnings.append("未能从表单页面解析本学期已请假天数，已跳过本地已用天数累加校验。")
        return total_periods, maxts, used_ts, warnings

    def _reconcile_leave_timeout(
        self,
        *,
        start_date: str,
        start_period: int,
        end_date: str,
        end_period: int,
        parse_warnings: list[str],
        cause: Exception,
    ) -> dict[str, Any]:
        reconciled = self._find_matching_active_leave(
            start_date=start_date,
            start_period=start_period,
            end_date=end_date,
            end_period=end_period,
        )
        if reconciled is None:
            raise WyuJwxtError(
                "提交请假请求超时，核对最近请假列表未发现新记录，可安全重试。"
            ) from cause
        return {
            "ok": True,
            "reconciled": True,
            "reconciled_after_timeout": True,
            "message": (
                "提交请求超时或传输中断，但核对请假列表发现该申请已成功入库"
                f"（ID={reconciled.application_id}，状态：{reconciled.audit_status}），请勿重复提交。"
            ),
            "existing_application": reconciled.model_dump(),
            **({"warnings": parse_warnings} if parse_warnings else {}),
        }

    def apply_leave(
        self,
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
        """Submit a student leave application via /new/student/xsqjsq/add."""
        cleaned_reason, qjlxdm = self._validate_leave_inputs(reason, leave_type, teacher_code)
        self._load_cookies()

        if not allow_duplicate:
            existing = self._find_matching_active_leave(
                start_date=start_date,
                start_period=start_period,
                end_date=end_date,
                end_period=end_period,
            )
            if existing is not None:
                raise WyuJwxtError(
                    f"检测到相同时间段的已有请假申请（ID={existing.application_id}，"
                    f"时间：{existing.start_date} 第{existing.start_period}节 ~ "
                    f"{existing.end_date} 第{existing.end_period}节，状态：{existing.audit_status}），"
                    "已阻止重复提交。如确需重复提交，请显式传入 allow_duplicate=True。"
                )

        add_referer = f"{self.base_url}{self.LEAVE_ADD_PAGE}?action=0"
        s_date, e_date = start_date.strip(), end_date.strip()
        s_period, e_period = f"{start_period:02d}", f"{end_period:02d}"

        with self._make_client() as client:
            add_html = self._get_text(
                client,
                self.LEAVE_ADD_PAGE,
                params={"action": "0"},
                referer=f"{self.base_url}{self.LEAVE_PAGE}",
            )
            total_periods, maxts, used_ts, parse_warnings = self._parse_leave_form_constraints(add_html)
            ts, qjxss = calculate_leave_duration(
                start_date=start_date,
                start_period=start_period,
                end_date=end_date,
                end_period=end_period,
                total_periods_per_day=total_periods,
            )
            if maxts is not None and used_ts is not None and int(float(ts)) + used_ts > maxts:
                raise WyuJwxtError(
                    f"已超出本学期最大请假天数（最大 {maxts} 天，已请假 {used_ts} 天，本次 {ts} 天）"
                )

            filename, filepath = (
                self._upload_leave_attachment(client, Path(attachment_path), referer=add_referer)
                if attachment_path
                else ("", "")
            )

            post_data: dict[str, Any] = {
                "action": "0",
                "pk": "",
                "qsrq": s_date,
                "jsrq": e_date,
                "qsjcdm": s_period,
                "jsjcdm": e_period,
                "qjxss": str(qjxss),
                "qjlxdm": qjlxdm,
                "ts": ts,
                "bz": cleaned_reason,
                "sflx": "0" if leave_campus else "1",
                "sfxwzs": "0" if off_campus_housing else "1",
                "filename": filename,
                "filepath": filepath,
            }
            if qjlxdm == "03":
                post_data["teadm"] = teacher_code.strip()

            try:
                result = self._post_json(
                    client, self.LEAVE_ADD, data=post_data, referer=add_referer, retry=False
                )
            except WyuJwxtError as exc:
                if isinstance(exc.__cause__, httpx.TransportError):
                    return self._reconcile_leave_timeout(
                        start_date=start_date,
                        start_period=start_period,
                        end_date=end_date,
                        end_period=end_period,
                        parse_warnings=parse_warnings,
                        cause=exc,
                    )
                raise

        self._touch_session_verified()
        return {
            "ok": True,
            "message": str(result.get("message") or "提交成功"),
            **({"warnings": parse_warnings} if parse_warnings else {}),
            "submitted": {
                "start_date": s_date,
                "start_period": s_period,
                "end_date": e_date,
                "end_period": e_period,
                "days": float(ts),
                "hours": qjxss,
                "leave_type_code": qjlxdm,
                "leave_campus": leave_campus,
                "off_campus_housing": off_campus_housing,
                "reason": cleaned_reason,
                "attachment_name": filename,
            },
            "raw_response": result,
        }

    def _find_leave_by_id(self, application_id: str) -> LeaveApplication | None:
        """Locate a leave application by its primary key (sqdm) across pages."""
        target_id = application_id.strip()
        page = 1
        page_size = 100
        while True:
            apps, total = self.get_leave_applications(page=page, page_size=page_size)
            for app in apps:
                if app.application_id == target_id:
                    return app
            if not apps or page * page_size >= total:
                return None
            page += 1

    @staticmethod
    def _is_deletable_leave(app: LeaveApplication) -> bool:
        status = (app.audit_status or "").strip()
        if status and status != "未知":
            return status in _DELETABLE_LEAVE_STATUS_NAMES
        code = (app.audit_status_code or "").strip()
        return code in _DELETABLE_LEAVE_STATUS_CODES

    def _reconcile_delete_transport_error(
        self,
        *,
        application_id: str,
        target: LeaveApplication,
        cause: Exception,
    ) -> dict[str, Any]:
        """Re-query leave applications with backoff after an uncertain delete transport error."""
        last_check_error: Exception | None = None
        for delay in _RECONCILE_BACKOFFS:
            if delay > 0:
                time.sleep(delay)
            try:
                remaining = self._find_leave_by_id(application_id)
            except SessionExpiredError:
                raise
            except WyuJwxtError as check_exc:
                last_check_error = check_exc
                continue

            if remaining is None:
                return {
                    "ok": True,
                    "reconciled": True,
                    "reconciled_after_timeout": isinstance(cause.__cause__, httpx.TimeoutException),
                    "verified_deleted": True,
                    "message": (
                        "删除请假请求传输中断或超时，但回查请假列表确认该申请"
                        f"（ID={application_id}）已成功删除。"
                    ),
                    "deleted_application": target.model_dump(),
                }
            raise WyuJwxtError(
                f"删除请假请求传输中断或超时，回查请假列表该申请（ID={application_id}）仍存在，可安全重试。"
            ) from cause

        raise WyuJwxtError(
            f"删除请假请求传输中断或超时，且多次回查请假列表均失败（{last_check_error}）。"
            f"删除结果不确定，请稍后调用 get_leave_applications 核对（ID={application_id}）后再决定是否重试。"
        ) from cause

    def delete_leave(self, application_id: str) -> dict[str, Any]:
        """Delete/revoke a pending or returned leave application via /new/student/xsqjsq/delete."""
        cleaned_id = application_id.strip()
        if not cleaned_id:
            raise ValueError("请假申请单号 application_id 不能为空")
        self._load_cookies()

        target = self._find_leave_by_id(cleaned_id)
        if target is None:
            raise WyuJwxtError(f"未找到请假申请记录（ID={cleaned_id}），无法删除。")
        if not self._is_deletable_leave(target):
            status_label = target.audit_status or target.audit_status_code or "未知状态"
            raise WyuJwxtError(
                f"请假申请（ID={cleaned_id}）当前状态为“{status_label}”，"
                "仅允许撤销/删除“未审核”或“退回”状态的申请。"
            )

        delete_referer = f"{self.base_url}{self.LEAVE_UPDATE_PAGE}?action=1&pk={cleaned_id}"
        post_data = {"action": "2", "pk": cleaned_id}

        with self._make_client() as client:
            try:
                result = self._post_json(
                    client,
                    self.LEAVE_DELETE,
                    data=post_data,
                    referer=delete_referer,
                    retry=False,
                )
            except WyuJwxtError as exc:
                if isinstance(exc.__cause__, httpx.TransportError):
                    return self._reconcile_delete_transport_error(
                        application_id=cleaned_id,
                        target=target,
                        cause=exc,
                    )
                raise

        self._touch_session_verified()
        remaining = self._find_leave_by_id(cleaned_id)
        if remaining is not None:
            raise WyuJwxtError(
                f"教务系统返回删除成功，但回查请假列表该申请（ID={cleaned_id}，"
                f"状态：{remaining.audit_status}）仍存在，请稍后核对。"
            )

        return {
            "ok": True,
            "verified_deleted": True,
            "message": str(result.get("message") or "删除申请成功"),
            "deleted_application": target.model_dump(),
            "raw_response": result,
        }

    @staticmethod
    def _parse_update_form_defaults(update_html: str) -> dict[str, str]:
        """Extract hidden/default fields (such as teadm, filename, filepath) from update.page."""
        defaults: dict[str, str] = {}
        soup = BeautifulSoup(update_html, "html.parser")
        for tag in soup.find_all(["input", "select", "textarea"]):
            name = str(tag.get("name") or tag.get("id") or "").strip()
            if not name:
                continue
            val = str(tag.get("value") or "").strip()
            if not val and tag.name == "textarea":
                val = tag.get_text(strip=True)
            if val:
                defaults[name] = val

        tea_match = re.search(r"var\s+teaDefaultVal\s*=\s*'([^']*)'", update_html)
        if tea_match and tea_match.group(1).strip():
            defaults["teadm"] = tea_match.group(1).strip()
        fname_match = re.search(r"var\s+fname\s*=\s*'([^']*)'", update_html)
        if fname_match and fname_match.group(1).strip():
            defaults["filename"] = fname_match.group(1).strip()
        return defaults

    def _reconcile_update_transport_error(
        self,
        *,
        application_id: str,
        expected: dict[str, Any],
        parse_warnings: list[str],
        cause: Exception,
    ) -> dict[str, Any]:
        last_check_error: Exception | None = None
        for delay in _RECONCILE_BACKOFFS:
            if delay > 0:
                time.sleep(delay)
            try:
                latest = self._find_leave_by_id(application_id)
            except SessionExpiredError:
                raise
            except WyuJwxtError as check_exc:
                last_check_error = check_exc
                continue

            if latest is not None and (
                latest.start_date == expected["start_date"]
                and latest.end_date == expected["end_date"]
                and latest.start_period.zfill(2) == expected["start_period"]
                and latest.end_period.zfill(2) == expected["end_period"]
                and latest.reason.strip() == expected["reason"]
                and latest.leave_type_code == expected["leave_type_code"]
            ):
                return {
                    "ok": True,
                    "reconciled": True,
                    "reconciled_after_timeout": isinstance(cause.__cause__, httpx.TimeoutException),
                    "message": (
                        "修改请假请求传输中断或超时，但回查请假列表确认该申请"
                        f"（ID={application_id}）已成功更新。"
                    ),
                    "updated_application": latest.model_dump(),
                    **({"warnings": parse_warnings} if parse_warnings else {}),
                }
            raise WyuJwxtError(
                f"修改请假请求传输中断或超时，回查请假列表该申请（ID={application_id}）尚未更新，可安全重试。"
            ) from cause

        raise WyuJwxtError(
            f"修改请假请求传输中断或超时，且多次回查请假列表均失败（{last_check_error}）。"
            f"修改结果不确定，请稍后调用 get_leave_applications 核对（ID={application_id}）。"
        ) from cause

    def update_leave(
        self,
        application_id: str,
        *,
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
    ) -> dict[str, Any]:
        """Update a pending or returned leave application via /new/student/xsqjsq/update."""
        cleaned_id = application_id.strip()
        if not cleaned_id:
            raise ValueError("请假申请单号 application_id 不能为空")
        self._load_cookies()

        target = self._find_leave_by_id(cleaned_id)
        if target is None:
            raise WyuJwxtError(f"未找到请假申请记录（ID={cleaned_id}），无法修改。")
        if not self._is_deletable_leave(target):
            status_label = target.audit_status or target.audit_status_code or "未知状态"
            raise WyuJwxtError(
                f"请假申请（ID={cleaned_id}）当前状态为“{status_label}”，"
                "仅允许修改“未审核”或“退回”状态的申请。"
            )

        update_referer = f"{self.base_url}{self.LEAVE_UPDATE_PAGE}?action=1&pk={cleaned_id}"
        with self._make_client() as client:
            update_html = self._get_text(
                client,
                self.LEAVE_UPDATE_PAGE,
                params={"action": "1", "pk": cleaned_id},
                referer=f"{self.base_url}{self.LEAVE_PAGE}",
            )
            total_periods, maxts, used_ts, parse_warnings = self._parse_leave_form_constraints(update_html)
            form_defaults = self._parse_update_form_defaults(update_html)

            eff_start_date = (start_date if start_date is not None else target.start_date).strip()
            eff_end_date = (end_date if end_date is not None else target.end_date).strip()
            eff_start_period = (
                int(start_period)
                if start_period is not None
                else int(target.start_period or 1)
            )
            eff_end_period = (
                int(end_period)
                if end_period is not None
                else int(target.end_period or 1)
            )
            eff_reason = reason if reason is not None else target.reason
            eff_leave_type = (
                leave_type
                if leave_type is not None
                else (target.leave_type_code or target.leave_type or "事假")
            )
            eff_leave_campus = target.leave_campus if leave_campus is None else leave_campus
            eff_off_campus = (
                target.off_campus_housing if off_campus_housing is None else off_campus_housing
            )
            eff_teacher_code = (
                teacher_code.strip()
                if teacher_code is not None
                else form_defaults.get("teadm", "")
            )

            cleaned_reason, qjlxdm = self._validate_leave_inputs(
                eff_reason, eff_leave_type, eff_teacher_code
            )
            ts, qjxss = calculate_leave_duration(
                start_date=eff_start_date,
                start_period=eff_start_period,
                end_date=eff_end_date,
                end_period=eff_end_period,
                total_periods_per_day=total_periods,
            )

            if maxts is not None and used_ts is not None:
                prev_days_int = int(target.days) if target.days is not None else 0
                adjusted_used = max(0, used_ts - prev_days_int)
                if int(float(ts)) + adjusted_used > maxts:
                    raise WyuJwxtError(
                        f"已超出本学期最大请假天数（最大 {maxts} 天，扣除原申请后已请假 {adjusted_used} 天，本次 {ts} 天）"
                    )

            if clear_attachment:
                filename, filepath = "", ""
            elif attachment_path:
                filename, filepath = self._upload_leave_attachment(
                    client, Path(attachment_path), referer=update_referer
                )
            else:
                filename = target.attachment_name or form_defaults.get("filename", "")
                filepath = target.attachment_path or form_defaults.get("uploadFile", "")

            s_period, e_period = f"{eff_start_period:02d}", f"{eff_end_period:02d}"
            post_data: dict[str, Any] = {
                "action": "1",
                "pk": cleaned_id,
                "qsrq": eff_start_date,
                "jsrq": eff_end_date,
                "qsjcdm": s_period,
                "jsjcdm": e_period,
                "qjxss": str(qjxss),
                "qjlxdm": qjlxdm,
                "ts": ts,
                "bz": cleaned_reason,
                "sflx": "0" if eff_leave_campus else "1",
                "sfxwzs": "0" if eff_off_campus else "1",
                "filename": filename,
                "filepath": filepath,
            }
            if qjlxdm == "03":
                post_data["teadm"] = eff_teacher_code

            expected_state = {
                "start_date": eff_start_date,
                "start_period": s_period,
                "end_date": eff_end_date,
                "end_period": e_period,
                "reason": cleaned_reason,
                "leave_type_code": qjlxdm,
            }

            try:
                result = self._post_json(
                    client,
                    self.LEAVE_UPDATE,
                    data=post_data,
                    referer=update_referer,
                    retry=False,
                )
            except WyuJwxtError as exc:
                if isinstance(exc.__cause__, httpx.TransportError):
                    return self._reconcile_update_transport_error(
                        application_id=cleaned_id,
                        expected=expected_state,
                        parse_warnings=parse_warnings,
                        cause=exc,
                    )
                raise

        self._touch_session_verified()
        latest = self._find_leave_by_id(cleaned_id)
        return {
            "ok": True,
            "message": str(result.get("message") or "修改申请成功"),
            **({"warnings": parse_warnings} if parse_warnings else {}),
            "previous_application": target.model_dump(),
            "updated_application": latest.model_dump() if latest is not None else None,
            "submitted": {
                "application_id": cleaned_id,
                "start_date": eff_start_date,
                "start_period": s_period,
                "end_date": eff_end_date,
                "end_period": e_period,
                "days": float(ts),
                "hours": qjxss,
                "leave_type_code": qjlxdm,
                "leave_campus": eff_leave_campus,
                "off_campus_housing": eff_off_campus,
                "reason": cleaned_reason,
                "attachment_name": filename,
            },
            "raw_response": result,
        }

    def get_notices(self, keyword: str = "") -> list[Notice]:
        """Fetch academic announcements from /new/desktop/newsData."""
        self._load_cookies()
        cleaned_kw = keyword.strip()
        referer = f"{self.base_url}{self.DESKTOP_NEWS_PAGE}"

        with self._make_client() as client:
            self._get_text(
                client,
                self.DESKTOP_NEWS_PAGE,
                referer=f"{self.base_url}{self.DESKTOP_PAGE}",
            )
            payload = self._post_json(
                client,
                self.DESKTOP_NEWS_DATA,
                data={"bt": cleaned_kw},
                referer=referer,
            )

        self._touch_session_verified()
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            rows = []
        return [Notice.from_raw(row) for row in rows if isinstance(row, dict)]

    def get_notice_detail(self, notice_id: str) -> Notice:
        """Fetch full text content of a specific notice via /new/desktop/ggtzview.page."""
        cleaned_id = notice_id.strip()
        if not cleaned_id:
            raise ValueError("公告 ID（notice_id）不能为空")
        self._load_cookies()
        referer = f"{self.base_url}{self.DESKTOP_NEWS_PAGE}"

        with self._make_client() as client:
            page_html = self._get_text(
                client,
                self.DESKTOP_NOTICE_DETAIL,
                params={"ggtzdm": cleaned_id},
                referer=referer,
            )

        soup = BeautifulSoup(page_html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()

        title = ""
        for selector in ("h1", "h2", "h3", ".title", ".notice-title", ".layui-card-header"):
            node = soup.select_one(selector)
            if node and node.get_text(strip=True):
                title = node.get_text(strip=True)
                break

        published_at = ""
        date_match = re.search(r"\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?", soup.get_text(" ", strip=True))
        if date_match:
            published_at = date_match.group(0)

        body_node = (
            soup.select_one(".layui-card-body")
            or soup.select_one("#content")
            or soup.select_one(".content")
            or soup.body
            or soup
        )
        lines = [line.strip() for line in body_node.get_text("\n").splitlines() if line.strip()]
        content = "\n".join(lines)

        self._touch_session_verified()
        return Notice(
            notice_id=cleaned_id,
            title=title or f"公告 {cleaned_id}",
            published_at=published_at,
            summary=content[:120] + ("..." if len(content) > 120 else ""),
            content=content,
        )

    @staticmethod
    def _parse_calendar_matrix(term_code: str, months_data: list[Any]) -> SchoolCalendar:
        """Parse /new/xlxx/data month matrix into a structured SchoolCalendar."""
        year, semester = parse_term_code(term_code)
        term_label = f"{year}-{year + 1}-{semester}"

        # week_num -> {iso_date: is_teaching_day}
        week_days: dict[int, dict[str, bool]] = {}
        special_by_date: dict[str, CalendarSpecialDay] = {}
        all_dates: set[str] = set()

        for month_block in months_data:
            if not isinstance(month_block, list):
                continue
            for row in month_block:
                if not isinstance(row, list) or not row:
                    continue
                first_cell = row[0] if isinstance(row[0], dict) else {}
                if first_cell.get("type") != "zc":
                    continue
                try:
                    week_num = int(str(first_cell.get("value") or "").strip())
                except ValueError:
                    continue
                if week_num < 1:
                    continue

                bucket = week_days.setdefault(week_num, {})
                for cell in row[1:]:
                    if not isinstance(cell, dict) or cell.get("type") != "day":
                        continue
                    iso_date = str(cell.get("fullText") or "").strip()[:10]
                    if not iso_date:
                        continue
                    try:
                        date.fromisoformat(iso_date)
                    except ValueError:
                        continue
                    is_teaching = str(cell.get("zt") or "").strip() == "1"
                    bucket[iso_date] = is_teaching
                    all_dates.add(iso_date)

                    remark = html_lib.unescape(str(cell.get("bz") or "")).strip()
                    if remark:
                        special_by_date[iso_date] = CalendarSpecialDay(
                            date=iso_date,
                            week=week_num,
                            is_teaching_day=is_teaching,
                            remark=remark,
                        )

        weeks: list[CalendarWeek] = []
        term_start_date: str | None = None
        for week_num in sorted(week_days.keys()):
            day_map = week_days[week_num]
            if not day_map:
                continue
            sorted_dates = sorted(day_map.keys())
            monday_date = ""
            for d_str in sorted_dates:
                if date.fromisoformat(d_str).weekday() == 0:
                    monday_date = d_str
                    break
            if not monday_date:
                # Fallback: infer Monday from the earliest date in this week
                first_d = date.fromisoformat(sorted_dates[0])
                monday_date = (first_d - timedelta(days=first_d.weekday())).isoformat()

            if week_num == 1:
                term_start_date = monday_date

            teaching_cnt = sum(1 for flag in day_map.values() if flag)
            rest_cnt = len(day_map) - teaching_cnt
            weeks.append(
                CalendarWeek(
                    week=week_num,
                    start_date=sorted_dates[0],
                    end_date=sorted_dates[-1],
                    monday_date=monday_date,
                    teaching_days=teaching_cnt,
                    rest_days=rest_cnt,
                )
            )

        sorted_all = sorted(all_dates)
        return SchoolCalendar(
            term_code=term_code,
            term=term_label,
            term_start_date=term_start_date,
            first_date=sorted_all[0] if sorted_all else None,
            last_date=sorted_all[-1] if sorted_all else None,
            total_weeks=len(weeks),
            weeks=weeks,
            special_days=[special_by_date[d] for d in sorted(special_by_date.keys())],
        )

    def get_school_calendar(
        self,
        academic_year: int | None = None,
        semester: int | None = None,
    ) -> SchoolCalendar:
        """Fetch official academic calendar from /new/xlxx/data."""
        if (academic_year is None) != (semester is None):
            raise ValueError("academic_year 和 semester 必须同时传入，或者同时省略以查询当前学期校历")
        self._load_cookies()
        referer = f"{self.base_url}{self.CALENDAR_PAGE}"

        with self._make_client() as client:
            cal_html = self._get_text(
                client,
                self.CALENDAR_PAGE,
                referer=f"{self.base_url}{self.WELCOME_PAGE}",
            )
            if academic_year is not None and semester is not None:
                xnxqdm = build_term_code(academic_year, semester)
            else:
                soup = BeautifulSoup(cal_html, "html.parser")
                selected_opt = soup.select_one("select#xnxqdm option[selected]")
                if selected_opt and selected_opt.get("value"):
                    xnxqdm = str(selected_opt["value"]).strip()
                else:
                    inf_year, inf_sem = infer_term_for_date()
                    xnxqdm = build_term_code(inf_year, inf_sem)

            payload = self._post_json(
                client,
                self.CALENDAR_DATA,
                data={"xnxqdm": xnxqdm},
                referer=referer,
            )

        self._touch_session_verified()
        months_data = payload.get("data") if isinstance(payload, dict) else []
        if not isinstance(months_data, list):
            months_data = []
        return self._parse_calendar_matrix(xnxqdm, months_data)

    @staticmethod
    def _parse_study_requirements(record: dict[str, Any]) -> list[GraduationRequirement]:
        requirements: list[GraduationRequirement] = []
        for idx in range(1, 16):
            desc = html_lib.unescape(str(record.get(f"tjmc{idx}") or "")).strip()
            if not desc:
                continue
            try:
                required = float(record.get(f"yqxf{idx}"))
            except (TypeError, ValueError):
                required = 0.0
            try:
                earned = float(record.get(f"tjz{idx}"))
            except (TypeError, ValueError):
                earned = 0.0
            remaining = round(max(0.0, required - earned), 2)
            requirements.append(
                GraduationRequirement(
                    index=idx,
                    description=desc,
                    required_credits=round(required, 2),
                    earned_credits=round(earned, 2),
                    remaining_credits=remaining,
                    is_met=earned >= required,
                )
            )
        return requirements

    def get_graduation_progress(self) -> GraduationProgress:
        """Fetch training plan requirements, credit category totals, and per-course completion status."""
        self._load_cookies()

        with self._make_client() as client:
            # 1. Fetch official graduation rule progress from /new/desktop/xsxxqk
            self._get_text(
                client,
                self.DESKTOP_PAGE,
                referer=f"{self.base_url}{self.WELCOME_PAGE}",
            )
            progress_payload = self._post_json(
                client,
                self.DESKTOP_STUDY_PROGRESS,
                data={},
                referer=f"{self.base_url}{self.DESKTOP_PAGE}",
            )

            records = progress_payload if isinstance(progress_payload, list) else (
                progress_payload.get("data") or progress_payload.get("rows") or []
                if isinstance(progress_payload, dict)
                else []
            )
            primary_record: dict[str, Any] = (
                records[0] if records and isinstance(records[0], dict) else {}
            )

            plan_id = str(primary_record.get("jxjhdm") or "").strip()
            plan_type = html_lib.unescape(str(primary_record.get("jhlxmc") or "培养方案")).strip()
            major = html_lib.unescape(str(primary_record.get("syzymc") or "")).strip()
            updated_at = str(primary_record.get("cjsj") or "").strip()
            requirements = self._parse_study_requirements(primary_record) if primary_record else []

            # Fallback: look up primary training plan from /new/student/xsjxjh/xsjxjhDatas
            if not plan_id:
                self._get_text(
                    client,
                    self.PLAN_PAGE,
                    referer=f"{self.base_url}{self.WELCOME_PAGE}",
                )
                plan_list = self._post_json(
                    client,
                    self.PLAN_LIST_DATA,
                    data={"page": "1", "rows": "20"},
                    referer=f"{self.base_url}{self.PLAN_PAGE}",
                )
                plan_rows = [
                    r for r in (plan_list.get("rows") or []) if isinstance(r, dict)
                ]
                chosen = next(
                    (r for r in plan_rows if str(r.get("jhlxdm") or "") == "01" or "培养方案" in str(r.get("jhlxmc") or "")),
                    plan_rows[0] if plan_rows else None,
                )
                if chosen:
                    plan_id = str(chosen.get("jxjhdm") or "").strip()
                    plan_type = html_lib.unescape(str(chosen.get("jhlxmc") or plan_type)).strip()
                    major = major or html_lib.unescape(str(chosen.get("sydx") or "")).strip()

            if not plan_id:
                raise WyuJwxtError("未能在教务系统中找到当前学生的培养方案（jxjhdm）。")

            # 2. Fetch credit category totals and per-course audit records
            audit_referer = f"{self.base_url}{self.PLAN_AUDIT_PAGE}?jxjhdm={plan_id}"
            self._get_text(
                client,
                self.PLAN_AUDIT_PAGE,
                params={"jxjhdm": plan_id},
                referer=f"{self.base_url}{self.PLAN_PAGE}",
            )

            xf_payload = self._post_json(
                client,
                self.PLAN_CREDITS_DATA,
                data={"jxjhdm": plan_id, "jhfxdm": ""},
                referer=audit_referer,
            )
            categories = [
                CreditCategorySummary.from_raw(row)
                for row in (xf_payload.get("rows") or [])
                if isinstance(row, dict)
            ]

            courses: list[PlanCourseStatus] = []
            page = 1
            page_size = _GRADES_PAGE_SIZE
            while True:
                cj_payload = self._post_json(
                    client,
                    self.PLAN_COURSES_DATA,
                    data={
                        "jxjhdm": plan_id,
                        "page": str(page),
                        "rows": str(page_size),
                    },
                    referer=audit_referer,
                )
                rows = cj_payload.get("rows") or []
                courses.extend(
                    PlanCourseStatus.from_raw(row)
                    for row in rows
                    if isinstance(row, dict)
                )
                total = int(cj_payload.get("total") or 0)
                if not rows or page * page_size >= total:
                    break
                page += 1

        in_plan_total = round(sum(c.in_plan_credits for c in categories), 2)
        out_plan_total = round(sum(c.out_of_plan_credits for c in categories), 2)
        self._touch_session_verified()

        return GraduationProgress(
            plan_id=plan_id,
            plan_type=plan_type,
            major=major,
            updated_at=updated_at,
            total_earned_credits=round(in_plan_total + out_plan_total, 2),
            in_plan_earned_credits=in_plan_total,
            out_of_plan_earned_credits=out_plan_total,
            requirements=requirements,
            credit_categories=categories,
            courses=courses,
        )
