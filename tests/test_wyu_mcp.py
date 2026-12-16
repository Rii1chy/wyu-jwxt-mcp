"""Unit tests for wyu-jwxt-mcp using anonymized fixture data."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from wyu_mcp import get_data_dir
from wyu_mcp.auth import (
    PendingLoginManager,
    clear_dotenv_credentials,
    load_dotenv_file,
    save_dotenv_credentials,
)
from wyu_mcp.cache import LocalCache
from wyu_mcp.client import (
    DEFAULT_BASE_URL,
    WyuJwxtClient,
    WyuJwxtError,
    _extract_schedule_date_range_from_html,
    calculate_leave_duration,
    create_http_client,
    normalize_leave_type,
    parse_cookie_string,
    validate_base_url,
)
from wyu_mcp.login_cli import encrypt_password
from wyu_mcp.models import Course, Exam, Grade, LeaveApplication, StudentInfo
from wyu_mcp.server import (
    BearerAuthMiddleware,
    _summarize_grades,
    build_http_app,
    is_loopback_host,
)


def test_validate_base_url_allowlist() -> None:
    assert validate_base_url("https://jxgl.wyu.edu.cn") == "https://jxgl.wyu.edu.cn"
    assert validate_base_url("https://jxgl.wyu.edu.cn/") == "https://jxgl.wyu.edu.cn"
    assert validate_base_url("https://JXGL.WYU.EDU.CN:443/") == "https://jxgl.wyu.edu.cn"

    for bad in [
        "http://jxgl.wyu.edu.cn",
        "https://evil.example.com",
        "https://jxgl.wyu.edu.cn.evil.com",
        "https://user:pass@jxgl.wyu.edu.cn",
        "https://jxgl.wyu.edu.cn/path",
        "https://jxgl.wyu.edu.cn:8443",
        "",
    ]:
        with pytest.raises(ValueError):
            validate_base_url(bad)


def test_parse_cookie_string() -> None:
    assert parse_cookie_string("ABC123") == {"JSESSIONID": "ABC123"}
    assert parse_cookie_string("Cookie: JSESSIONID=xyz; route=123") == {
        "JSESSIONID": "xyz",
        "route": "123",
    }
    assert parse_cookie_string("   ") == {}


def test_calculate_leave_duration() -> None:
    # Same day: 2 periods out of 12 -> 0.17 days, 2 hours
    days, hours = calculate_leave_duration("2026-10-10", 1, "2026-10-10", 2, 12)
    assert days == "0.17"
    assert hours == 2

    # Multi-day: Oct 10 period 7..12 (0.50) + Oct 11 full (1) + Oct 12 period 1..6 (0.50) = 2.00 days, 24 hours
    days2, hours2 = calculate_leave_duration("2026-10-10", 7, "2026-10-12", 6, 12)
    assert days2 == "2.00"
    assert hours2 == 24

    with pytest.raises(ValueError):
        calculate_leave_duration("2026-10-12", 1, "2026-10-10", 2)
    with pytest.raises(ValueError):
        calculate_leave_duration("2026-10-10", 5, "2026-10-10", 3)
    with pytest.raises(ValueError):
        calculate_leave_duration("2026/10/10", 1, "2026-10-10", 2)


def test_normalize_leave_type() -> None:
    assert normalize_leave_type("事假") == "01"
    assert normalize_leave_type("02") == "02"
    assert normalize_leave_type("竞训") == "03"
    with pytest.raises(ValueError):
        normalize_leave_type("年假")


def test_models_parsing_and_masking() -> None:
    course = Course.from_raw(
        {
            "kcmc": "数据结构",
            "teaxms": "张老师",
            "jxcdmc": "北主楼301",
            "qssj": "08:15",
            "jssj": "09:50",
            "jsxq": 2,  # Java Monday -> ISO 1
            "zc": "1-3,5",
            "xnxqdm": "202601",
            "kcbh": "CS101",
        }
    )
    assert course.weekday == 1
    assert course.weekday_name == "周一"
    assert course.weeks == [1, 2, 3, 5]

    grade = Grade.from_raw({"kcmc": "高等数学", "zcj": "92", "xf": "4.0", "xnxqmc": "2025-2026-1"})
    assert grade.credit == 4.0
    assert grade.score == "92"

    exam = Exam.from_raw({"kcmc": "高等数学", "ksrq": "2026-01-10", "kssj": "09:00-11:00", "kscdmc": "南主楼102"})
    assert exam.classroom == "南主楼102"

    info = StudentInfo.from_welcome_and_form(
        student_id="3123000001",
        name="测试学生",
        fields={
            "sfzh": "440700200501011234",
            "dh": "13800138000",
            "ksh": "23440701123456",
            "jtdz": "广东省江门市测试路1号",
        },
    )
    masked = info.to_output_dict(include_sensitive=False)
    assert "440700200501011234" not in masked["id_number"]
    assert "13800138000" not in masked["phone"]
    assert "测试路" not in masked["home_address"]

    leave = LeaveApplication.from_raw(
        {
            "sqdm": "SQ001",
            "qjlxdm": "01",
            "sflx": "0",
            "sfxwzs": "1",
            "qsrq": "2026-10-15",
            "qsjcdm": "01",
            "jsrq": "2026-10-15",
            "jsjcdm": "02",
            "ts": "0.17",
            "qjxss": "2",
            "shztdm": "1",
        }
    )
    assert leave.leave_campus is True
    assert leave.off_campus_housing is False
    assert leave.audit_status == "未审核"


def test_summarize_grades_excludes_non_numeric_with_note() -> None:
    grades = [
        {"course_name": "高数", "score": "90", "credit": 4.0},
        {"course_name": "英语", "score": "80", "credit": 2.0},
        {"course_name": "体育", "score": "良好", "credit": 1.0},
        {"course_name": "军训", "score": "通过", "credit": 2.0},
    ]
    summary = _summarize_grades(grades)
    assert summary["course_count"] == 4
    assert summary["numeric_course_count"] == 2
    assert summary["excluded_non_numeric_courses"] == 2
    assert summary["total_credits"] == 9.0
    assert summary["numeric_graded_credits"] == 6.0
    assert summary["weighted_average_score"] == 86.67
    assert "已排除 2 门" in summary["calculation_note"]


def test_extract_schedule_date_range_from_html() -> None:
    html = """<script>var d1 = "2026-09-01"; var d2 = "2026-09-07";</script>"""
    assert _extract_schedule_date_range_from_html(html) == (
        "2026-09-01 00:00:00",
        "2026-09-07 23:59:59",
    )
    assert _extract_schedule_date_range_from_html("<html>no dates</html>") is None


def test_import_cookie_file_and_clear_session(tmp_path: Path) -> None:
    session_file = tmp_path / ".session.json"
    cookie_src = tmp_path / "cookie.txt"
    cookie_src.write_text("JSESSIONID=FAKE_TOKEN_123", encoding="utf-8")

    client = WyuJwxtClient(session_file=session_file, base_url=DEFAULT_BASE_URL)
    parsed = client.import_cookie_file(cookie_src, delete_after=True)
    assert parsed == {"JSESSIONID": "FAKE_TOKEN_123"}
    assert not cookie_src.exists()
    assert session_file.exists()

    assert client.clear_session() is True
    assert not session_file.exists()
    assert client.clear_session() is False


def test_student_info_raises_when_page_structure_changed(tmp_path: Path) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(
        json.dumps({"base_url": DEFAULT_BASE_URL, "cookies": {"JSESSIONID": "OK"}}),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/welcome.page":
            return httpx.Response(200, text='<div data-userbh="3123000001" data-userxm="测试学生"></div>')
        if request.url.path == "/new/student/xjkpxx/edit.page":
            return httpx.Response(200, text="<html><body>改版后的空白页</body></html>")
        return httpx.Response(404)

    client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(WyuJwxtError, match="未能从学籍卡片页面解析出任何字段"):
        client.get_student_info()


def test_apply_leave_blocks_duplicate_and_reconciles_timeout(tmp_path: Path) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(
        json.dumps({"base_url": DEFAULT_BASE_URL, "cookies": {"JSESSIONID": "OK"}}),
        encoding="utf-8",
    )

    # Case 1: Active duplicate exists -> blocked before POST /add
    def dup_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave list</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "rows": [
                        {
                            "sqdm": "DUP001",
                            "qsrq": "2026-10-20",
                            "qsjcdm": "01",
                            "jsrq": "2026-10-20",
                            "jsjcdm": "02",
                            "shztdm": "1",
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected request: {request.url.path}")

    dup_client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(dup_handler),
    )
    with pytest.raises(WyuJwxtError, match="已阻止重复提交"):
        dup_client.apply_leave("2026-10-20", 1, "2026-10-20", 2, "复诊")

    # Case 2: POST /add times out, but re-query shows the leave was created
    state = {"created": False}

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave list</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            rows = (
                [
                    {
                        "sqdm": "NEW001",
                        "qsrq": "2026-10-21",
                        "qsjcdm": "03",
                        "jsrq": "2026-10-21",
                        "jsjcdm": "04",
                        "shztdm": "1",
                    }
                ]
                if state["created"]
                else []
            )
            return httpx.Response(200, json={"total": len(rows), "rows": rows})
        if request.url.path == "/new/student/xsqjsq/add.page":
            return httpx.Response(
                200,
                text="<script>var xqjcdm = '01,02,03,04,05,06,07,08,09,10,11,12';</script>",
            )
        if request.url.path == "/new/student/xsqjsq/add":
            state["created"] = True
            raise httpx.ReadTimeout("simulated timeout", request=request)
        return httpx.Response(404)

    timeout_client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(timeout_handler),
    )
    res = timeout_client.apply_leave("2026-10-21", 3, "2026-10-21", 4, "看病")
    assert res["ok"] is True
    assert res["reconciled_after_timeout"] is True
    assert res["existing_application"]["application_id"] == "NEW001"


def test_http_bearer_auth_and_host_policy() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("0.0.0.0") is False

    with pytest.raises(ValueError, match="必须设置环境变量 WYU_HTTP_TOKEN"):
        build_http_app(host="0.0.0.0", token="")

    async def dummy_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = BearerAuthMiddleware(dummy_app, token="secret-token")

    async def call_with_headers(headers: list[tuple[bytes, bytes]]) -> int:
        status_holder: dict[str, int] = {}

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.start":
                status_holder["status"] = msg["status"]

        await mw({"type": "http", "headers": headers}, receive, send)
        return status_holder["status"]

    assert asyncio.run(call_with_headers([])) == 401
    assert asyncio.run(call_with_headers([(b"authorization", b"Bearer wrong")])) == 401
    assert asyncio.run(call_with_headers([(b"authorization", b"Bearer secret-token")])) == 200


def test_data_dir_and_encrypt_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom = tmp_path / "custom_data"
    monkeypatch.setenv("WYU_DATA_DIR", str(custom))
    assert get_data_dir() == custom
    assert custom.exists()

    enc = encrypt_password("test1234", "abcd")
    assert len(enc) == 32
    assert all(ch in "0123456789abcdef" for ch in enc)

    cache = LocalCache(tmp_path / ".cache.db")
    cache.set("k", {"v": 1})
    val, age, fresh = cache.get("k", 60)
    assert val == {"v": 1}
    assert fresh is True
    assert age is not None


def test_create_http_client_handles_bracketed_ipv6_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,[::1],[fd00::]/8")
    monkeypatch.setenv("no_proxy", "localhost,[::1]")
    monkeypatch.delenv("WYU_TRUST_ENV", raising=False)

    with create_http_client(DEFAULT_BASE_URL) as client:
        assert client._trust_env is False

    monkeypatch.setenv("WYU_TRUST_ENV", "true")
    with create_http_client(DEFAULT_BASE_URL) as client:
        assert client is not None


def test_two_step_pending_login_and_saved_dotenv_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("WYU_USERNAME", raising=False)
    monkeypatch.delenv("WYU_PASSWORD", raising=False)
    monkeypatch.delenv("WYU_COOKIE", raising=False)

    png_bytes = b"\x89PNG\r\n\x1a\nfake-captcha-png"
    received_forms: list[dict[str, str]] = []
    mode = {"response_code": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(
                200,
                text="<html>login</html>",
                headers={"Set-Cookie": "JSESSIONID=PRELOGIN123; Path=/"},
            )
        if request.url.path == "/yzm":
            return httpx.Response(
                200,
                content=png_bytes,
                headers={"Content-Type": "image/png"},
            )
        if request.url.path == "/new/login":
            from urllib.parse import parse_qs

            parsed = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            received_forms.append(parsed)
            if mode["response_code"] == -302:
                return httpx.Response(200, json={"code": -302, "message": "需要扫码认证"})
            return httpx.Response(
                200,
                json={"code": 0, "message": "ok"},
                headers={"Set-Cookie": "JSESSIONID=AUTHED999; Path=/"},
            )
        if request.url.path == "/new/welcome.page":
            return httpx.Response(
                200,
                text='<div data-userbh="3123000001" data-userxm="张三"></div>',
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    session_file = tmp_path / ".session.json"
    client = WyuJwxtClient(session_file=session_file, base_url=DEFAULT_BASE_URL, transport=transport)
    manager = PendingLoginManager(
        data_dir=tmp_path,
        client=client,
        base_url=DEFAULT_BASE_URL,
        ttl_seconds=180,
        transport=transport,
    )

    # 1. First login: no saved credentials yet
    step1 = manager.start_login()
    assert step1["has_saved_credentials"] is False
    assert step1["mime_type"] == "image/png"
    assert step1["image_bytes"] == png_bytes
    cap_path = Path(step1["captcha_path"])
    assert cap_path.exists()

    special_pwd = 'P@ss#123"word'
    res1 = manager.complete_login(
        login_id=step1["login_id"],
        verify_code="ab12",
        username="3123000001",
        password=special_pwd,
        save_credentials=True,
    )
    assert res1["ok"] is True
    assert res1["logged_in"] is True
    assert res1["credentials_saved_to_dotenv"] is True
    assert res1["student_id"] == "3123000001"
    assert not cap_path.exists()
    assert received_forms[-1]["account"] == "3123000001"
    assert received_forms[-1]["pwd"] == encrypt_password(special_pwd, "ab12")

    # 2. Second login: reuses saved .env credentials with only 4-char verify_code
    step2 = manager.start_login()
    assert step2["has_saved_credentials"] is True
    assert step2["saved_username"] == "3123000001"
    res2 = manager.complete_login(login_id=step2["login_id"], verify_code="cd34")
    assert res2["ok"] is True
    assert res2["credential_source"] == "dotenv"
    assert received_forms[-1]["pwd"] == encrypt_password(special_pwd, "cd34")

    # 3. Secondary auth (-302) returns clear error and cleans up captcha
    mode["response_code"] = -302
    step3 = manager.start_login()
    cap3 = Path(step3["captcha_path"])
    res3 = manager.complete_login(login_id=step3["login_id"], verify_code="ef56")
    assert res3["ok"] is False
    assert res3["code"] == -302
    assert res3["error_type"] == "secondary_auth_required"
    assert not cap3.exists()

    # 4. Expired login_id raises WyuJwxtError
    short_mgr = PendingLoginManager(
        data_dir=tmp_path,
        client=client,
        base_url=DEFAULT_BASE_URL,
        ttl_seconds=-1,
        transport=transport,
    )
    step4 = short_mgr.start_login()
    with pytest.raises(WyuJwxtError, match="已过期"):
        short_mgr.complete_login(login_id=step4["login_id"], verify_code="gh78")

    # 5. Dotenv save/clear preserves unrelated keys
    env_file = tmp_path / ".env"
    env_file.write_text("WYU_BASE_URL=https://jxgl.wyu.edu.cn\n", encoding="utf-8")
    save_dotenv_credentials(env_file, "3123000001", special_pwd)
    loaded = load_dotenv_file(env_file)
    assert loaded["WYU_BASE_URL"] == "https://jxgl.wyu.edu.cn"
    assert loaded["WYU_PASSWORD"] == special_pwd
    assert clear_dotenv_credentials(env_file) is True
    after_clear = load_dotenv_file(env_file)
    assert "WYU_USERNAME" not in after_clear
    assert "WYU_PASSWORD" not in after_clear
    assert after_clear["WYU_BASE_URL"] == "https://jxgl.wyu.edu.cn"
