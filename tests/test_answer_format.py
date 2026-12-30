import random

import pytest

from app.services.answer_format import AnswerFormatter, format_answer


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("1. 청년 월세 지원 (상시 모집): 월 20만 원", "1. **청년 월세 지원** (상시 모집): 월 20만 원"),
        ("1. 공공임대(통합공공임대) (마감)", "1. **공공임대(통합공공임대)** (마감)"),
        ("- 금리: 연 1.3%", "- **금리**: 연 1.3%"),
        # 하위 목록이 있을 때만 제목으로 봄
        ("- 신청 조건\n   - 만 19세 이상", "- **신청 조건**\n   - 만 19세 이상"),
        ("- 취업 중인 청년\n- 재학생", "- 취업 중인 청년\n- 재학생"),
        # 이미 굵은 글씨면 그대로
        ("- **금리**: 연 1.3%", "- **금리**: 연 1.3%"),
        ("`취업지원` 메뉴", "취업지원 메뉴"),
        # 기호로 끝난 굵은 글씨에 글자가 붙으면 화면에 **가 보여 굵기를 뺌
        ("금리는 **2.5%**예요", "금리는 2.5%예요"),
        ("금리는 **2.5%** 예요", "금리는 **2.5%** 예요"),
        ("관련 링크(https://a.go.kr/x)에서", "[관련 링크](https://a.go.kr/x)에서"),
        ("찾아보세요: https://a.go.kr/x?a=1|b&c=2.", "찾아보세요: [관련 링크](https://a.go.kr/x?a=1|b&c=2)."),
        ("[관련 링크](https://a.go.kr/x)", "[관련 링크](https://a.go.kr/x)"),
        # 2번부터는 문단 바로 아래에 오면 목록으로 읽히지 않음
        ("안내예요.\n2. 둘째", "안내예요.\n\n2. 둘째"),
        ("1. 첫째\n2. 둘째", "1. 첫째\n2. 둘째"),
        ("", ""),
    ],
)
def test_format_answer(raw, shown):
    assert format_answer(raw) == shown


ANSWER = """안내해 드릴게요.
2. 청년 월세 지원 (마감): 월 `20만 원`
- 신청 조건
   - 연령: 만 19세~34세
- 문의처

관련 링크(https://a.go.kr/x?a=1|b)에서 **2.5%**예요.
- 마지막
"""


# 조각이 어디서 잘리든 다시 열었을 때(format_answer)와 같은 모양이어야 함
def test_stream_matches_whole_answer():
    rng = random.Random(0)
    for _ in range(200):
        formatter = AnswerFormatter()
        out, rest = "", ANSWER
        while rest:
            size = rng.randint(1, 12)
            out += formatter.feed(rest[:size])
            rest = rest[size:]
        assert out + formatter.close() == format_answer(ANSWER)


def test_stream_sends_line_when_complete():
    formatter = AnswerFormatter()

    assert formatter.feed("- 금리: 연 1.3") == ""
    assert formatter.feed("%\n- 한도") == "- **금리**: 연 1.3%"
    # 하위 목록이 오는지 알 때까지 제목 후보를 보내지 않음
    assert formatter.feed("\n") == ""
    assert formatter.feed("   - 최대 60만 원\n") == "\n- **한도**"
    assert formatter.close() == "\n   - 최대 60만 원\n"
