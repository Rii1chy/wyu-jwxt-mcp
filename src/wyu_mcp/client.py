"""Read-only HTTP client for Wuyi University (jxgl.wyu.edu.cn) academic system.

Authentication uses an existing browser session cookie supplied by the user
after logging into https://jxgl.wyu.edu.cn/ manually. No passwords are stored
and no CAPTCHA solving/bypassing is performed.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
from datetime import date
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from .models import Course, Exam, Grade, LeaveApplication, StudentInfo

DEFAULT_BASE_URL = "https://jxgl.wyu.edu.cn"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class WyuJwxtError(Exception):
    """Base error for WYU academic system client."""


class SessionExpiredError(WyuJwxtError):
    """Raised when the user's browser session cookie is missing or expired."""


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
        value = value.strip()
        if name:
            cookies[name] = value
    return cookies


def build_term_code(academic_year: int, semester: int) -> str:
    if semester not in (1, 2):
        raise ValueError("semester 必须为 1（秋季第一学期）或 2（春季第二学期）")
    return f"{academic_year}{semester:02d}"


def _build_schedule_date_range(academic_year: int, semester: int) -> tuple[str, str]:
    if semester == 1:
        year, month = academic_year, 8
    else:
        year, month = academic_year + 1, 2
    return (
        f"{year}-{month:02d}-22 00:00:00",
        f"{year}-{month:02d}-28 23:59:59",
    )


_LEAVE_TYPE_ALIASES = {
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

ALLOWED_LEAVE_UPLOAD_EXTS = ("jpg", "gif", "png", "bmp", "jpeg", "pdf", "zip", "rar")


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
    total_periods_per_day: int = 12,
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
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session_file = session_file
        self.timeout = timeout
        self._cookies: dict[str, str] = {}
        self._load_cookies()

    def _load_cookies(self) -> None:
        env_cookie = os.environ.get("WYU_COOKIE", "").strip()
        if env_cookie:
            self._cookies = parse_cookie_string(env_cookie)
            return
        if self.session_file.exists():
            try:
                data = json.loads(self.session_file.read_text(encoding="utf-8"))
                cookies = data.get("cookies")
                if isinstance(cookies, dict):
                    self._cookies = {str(k): str(v) for k, v in cookies.items()}
            except (OSError, json.JSONDecodeError):
                self._cookies = {}

    def save_cookie_string(self, raw_cookie: str) -> dict[str, str]:
        parsed = parse_cookie_string(raw_cookie)
        if not parsed:
            raise WyuJwxtError("未能从输入中解析出有效 Cookie，请粘贴浏览器中的 Cookie 或 JSESSIONID。")
        self._cookies = parsed
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        self.session_file.write_text(
            json.dumps({"base_url": self.base_url, "cookies": parsed}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return parsed

    def _make_client(self) -> httpx.Client:
        if not self._cookies:
            raise SessionExpiredError(
                "尚未配置教务系统登录态。请先在浏览器登录 https://jxgl.wyu.edu.cn/，"
                "复制 Cookie（或 JSESSIONID）后调用 set_session_cookie 工具导入。"
            )
        return httpx.Client(
            base_url=self.base_url,
            headers={
                "User-Agent": DEFAULT_UA,
                "Referer": f"{self.base_url}/",
            },
            cookies=self._cookies,
            timeout=self.timeout,
            follow_redirects=True,
        )

    def _looks_like_login_page(self, resp: httpx.Response) -> bool:
        final_path = resp.url.path
        if final_path in ("", "/", "/new/login"):
            return True
        text = resp.text[:1500]
        return 'id="login-form"' in text or "五邑大学教务管理系统" in text and "verifycode" in text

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

        if self._looks_like_login_page(resp):
            raise SessionExpiredError(
                "教务系统登录态已过期。请重新在浏览器登录 https://jxgl.wyu.edu.cn/ "
                "并更新 Cookie（调用 set_session_cookie）。"
            )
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

        if self._looks_like_login_page(resp):
            raise SessionExpiredError(
                "教务系统登录态已过期。请重新在浏览器登录 https://jxgl.wyu.edu.cn/ "
                "并更新 Cookie（调用 set_session_cookie）。"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise SessionExpiredError(
                "教务系统未返回 JSON 数据（通常是 Cookie 已失效或被重定向到登录页）。"
            ) from exc

        if isinstance(payload, dict) and isinstance(payload.get("code"), int) and payload["code"] < 0:
            raise WyuJwxtError(str(payload.get("message") or f"教务系统返回错误 code={payload['code']}"))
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
        except SessionExpiredError as exc:
            return {"logged_in": False, "reason": str(exc)}
        except WyuJwxtError as exc:
            return {"logged_in": False, "reason": str(exc)}

        user_id_match = re.search(r'''data-userbh=["']([^"']+)["']''', html)
        user_name_match = re.search(r'''data-userxm=["']([^"']+)["']''', html)
        if not user_id_match or not user_name_match:
            return {
                "logged_in": False,
                "reason": "Cookie 可能已过期，未能从欢迎页识别到当前登录用户信息。",
            }
        return {
            "logged_in": True,
            "student_id": user_id_match.group(1),
            "name": user_name_match.group(1),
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
            self._get_text(client, self.SCHEDULE_PAGE, params={"xnxqdm": xnxqdm})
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

        courses: list[Course] = []
        for row in result.get("data") or []:
            if isinstance(row, dict):
                courses.append(Course.from_raw(row))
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
        xnxqdm = build_term_code(academic_year, semester) if (academic_year is not None and semester is not None) else ""

        page_size = 200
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
                        "rows": str(page_size),
                        "sort": "cjdm",
                        "order": "desc",
                    },
                    referer=referer,
                )
                rows = result.get("rows") or []
                for row in rows:
                    if isinstance(row, dict):
                        grades.append(Grade.from_raw(row))
                total = int(result.get("total") or 0)
                if not rows or page * page_size >= total:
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

        exams: list[Exam] = []
        for row in result.get("rows") or []:
            if isinstance(row, dict):
                exams.append(Exam.from_raw(row))
        return exams

    def get_student_info(self) -> StudentInfo:
        """Fetch student profile card."""
        self._load_cookies()
        with self._make_client() as client:
            welcome_html = self._get_text(client, self.WELCOME_PAGE)
            user_id_match = re.search(r'''data-userbh=["']([^"']+)["']''', welcome_html)
            user_name_match = re.search(r'''data-userxm=["']([^"']+)["']''', welcome_html)
            if not user_id_match or not user_name_match:
                raise SessionExpiredError("无法从欢迎页获取学号/姓名，请检查 Cookie 是否有效。")

            edit_html = self._get_text(client, self.STUDENT_INFO_PAGE)

        soup = BeautifulSoup(edit_html, "html.parser")
        fields: dict[str, str] = {}
        for tag in soup.find_all(["input", "select", "textarea"]):
            name = tag.get("name")
            if not name:
                continue
            value = str(tag.get("value") or "")
            if value == "" and tag.name == "select":
                selected = tag.find("option", selected=True)
                if selected:
                    value = str(selected.get("value") or "")
            elif value == "" and tag.name == "textarea":
                value = tag.get_text(strip=True)
            fields[str(name)] = value

        return StudentInfo.from_welcome_and_form(
            user_id_match.group(1),
            user_name_match.group(1),
            fields,
        )

    def get_leave_applications(
        self,
        page: int = 1,
        page_size: int = 100,
    ) -> tuple[list[LeaveApplication], int]:
        """Fetch student leave application records."""
        if page < 1:
            raise ValueError("page 必须 >= 1")
        if page_size < 1 or page_size > 300:
            raise ValueError("page_size 必须在 1 到 300 之间")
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
        with self._make_client() as client:
            payload = self._post_json(
                client,
                self.TEACHER_COMBO,
                data={"q": query.strip()} if query.strip() else {},
                referer=referer,
            )
        rows = payload if isinstance(payload, list) else payload.get("rows") or payload.get("data") or []
        teachers: list[dict[str, str]] = []
        for row in rows:
            if isinstance(row, dict):
                teachers.append(
                    {
                        "code": str(row.get("dm") or "").strip(),
                        "name": str(row.get("mc") or "").strip(),
                        "teacher_no": str(row.get("teabh") or "").strip(),
                    }
                )
        return teachers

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

        if self._looks_like_login_page(resp):
            raise SessionExpiredError(
                "教务系统登录态已过期。请重新在浏览器登录 https://jxgl.wyu.edu.cn/ "
                "并更新 Cookie（调用 set_session_cookie）。"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise WyuJwxtError("上传附件接口未返回有效 JSON。") from exc
        if isinstance(payload, dict) and isinstance(payload.get("code"), int) and payload["code"] < 0:
            raise WyuJwxtError(str(payload.get("message") or f"上传附件失败 code={payload['code']}"))
        remote_path = str(payload.get("data") or "").strip() if isinstance(payload, dict) else ""
        if not remote_path:
            raise WyuJwxtError(f"上传附件未返回文件路径: {payload}")
        return file_path.name, remote_path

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
    ) -> dict[str, Any]:
        """Submit a student leave application via /new/student/xsqjsq/add."""
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValueError("请假原因不能为空")
        if len(cleaned_reason) > 300:
            raise ValueError("请假原因最多输入 300 个字符")

        qjlxdm = normalize_leave_type(leave_type)
        if qjlxdm == "03" and not teacher_code.strip():
            raise ValueError("请假类型为'竞训'(03)时，必须提供带队教师代码 teacher_code")

        self._load_cookies()
        add_referer = f"{self.base_url}{self.LEAVE_ADD_PAGE}?action=0"

        with self._make_client() as client:
            add_html = self._get_text(
                client,
                self.LEAVE_ADD_PAGE,
                params={"action": "0"},
                referer=f"{self.base_url}{self.LEAVE_PAGE}",
            )
            if re.search(r"var\s+xqjcsEmpty\s*=\s*'true'\s*===\s*'true'", add_html):
                raise WyuJwxtError("校区未设置节次时间，教务系统当前禁止提交请假申请。")

            xqjcdm_match = re.search(r"var\s+xqjcdm\s*=\s*'([^']+)'", add_html)
            total_periods = (
                len([p for p in xqjcdm_match.group(1).split(",") if p.strip()])
                if xqjcdm_match
                else 12
            )
            ts, qjxss = calculate_leave_duration(
                start_date=start_date,
                start_period=start_period,
                end_date=end_date,
                end_period=end_period,
                total_periods_per_day=total_periods,
            )

            maxts_match = re.search(r'var\s+maxts\s*=\s*parseInt\("(\d+)"\)', add_html)
            used_match = re.search(r'parseInt\("(\d+)"\);\s*\n\s*var\s+maxts', add_html)
            if maxts_match:
                maxts = int(maxts_match.group(1))
                used_ts = int(used_match.group(1)) if used_match else 0
                if int(float(ts)) + used_ts > maxts:
                    raise WyuJwxtError(
                        f"已超出本学期最大请假天数（最大 {maxts} 天，已请假 {used_ts} 天，本次 {ts} 天）"
                    )

            filename = ""
            filepath = ""
            if attachment_path:
                filename, filepath = self._upload_leave_attachment(
                    client, Path(attachment_path), referer=add_referer
                )

            post_data: dict[str, Any] = {
                "action": "0",
                "pk": "",
                "qsrq": start_date.strip(),
                "jsrq": end_date.strip(),
                "qsjcdm": f"{start_period:02d}",
                "jsjcdm": f"{end_period:02d}",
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

            result = self._post_json(
                client,
                self.LEAVE_ADD,
                data=post_data,
                referer=add_referer,
            )

        return {
            "ok": True,
            "message": str(result.get("message") or "提交成功"),
            "submitted": {
                "start_date": start_date.strip(),
                "start_period": f"{start_period:02d}",
                "end_date": end_date.strip(),
                "end_period": f"{end_period:02d}",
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
