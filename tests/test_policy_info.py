from datetime import date

import pytest

from app.schemas.analysis import Category
from app.schemas.policy_info import (
    ALWAYS_OPEN_CODE,
    CLOSED_CODE,
    ApplicationStatus,
    EarlyClose,
    application_status,
    category_of,
    clean_url,
    early_close,
)

TODAY = date(2026, 10, 23)
PERIOD_CODE = "0057001"


@pytest.mark.parametrize(
    ("code", "start", "end", "expected"),
    [
        (PERIOD_CODE, date(2026, 10, 1), date(2026, 10, 31), ApplicationStatus.OPEN),
        # 마감일 당일까지는 신청 가능
        (PERIOD_CODE, date(2026, 10, 1), TODAY, ApplicationStatus.OPEN),
        (PERIOD_CODE, date(2026, 11, 1), date(2026, 11, 30), ApplicationStatus.UPCOMING),
        (ALWAYS_OPEN_CODE, None, None, ApplicationStatus.ALWAYS_OPEN),
        (CLOSED_CODE, None, None, ApplicationStatus.CLOSED),
        # 마감 코드는 기간이 남아 있어도 조기 종료로 봄
        (CLOSED_CODE, date(2026, 10, 1), date(2026, 12, 31), ApplicationStatus.CLOSED),
        (PERIOD_CODE, date(2026, 9, 1), date(2026, 10, 22), ApplicationStatus.CLOSED),
        (PERIOD_CODE, None, None, ApplicationStatus.UNKNOWN),
        (None, None, None, ApplicationStatus.UNKNOWN),
    ],
)
def test_application_status(code, start, end, expected):
    assert application_status(code, start, end, TODAY) == expected


# 선착순·본문 문구는 강하게, 규모 제한만이면 약하게. 지금 신청할 수 없는 정책에는 안내하지 않음
@pytest.mark.parametrize(
    ("status", "first_come", "scale_limit", "text", "expected"),
    [
        (ApplicationStatus.OPEN, True, False, False, EarlyClose.LIKELY),
        (ApplicationStatus.ALWAYS_OPEN, None, None, True, EarlyClose.LIKELY),
        (ApplicationStatus.OPEN, True, True, False, EarlyClose.LIKELY),
        (ApplicationStatus.OPEN, False, True, False, EarlyClose.POSSIBLE),
        (ApplicationStatus.OPEN, None, None, False, None),
        (ApplicationStatus.UPCOMING, True, True, True, None),
        (ApplicationStatus.CLOSED, True, True, True, None),
        (ApplicationStatus.UNKNOWN, True, True, True, None),
    ],
)
def test_early_close(status, first_come, scale_limit, text, expected):
    assert early_close(status, first_come, scale_limit, text) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://www.myhome.go.kr/hws/portal/main", "https://www.myhome.go.kr/hws/portal/main"),
        ("  http://www.saca.or.kr/  ", "http://www.saca.or.kr/"),
        ("www.fbo.or.kr", "https://www.fbo.or.kr"),
        ("www.khug.or.kr/jeonse/index.js", "https://www.khug.or.kr/jeonse/index.js"),
        ("전화문의", None),
        ("-", None),
        ("", None),
        (None, None),
    ],
)
def test_clean_url(value, expected):
    assert clean_url(value) == expected


# 옛 분류와 새 분류 이름을 같은 분류로 보고, 여러 개면 첫 번째, 없으면 지어내지 않음
@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["금융･복지･문화"], Category.WELFARE_CULTURE),
        (["복지문화"], Category.WELFARE_CULTURE),
        (["참여권리", "참여권리"], Category.PARTICIPATION),
        (["일자리", "교육"], Category.JOB),
        (["모르는 분류", "주거"], Category.HOUSING),
        ([], None),
    ],
)
def test_category_of(names, expected):
    assert category_of(names) == expected
