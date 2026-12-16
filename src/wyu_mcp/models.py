"""Data models for Wuyi University (jxgl.wyu.edu.cn) academic data."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

_WEEK_SPLIT_RE = re.compile(r"[,，\s]+")

_WEEKDAY_NAMES: dict[int, str] = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}

_LEAVE_TYPE_NAMES: dict[str, str] = {
    "01": "事假",
    "02": "病假",
    "03": "竞训",
}

_LEAVE_AUDIT_STATUS: dict[str, str] = {
    "0": "退回",
    "1": "未审核",
    "2": "审核中",
    "3": "审核通过",
    "4": "审核不通过",
}


def _clean_str(raw: dict[str, Any], key: str) -> str:
    return str(raw.get(key) or "").strip()


def _parse_weeks(raw: Any) -> list[int]:
    """Parse week string like '1,2,3,5-8' into a sorted list of ints."""
    if not raw:
        return []
    if isinstance(raw, list):
        weeks_from_list: set[int] = set()
        for item in raw:
            try:
                weeks_from_list.add(int(item))
            except (TypeError, ValueError):
                continue
        return sorted(weeks_from_list)

    weeks: set[int] = set()
    for part in _WEEK_SPLIT_RE.split(str(raw).strip()):
        if not part:
            continue
        if "-" in part:
            start_str, end_str = part.split("-", 1)
            try:
                weeks.update(range(int(start_str), int(end_str) + 1))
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
    date: str = Field(default="", description="上课日期（YYYY-MM-DD，按单周查询或推算得出）")
    term_code: str = Field(default="", description="学年学期代码，如 202502")
    course_code: str = Field(default="", description="课程编号")

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "Course":
        iso_weekday = _java_weekday_to_iso(raw.get("jsxq"))
        return cls(
            name=_clean_str(raw, "kcmc"),
            teacher=_clean_str(raw, "teaxms"),
            classroom=_clean_str(raw, "jxcdmc"),
            start_time=_clean_str(raw, "qssj"),
            end_time=_clean_str(raw, "jssj"),
            weekday=iso_weekday,
            weekday_name=_WEEKDAY_NAMES.get(iso_weekday, ""),
            weeks=_parse_weeks(raw.get("zc")),
            date=_clean_str(raw, "qsrq"),
            term_code=_clean_str(raw, "xnxqdm"),
            course_code=_clean_str(raw, "kcbh"),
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
            course_name=_clean_str(raw, "kcmc"),
            score=_clean_str(raw, "zcj"),
            credit=_to_float(raw.get("xf")),
            term=_clean_str(raw, "xnxqmc"),
            department=_clean_str(raw, "kkbmmc"),
            nature=_clean_str(raw, "xdfsmc"),
            course_code=_clean_str(raw, "kcbh"),
            student_name=_clean_str(raw, "xsxm"),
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
            course_name=_clean_str(raw, "kcmc"),
            date=_clean_str(raw, "ksrq"),
            time=_clean_str(raw, "kssj"),
            classroom=_clean_str(raw, "kscdmc"),
            exam_form=_clean_str(raw, "ksxsmc"),
            exam_type=_clean_str(raw, "khxsmc"),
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
            enrollment_date=_clean_str(fields, "rxrq"),
            pinyin_name=_clean_str(fields, "py"),
            english_name=_clean_str(fields, "xsywxm"),
            previous_school=_clean_str(fields, "lyzx"),
            email=_clean_str(fields, "email"),
            phone=_clean_str(fields, "dh"),
            id_number=_clean_str(fields, "sfzh"),
            home_address=_clean_str(fields, "jtdz"),
            exam_number=_clean_str(fields, "ksh"),
        )

    def to_output_dict(self, include_sensitive: bool = False) -> dict[str, Any]:
        data = self.model_dump()
        if not include_sensitive:
            data["id_number"] = _mask_secret(self.id_number, 3, 2)
            data["phone"] = _mask_secret(self.phone, 3, 2)
            data["exam_number"] = _mask_secret(self.exam_number, 3, 2)
            data["home_address"] = "[已脱敏，如需查看请传 include_sensitive=True]" if self.home_address else ""
        return data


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
        type_code = _clean_str(raw, "qjlxdm")
        status_code = _clean_str(raw, "shztdm")
        hours_val = _to_float(raw.get("qjxss"))
        hours: int | float | None = (
            int(hours_val) if hours_val is not None and hours_val.is_integer() else hours_val
        )

        return cls(
            application_id=_clean_str(raw, "sqdm"),
            student_id=_clean_str(raw, "xsbh"),
            student_name=_clean_str(raw, "xsxm"),
            leave_type_code=type_code,
            leave_type=_clean_str(raw, "qjlxmc") or _LEAVE_TYPE_NAMES.get(type_code, ""),
            leave_campus=_clean_str(raw, "sflx") == "0",
            off_campus_housing=_clean_str(raw, "sfxwzs") == "0",
            start_date=_clean_str(raw, "qsrq"),
            start_period=_clean_str(raw, "qsjcdm"),
            start_time=_clean_str(raw, "qssj"),
            end_date=_clean_str(raw, "jsrq"),
            end_period=_clean_str(raw, "jsjcdm"),
            end_time=_clean_str(raw, "jssj"),
            days=_to_float(raw.get("ts")),
            hours=hours,
            teacher=_clean_str(raw, "teaxm"),
            reason=_clean_str(raw, "bz"),
            attachment_name=_clean_str(raw, "filename"),
            attachment_path=_clean_str(raw, "filepath"),
            applied_at=_clean_str(raw, "cjsj"),
            audit_status_code=status_code,
            audit_status=_clean_str(raw, "shztmc") or _LEAVE_AUDIT_STATUS.get(status_code, "未知"),
            audit_note=_clean_str(raw, "shjgsm"),
        )


class FitnessScore(BaseModel):
    """Physical fitness test record (strictly excluding PII such as ID number / phone / address)."""

    term: str = Field(default="", description="学年学期名称，如 2025-2026-1")
    total_score: float | None = Field(default=None, description="体测总分")
    grade_level: str = Field(default="", description="总评等级（优秀/良好/及格/不及格等）")
    remark: str = Field(default="", description="成绩备注（无/免测等）")
    bonus_score: float | None = Field(default=None, description="附加分")
    height_cm: float | None = Field(default=None, description="身高（cm）")
    weight_kg: float | None = Field(default=None, description="体重（kg）")
    bmi_score: float | None = Field(default=None, description="BMI 评分")
    bmi_level: str = Field(default="", description="BMI 等级（正常/低体重/超重/肥胖）")
    vital_capacity_ml: float | None = Field(default=None, description="肺活量（ml）")
    vital_capacity_score: float | None = Field(default=None, description="肺活量评分")
    vital_capacity_level: str = Field(default="", description="肺活量等级")
    run_50m_seconds: float | None = Field(default=None, description="50 米跑成绩（秒）")
    run_50m_score: float | None = Field(default=None, description="50 米跑评分")
    run_50m_level: str = Field(default="", description="50 米跑等级")
    standing_long_jump_cm: float | None = Field(default=None, description="立定跳远成绩（cm）")
    standing_long_jump_score: float | None = Field(default=None, description="立定跳远评分")
    standing_long_jump_level: str = Field(default="", description="立定跳远等级")
    sit_and_reach_cm: float | None = Field(default=None, description="坐位体前屈成绩（cm）")
    sit_and_reach_score: float | None = Field(default=None, description="坐位体前屈评分")
    sit_and_reach_level: str = Field(default="", description="坐位体前屈等级")
    endurance_run_item: str = Field(default="1000米/800米跑", description="耐力跑项目名称（男1000米/女800米）")
    endurance_run_seconds: float | None = Field(default=None, description="耐力跑成绩（秒）")
    endurance_run_score: float | None = Field(default=None, description="耐力跑评分")
    endurance_run_level: str = Field(default="", description="耐力跑等级")
    endurance_run_bonus: float | None = Field(default=None, description="耐力跑加分")
    strength_item: str = Field(default="引体向上/仰卧起坐", description="力量项目名称（男引体向上/女仰卧起坐）")
    strength_count: float | None = Field(default=None, description="力量项目次数")
    strength_score: float | None = Field(default=None, description="力量项目评分")
    strength_level: str = Field(default="", description="力量项目等级")
    strength_bonus: float | None = Field(default=None, description="力量项目加分")

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "FitnessScore":
        gender_code = _clean_str(raw, "xbdm")
        if gender_code == "1":
            endurance_item = "1000米跑"
            strength_item = "引体向上"
        elif gender_code == "2":
            endurance_item = "800米跑"
            strength_item = "1分钟仰卧起坐"
        else:
            endurance_item = "1000米/800米跑"
            strength_item = "引体向上/仰卧起坐"

        return cls(
            term=_clean_str(raw, "xnxqmc"),
            total_score=_to_float(raw.get("zf")),
            grade_level=_clean_str(raw, "dj"),
            remark=_clean_str(raw, "cjbzmc"),
            bonus_score=_to_float(raw.get("fjf")),
            height_cm=_to_float(raw.get("sg")),
            weight_kg=_to_float(raw.get("tz")),
            bmi_score=_to_float(raw.get("tzpf")),
            bmi_level=_clean_str(raw, "tzdj"),
            vital_capacity_ml=_to_float(raw.get("fhl")),
            vital_capacity_score=_to_float(raw.get("fhlpf")),
            vital_capacity_level=_clean_str(raw, "fhldj"),
            run_50m_seconds=_to_float(raw.get("wsm")),
            run_50m_score=_to_float(raw.get("wsmpf")),
            run_50m_level=_clean_str(raw, "wsmdj"),
            standing_long_jump_cm=_to_float(raw.get("ldty")),
            standing_long_jump_score=_to_float(raw.get("ldtypf")),
            standing_long_jump_level=_clean_str(raw, "ldtydj"),
            sit_and_reach_cm=_to_float(raw.get("zwtqq")),
            sit_and_reach_score=_to_float(raw.get("zwtqqpf")),
            sit_and_reach_level=_clean_str(raw, "zwtqqdj"),
            endurance_run_item=endurance_item,
            endurance_run_seconds=_to_float(raw.get("yqmorbbm")),
            endurance_run_score=_to_float(raw.get("yqmorbbmpf")),
            endurance_run_level=_clean_str(raw, "yqmorbbmdj"),
            endurance_run_bonus=_to_float(raw.get("yqmorbbmjf")),
            strength_item=strength_item,
            strength_count=_to_float(raw.get("ytxsorywqz")),
            strength_score=_to_float(raw.get("ytxsorywqzpf")),
            strength_level=_clean_str(raw, "ytxsorywqzdj"),
            strength_bonus=_to_float(raw.get("ytxsorywqzjf")),
        )
