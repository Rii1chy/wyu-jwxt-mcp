"""HTTP client for Wuyi University (jxgl.wyu.edu.cn) academic system.

Supports academic queries (schedule, grades, exams, student profile, leave
records) and optional leave application submission. Authentication uses an
existing browser session cookie or the local interactive login helper.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from . import write_private_text
from .models import Course, Exam, Grade, LeaveApplication, StudentInfo

DEFAULT_BASE_URL = "https://jxgl.wyu.edu.cn"
ALLOWED_HOST = "jxgl.wyu.edu.cn"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ALLOWED_LEAVE_UPLOAD_EXTS = ("jpg", "gif", "png", "bmp", "jpeg", "pdf", "zip", "rar")

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})

_SESSION_EXPIRED_MSG = (
    "教务系统登录态已过期（通常不活跃数十分钟至数小时后失效）。"
    "请调用 start_login 获取验证码重新登录，或运行 wyu-login --web / 从浏览器导入新 Cookie"
    "（若触发二次扫码认证，请使用浏览器登录后导入 Cookie）。"
)
_GRADES_PAGE_SIZE = 200
_MAX_LEAVE_PAGE_SIZE = 300
_MAX_LEAVE_REASON_LEN = 300
_DEFAULT_TOTAL_PERIODS = 12
_INACTIVE_LEAVE_STATUS_CODES = frozenset({"0", "4"})  # 0=退回, 4=审核不通过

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


def create_http_client(
    base_url: str = DEFAULT_BASE_URL,
    *,
    cookies: dict[str, str] | None = None,
    timeout: float = 20.0,
    transport: httpx.BaseTransport | None = None,
    trust_env: bool | None = None,
) -> httpx.Client:
    """Create an httpx.Client safe for cloud containers with non-standard NO_PROXY entries.

    By default ``trust_env=False`` to avoid httpx crashing on bracketed IPv6
    entries in ``NO_PROXY`` (common in cloud sandboxes/Kubernetes). Set
    ``WYU_TRUST_ENV=true`` to opt back in; if httpx still raises ``ValueError``
    while parsing proxy env vars, we fall back to ``trust_env=False``.
    """
    validated_url = validate_base_url(base_url)
    if trust_env is None:
        raw_flag = os.environ.get("WYU_TRUST_ENV", "")
        use_trust_env = raw_flag.strip().lower() in _TRUTHY_VALUES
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

    try:
        return httpx.Client(**kwargs)
    except (ValueError, httpx.InvalidURL):
        if use_trust_env:
            kwargs["trust_env"] = False
            return httpx.Client(**kwargs)
        raise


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
    """HTTP client backed by a user-provided browser Cookie."""

    SCHEDULE_PAGE = "/new/student/xsgrkb/main.page"
    SCHEDULE_DATA = "/new/student/xsgrkb/getCalendarWeekDatas"
    GRADES_PAGE = "/new/student/xskccj/main.page"
    GRADES_LIST = "/new/student/xskccj/kccjList.page"
    GRADES_DATA = "/new/student/xskccj/kccjDatas"
    EXAMS_PAGE = "/new/student/xsksrw/list.page"
    EXAMS_DATA = "/new/student/xsksrw/paginateXsksrw"
    STUDENT_INFO_PAGE = "/new/student/xjkpxx/edit.page"
    LEAVE_PAGE = "/new/student/xsqjsq"
    LEAVE_DATA = "/new/student/xsqjsq/datas"
    LEAVE_ADD_PAGE = "/new/student/xsqjsq/add.page"
    LEAVE_ADD = "/new/student/xsqjsq/add"
    TEACHER_COMBO = "/new/combo/teaCombo"
    UPLOAD_FILE = "/new/upload/upload"
    WELCOME_PAGE = "/new/welcome.page"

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
        self._load_cookies()

    def _load_cookies(self) -> None:
        env_cookie = os.environ.get("WYU_COOKIE", "").strip()
        if env_cookie:
            self._cookies = parse_cookie_string(env_cookie)
            return
        if not self.session_file.exists():
            return
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
            cookies = data.get("cookies")
            if isinstance(cookies, dict):
                self._cookies = {str(k): str(v) for k, v in cookies.items()}
        except (OSError, json.JSONDecodeError):
            self._cookies = {}

    def save_cookie_dict(self, cookies: dict[str, str]) -> dict[str, str]:
        cleaned = {str(k).strip(): str(v).strip() for k, v in cookies.items() if str(k).strip()}
        if not cleaned:
            raise WyuJwxtError("未能获取到有效 Cookie。")
        self._cookies = cleaned
        write_private_text(
            self.session_file,
            json.dumps({"base_url": self.base_url, "cookies": cleaned}, ensure_ascii=False, indent=2),
        )
        return cleaned

    def save_cookie_string(self, raw_cookie: str) -> dict[str, str]:
        parsed = parse_cookie_string(raw_cookie)
        if not parsed:
            raise WyuJwxtError("未能从输入中解析出有效 Cookie，请粘贴浏览器中的 Cookie 或 JSESSIONID。")
        return self.save_cookie_dict(parsed)

    def import_cookie_file(self, file_path: Path, delete_after: bool = False) -> dict[str, str]:
        """Read a Cookie string from a local file and save it into the session file."""
        if not file_path.is_file():
            raise WyuJwxtError(f"Cookie 文件不存在：{file_path}")
        try:
            raw = file_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise WyuJwxtError(f"读取 Cookie 文件失败：{exc}") from exc
        parsed = self.save_cookie_string(raw)
        if delete_after:
            try:
                file_path.unlink()
            except OSError:
                pass
        return parsed

    def clear_session(self) -> bool:
        """Delete the local session file and clear in-memory cookies."""
        self._cookies = {}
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
                "尚未配置教务系统登录态。请调用 start_login 获取验证码登录，"
                "或运行 wyu-login --web / 从浏览器导入 Cookie。"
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
    ) -> str:
        headers = {"Referer": referer} if referer else {}
        try:
            resp = client.get(path, params=params, headers=headers)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise WyuJwxtError(f"请求 {path} 失败: {exc}") from exc

        self._ensure_not_login_page(resp)
        return resp.text

    def _post_json(
        self,
        client: httpx.Client,
        path: str,
        data: dict[str, Any],
        referer: str,
    ) -> dict[str, Any]:
        headers = {
            "Referer": referer,
            "X-Requested-With": "XMLHttpRequest",
        }
        try:
            resp = client.post(path, data=data, headers=headers)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise WyuJwxtError(f"请求 {path} 失败: {exc}") from exc

        self._ensure_not_login_page(resp)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise SessionExpiredError(
                "教务系统未返回 JSON 数据（通常是 Cookie 已失效或被重定向到登录页）。"
            ) from exc

        self._check_api_error(payload, "教务系统返回错误")
        return payload

    def check_session(self) -> dict[str, Any]:
        """Verify whether the stored session cookie is currently valid."""
        self._load_cookies()
        if not self._cookies:
            return {
                "logged_in": False,
                "reason": "未配置 Cookie，请先在浏览器登录 https://jxgl.wyu.edu.cn/ 并调用 set_session_cookie 导入。",
            }
        try:
            with self._make_client() as client:
                html = self._get_text(client, self.WELCOME_PAGE)
        except WyuJwxtError as exc:
            return {"logged_in": False, "reason": str(exc)}

        user = _extract_welcome_user(html)
        if user is None:
            return {
                "logged_in": False,
                "reason": "Cookie 可能已过期，未能从欢迎页识别到当前登录用户信息。",
            }
        student_id, name = user
        return {
            "logged_in": True,
            "student_id": student_id,
            "name": name,
            "base_url": self.base_url,
        }

    def get_schedule(
        self,
        academic_year: int,
        semester: int,
        week: int | None = None,
    ) -> list[Course]:
        """Fetch course timetable for the specified term (and optional week)."""
        self._load_cookies()
        xnxqdm = build_term_code(academic_year, semester)
        d1, d2 = _build_schedule_date_range(academic_year, semester)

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
                referer=f"{self.base_url}{self.SCHEDULE_PAGE}",
            )

        courses = [Course.from_raw(row) for row in (result.get("data") or []) if isinstance(row, dict)]
        if week is not None:
            courses = [c for c in courses if not c.weeks or week in c.weeks]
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
        return grades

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

        student_id, name = user
        return StudentInfo.from_welcome_and_form(student_id, name, fields)

    def get_leave_applications(
        self,
        page: int = 1,
        page_size: int = 100,
    ) -> tuple[list[LeaveApplication], int]:
        """Fetch student leave application records."""
        if page < 1:
            raise ValueError("page 必须 >= 1")
        if page_size < 1 or page_size > _MAX_LEAVE_PAGE_SIZE:
            raise ValueError(f"page_size 必须在 1 到 {_MAX_LEAVE_PAGE_SIZE} 之间")
        self._load_cookies()
        referer = f"{self.base_url}{self.LEAVE_PAGE}"

        with self._make_client() as client:
            self._get_text(client, self.LEAVE_PAGE)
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
            "reconciled_after_timeout": True,
            "message": (
                "提交请求超时，但核对请假列表发现该申请已成功入库"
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
                result = self._post_json(client, self.LEAVE_ADD, data=post_data, referer=add_referer)
            except WyuJwxtError as exc:
                if isinstance(exc.__cause__, httpx.TimeoutException):
                    return self._reconcile_leave_timeout(
                        start_date=start_date,
                        start_period=start_period,
                        end_date=end_date,
                        end_period=end_period,
                        parse_warnings=parse_warnings,
                        cause=exc,
                    )
                raise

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
