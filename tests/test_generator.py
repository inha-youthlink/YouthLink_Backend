from dataclasses import replace
from datetime import date

import pytest

from app.core.config import Settings
from app.core.dependencies import PipelineDeps
from app.llm.client import ChatUsage, LLMStreamError
from app.pipeline import generator
from app.pipeline.analyzer import AnalysisResult
from app.pipeline.conditions import RegionIndex, build_conditions
from app.pipeline.context import PipelineContext
from app.pipeline.evidence import AnswerKind, CompareGroup, Evidence
from app.pipeline.generator import (
    AnswerDelta,
    CardsDecided,
    GenerationResult,
    parse_card_line,
)
from app.pipeline.grouping import PolicyGroup
from app.repositories.policy_repository import PolicyRecord, RegionRow
from app.schemas.pipeline import PipelineInput, Profile
from app.schemas.policy_info import ALWAYS_OPEN_CODE, CLOSED_CODE


@pytest.mark.parametrize(
    ("text", "numbers", "body"),
    [
        ("[소개: 1,3,4]\n답변", [1, 3, 4], "답변"),
        ("[소개: 1, 3]\n\n답변", [1, 3], "답변"),
        ("\n[소개:2]\n답변", [2], "답변"),
        ("[소개: ]\n안녕하세요", [], "안녕하세요"),
        ("[소개: 없음]\n안녕하세요", [], "안녕하세요"),
        ("[소개: 1번, 3번]\n답변", [1, 3], "답변"),
        # LLM은 빼기만 할 수 있어 순서를 바꿔도 후보 순서로 되돌리고, 중복과 없는 번호는 버림
        ("[소개: 3,1,1,9,0]\n답변", [1, 3], "답변"),
    ],
)
def test_parse_card_line(text, numbers, body):
    result = parse_card_line(text, candidate_count=5)

    assert result.numbers == numbers
    assert result.body == body


@pytest.mark.parametrize(
    "text",
    [
        "답변만 있음",
        "1. 정책 [소개: 1]\n답변",
        "[소개: 1,2] 첫 줄에 답변이 이어짐",
    ],
)
def test_parse_card_line_without_valid_first_line(text):
    result = parse_card_line(text, candidate_count=5)

    assert result.numbers is None
    assert result.body == text.strip()


CHUNK = 3


class FakeLLM:
    chat_model = "fake-chat-model"

    def __init__(self, text: str, chunk: int = CHUNK, fail_after: int | None = None) -> None:
        self._text = text
        self._chunk = chunk
        # 이 조각 수만큼 보낸 뒤 실패해, 스트림이 끝나기 전에 나간 이벤트를 확인함
        self._fail_after = fail_after
        self.messages: list[dict[str, str]] = []
        self.closed = False

    # 실제 스트림처럼 몇 글자씩 나눠 보내 첫 줄이 조각 경계에 걸리는 경우도 거침
    async def chat_stream(self, messages):
        self.messages = messages
        try:
            for sent, start in enumerate(range(0, len(self._text), self._chunk)):
                if sent == self._fail_after:
                    raise LLMStreamError("중간 실패")
                yield self._text[start:start + self._chunk]
            yield ChatUsage(prompt_tokens=100, completion_tokens=20)
        finally:
            self.closed = True


class FakeCommonCodes:
    async def get_names(self, codes):
        return {}


def _record(policy_no: str, name: str, code: str | None = None, **links) -> PolicyRecord:
    return PolicyRecord(
        policy_no=policy_no,
        policy_name=name,
        application_period_type_code=code,
        application_start_date=None,
        application_end_date=None,
        application_url=links.get("application_url"),
        reference_url_1=links.get("reference_url_1"),
        reference_url_2=links.get("reference_url_2"),
        supervising_org_name=links.get("org"),
    )


def _ctx(llm: FakeLLM, kind: AnswerKind = AnswerKind.RECOMMEND, fixed_cards: bool = False) -> PipelineContext:
    settings = Settings(openai_api_key="test", database_url="postgresql+asyncpg://test@localhost/test")
    deps = PipelineDeps(
        settings=settings, llm=llm, retriever=None, policy_repository=None, common_code_repository=FakeCommonCodes()
    )
    ctx = PipelineContext(
        input=PipelineInput(question="서울 월세 지원 알려줘"), deps=deps, query="서울 월세 지원 알려줘", today=date(2026, 10, 23)
    )
    ctx.answer_kind = kind
    ctx.evidence = Evidence(
        candidates=[PolicyGroup("P-RENT", 0.9, []), PolicyGroup("P-LOAN", 0.8, [])],
        policies={
            "P-RENT": _record(
                "P-RENT",
                "청년 월세 지원",
                application_url="www.example.go.kr",
                reference_url_1="https://www.example.go.kr",
                reference_url_2="https://www.example.go.kr/rent",
                org="서울특별시 주택정책과",
            ),
            "P-LOAN": _record("P-LOAN", "청년 전세 이자 지원", CLOSED_CODE),
        },
        documents={"P-RENT": ["정책명: 청년 월세 지원\n적용 지역: 서울특별시", "지원 내용: 월 20만 원"]},
        fixed_cards=fixed_cards,
    )
    return ctx


# 스트림을 끝까지 모아 결과만 봄 (한 번에 받는 /internal과 같은 방식)
async def _generate(ctx: PipelineContext) -> GenerationResult:
    events = [event async for event in generator.generate_stream(ctx)]
    assert isinstance(events[-1], GenerationResult)
    return events[-1]


def _system_prompt(llm: FakeLLM) -> str:
    return llm.messages[0]["content"]


async def test_generate_uses_whole_documents_of_candidates():
    llm = FakeLLM("[소개: 2]\n전세 이자 지원은 마감되었어요.")

    result = await _generate(_ctx(llm))

    user_message = llm.messages[1]["content"]
    # 후보 순서가 근거 번호이고, 청크가 없는 정책도 번호가 밀리지 않도록 블록을 만듦
    assert "<정책 1> 청년 월세 지원" in user_message
    assert "적용 지역: 서울특별시\n지원 내용: 월 20만 원" in user_message
    # scheme이 빠진 신청 링크는 https를 붙이고, 신청 링크와 같은 참고 링크는 건너뜀
    assert (
        "<정책 1> 청년 월세 지원\n[신청 상태] 정보 없음\n[신청 링크] https://www.example.go.kr\n"
        "[참고 링크] https://www.example.go.kr/rent\n[담당 기관] 서울특별시 주택정책과\n[정책 정보]"
    ) in user_message
    assert (
        "<정책 2> 청년 전세 이자 지원\n[신청 상태] 마감\n[신청 링크] 정보 없음\n[참고 링크] 정보 없음\n"
        "[담당 기관] 정보 없음\n[정책 정보]\n정보 없음"
    ) in user_message
    assert result.card_numbers == [2]
    assert result.answer == "전세 이자 지원은 마감되었어요."
    assert result.prompt_version == "answer_common_v4+answer_cards_v2+answer_recommend_v3"
    assert len(result.contexts) == 2


# 조기 마감 안내는 신청 상태 바로 아래. 마감된 정책에는 붙이지 않음
async def test_evidence_marks_early_close():
    llm = FakeLLM("[소개: 1]\n청년 월세 지원은 선착순이에요.")
    ctx = _ctx(llm)
    ctx.evidence.policies["P-RENT"] = replace(
        ctx.evidence.policies["P-RENT"], application_period_type_code=ALWAYS_OPEN_CODE, first_come_first_served=True
    )
    ctx.evidence.policies["P-LOAN"] = replace(ctx.evidence.policies["P-LOAN"], support_scale_limit=True)

    await _generate(ctx)

    user_message = llm.messages[1]["content"]
    assert (
        "<정책 1> 청년 월세 지원\n[신청 상태] 상시 모집\n"
        "[조기 마감] 선착순·예산 소진 시 기간 중에도 조기 마감될 수 있어요\n[신청 링크]"
    ) in user_message
    assert "<정책 2> 청년 전세 이자 지원\n[신청 상태] 마감\n[신청 링크]" in user_message


async def test_search_detail_keeps_card_line():
    llm = FakeLLM("[소개: 1]\n청년 월세 지원은 월 20만 원을 지원해요.")

    result = await _generate(_ctx(llm, AnswerKind.DETAIL))

    # 처음 묻는 정책 이름은 검색 후보 중 하나를 LLM이 골라야 해서 첫 줄 형식을 유지함
    assert result.prompt_version == "answer_common_v4+answer_cards_v2+answer_detail_v3"
    assert "# 출력 형식" in _system_prompt(llm)
    assert "# 신청 방법 안내" in _system_prompt(llm)
    assert result.card_numbers == [1]


async def test_fixed_cards_skip_card_line():
    llm = FakeLLM("청년 월세 지원은 월 20만 원을 지원해요.")

    result = await _generate(_ctx(llm, AnswerKind.DETAIL, fixed_cards=True))

    assert result.prompt_version == "answer_common_v4+answer_detail_v3"
    assert "[소개:" not in _system_prompt(llm)
    assert result.card_numbers == [1, 2]
    assert result.answer == "청년 월세 지원은 월 20만 원을 지원해요."


async def test_short_answer_has_no_evidence():
    llm = FakeLLM("안녕하세요! 궁금한 청년 정책이 있으면 물어봐 주세요.")
    ctx = _ctx(llm, AnswerKind.SHORT, fixed_cards=True)
    ctx.evidence = Evidence(fixed_cards=True)

    result = await _generate(ctx)

    assert result.prompt_version == "answer_short_v2"
    assert llm.messages[1]["content"] == "[질문]\n서울 월세 지원 알려줘"
    assert result.contexts == []
    assert result.card_numbers == []


async def test_reply_skips_llm():
    llm = FakeLLM("호출되면 안 됨")
    ctx = _ctx(llm, AnswerKind.CLARIFY, fixed_cards=True)
    ctx.evidence = Evidence(
        candidates=ctx.evidence.candidates, policies=ctx.evidence.policies, fixed_cards=True, reply="어느 정책을 말씀하시나요?"
    )

    result = await _generate(ctx)

    assert llm.messages == []
    assert result.answer == "어느 정책을 말씀하시나요?"
    assert result.prompt_version is None
    assert result.card_numbers == [1, 2]
    assert (result.prompt_tokens, result.completion_tokens) == (0, 0)


async def test_profile_region_and_conditions_shown_for_filtered_evidence():
    llm = FakeLLM("[소개: 1]\n월세 지원이 있어요.")
    ctx = _ctx(llm)
    profile = Profile(region_code="41117")
    ctx.input = PipelineInput(question="월세 지원 알려줘", profile=profile)
    ctx.regions = RegionIndex([
        RegionRow("41", "경기도", "수원시 권선구", "41113"), RegionRow("41", "경기도", "수원시 영통구", "41117"),
    ])
    ctx.conditions = build_conditions(None, profile, ctx.regions, {})
    ctx.evidence = Evidence(**{**ctx.evidence.__dict__, "filtered": True})

    await _generate(ctx)

    user_message = llm.messages[1]["content"]
    # 구가 있는 시는 시 단위로 보여 줌
    assert "[사용자 프로필]\n지역: 경기도 수원시" in user_message
    assert "[검색 조건]\n지역: 경기도 수원시" in user_message


async def _events(ctx: PipelineContext) -> list:
    events = []
    try:
        async for event in generator.generate_stream(ctx):
            events.append(event)
    except LLMStreamError:
        pass
    return events


# 조각을 어떻게 나눠 받아도 한 번에 받아 파싱한 결과와 같고, 내보낸 조각을 이으면 답변과 같음
@pytest.mark.parametrize("chunk", [1, 2, 5, 1000])
@pytest.mark.parametrize(
    "text",
    [
        "[소개: 2]\n전세 이자 지원은 마감되었어요.",
        "\n[소개:1, 2]\n\n  첫 문장.  \n\n둘째 문장  ",
        "[소개: 없음]\n안녕하세요",
        "[소개: 1]",
        "첫 줄 없이 바로 답변하고 끝에 공백   ",
        "[중요] 대괄호로 시작하지만 카드 줄이 아님\n다음 줄",
        "[소개: 1,2] 첫 줄에 답변이 이어짐",
        "가" * 50 + "\n[소개: 1]",
        "[소개: 1]" + " " * 40 + "\n줄 끝 공백이 긴 카드 줄",
    ],
)
async def test_stream_matches_whole_answer(text, chunk):
    expected = parse_card_line(text, candidate_count=2)

    events = await _events(_ctx(FakeLLM(text, chunk=chunk)))

    result = events[-1]
    assert isinstance(result, GenerationResult)
    assert (result.card_numbers, result.answer) == (expected.numbers, expected.body)
    assert "".join(e.text for e in events if isinstance(e, AnswerDelta)) == expected.body
    assert (result.prompt_tokens, result.completion_tokens) == (100, 20)


# 카드는 한 번, 항상 첫 본문 조각보다 먼저
async def test_stream_sends_cards_once_before_first_delta():
    events = await _events(_ctx(FakeLLM("[소개: 2]\n전세 이자 지원은 마감되었어요.")))

    kinds = [type(event) for event in events]
    assert kinds.count(CardsDecided) == 1
    assert kinds.index(CardsDecided) < kinds.index(AnswerDelta)
    assert events[kinds.index(CardsDecided)] == CardsDecided([2])


# 40자가 넘도록 줄바꿈이 없으면 스트림이 끝나기 전에 카드 줄이 아니라고 보고 본문을 보냄
async def test_long_first_line_is_not_held():
    llm = FakeLLM("[" + "가" * 44 + "\n나머지", chunk=45, fail_after=1)

    events = await _events(_ctx(llm))

    assert events[0] == CardsDecided(None)
    assert isinstance(events[1], AnswerDelta)


# 카드가 정해진 답변은 LLM 첫 조각을 받기 전에 카드를 보냄
async def test_fixed_cards_sent_before_llm_output():
    events = await _events(_ctx(FakeLLM("답변", fail_after=0), AnswerKind.DETAIL, fixed_cards=True))

    assert events == [CardsDecided([1, 2])]


async def test_reply_streams_as_one_delta():
    ctx = _ctx(FakeLLM("호출되면 안 됨"), AnswerKind.CLARIFY, fixed_cards=True)
    ctx.evidence = Evidence(candidates=ctx.evidence.candidates, policies=ctx.evidence.policies, reply="어느 정책인가요?")

    events = await _events(ctx)

    assert events[:2] == [CardsDecided([1, 2]), AnswerDelta("어느 정책인가요?")]
    assert isinstance(events[2], GenerationResult)


# 받는 쪽이 조각 사이에서 닫으면(연결 끊김) LLM 스트림이 기다리지 않고 바로 닫힘
async def test_closing_stream_closes_llm_stream():
    llm = FakeLLM("[소개: 1]\n긴 답변이 이어짐")
    events = generator.generate_stream(_ctx(llm))

    assert isinstance(await anext(events), CardsDecided)
    await events.aclose()

    assert llm.closed


# 지목 1개(1번) + 검색 대상 2개(2~3번, 후보 없음)
COMPARE_GROUPS = [
    CompareGroup("청년 월세 지원", 1, fixed=True),
    CompareGroup("도약계좌", 2, fixed=False),
    CompareGroup("없는 정책", 0, fixed=False),
]


def _compare_ctx(llm: FakeLLM, groups: list[CompareGroup] = COMPARE_GROUPS, fixed_cards: bool = False):
    ctx = _ctx(llm, AnswerKind.COMPARE, fixed_cards)
    names = {"P-RENT": "청년 월세 지원", "P-SAVE": "청년 자산형성 지원(청년도약계좌)", "P-JOB": "청년일자리도약장려금"}
    nos = list(names)[: sum(group.size for group in groups)]
    ctx.evidence = Evidence(
        candidates=[PolicyGroup(no, 0.0, []) for no in nos],
        policies={no: _record(no, names[no]) for no in nos},
        fixed_cards=fixed_cards,
        filtered=not fixed_cards,
        compare_groups=groups,
    )
    return ctx


# 근거는 대상별 머리말로 나누고, 평가 서버로 가는 근거 블록에는 머리말을 넣지 않음
async def test_compare_evidence_grouped_by_target():
    llm = FakeLLM("[소개: 1,2]\n청년 월세 지원과 청년도약계좌를 비교해 드릴게요.")

    result = await _generate(_compare_ctx(llm))

    user_message = llm.messages[1]["content"]
    assert "[비교 대상 1: 청년 월세 지원 (사용자가 가리킨 정책)]\n\n<정책 1> 청년 월세 지원" in user_message
    assert "[비교 대상 2: 도약계좌]\n\n<정책 2> 청년 자산형성 지원(청년도약계좌)" in user_message
    assert "\n\n<정책 3> 청년일자리도약장려금" in user_message
    assert "[비교 대상 3: 없는 정책]\n검색된 정책 없음" in user_message
    # 표시 문구가 카드 규칙과 어긋나면 LLM이 지목 대상을 알아보지 못함
    assert "(사용자가 가리킨 정책)" in _system_prompt(llm)
    assert result.prompt_version == "answer_common_v4+answer_compare_cards_v1+answer_compare_v1"
    assert "# 비교 답변" in _system_prompt(llm)
    assert "최대 3개" not in _system_prompt(llm)
    assert result.card_numbers == [1, 2]
    assert len(result.contexts) == 3
    assert not any("[비교 대상" in context for context in result.contexts)


# 한 대상에서 여럿을 고르거나 지목한 정책을 빼면 카드를 보내기 전에 고침
@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("[소개: 2,3]\n비교", [1, 2]),
        ("비교 본문만 있음", [1, 2]),
        ("[소개: 1]\n도약계좌는 찾지 못했어요.", [1]),
    ],
)
async def test_compare_card_line_checked_before_cards(text, cards):
    ctx = _compare_ctx(FakeLLM(text))

    events = await _events(ctx)

    assert events[0] == CardsDecided(cards)
    assert events[-1].card_numbers == cards
    assert ctx.trace.get("compare", {}).get("card_line_fixed", False) is (text != "[소개: 1]\n도약계좌는 찾지 못했어요.")


async def test_compare_targets_only_skip_card_line():
    groups = [CompareGroup("청년 월세 지원", 1, fixed=True), CompareGroup("청년 자산형성 지원(청년도약계좌)", 1, fixed=True)]
    llm = FakeLLM("두 정책을 비교해 드릴게요.")

    result = await _generate(_compare_ctx(llm, groups, fixed_cards=True))

    assert result.prompt_version == "answer_common_v4+answer_compare_v1"
    assert "[소개:" not in _system_prompt(llm)
    assert result.card_numbers == [1, 2]


# 월세 묶음 2개(1~2) + 지목 1개(3)
COMPOSITE_GROUPS = [CompareGroup("질문 1: 월세 지원", 2, fixed=False), CompareGroup("질문 2: 도약계좌 신청 기간", 1, fixed=True)]
COMPOSITE_LINES = ["1. 월세 지원", "2. 도약계좌 신청 기간", "3. 중위소득이 뭐야 (따로 답하지 않음: 청년 정책 질문이 아님)"]


def _composite_ctx(llm: FakeLLM, dropped: int = 0) -> PipelineContext:
    ctx = _ctx(llm, AnswerKind.COMPOSITE)
    names = {"P-RENT": "청년 월세 지원", "P-LOAN": "청년 전세 이자 지원", "P-SAVE": "청년도약계좌"}
    ctx.evidence = Evidence(
        candidates=[PolicyGroup(no, 0.0, []) for no in names],
        policies={no: _record(no, name) for no, name in names.items()},
        filtered=True,
        composite_groups=COMPOSITE_GROUPS,
        question_lines=COMPOSITE_LINES,
    )
    ctx.analysis = AnalysisResult(
        sub_queries=[], is_new_topic=False, fallback_reason=None, prompt_version="analyze_v10", model="m",
        dropped_sub_queries=dropped,
    )
    return ctx


# 추천 답변 규칙을 물려받고 복합 규칙을 뒤에 덧붙임. 질문은 번호 목록, 근거는 하위 질문별 머리말로 나눔
async def test_composite_prompt_and_grouped_evidence():
    llm = FakeLLM("[소개: 1,3]\n월세 지원으로는 다음 정책이 있어요.")

    result = await _generate(_composite_ctx(llm))

    assert result.prompt_version == (
        "answer_common_v4+answer_composite_cards_v2+answer_recommend_v3+answer_composite_v2"
    )
    system = _system_prompt(llm)
    assert system.index("# 추천 답변") < system.index("# 여러 질문 답변")
    user_message = llm.messages[1]["content"]
    assert "[질문 1: 월세 지원]\n\n<정책 1> 청년 월세 지원" in user_message
    assert "[질문 2: 도약계좌 신청 기간 (사용자가 가리킨 정책)]\n\n<정책 3> 청년도약계좌" in user_message
    assert user_message.endswith("[질문]\n" + "\n".join(COMPOSITE_LINES))
    # 표시 문구가 지시문과 어긋나면 LLM이 안내할 질문을 알아보지 못함
    assert "(따로 답하지 않음: 이유)" in system
    assert "청년 정책 질문이 아님" in system
    assert result.card_numbers == [1, 3]
    assert not any("[질문 1" in context for context in result.contexts)


# 지목한 정책을 빼거나 첫 줄 형식을 어기면 카드를 보내기 전에 고침
@pytest.mark.parametrize(
    ("text", "cards"),
    [("[소개: 1,2]\n답변", [1, 2, 3]), ("답변만 있음", [1, 3])],
)
async def test_composite_card_line_checked_before_cards(text, cards):
    ctx = _composite_ctx(FakeLLM(text))

    events = await _events(ctx)

    assert events[0] == CardsDecided(cards)
    assert ctx.trace["composite"]["card_line_fixed"] is True


# 한 정책이 두 질문의 답이면 하나만 고를 수 있어 고르지 않은 묶음을 채우지 않음
async def test_composite_card_line_keeps_skipped_group():
    ctx = _composite_ctx(FakeLLM("[소개: 3]\n답변"))

    events = await _events(ctx)

    assert events[0] == CardsDecided([3])
    assert "card_line_fixed" not in ctx.trace.get("composite", {})


# 분석이 버린 하위 질문은 모델에 맡기지 않고 코드가 답변 끝에 안내를 붙임
async def test_dropped_sub_queries_notice_appended():
    llm = FakeLLM("[소개: 1,3]\n답변입니다.")

    events = await _events(_composite_ctx(llm, dropped=2))

    result = events[-1]
    assert result.answer == f"답변입니다.\n\n{generator.DROPPED_NOTICE}"
    assert "".join(e.text for e in events if isinstance(e, AnswerDelta)) == result.answer


async def test_no_notice_without_dropped_sub_queries():
    result = await _generate(_composite_ctx(FakeLLM("[소개: 1,3]\n답변입니다.")))

    assert result.answer == "답변입니다."
