import re
from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from app.schemas.analysis import Category

ALWAYS_OPEN_CODE = "0057002"
CLOSED_CODE = "0057003"

KST = ZoneInfo("Asia/Seoul")

# URL 칸에 "전화문의", "-" 같은 글자가 들어 있는 경우가 있어 주소 모양일 때만 링크로 씀
DOMAIN_LIKE = re.compile(r"[\w-]+(\.[\w-]+)+(/\S*)?", re.ASCII)

# 정책 대분류에 옛 분류와 새 분류가 섞여 있어 둘 다 맞춤. 검색 가산점, 카드 분류, 정책 검색의 분류 필터가 함께 씀
CATEGORY_NAMES = {
    Category.JOB: frozenset({"일자리"}),
    Category.HOUSING: frozenset({"주거"}),
    Category.EDUCATION: frozenset({"교육･직업훈련", "교육"}),
    Category.WELFARE_CULTURE: frozenset({"금융･복지･문화", "복지문화"}),
    Category.PARTICIPATION: frozenset({"참여･기반", "참여권리"}),
}
_CATEGORY_BY_NAME = {name: category for category, names in CATEGORY_NAMES.items() for name in names}

# 세부 분류도 옛 이름이 두 개 남아 있어 새 이름으로 맞춤 (11-22 확인, 나머지는 이름이 같음)
OLD_MIDDLE_CATEGORY_NAMES = {"온라인교육": "온·오프라인교육", "문화활동": "문화활동 및 생활지원"}


def middle_category_names(name: str) -> frozenset[str]:
    return frozenset({name, *(old for old, new in OLD_MIDDLE_CATEGORY_NAMES.items() if new == name)})


class ApplicationStatus(StrEnum):
    OPEN = "OPEN"
    ALWAYS_OPEN = "ALWAYS_OPEN"
    UPCOMING = "UPCOMING"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


# 서버 시간대가 UTC여도 신청 상태는 한국 날짜 기준으로 판단함
def today_kst() -> date:
    return datetime.now(KST).date()


# 특정기간 코드는 기간이 지나도 마감으로 바뀌지 않아 날짜로 판단함
# 마감 코드는 기간이 남아 있어도 조기 종료로 봄
def application_status(
    period_type_code: str | None, start: date | None, end: date | None, today: date
) -> ApplicationStatus:
    if period_type_code == ALWAYS_OPEN_CODE:
        return ApplicationStatus.ALWAYS_OPEN
    if period_type_code == CLOSED_CODE:
        return ApplicationStatus.CLOSED

    if start is None and end is None:
        return ApplicationStatus.UNKNOWN
    if end is not None and end < today:
        return ApplicationStatus.CLOSED
    if start is not None and start > today:
        return ApplicationStatus.UPCOMING
    return ApplicationStatus.OPEN


class EarlyClose(StrEnum):
    LIKELY = "LIKELY"
    POSSIBLE = "POSSIBLE"


# 기간이 같아도 시·구마다 예산이 따로 떨어지는데(인천 자격증 응시료 지원, 12-10) API에 소진 여부가 없어
# 상태는 그대로 두고 안내만 함. 규모 제한은 신청 사업이 아닌 정책에도 켜져 있어 약한 문구로 둠
EARLY_CLOSE_NOTICES = {
    EarlyClose.LIKELY: "선착순·예산 소진 시 기간 중에도 조기 마감될 수 있어요",
    EarlyClose.POSSIBLE: "지원 인원·예산이 정해져 있어 기간 중에도 마감될 수 있어요",
}


def early_close(
    status: ApplicationStatus,
    first_come_first_served: bool | None,
    support_scale_limit: bool | None,
    early_close_text: bool | None,
) -> EarlyClose | None:
    if status not in (ApplicationStatus.OPEN, ApplicationStatus.ALWAYS_OPEN):
        return None
    if first_come_first_served or early_close_text:
        return EarlyClose.LIKELY
    if support_scale_limit:
        return EarlyClose.POSSIBLE
    return None


# 카드에는 분류가 하나라 대분류가 여러 개면 첫 번째를 씀. 대분류가 없으면 지어내지 않고 None
def category_of(large_categories: list[str]) -> Category | None:
    return next((_CATEGORY_BY_NAME[name] for name in large_categories if name in _CATEGORY_BY_NAME), None)


def clean_url(value: str | None) -> str | None:
    value = (value or "").strip()
    if re.match(r"https?://", value, re.IGNORECASE):
        return value
    # "www.fbo.or.kr"처럼 scheme이 빠진 주소는 그대로 두면 링크가 열리지 않아 https를 붙임
    if DOMAIN_LIKE.fullmatch(value):
        return f"https://{value}"
    return None
