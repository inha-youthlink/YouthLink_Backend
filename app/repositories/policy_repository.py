from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.schemas.pipeline import PolicyItem
from app.schemas.policy_info import (
    ALWAYS_OPEN_CODE,
    CLOSED_CODE,
    EarlyClose,
    application_status,
    category_of,
    clean_url,
    early_close,
)

NO_RESTRICTION_MARRIAGE_CODE = "0055003"
NO_INCOME_LIMIT_CODE = "0043001"
ANNUAL_INCOME_CODE = "0043002"
OTHER_INCOME_CODE = "0043003"
# 정책 소득 상한은 만 원 단위인데 원 단위로 들어간 값이 섞여 있어(예: 43,056,240) 이 이상은 판정하지 않음
MAX_INCOME_MANWON = 100_000

# 본문에 조기 마감 조건이 적힌 정책. "예산 범위 내 지원"은 강사료·수당 지급 방식 설명이 많아 넣지 않음
EARLY_CLOSE_TEXT_SQL = r"""concat_ws(' ', p.support_content, p.application_method, p.screening_method,
                 p.additional_notes, p.application_period_raw)
       ~ '(예산|재원)\s*(소진|조기)|소진\s*시|조기\s*(마감|종료)|선착순'"""

# 카드(PolicyRecord)에 필요한 컬럼. 정책 테이블 별칭은 p
RECORD_COLUMNS = f"""p.policy_no, p.policy_name,
       p.application_period_type_code, p.application_start_date, p.application_end_date,
       p.application_url, p.reference_url_1, p.reference_url_2, p.supervising_org_name, p.large_categories,
       p.first_come_first_served, p.support_scale_limit, {EARLY_CLOSE_TEXT_SQL} AS early_close_text"""

_GET_BY_IDS_SQL = text(f"""
SELECT {RECORD_COLUMNS}
FROM policy p
WHERE p.policy_no = ANY(:policy_nos)
""")

# 신청 상태 순서: 진행 중 → 예정 → 상시 → 기간 정보 없음 → 마감. 판단 순서는 application_status()와 같음
STATUS_GROUP_SQL = """CASE
        WHEN p.application_period_type_code = :always_open_code THEN 2
        WHEN p.application_period_type_code = :closed_code THEN 4
        WHEN p.application_start_date IS NULL AND p.application_end_date IS NULL THEN 3
        WHEN p.application_end_date < :today THEN 4
        WHEN p.application_start_date > :today THEN 1
        ELSE 0
    END"""

# 진행 중은 마감 임박, 예정은 시작 임박, 마감은 최근 마감 순. 정책 검색과 스크랩 목록이 함께 씀
# 그 뒤 순서(같은 그룹·같은 날짜)는 쓰는 곳마다 붙임
STATUS_ORDER_SQL = """status_group,
    CASE WHEN status_group = 0 THEN application_end_date END ASC NULLS LAST,
    CASE WHEN status_group = 1 THEN application_start_date END ASC,
    CASE WHEN status_group = 4 THEN application_end_date END DESC NULLS LAST"""

# 상시·정보 없음 그룹과, 날짜가 같은 정책은 최신 정책 먼저 (정책 번호가 등록일로 시작함)
# 페이지가 바뀌어도 순서가 흔들리지 않게 마지막에 정책 번호로 정함
_SEARCH_ORDER_SQL = f"""{STATUS_ORDER_SQL},
    policy_no DESC"""

# 추천(계약 "신청 가능한 정책 우선"): 지금 신청할 수 있는 상시를 예정보다 앞에 둠 (진행 중 → 상시 → 예정 → 정보 없음 → 마감)
# 검색은 곧 신청할 정책을 놓치지 않게 예정을 앞에 둠. 그룹 안 순서는 같음
_AVAILABLE_FIRST_ORDER_SQL = f"""CASE status_group WHEN 2 THEN 1 WHEN 1 THEN 2 ELSE status_group END,
    {_SEARCH_ORDER_SQL}"""

_GET_BRIEFS_SQL = text(f"""
SELECT {RECORD_COLUMNS}, p.middle_categories, p.description, p.support_content
FROM policy p
WHERE p.policy_no = ANY(:policy_nos)
""")

# 정책마다 한 번만 셈 (세부 분류가 둘인 정책은 각각에 하나씩)
_COUNT_MIDDLE_CATEGORIES_SQL = text("""
SELECT t.middle, count(DISTINCT p.policy_no) AS policies
FROM policy p, unnest(p.large_categories, p.middle_categories) AS t(large, middle)
WHERE p.policy_no = ANY(:policy_nos) AND t.large = ANY(:large_categories) AND t.middle IS NOT NULL
GROUP BY t.middle
""")

_GET_DETAIL_SQL = text(f"""
SELECT {RECORD_COLUMNS},
       p.description, p.support_content, p.application_method, p.submission_documents,
       p.additional_qualification, p.participation_exclusion, p.operating_org_name,
       p.min_age, p.max_age, p.income_condition_code, p.min_income, p.max_income, p.income_etc,
       c.code_name AS marriage_name, p.is_active,
       p.screening_method, p.additional_notes, p.application_period_raw, p.synced_at
FROM policy p
LEFT JOIN common_code c ON c.code = p.marriage_status_code
WHERE p.policy_no = :policy_no
""")

_GET_ELIGIBILITY_NAMES_SQL = text("""
SELECT e.condition_type, c.code_name
FROM policy_eligibility_code e
JOIN common_code c ON c.code = e.condition_code
WHERE e.policy_no = :policy_no
ORDER BY e.condition_type, e.condition_code
""")

_LIST_REGIONS_SQL = text("""
SELECT region_code, sido_code, sido_name, sigungu_name
FROM region
WHERE is_active
""")

# 범위 View(v_policy_*_scope)와 같은 계산을 요청한 정책만 해석 View에서 함. 범위 View는 전체 정책을 집계해 약 0.3초 걸림
_GET_REGION_SCOPES_SQL = text("""
WITH resolved AS (
    SELECT policy_no, resolved_region_code, sido_code, region_name, is_active, resolution_type
    FROM v_policy_region_resolved
    WHERE policy_no = ANY(:policy_nos)
),
policy_stats AS (
    SELECT policy_no,
           count(DISTINCT resolved_region_code) FILTER (WHERE is_active) AS active_count,
           count(*) FILTER (WHERE resolution_type = 'UNRESOLVED' OR NOT is_active) AS unknown_count
    FROM resolved
    GROUP BY policy_no
),
sido_stats AS (
    SELECT policy_no, sido_code, count(DISTINCT resolved_region_code) AS region_count, min(region_name) AS region_name
    FROM resolved
    WHERE is_active AND resolution_type <> 'UNRESOLVED'
    GROUP BY policy_no, sido_code
),
sido_total AS (
    SELECT sido_code, min(sido_name) AS sido_name, count(*) AS region_count
    FROM region
    WHERE is_active
    GROUP BY sido_code
)
SELECT s.policy_no,
       CASE WHEN p.unknown_count > 0 THEN 'UNKNOWN'
            WHEN p.active_count = (SELECT count(*) FROM region WHERE is_active) THEN 'NATIONWIDE'
            ELSE 'PARTIAL' END AS region_scope,
       t.sido_name,
       CASE WHEN s.region_count = t.region_count THEN 'SIDO_WIDE' ELSE 'PARTIAL' END AS sido_scope,
       s.region_count AS resolved_active_region_count,
       (SELECT count(*) FROM sido_total) AS total_sidos,
       s.region_name
FROM sido_stats s
JOIN sido_total t USING (sido_code)
JOIN policy_stats p USING (policy_no)
ORDER BY s.policy_no, s.sido_code
""")

# 확실히 안 맞는 정책만 빼므로 정보가 없거나 "제한없음"·"기타"인 정책은 남김
_CODE_CONDITION_SQL = """(
    NOT EXISTS (SELECT 1 FROM policy_eligibility_code e
                WHERE e.policy_no = p.policy_no AND e.condition_type = :{type_param})
    OR EXISTS (SELECT 1 FROM policy_eligibility_code e JOIN common_code c ON c.code = e.condition_code
               WHERE e.policy_no = p.policy_no AND e.condition_type = :{type_param}
                 AND (e.condition_code = :{code_param} OR c.code_name IN ('제한없음', '기타')))
)"""

_GET_DOCUMENTS_SQL = text("""
SELECT policy_no, content
FROM policy_chunk
WHERE policy_no = ANY(:policy_nos)
ORDER BY policy_no, chunk_index
""")


@dataclass(frozen=True)
class RegionRow:
    sido_code: str
    sido_name: str
    sigungu_name: str
    region_code: str


# 저장소 계층의 필터 조건. 값이 None이거나 비면 그 조건으로 거르지 않음
@dataclass(frozen=True)
class PolicyFilter:
    sido_code: str | None = None
    # 시군구 단위 지역 조건. 있으면 시도 조건 대신 씀 (구가 있는 시는 그 시의 구 코드 전부)
    region_codes: tuple[str, ...] = ()
    age: int | None = None
    # condition_type(JOB, SCHOOL, MAJOR, SPECIAL) → 사용자 코드
    eligibility_codes: dict[str, str] = field(default_factory=dict)
    marriage_code: str | None = None
    annual_income_won: int | None = None
    exclude_closed: bool = False
    exclude_upcoming: bool = False
    # 지역 표시가 "전국"인 정책(전국 범위이거나 모든 시도를 덮음)을 뺌. 사용자가 자기 지역 정책만 원할 때
    exclude_nationwide: bool = False
    # 정책 검색용. 대분류 이름 중 하나라도 있으면 남김 (옛 분류 이름도 함께 받음)
    large_categories: tuple[str, ...] = ()
    # 정책 검색용. 낱말마다 이름·설명·키워드 중 한 곳에 있어야 남김
    keywords: tuple[str, ...] = ()
    # 추천 에이전트용. 세부 분류 이름 중 하나라도 있으면 남김. 대분류가 있으면 그 대분류의 세부 분류만 봄
    middle_categories: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return self == PolicyFilter()


@dataclass(frozen=True)
class PolicyRecord:
    policy_no: str
    policy_name: str
    application_period_type_code: str | None
    application_start_date: date | None
    application_end_date: date | None
    application_url: str | None
    reference_url_1: str | None
    reference_url_2: str | None
    supervising_org_name: str | None
    large_categories: list[str] = field(default_factory=list)
    first_come_first_served: bool | None = None
    support_scale_limit: bool | None = None
    early_close_text: bool = False

    def early_close(self, today: date) -> EarlyClose | None:
        status = application_status(
            self.application_period_type_code, self.application_start_date, self.application_end_date, today
        )
        return early_close(status, self.first_come_first_served, self.support_scale_limit, self.early_close_text)

    # 검색 답변의 카드와 기록 복원 카드가 같은 규칙으로 만들어져야 해서 한 곳에 둠
    def to_item(self, score: float, today: date, region_label: str | None) -> PolicyItem:
        return PolicyItem(
            policy_no=self.policy_no,
            policy_name=self.policy_name,
            application_start_date=self.application_start_date,
            application_end_date=self.application_end_date,
            application_url=clean_url(self.application_url),
            score=score,
            application_status=application_status(
                self.application_period_type_code, self.application_start_date, self.application_end_date, today
            ),
            supervising_org_name=self.supervising_org_name,
            region_label=region_label,
            category=category_of(self.large_categories),
        )


# 추천 에이전트 검색 결과 한 줄에 쓰는 정책 정보 (카드 정보 + 세부 분류·요약 원문)
@dataclass(frozen=True)
class PolicyBriefRecord:
    record: PolicyRecord
    middle_categories: list[str]
    description: str | None
    support_content: str | None


# 정책 상세 (공개 API). 문장 조립은 서비스에서 함
@dataclass(frozen=True)
class PolicyDetailRecord:
    record: PolicyRecord
    description: str | None
    support_content: str | None
    application_method: str | None
    submission_documents: str | None
    additional_qualification: str | None
    participation_exclusion: str | None
    operating_org_name: str | None
    min_age: int | None
    max_age: int | None
    income_condition_code: str | None
    min_income: int | None
    max_income: int | None
    income_etc: str | None
    marriage_name: str | None
    # condition_type(JOB, SCHOOL, MAJOR, SPECIAL) → 코드 이름
    eligibility_names: dict[str, list[str]] = field(default_factory=dict)
    # 원천에서 사라진 정책은 ETL이 지우지 않고 비활성으로 남김. 보여 줄지는 서비스가 정함
    is_active: bool = True
    # 신청 가이드 PDF에서만 씀 (심사 방법, 기타 사항, 기간 원문, 정보 기준일)
    screening_method: str | None = None
    additional_notes: str | None = None
    application_period_raw: str | None = None
    synced_at: datetime | None = None


RECORD_FIELDS = frozenset(PolicyRecord.__dataclass_fields__)


class PolicyRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    # ANY는 결과 순서를 보장하지 않아 dict로 반환함. 호출 측에서 묶기 결과 순서대로 꺼내 씀
    async def get_by_ids(self, policy_nos: list[str]) -> dict[str, PolicyRecord]:
        if not policy_nos:
            return {}

        async with self._session_factory() as session:
            result = await session.execute(_GET_BY_IDS_SQL, {"policy_nos": policy_nos})
            return {row["policy_no"]: PolicyRecord(**row) for row in result.mappings()}

    async def get_briefs(self, policy_nos: list[str]) -> dict[str, PolicyBriefRecord]:
        if not policy_nos:
            return {}
        async with self._session_factory() as session:
            result = await session.execute(_GET_BRIEFS_SQL, {"policy_nos": policy_nos})
            briefs = {}
            for row in result.mappings():
                values = dict(row)
                extra = {name: values.pop(name) for name in ("middle_categories", "description", "support_content")}
                briefs[values["policy_no"]] = PolicyBriefRecord(
                    record=PolicyRecord(**values),
                    middle_categories=list(extra["middle_categories"] or []),
                    description=extra["description"],
                    support_content=extra["support_content"],
                )
            return briefs

    # 세부 분류 이름 → 정책 수. 옛 이름도 그대로 돌려주므로 합치는 일은 부르는 쪽이 함
    async def count_middle_categories(self, policy_nos: list[str], large_categories: list[str]) -> dict[str, int]:
        if not policy_nos or not large_categories:
            return {}
        params = {"policy_nos": policy_nos, "large_categories": large_categories}
        async with self._session_factory() as session:
            result = await session.execute(_COUNT_MIDDLE_CATEGORIES_SQL, params)
            return {row.middle: row.policies for row in result}

    # 벡터 검색이 놓치는 줄인 이름("도약계좌" → "청년 자산형성 지원(청년도약계좌)")을 찾으려고 공백을 빼고 포함 여부로 비교함
    async def find_nos_by_name(self, name: str, policy_nos: list[str] | None, limit: int) -> list[str]:
        compact = "".join(name.split())
        # 한 글자는 거의 모든 정책 이름에 들어 있어 이름 일치로 보지 않음
        if len(compact) < 2 or policy_nos == []:
            return []
        params: dict[str, Any] = {"pattern": f"%{_escape_like(compact)}%", "limit": limit}
        clauses = ["p.is_active", r"replace(p.policy_name, ' ', '') ILIKE :pattern ESCAPE '\'"]
        if policy_nos is not None:
            clauses.append("p.policy_no = ANY(:policy_nos)")
            params["policy_nos"] = policy_nos
        sql = text(f"SELECT p.policy_no FROM policy p WHERE {' AND '.join(clauses)} ORDER BY p.policy_no DESC LIMIT :limit")
        async with self._session_factory() as session:
            return list((await session.execute(sql, params)).scalars())

    async def list_regions(self) -> list[RegionRow]:
        async with self._session_factory() as session:
            result = await session.execute(_LIST_REGIONS_SQL)
            return [RegionRow(**row) for row in result.mappings()]

    async def filter_policy_nos(self, policy_filter: PolicyFilter, today: date) -> list[str]:
        sql, params = _build_filter_sql(policy_filter, today)
        async with self._session_factory() as session:
            result = await session.execute(text(sql), params)
            return list(result.scalars())

    # 정책 하나가 필터를 통과하는지. 신청 가이드가 프로필 조건(채팅 추천과 같은 1차 필터) 밖의 정책인지 볼 때 씀
    async def matches_filter(self, policy_filter: PolicyFilter, policy_no: str, today: date) -> bool:
        where, params = _filter_where(policy_filter, today)
        sql = text(f"SELECT EXISTS (SELECT 1 FROM policy p WHERE p.policy_no = :policy_no AND {where})")
        async with self._session_factory() as session:
            result = await session.execute(sql, {**params, "policy_no": policy_no})
            return bool(result.scalar_one())

    async def get_detail(self, policy_no: str) -> PolicyDetailRecord | None:
        async with self._session_factory() as session:
            row = (await session.execute(_GET_DETAIL_SQL, {"policy_no": policy_no})).mappings().first()
            if row is None:
                return None
            names: dict[str, list[str]] = {}
            for code in (await session.execute(_GET_ELIGIBILITY_NAMES_SQL, {"policy_no": policy_no})).mappings():
                names.setdefault(code["condition_type"], []).append(code["code_name"])
        return PolicyDetailRecord(
            record=PolicyRecord(**{key: value for key, value in row.items() if key in RECORD_FIELDS}),
            eligibility_names=names,
            **{key: value for key, value in row.items() if key not in RECORD_FIELDS},
        )

    # 전체 개수는 요청한 페이지가 범위를 넘어 비어 있어도 알려야 해서 따로 셈
    async def search(
        self, policy_filter: PolicyFilter, today: date, offset: int, limit: int, *, available_first: bool = False
    ) -> tuple[list[PolicyRecord], int]:
        where, params = _filter_where(policy_filter, today)
        params.update(
            always_open_code=ALWAYS_OPEN_CODE, closed_code=CLOSED_CODE, today=today, offset=offset, limit=limit
        )
        count_sql = text(f"SELECT count(*) FROM policy p WHERE {where}")
        page_sql = text(f"""
SELECT * FROM (
    SELECT {RECORD_COLUMNS}, {STATUS_GROUP_SQL} AS status_group
    FROM policy p
    WHERE {where}
) matched
ORDER BY {_AVAILABLE_FIRST_ORDER_SQL if available_first else _SEARCH_ORDER_SQL}
OFFSET :offset LIMIT :limit
""")
        async with self._session_factory() as session:
            total = (await session.execute(count_sql, params)).scalar_one()
            result = await session.execute(page_sql, params)
            records = [
                PolicyRecord(**{key: value for key, value in row.items() if key in RECORD_FIELDS})
                for row in result.mappings()
            ]
        return records, total

    async def get_region_labels(self, policy_nos: list[str]) -> dict[str, str]:
        if not policy_nos:
            return {}
        async with self._session_factory() as session:
            return await fetch_region_labels(session, policy_nos)

    # 청크가 정책 원본 전체를 풀어 쓴 것이라, 검색된 청크만이 아니라 정책 전체를 근거로 씀
    async def get_documents(self, policy_nos: list[str]) -> dict[str, list[str]]:
        if not policy_nos:
            return {}

        async with self._session_factory() as session:
            result = await session.execute(_GET_DOCUMENTS_SQL, {"policy_nos": policy_nos})
            documents: dict[str, list[str]] = {}
            for row in result.mappings():
                documents.setdefault(row["policy_no"], []).append(row["content"])
            return documents


# 기록 복원(chat_repository)도 같은 표시를 쓰도록 세션을 받는 함수로 둠
async def fetch_region_labels(session: AsyncSession, policy_nos: list[str]) -> dict[str, str]:
    result = await session.execute(_GET_REGION_SCOPES_SQL, {"policy_nos": policy_nos})
    by_policy: dict[str, list[Any]] = {}
    for row in result.mappings():
        by_policy.setdefault(row["policy_no"], []).append(row)
    return {policy_no: _region_label(rows) for policy_no, rows in by_policy.items()}


def _region_label(rows: list[Any]) -> str:
    if rows[0]["region_scope"] == "NATIONWIDE" or len(rows) == rows[0]["total_sidos"]:
        return "전국"
    if len(rows) > 1:
        return f"{rows[0]['sido_name']} 외 {len(rows) - 1}개 시도"
    row = rows[0]
    if row["sido_scope"] == "SIDO_WIDE":
        return row["sido_name"]
    if row["resolved_active_region_count"] == 1 and row["region_name"]:
        return row["region_name"]
    return f"{row['sido_name']} {row['resolved_active_region_count']}곳"


def _build_filter_sql(policy_filter: PolicyFilter, today: date) -> tuple[str, dict[str, Any]]:
    where, params = _filter_where(policy_filter, today)
    return f"SELECT p.policy_no FROM policy p\nWHERE {where}", params


# 조건이 있는 것만 붙여 asyncpg가 타입을 알 수 없는 NULL 비교 파라미터를 피함
# 비활성 정책(원천에서 사라짐)은 1차 필터(채팅, 앞으로 추천)와 정책 검색에서 항상 뺌
def _filter_where(policy_filter: PolicyFilter, today: date) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = ["p.is_active"]
    params: dict[str, Any] = {}

    # 시도 전체·전국 정책도 그 안의 시군구 코드를 모두 가져 코드 하나만 맞으면 남김
    # 범위 View(v_policy_*_scope)는 전체 정책을 집계해 느려(약 0.3초) 정책별 해석 View를 씀
    if policy_filter.region_codes:
        clauses.append("""EXISTS (
    SELECT 1 FROM v_policy_region_resolved v
    WHERE v.policy_no = p.policy_no AND v.resolved_region_code = ANY(:region_codes)
)""")
        params["region_codes"] = list(policy_filter.region_codes)
    elif policy_filter.sido_code:
        clauses.append("""EXISTS (
    SELECT 1 FROM v_policy_region_resolved v
    WHERE v.policy_no = p.policy_no AND v.sido_code = :sido_code
)""")
        params["sido_code"] = policy_filter.sido_code

    # 지역 표시(_region_label)의 "전국"과 같은 기준: 덮는 시도 수가 전체 시도 수와 같으면 전국
    if policy_filter.exclude_nationwide:
        clauses.append("""(
    SELECT count(DISTINCT v.sido_code) FROM v_policy_region_resolved v
    WHERE v.policy_no = p.policy_no AND v.is_active
) < (SELECT count(DISTINCT sido_code) FROM region WHERE is_active)""")

    if policy_filter.age is not None:
        clauses.append("(p.min_age IS NULL OR p.min_age <= :age) AND (p.max_age IS NULL OR p.max_age >= :age)")
        params["age"] = policy_filter.age

    for index, (condition_type, code) in enumerate(sorted(policy_filter.eligibility_codes.items())):
        type_param, code_param = f"type_{index}", f"code_{index}"
        clauses.append(_CODE_CONDITION_SQL.format(type_param=type_param, code_param=code_param))
        params[type_param], params[code_param] = condition_type, code

    if policy_filter.marriage_code:
        clauses.append(
            "(p.marriage_status_code IS NULL OR p.marriage_status_code IN (:marriage_code, :no_restriction_marriage))"
        )
        params["marriage_code"] = policy_filter.marriage_code
        params["no_restriction_marriage"] = NO_RESTRICTION_MARRIAGE_CODE

    # 부부 합산 기준이어도 본인 소득만으로 상한을 넘으면 확실히 해당되지 않아 상한만 봄
    if policy_filter.annual_income_won is not None:
        clauses.append("""(
    p.income_condition_code IS DISTINCT FROM :annual_income_code
    OR p.max_income IS NULL OR p.max_income <= 0 OR p.max_income >= :max_income_manwon
    OR p.max_income * 10000 >= :annual_income_won
)""")
        params["annual_income_code"] = ANNUAL_INCOME_CODE
        params["max_income_manwon"] = MAX_INCOME_MANWON
        params["annual_income_won"] = policy_filter.annual_income_won

    # 기간이 없는 정책(정보 없음)은 NULL 비교로 함께 빠지지 않도록 COALESCE로 감쌈
    if policy_filter.exclude_closed:
        clauses.append("""NOT COALESCE(
    p.application_period_type_code = :closed_code
    OR (p.application_period_type_code IS DISTINCT FROM :always_open_code AND p.application_end_date < :today),
    FALSE
)""")
    if policy_filter.exclude_upcoming:
        clauses.append("""NOT COALESCE(
    p.application_period_type_code IS DISTINCT FROM :always_open_code
    AND p.application_period_type_code IS DISTINCT FROM :closed_code
    AND p.application_start_date > :today,
    FALSE
)""")
    if policy_filter.exclude_closed or policy_filter.exclude_upcoming:
        params.update(closed_code=CLOSED_CODE, always_open_code=ALWAYS_OPEN_CODE, today=today)

    if policy_filter.large_categories:
        clauses.append("p.large_categories && CAST(:large_categories AS TEXT[])")
        params["large_categories"] = list(policy_filter.large_categories)

    # 대분류와 세부 분류 배열은 같은 자리끼리 짝이라("권익보호"가 일자리·참여권리 둘 다 있음) 짝으로 봄
    if policy_filter.middle_categories:
        large = "AND t.large = ANY(CAST(:large_categories AS TEXT[]))" if policy_filter.large_categories else ""
        clauses.append(f"""EXISTS (
    SELECT 1 FROM unnest(p.large_categories, p.middle_categories) AS t(large, middle)
    WHERE t.middle = ANY(CAST(:middle_categories AS TEXT[])) {large}
)""")
        params["middle_categories"] = list(policy_filter.middle_categories)

    # 키워드 배열은 낱말 단위라 "월세"로 "청년월세"를 찾을 수 있게 이어 붙인 문자열에서 찾음
    for index, word in enumerate(policy_filter.keywords):
        param = f"keyword_{index}"
        clauses.append(f"""(
    p.policy_name ILIKE :{param} ESCAPE '\\'
    OR p.description ILIKE :{param} ESCAPE '\\'
    OR array_to_string(p.keywords, ' ') ILIKE :{param} ESCAPE '\\'
)""")
        params[param] = f"%{_escape_like(word)}%"

    return "\nAND ".join(clauses), params


# 검색어의 %·_가 와일드카드로 읽혀 모든 정책이 걸리지 않게 글자 그대로 찾음
def _escape_like(word: str) -> str:
    return word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
