"""Data models for Wuyi University (jxgl.wyu.edu.cn) academic data."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field


def _parse_weeks(raw: Any) -> list[int]:
    """Parse week string like '1,2,3,5-8' into a sorted list of ints."""
    if not raw:
        return []
    if isinstance(raw, list):
        result: list[int] = []
        for item in raw:
            try:
                result.append(int(item))
            except (TypeError, ValueError):
                continue
        return sorted(set(result))

    weeks: set[int] = set()
    for part in re.split(r"[,，\s]+", str(raw).strip()):
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            try:
                start, end = int(bounds[0]), int(bounds[1])
                weeks.update(range(start, end + 1))
            except ValueError:
                continue
        else:
            try:
                weeks.add(int(part))
            except ValueError:
                continue
    return sorted(weeks)


def _to_int(raw: Any, default: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


_WEEKDAY_NAMES = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}


def _java_weekday_to_iso(raw: Any) -> int:
    """Convert Java Calendar.DAY_OF_WEEK (1=Sun, 2=Mon ... 7=Sat) to ISO (1=Mon ... 7=Sun)."""
    val = _to_int(raw, 0)
    if val == 1:
        return 7
    if 2 <= val <= 7:
        return val - 1
    return 0


def _to_float(raw: Any) -> float | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _mask_secret(value: str, keep_head: int = 3, keep_tail: int = 2) -> str:
    if not value:
        return ""
    if len(value) <= keep_head + keep_tail:
        return "*" * len(value)
    return f"{value[:keep_head]}{'*' * (len(value) - keep_head - keep_tail)}{value[-keep_tail:]}"


class Course(BaseModel):
    name: str = Field(description="课程名称")
    teacher: str = Field(default="", description="任课教师")
    classroom: str = Field(default="", description="上课地点/教室")
    start_time: str = Field(default="", description="开始时间")
    end_time: str = Field(default="", description="结束时间")
    weekday: int = Field(default=0, description="星期几（ISO标准：1=周一 ... 7=周日）")
    weekday_name: str = Field(default="", description="星期中文名，如 周一")
    weeks: list[int] = Field(default_factory=list, description="上课周次列表")
    term_code: str = Field(default="", description="学年学期代码，如 202502")
    course_code: str = Field(default="", description="课程编号")

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "Course":
        iso_weekday = _java_weekday_to_iso(raw.get("jsxq"))
        return cls(
            name=str(raw.get("kcmc") or "").strip(),
            teacher=str(raw.get("teaxms") or "").strip(),
            classroom=str(raw.get("jxcdmc") or "").strip(),
            start_time=str(raw.get("qssj") or "").strip(),
            end_time=str(raw.get("jssj") or "").strip(),
            weekday=iso_weekday,
            weekday_name=_WEEKDAY_NAMES.get(iso_weekday, ""),
            weeks=_parse_weeks(raw.get("zc")),
            term_code=str(raw.get("xnxqdm") or "").strip(),
            course_code=str(raw.get("kcbh") or "").strip(),
        )


class Grade(BaseModel):
    course_name: str = Field(description="课程名称")
    score: str = Field(default="", description="总成绩")
    credit: float | None = Field(default=None, description="学分")
    term: str = Field(default="", description="学年学期名称")
    department: str = Field(default="", description="开课学院")
    nature: str = Field(default="", description="课程性质（必修/选修等）")
    course_code: str = Field(default="", description="课程编号")
    student_name: str = Field(default="", description="学生姓名")

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "Grade":
        return cls(
            course_name=str(raw.get("kcmc") or "").strip(),
            score=str(raw.get("zcj") or "").strip(),
            credit=_to_float(raw.get("xf")),
            term=str(raw.get("xnxqmc") or "").strip(),
            department=str(raw.get("kkbmmc") or "").strip(),
            nature=str(raw.get("xdfsmc") or "").strip(),
            course_code=str(raw.get("kcbh") or "").strip(),
            student_name=str(raw.get("xsxm") or "").strip(),
        )


class Exam(BaseModel):
    course_name: str = Field(description="课程名称")
    date: str = Field(default="", description="考试日期")
    time: str = Field(default="", description="考试时间")
    classroom: str = Field(default="", description="考场名称")
    exam_form: str = Field(default="", description="考试形式（开卷/闭卷等）")
    exam_type: str = Field(default="", description="考试类型（笔试/机试等）")

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "Exam":
        return cls(
            course_name=str(raw.get("kcmc") or "").strip(),
            date=str(raw.get("ksrq") or "").strip(),
            time=str(raw.get("kssj") or "").strip(),
            classroom=str(raw.get("kscdmc") or "").strip(),
            exam_form=str(raw.get("ksxsmc") or "").strip(),
            exam_type=str(raw.get("khxsmc") or "").strip(),
        )


class StudentInfo(BaseModel):
    student_id: str = Field(description="学号")
    name: str = Field(description="姓名")
    enrollment_date: str = Field(default="", description="入学日期")
    pinyin_name: str = Field(default="", description="姓名拼音")
    english_name: str = Field(default="", description="英文名")
    previous_school: str = Field(default="", description="毕业中学")
    email: str = Field(default="", description="邮箱")
    phone: str = Field(default="", description="手机号")
    id_number: str = Field(default="", description="身份证号")
    home_address: str = Field(default="", description="家庭地址")
    exam_number: str = Field(default="", description="考生号")

    @classmethod
    def from_welcome_and_form(
        cls,
        student_id: str,
        name: str,
        fields: dict[str, str],
    ) -> "StudentInfo":
        return cls(
            student_id=student_id.strip(),
            name=name.strip(),
            enrollment_date=fields.get("rxrq", "").strip(),
            pinyin_name=fields.get("py", "").strip(),
            english_name=fields.get("xsywxm", "").strip(),
            previous_school=fields.get("lyzx", "").strip(),
            email=fields.get("email", "").strip(),
            phone=fields.get("dh", "").strip(),
            id_number=fields.get("sfzh", "").strip(),
            home_address=fields.get("jtdz", "").strip(),
            exam_number=fields.get("ksh", "").strip(),
        )

    def to_output_dict(self, include_sensitive: bool = False) -> dict[str, Any]:
        data = self.model_dump()
        if not include_sensitive:
            data["id_number"] = _mask_secret(self.id_number, 3, 2)
            data["phone"] = _mask_secret(self.phone, 3, 2)
            data["exam_number"] = _mask_secret(self.exam_number, 3, 2)
            data["home_address"] = "[已脱敏，如需查看请传 include_sensitive=True]" if self.home_address else ""
        return data


_LEAVE_TYPE_NAMES = {
    "01": "事假",
    "02": "病假",
    "03": "竞训",
}

_LEAVE_AUDIT_STATUS = {
    "0": "退回",
    "1": "未审核",
    "2": "审核中",
    "3": "审核通过",
    "4": "审核不通过",
}


class LeaveApplication(BaseModel):
    application_id: str = Field(description="请假申请主键ID（sqdm）")
    student_id: str = Field(default="", description="学号")
    student_name: str = Field(default="", description="姓名")
    leave_type_code: str = Field(default="", description="请假类型代码：01=事假，02=病假，03=竞训")
    leave_type: str = Field(default="", description="请假类型名称")
    leave_campus: bool = Field(default=False, description="是否离校")
    off_campus_housing: bool = Field(default=False, description="是否校外住宿")
    start_date: str = Field(default="", description="请假起始日期（YYYY-MM-DD）")
    start_period: str = Field(default="", description="起始节次（含，如 01）")
    start_time: str = Field(default="", description="起始时间")
    end_date: str = Field(default="", description="请假结束日期（YYYY-MM-DD）")
    end_period: str = Field(default="", description="结束节次（含，如 02）")
    end_time: str = Field(default="", description="结束时间")
    days: float | None = Field(default=None, description="请假天数")
    hours: int | float | None = Field(default=None, description="请假学时数")
    teacher: str = Field(default="", description="带队教师")
    reason: str = Field(default="", description="请假原因/备注")
    attachment_name: str = Field(default="", description="附件文件名")
    attachment_path: str = Field(default="", description="附件服务器路径")
    applied_at: str = Field(default="", description="申请时间")
    audit_status_code: str = Field(default="", description="审核状态代码")
    audit_status: str = Field(default="", description="审核状态名称")
    audit_note: str = Field(default="", description="审核结果说明")

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "LeaveApplication":
        type_code = str(raw.get("qjlxdm") or "").strip()
        type_name = str(raw.get("qjlxmc") or "").strip() or _LEAVE_TYPE_NAMES.get(type_code, "")
        status_code = str(raw.get("shztdm") or "").strip()
        status_name = str(raw.get("shztmc") or "").strip() or _LEAVE_AUDIT_STATUS.get(status_code, "未知")
        hours_val = _to_float(raw.get("qjxss"))
        hours: int | float | None = int(hours_val) if hours_val is not None and hours_val.is_integer() else hours_val

        return cls(
            application_id=str(raw.get("sqdm") or "").strip(),
            student_id=str(raw.get("xsbh") or "").strip(),
            student_name=str(raw.get("xsxm") or "").strip(),
            leave_type_code=type_code,
            leave_type=type_name,
            leave_campus=str(raw.get("sflx") or "").strip() == "0",
            off_campus_housing=str(raw.get("sfxwzs") or "").strip() == "0",
            start_date=str(raw.get("qsrq") or "").strip(),
            start_period=str(raw.get("qsjcdm") or "").strip(),
            start_time=str(raw.get("qssj") or "").strip(),
            end_date=str(raw.get("jsrq") or "").strip(),
            end_period=str(raw.get("jsjcdm") or "").strip(),
            end_time=str(raw.get("jssj") or "").strip(),
            days=_to_float(raw.get("ts")),
            hours=hours,
            teacher=str(raw.get("teaxm") or "").strip(),
            reason=str(raw.get("bz") or "").strip(),
            attachment_name=str(raw.get("filename") or "").strip(),
            attachment_path=str(raw.get("filepath") or "").strip(),
            applied_at=str(raw.get("cjsj") or "").strip(),
            audit_status_code=status_code,
            audit_status=status_name,
            audit_note=str(raw.get("shjgsm") or "").strip(),
        )
