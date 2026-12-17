"""Unit tests for wyu-jwxt-mcp using anonymized fixture data."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import mcp.types as types
import pytest

import wyu_mcp.server as server_mod
from wyu_mcp import get_data_dir
from wyu_mcp.auth import (
    PendingLoginManager,
    clear_dotenv_credentials,
    encrypt_password,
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
    sanitize_no_proxy,
    validate_base_url,
)
from wyu_mcp.models import Course, Exam, FitnessScore, Grade, LeaveApplication, StudentInfo
from wyu_mcp.server import (
    BearerAuthMiddleware,
    _attach_course_dates,
    _compute_current_week,
    _detect_schedule_conflicts,
    _diff_grades,
    _enrich_exams_with_countdown,
    _summarize_grades,
    _summarize_leaves,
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


def test_save_cookie_and_clear_session(tmp_path: Path) -> None:
    session_file = tmp_path / ".session.json"
    client = WyuJwxtClient(session_file=session_file, base_url=DEFAULT_BASE_URL)
    parsed = client.save_cookie_string("JSESSIONID=FAKE_TOKEN_123")
    assert parsed == {"JSESSIONID": "FAKE_TOKEN_123"}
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
    assert sanitize_no_proxy("localhost,127.0.0.1,[::1],[fd00::]/8,.local") == "localhost,127.0.0.1,.local"

    raw_no_proxy = "localhost,127.0.0.1,[::1],[fd00::]/8"
    for _k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(_k, raising=False)
    monkeypatch.setenv("NO_PROXY", raw_no_proxy)
    monkeypatch.setenv("no_proxy", raw_no_proxy)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.delenv("WYU_TRUST_ENV", raising=False)

    # Default trust_env=True sanitizes NO_PROXY while keeping proxy env active
    with create_http_client(DEFAULT_BASE_URL) as client:
        assert client._trust_env is True
        proxy_urls = [
            str(getattr(getattr(m, "_pool", None), "_proxy_url", ""))
            for m in client._mounts.values()
        ]
        assert any("127.0.0.1" in u and "7890" in u for u in proxy_urls)
    # Original process env is restored untouched
    assert httpx._utils.os.environ["NO_PROXY"] == raw_no_proxy

    # Explicit opt-out disables trust_env
    monkeypatch.setenv("WYU_TRUST_ENV", "false")
    with create_http_client(DEFAULT_BASE_URL) as client:
        assert client._trust_env is False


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


def test_start_login_retries_on_disconnect_and_cleans_old_captcha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("wyu_mcp.auth._START_LOGIN_BACKOFFS", (0.0, 0.0))
    png_bytes = b"\x89PNG\r\n\x1a\nretry-captcha"
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return httpx.Response(200, text="<html>login</html>", headers={"Set-Cookie": "JSESSIONID=RETRYOK"})
        if request.url.path == "/yzm":
            return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = WyuJwxtClient(session_file=tmp_path / ".session.json", base_url=DEFAULT_BASE_URL, transport=transport)
    manager = PendingLoginManager(data_dir=tmp_path, client=client, base_url=DEFAULT_BASE_URL, transport=transport)

    first = manager.start_login()
    assert attempts["count"] == 3
    first_cap = Path(first["captcha_path"])
    assert first_cap.exists()

    # Calling start_login again immediately deletes the old captcha file and pending record
    second = manager.start_login()
    second_cap = Path(second["captcha_path"])
    assert not first_cap.exists()
    assert second_cap.exists()
    assert list(tmp_path.glob(".captcha_*")) == [second_cap]


def test_leave_virtual_pagination(tmp_path: Path) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(
        json.dumps({"base_url": DEFAULT_BASE_URL, "cookies": {"JSESSIONID": "OK"}}),
        encoding="utf-8",
    )
    all_rows = [
        {
            "sqdm": f"SQ{i:03d}",
            "qjlxdm": "01",
            "qsrq": "2026-10-01",
            "qsjcdm": "01",
            "jsrq": "2026-10-01",
            "jsjcdm": "02",
            "shztdm": "2" if i > 1 else "1",
        }
        for i in range(1, 23)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            from urllib.parse import parse_qs

            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            page = int(form["page"])
            # Simulate WYU backend enforcing minimum 10 rows per page
            rows_per_page = max(10, int(form["rows"]))
            start = (page - 1) * rows_per_page
            return httpx.Response(
                200,
                json={"total": len(all_rows), "rows": all_rows[start : start + rows_per_page]},
            )
        return httpx.Response(404)

    client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )

    p1, total1 = client.get_leave_applications(page=1, page_size=5)
    assert total1 == 22
    assert [a.application_id for a in p1] == ["SQ001", "SQ002", "SQ003", "SQ004", "SQ005"]

    p2, total2 = client.get_leave_applications(page=2, page_size=5)
    assert total2 == 22
    assert [a.application_id for a in p2] == ["SQ006", "SQ007", "SQ008", "SQ009", "SQ010"]

    # Cross server page boundary (items 8..14)
    p_cross, total_cross = client.get_leave_applications(page=2, page_size=7)
    assert total_cross == 22
    assert [a.application_id for a in p_cross] == [
        "SQ008", "SQ009", "SQ010", "SQ011", "SQ012", "SQ013", "SQ014",
    ]


def test_fitness_scores_parsing_and_pii_filtering() -> None:
    raw_male = {
        "xnxqdm": "202601",
        "xnxqmc": "2026-2027-1",
        "xbdm": "1",
        "zf": "70.7",
        "dj": "及格",
        "cjbzmc": "无",
        "fjf": "0",
        "sg": "175.9",
        "tz": "65.6",
        "tzpf": "100",
        "tzdj": "正常",
        "fhl": "3623",
        "fhlpf": "66",
        "fhldj": "及格",
        "wsm": "7.0",
        "wsmpf": "80",
        "wsmdj": "良好",
        "ldty": "225",
        "ldtypf": "66",
        "ldtydj": "及格",
        "zwtqq": "13.1",
        "zwtqqpf": "72",
        "zwtqqdj": "及格",
        "yqmorbbm": "268",
        "yqmorbbmpf": "62",
        "yqmorbbmdj": "及格",
        "ytxsorywqz": "8",
        "ytxsorywqzpf": "40",
        "ytxsorywqzdj": "不及格",
        # Sensitive PII fields that MUST be stripped
        "sfzh": "440700200501011234",
        "dh": "13800138000",
        "jtdz": "广东省江门市某小区1栋",
        "csrq": "2005-01-01",
        "xsbh": "3123000001",
        "xsxm": "张三",
    }
    score = FitnessScore.from_raw(raw_male)
    dumped = score.model_dump()
    assert dumped["term"] == "2026-2027-1"
    assert dumped["total_score"] == 70.7
    assert dumped["grade_level"] == "及格"
    assert dumped["endurance_run_item"] == "1000米跑"
    assert dumped["strength_item"] == "引体向上"
    serialized = json.dumps(dumped, ensure_ascii=False)
    for secret in ("440700200501011234", "13800138000", "某小区", "2005-01-01", "3123000001", "张三"):
        assert secret not in serialized


def test_schedule_dates_and_conflict_detection(tmp_path: Path) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(
        json.dumps({"base_url": DEFAULT_BASE_URL, "cookies": {"JSESSIONID": "OK"}}),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsgrkb/main.page":
            return httpx.Response(200, text="<html>schedule</html>")
        if request.url.path == "/new/student/xsgrkb/getCalendarWeekDatas":
            from urllib.parse import parse_qs

            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            zc = form.get("zc", "")
            if zc == "":
                # Full-term query has qsrq=None, triggering week probe
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "kcmc": "管理运筹学",
                                "teaxms": "李老师",
                                "jxcdmc": "北主楼1104",
                                "qssj": "10:10",
                                "jssj": "11:50",
                                "jsxq": "4",  # Wednesday (ISO 3)
                                "zc": "1-16",
                                "qsrq": None,
                            },
                            {
                                "kcmc": "选修实验课",
                                "teaxms": "王老师",
                                "jxcdmc": "实验楼202",
                                "qssj": "10:10",
                                "jssj": "11:50",
                                "jsxq": "4",  # Wednesday (ISO 3)
                                "zc": "15-16",
                                "qsrq": None,
                            },
                        ]
                    },
                )
            # Single-week probe returns exact qsrq
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "kcmc": "管理运筹学",
                            "jsxq": "4",
                            "zc": "1-16",
                            "qsrq": "2026-09-02",  # Week 1 Wednesday -> Week 1 Monday is 2026-08-31
                        }
                    ]
                },
            )
        return httpx.Response(404)

    client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    courses, term_start = client.get_schedule_with_meta(2026, 1, week=None)
    assert term_start == "2026-08-31"
    assert _compute_current_week(term_start, date(2026, 12, 16)) == 16

    dumped = [c.model_dump() for c in courses]
    enriched = _attach_course_dates(dumped, term_start, week_filter=16)
    assert enriched[0]["date"] == "2026-12-16"

    conflicts = _detect_schedule_conflicts(dumped, week_filter=None)
    assert len(conflicts) == 1
    assert conflicts[0]["weekday"] == 3
    assert conflicts[0]["overlap_weeks"] == [15, 16]
    assert conflicts[0]["overlap_time"] == "10:10-11:50"


def test_grade_diff_exam_countdown_and_leave_summary() -> None:
    prev = [
        {"term": "2026-2027-1", "course_code": "C01", "course_name": "运筹学", "score": "85", "gpa": 3.5, "credit": 3.0, "exam_type": "正常考试"},
    ]
    curr = [
        {"term": "2026-2027-1", "course_code": "C01", "course_name": "运筹学", "score": "88", "gpa": 3.8, "credit": 3.0, "exam_type": "正常考试"},
        {"term": "2026-2027-1", "course_code": "C02", "course_name": "操作系统", "score": "92", "gpa": 4.2, "credit": 3.5, "exam_type": "正常考试"},
    ]
    diff = _diff_grades(prev, curr)
    assert diff["has_changes"] is True
    assert diff["added_count"] == 1
    assert diff["updated_count"] == 1
    assert diff["added"][0]["course_name"] == "操作系统"
    assert diff["updated"][0]["previous"]["score"] == "85"
    assert diff["updated"][0]["current"]["score"] == "88"

    exams = _enrich_exams_with_countdown(
        [
            {"course_name": "A", "date": "2026-12-15"},
            {"course_name": "B", "date": "2026-12-16"},
            {"course_name": "C", "date": "2026-12-20"},
        ],
        today_date=date(2026, 12, 16),
    )
    assert [(e["days_until"], e["status"]) for e in exams] == [
        (-1, "finished"),
        (0, "today"),
        (4, "upcoming"),
    ]

    sample_leaves = [
        {"audit_status_code": "1", "audit_status": "未审核"},
        {"audit_status_code": "2", "audit_status": "审核通过"},
        {"audit_status_code": "2", "audit_status": "审核通过"},
    ]
    leave_summary = _summarize_leaves(sample_leaves, total=3)
    assert leave_summary["pending_count"] == 1
    assert leave_summary["status_counts"] == {"未审核": 1, "审核通过": 2}
    assert leave_summary["scope"] == "all"
    assert leave_summary["is_partial"] is False
    assert leave_summary["sampled_count"] == 3
    assert leave_summary["total_records"] == 3

    partial_summary = _summarize_leaves(sample_leaves, total=10)
    assert partial_summary["pending_count"] == 1
    assert partial_summary["scope"] == "current_page"
    assert partial_summary["is_partial"] is True
    assert partial_summary["sampled_count"] == 3
    assert partial_summary["total_records"] == 10
    assert "当前页" in partial_summary["note"]


def test_mcp_tools_structured_output_and_is_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nmcp-test"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text="<html>login</html>", headers={"Set-Cookie": "JSESSIONID=PRE"})
        if request.url.path == "/yzm":
            return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    test_client = WyuJwxtClient(session_file=tmp_path / ".session.json", base_url=DEFAULT_BASE_URL, transport=transport)
    test_cache = LocalCache(db_path=tmp_path / ".cache.db")
    test_mgr = PendingLoginManager(data_dir=tmp_path, client=test_client, base_url=DEFAULT_BASE_URL, transport=transport)

    monkeypatch.setattr(server_mod, "_client", test_client)
    monkeypatch.setattr(server_mod, "_cache", test_cache)
    monkeypatch.setattr(server_mod, "_login_manager", test_mgr)

    # 1. start_login has structured_content + ImageContent + is_error=False
    login_res = asyncio.run(server_mod.mcp.call_tool("start_login", {}))
    assert isinstance(login_res, types.CallToolResult)
    assert login_res.is_error is False
    assert isinstance(login_res.structured_content, dict)
    assert login_res.structured_content["ok"] is True
    assert login_res.structured_content["login_id"]
    assert any(isinstance(block, types.ImageContent) for block in login_res.content)

    # 2. Business errors set is_error=True
    bad_grades = asyncio.run(server_mod.mcp.call_tool("get_grades", {"academic_year": 2026}))
    assert bad_grades.is_error is True
    assert bad_grades.structured_content["error_type"] == "invalid_arguments"

    denied = asyncio.run(server_mod.mcp.call_tool("get_student_info", {"include_sensitive": True}))
    assert denied.is_error is True
    assert denied.structured_content["error_type"] == "permission_denied"

    ka_fail = asyncio.run(server_mod.mcp.call_tool("keep_session_alive", {}))
    assert ka_fail.is_error is True
    assert ka_fail.structured_content["error_type"] == "session_expired"

    # 3. check_login_status when logged out is normal query (is_error=False) with updated prompt
    status_res = asyncio.run(server_mod.mcp.call_tool("check_login_status", {}))
    assert status_res.is_error is False
    assert status_res.structured_content["logged_in"] is False
    assert "start_login" in status_res.structured_content["reason"]
    assert "set_session_cookie" not in status_res.structured_content["reason"]


def test_delete_leave_success_and_validation(tmp_path: Path) -> None:
    from urllib.parse import parse_qs

    session_file = tmp_path / ".session.json"
    session_file.write_text(
        json.dumps({"base_url": DEFAULT_BASE_URL, "cookies": {"JSESSIONID": "OK"}}),
        encoding="utf-8",
    )

    records = [
        {
            "sqdm": "SQ_PENDING",
            "qjlxdm": "01",
            "qsrq": "2026-12-16",
            "qsjcdm": "09",
            "jsrq": "2026-12-16",
            "jsjcdm": "10",
            "shztdm": "1",
            "shztmc": "未审核",
        },
        {
            "sqdm": "SQ_RETURNED",
            "qjlxdm": "01",
            "qsrq": "2026-12-15",
            "qsjcdm": "01",
            "jsrq": "2026-12-15",
            "jsjcdm": "02",
            "shztdm": "0",
            "shztmc": "退回",
        },
        {
            "sqdm": "SQ_APPROVED",
            "qjlxdm": "01",
            "qsrq": "2026-12-10",
            "qsjcdm": "01",
            "jsrq": "2026-12-10",
            "jsjcdm": "02",
            "shztdm": "3",
            "shztmc": "审核通过",
        },
    ]
    delete_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            return httpx.Response(200, json={"total": len(records), "rows": list(records)})
        if request.url.path == "/new/student/xsqjsq/delete":
            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            delete_requests.append(
                {
                    "form": form,
                    "referer": request.headers.get("referer"),
                    "xhr": request.headers.get("x-requested-with"),
                }
            )
            pk = form.get("pk")
            records[:] = [r for r in records if r["sqdm"] != pk]
            return httpx.Response(200, json={"code": 0, "data": "", "message": "删除申请成功"})
        return httpx.Response(404)

    client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )

    # 1. Deleting a pending application succeeds and verifies removal
    res = client.delete_leave("SQ_PENDING")
    assert res["ok"] is True
    assert res["verified_deleted"] is True
    assert res["message"] == "删除申请成功"
    assert res["deleted_application"]["application_id"] == "SQ_PENDING"
    assert len(delete_requests) == 1
    assert delete_requests[0]["form"] == {"action": "2", "pk": "SQ_PENDING"}
    assert delete_requests[0]["referer"] == f"{DEFAULT_BASE_URL}/new/student/xsqjsq/update.page?action=1&pk=SQ_PENDING"
    assert delete_requests[0]["xhr"] == "XMLHttpRequest"

    # 2. Deleting a returned application also succeeds
    res_ret = client.delete_leave("SQ_RETURNED")
    assert res_ret["ok"] is True
    assert res_ret["verified_deleted"] is True
    assert len(delete_requests) == 2

    # 3. Deleting a non-existent application is rejected without POST /delete
    with pytest.raises(WyuJwxtError, match="未找到请假申请记录"):
        client.delete_leave("SQ_NOT_EXIST")
    assert len(delete_requests) == 2

    # 4. Deleting an approved application is rejected without POST /delete
    with pytest.raises(WyuJwxtError, match="仅允许撤销/删除"):
        client.delete_leave("SQ_APPROVED")
    assert len(delete_requests) == 2

    # 5. Empty application_id raises ValueError
    with pytest.raises(ValueError, match="不能为空"):
        client.delete_leave("   ")


def test_delete_leave_timeout_reconciliation_and_mcp_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(
        json.dumps({"base_url": DEFAULT_BASE_URL, "cookies": {"JSESSIONID": "OK"}}),
        encoding="utf-8",
    )
    records = [
        {
            "sqdm": "SQ_TIMEOUT",
            "qjlxdm": "01",
            "qsrq": "2026-12-16",
            "qsjcdm": "09",
            "jsrq": "2026-12-16",
            "jsjcdm": "10",
            "shztdm": "1",
            "shztmc": "未审核",
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            return httpx.Response(200, json={"total": len(records), "rows": list(records)})
        if request.url.path == "/new/student/xsqjsq/delete":
            # Server actually deleted it, then timed out before responding
            records.clear()
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(404)

    test_client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    test_cache = LocalCache(db_path=tmp_path / ".cache.db")
    test_cache.set("leave:p1:r20", {"total": 1, "items": [{"application_id": "SQ_TIMEOUT"}]})

    monkeypatch.setattr("wyu_mcp.client._RECONCILE_BACKOFFS", (0.0, 0.0))
    monkeypatch.setattr(server_mod, "_client", test_client)
    monkeypatch.setattr(server_mod, "_cache", test_cache)

    tool_res = asyncio.run(server_mod.mcp.call_tool("delete_leave", {"application_id": "SQ_TIMEOUT"}))
    assert isinstance(tool_res, types.CallToolResult)
    assert tool_res.is_error is False
    assert tool_res.structured_content["ok"] is True
    assert tool_res.structured_content["reconciled"] is True
    assert tool_res.structured_content["reconciled_after_timeout"] is True
    assert tool_res.structured_content["verified_deleted"] is True
    # Cache must be cleared after deletion
    assert test_cache.get("leave:p1:r20", max_age_seconds=3600)[0] is None


def test_delete_leave_remote_protocol_error_reconciliation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("wyu_mcp.client._RECONCILE_BACKOFFS", (0.0, 0.0))
    session_file = tmp_path / ".session.json"
    session_file.write_text(
        json.dumps({"base_url": DEFAULT_BASE_URL, "cookies": {"JSESSIONID": "OK"}}),
        encoding="utf-8",
    )

    sample_row = {
        "sqdm": "SQ_DISCONNECT",
        "qjlxdm": "01",
        "qsrq": "2026-12-16",
        "qsjcdm": "09",
        "jsrq": "2026-12-16",
        "jsjcdm": "10",
        "shztdm": "1",
        "shztmc": "未审核",
    }

    # Case 1: RemoteProtocolError on delete + first re-check times out + second re-check confirms deleted
    state = {"records": [dict(sample_row)], "datas_calls": 0}

    def handler_reconcile_ok(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            state["datas_calls"] += 1
            if state["datas_calls"] == 2:
                raise httpx.ReadTimeout("recheck timeout 1")
            return httpx.Response(200, json={"total": len(state["records"]), "rows": list(state["records"])})
        if request.url.path == "/new/student/xsqjsq/delete":
            state["records"].clear()
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(404)

    client1 = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler_reconcile_ok),
    )
    res1 = client1.delete_leave("SQ_DISCONNECT")
    assert res1["ok"] is True
    assert res1["reconciled"] is True
    assert res1["verified_deleted"] is True
    assert state["datas_calls"] == 3

    # Case 2: RemoteProtocolError on delete + re-check shows record still exists -> safe to retry
    def handler_still_present(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            return httpx.Response(200, json={"total": 1, "rows": [dict(sample_row)]})
        if request.url.path == "/new/student/xsqjsq/delete":
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(404)

    client2 = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler_still_present),
    )
    with pytest.raises(WyuJwxtError, match="可安全重试"):
        client2.delete_leave("SQ_DISCONNECT")

    # Case 3: RemoteProtocolError on delete + all re-checks time out -> uncertain outcome message
    state3 = {"datas_calls": 0}

    def handler_recheck_all_fail(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            state3["datas_calls"] += 1
            if state3["datas_calls"] == 1:
                return httpx.Response(200, json={"total": 1, "rows": [dict(sample_row)]})
            raise httpx.ReadTimeout("recheck timeout")
        if request.url.path == "/new/student/xsqjsq/delete":
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(404)

    client3 = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler_recheck_all_fail),
    )
    with pytest.raises(WyuJwxtError, match="删除结果不确定"):
        client3.delete_leave("SQ_DISCONNECT")


def test_update_leave_partial_and_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(json.dumps({"cookies": {"JSESSIONID": "ok"}}), encoding="utf-8")
    monkeypatch.setattr("wyu_mcp.client._RECONCILE_BACKOFFS", (0.0, 0.0))

    pending_row = {
        "sqdm": "SQ_EDIT_1",
        "xsbh": "3123000001",
        "xsxm": "张三",
        "qjlxdm": "01",
        "qjlxmc": "事假",
        "sflx": "1",
        "sfxwzs": "1",
        "qsrq": "2026-12-18",
        "qsjcdm": "01",
        "jsrq": "2026-12-18",
        "jsjcdm": "04",
        "ts": "0.33",
        "qjxss": "4",
        "bz": "原请假原因",
        "shztdm": "1",
        "shztmc": "未审核",
        "filename": "proof.pdf",
        "filepath": "/uploads/proof.pdf",
    }
    approved_row = {
        **pending_row,
        "sqdm": "SQ_APPROVED",
        "shztdm": "3",
        "shztmc": "审核通过",
    }

    update_html = """
    <html><script>
    var xqjcsEmpty = 'false' === 'true';
    var xqjcdm = '01,02,03,04,05,06,07,08,09,10,11,12';
    var fname = 'proof.pdf';
    var zts = parseInt($('#ts').val())+parseInt("1");
    var maxts = parseInt("28");
    </script><input id="uploadFile" value="/uploads/proof.pdf"/></html>
    """
    captured_post: dict[str, str] = {}
    state = {"updated": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            row = dict(pending_row)
            if state["updated"]:
                row["bz"] = "修改后的原因"
                row["jsjcdm"] = "06"
            return httpx.Response(200, json={"total": 2, "rows": [row, dict(approved_row)]})
        if request.url.path == "/new/student/xsqjsq/update.page":
            return httpx.Response(200, text=update_html)
        if request.url.path == "/new/student/xsqjsq/update":
            from urllib.parse import parse_qs

            parsed = parse_qs(request.content.decode("utf-8"))
            for k, v in parsed.items():
                captured_post[k] = v[0]
            state["updated"] = True
            return httpx.Response(200, json={"code": 0, "message": "修改成功"})
        return httpx.Response(404)

    client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )

    # Guard: approved application cannot be updated
    with pytest.raises(WyuJwxtError, match="仅允许修改"):
        client.update_leave("SQ_APPROVED", reason="试图修改")

    # Partial update: only end_period and reason changed; start_date/attachment preserved
    res = client.update_leave("SQ_EDIT_1", end_period=6, reason="修改后的原因")
    assert res["ok"] is True
    assert captured_post["action"] == "1"
    assert captured_post["pk"] == "SQ_EDIT_1"
    assert captured_post["qsrq"] == "2026-12-18"
    assert captured_post["qsjcdm"] == "01"
    assert captured_post["jsjcdm"] == "06"
    assert captured_post["bz"] == "修改后的原因"
    assert captured_post["filename"] == "proof.pdf"
    assert captured_post["filepath"] == "/uploads/proof.pdf"
    assert res["updated_application"]["reason"] == "修改后的原因"


def test_preview_leave_impact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(json.dumps({"cookies": {"JSESSIONID": "ok"}}), encoding="utf-8")

    # 2026-08-31 is Week 1 Monday -> 2026-09-04 is Week 1 Friday (weekday 5, Java jsxq=6)
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xsgrkb/main.page":
            return httpx.Response(200, text="<html>schedule</html>")
        if request.url.path == "/new/student/xsgrkb/getCalendarWeekDatas":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "kcmc": "数据结构",
                            "teaxms": "李老师",
                            "jxcdmc": "南主楼301",
                            "qssj": "08:30",
                            "jssj": "10:05",
                            "jsxq": "6",  # Friday
                            "zc": "1",
                            "qsrq": "2026-09-04",
                            "xnxqdm": "202601",
                            "kcbh": "CS101",
                        },
                        {
                            "kcmc": "大学英语",
                            "teaxms": "王老师",
                            "jxcdmc": "北主楼202",
                            "qssj": "19:30",
                            "jssj": "21:05",
                            "jsxq": "6",  # Friday evening (outside periods 1..4)
                            "zc": "1",
                            "qsrq": "2026-09-04",
                            "xnxqdm": "202601",
                            "kcbh": "EN101",
                        },
                    ],
                },
            )
        if request.url.path == "/new/student/xsqjsq":
            return httpx.Response(200, text="<html>leave</html>")
        if request.url.path == "/new/student/xsqjsq/datas":
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "rows": [
                        {
                            "sqdm": "SQ_EXIST",
                            "qjlxdm": "01",
                            "qjlxmc": "事假",
                            "qsrq": "2026-09-04",
                            "qsjcdm": "01",
                            "jsrq": "2026-09-04",
                            "jsjcdm": "02",
                            "shztdm": "1",
                            "shztmc": "未审核",
                            "bz": "已有请假",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    test_client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    test_cache = LocalCache(db_path=tmp_path / ".cache.db")
    monkeypatch.setattr(server_mod, "_client", test_client)
    monkeypatch.setattr(server_mod, "_cache", test_cache)

    res = server_mod.preview_leave_impact("2026-09-04", 1, "2026-09-04", 4)
    assert res.is_error is False
    sc = res.structured_content
    assert sc["term"] == "2026-2027-1"
    assert sc["affected_course_count"] == 1
    assert sc["affected_courses"][0]["course_name"] == "数据结构"
    assert len(sc["teachers_to_notify"]) == 1
    assert sc["teachers_to_notify"][0]["teacher"] == "李老师"
    assert sc["existing_leave_conflict_count"] == 1
    assert sc["existing_leave_conflicts"][0]["application_id"] == "SQ_EXIST"


def test_get_notices_list_and_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(json.dumps({"cookies": {"JSESSIONID": "ok"}}), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/desktop/news":
            return httpx.Response(200, text="<html>news</html>")
        if request.url.path == "/new/desktop/newsData":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "ggtzdm": "N001",
                            "bt": "关于2026年补考安排的通知",
                            "cjsj": "2026-12-10 09:00:00",
                            "summary": "请相关同学按时参加补考",
                            "istop": "1",
                        },
                        {
                            "ggtzdm": "N002",
                            "bt": "2026-2027学年选课须知",
                            "cjsj": "2026-12-08 10:00:00",
                            "summary": "第一轮选课即将开始",
                            "istop": "0",
                        },
                    ],
                },
            )
        if request.url.path == "/new/desktop/ggtzview.page":
            return httpx.Response(
                200,
                text="<html><body><h1>关于2026年补考安排的通知</h1><div class='layui-card-body'>发布时间：2026-12-10 09:00:00\n补考将于下周举行。</div></body></html>",
            )
        return httpx.Response(404)

    test_client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    test_cache = LocalCache(db_path=tmp_path / ".cache.db")
    monkeypatch.setattr(server_mod, "_client", test_client)
    monkeypatch.setattr(server_mod, "_cache", test_cache)

    list_res = server_mod.get_notices(page=1, page_size=1)
    assert list_res.is_error is False
    sc = list_res.structured_content
    assert sc["mode"] == "list"
    assert sc["total"] == 2
    assert sc["count"] == 1
    assert sc["notices"][0]["notice_id"] == "N001"
    assert sc["notices"][0]["is_pinned"] is True

    detail_res = server_mod.get_notices(notice_id="N001")
    assert detail_res.is_error is False
    dsc = detail_res.structured_content
    assert dsc["mode"] == "detail"
    assert dsc["notice"]["title"] == "关于2026年补考安排的通知"
    assert "补考将于下周举行" in dsc["notice"]["content"]


def test_get_school_calendar_and_term_start_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(json.dumps({"cookies": {"JSESSIONID": "ok"}}), encoding="utf-8")

    cal_page = "<select id='xnxqdm'><option value='202601' selected>2026-2027-1</option></select>"
    cal_json = {
        "code": 0,
        "data": [
            [
                [{"type": "head", "value": "周次"}],
                [
                    {"type": "zc", "value": "1"},
                    {"type": "day", "fullText": "2026-08-30", "zt": "1", "bz": ""},
                    {"type": "day", "fullText": "2026-08-31", "zt": "1", "bz": "正式上课"},
                ],
            ],
            [
                [{"type": "head", "value": "周次"}],
                [
                    {"type": "zc", "value": "1"},
                    {"type": "day", "fullText": "2026-09-01", "zt": "1", "bz": ""},
                    {"type": "day", "fullText": "2026-09-05", "zt": "0", "bz": "周末"},
                ],
            ],
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/student/xlxx/xlxxlist.page":
            return httpx.Response(200, text=cal_page)
        if request.url.path == "/new/xlxx/data":
            return httpx.Response(200, json=cal_json)
        return httpx.Response(404)

    test_client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    test_cache = LocalCache(db_path=tmp_path / ".cache.db")
    monkeypatch.setattr(server_mod, "_client", test_client)
    monkeypatch.setattr(server_mod, "_cache", test_cache)

    res = server_mod.get_school_calendar()
    assert res.is_error is False
    sc = res.structured_content
    assert sc["term_code"] == "202601"
    assert sc["term_start_date"] == "2026-08-31"
    assert sc["total_weeks"] == 1
    assert sc["weeks"][0]["start_date"] == "2026-08-30"
    assert sc["weeks"][0]["end_date"] == "2026-09-05"
    assert sc["weeks"][0]["teaching_days"] == 3
    assert sc["weeks"][0]["rest_days"] == 1
    assert len(sc["special_days"]) == 2

    # Verify term_start_date was synced into local cache for get_schedule
    synced, _, _ = test_cache.get("term_start_date:202601", 3600)
    assert synced == "2026-08-31"


def test_get_graduation_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / ".session.json"
    session_file.write_text(json.dumps({"cookies": {"JSESSIONID": "ok"}}), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/new/desktop":
            return httpx.Response(200, text="<html>desktop</html>")
        if request.url.path == "/new/desktop/xsxxqk":
            return httpx.Response(
                200,
                json=[
                    {
                        "jxjhdm": "1008153",
                        "jhlxmc": "培养方案",
                        "syzymc": "信息管理与信息系统",
                        "cjsj": "2026-12-03 16:48:24",
                        "tjmc1": "通识教育类&#xff08;含核心&#xff09;学分大于等于4学分",
                        "yqxf1": 4,
                        "tjz1": 5,
                        "tjmc2": "限选学分大于等于15学分",
                        "yqxf2": 15,
                        "tjz2": 11,
                    }
                ],
            )
        if request.url.path == "/new/student/xsjxjh/xsbysh.page":
            return httpx.Response(200, text="<html>audit</html>")
        if request.url.path == "/new/student/xsjxjh/xsxfDatas":
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "rows": [
                        {"kcdlmc": "公共课", "xdfsmc": "必修", "jhnxf": 35.5, "jhwxf": 0},
                        {"kcdlmc": "通识课", "xdfsmc": "任选", "jhnxf": 0, "jhwxf": 5},
                    ],
                },
            )
        if request.url.path == "/new/student/xsjxjh/xscjDatas":
            return httpx.Response(
                200,
                json={
                    "total": 3,
                    "rows": [
                        {
                            "jkcbh": "C01",
                            "jkcmc": "高等数学",
                            "jxf": 4,
                            "jxnxqmc": "2023-2024-1",
                            "jkcdlmc": "公共课",
                            "jxdfsmc": "必修",
                            "djcj": "85",
                            "cjdm": "101",
                        },
                        {
                            "jkcbh": "C02",
                            "jkcmc": "中国近现代史纲要",
                            "jxf": 3,
                            "jxnxqmc": "2023-2024-1",
                            "jkcdlmc": "公共课",
                            "jxdfsmc": "必修",
                            "djcj": "57",
                            "cjdm": "102",
                        },
                        {
                            "jkcbh": "C03",
                            "jkcmc": "毕业设计",
                            "jxf": 8,
                            "jxnxqmc": "2026-2027-2",
                            "jkcdlmc": "专业实践课程",
                            "jxdfsmc": "必修",
                            "djcj": "",
                            "cjdm": "",
                        },
                    ],
                },
            )
        return httpx.Response(404)

    test_client = WyuJwxtClient(
        session_file=session_file,
        base_url=DEFAULT_BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    test_cache = LocalCache(db_path=tmp_path / ".cache.db")
    monkeypatch.setattr(server_mod, "_client", test_client)
    monkeypatch.setattr(server_mod, "_cache", test_cache)

    res = server_mod.get_graduation_progress(include_course_details=False)
    assert res.is_error is False
    sc = res.structured_content
    assert sc["major"] == "信息管理与信息系统"
    assert sc["summary"]["total_earned_credits"] == 40.5
    assert sc["summary"]["requirements_met"] == 1
    assert sc["summary"]["requirements_unmet"] == 1
    assert sc["unmet_requirements"][0]["remaining_credits"] == 4.0
    assert sc["requirements"][0]["description"] == "通识教育类（含核心）学分大于等于4学分"
    assert len(sc["failed_courses"]) == 1
    assert sc["failed_courses"][0]["course_name"] == "中国近现代史纲要"
    assert len(sc["unstudied_required_courses"]) == 1
    assert sc["unstudied_required_courses"][0]["course_name"] == "毕业设计"
    assert "courses" not in sc

    # With include_course_details=True (hits cache)
    res_full = server_mod.get_graduation_progress(include_course_details=True)
    assert len(res_full.structured_content["courses"]) == 3
