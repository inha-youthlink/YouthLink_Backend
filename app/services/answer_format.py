import re

# 답변의 글자는 그대로 두고 굵은 글씨와 링크만 입힘. 저장은 원문이고 화면에 보낼 때만 거침
# LLM에 맡기면 답변마다 달라져서 코드가 정함 (정책 이름·항목 이름 굵게, 주소는 모두 [관련 링크](주소))

STATUS = "상시 모집|신청 가능|신청 예정|마감|정보 없음"
POLICY = re.compile(rf"^(\d+\. )([^*]+?)(\s*\((?:{STATUS})[^)]*\).*)$")
LABEL = re.compile(r"^(\s*- )([^*:.]{1,30})(:(?:\s.*)?)$")
HEADING = re.compile(r"^(\s*)- ([^*:.]{1,20})$")
BULLET = re.compile(r"^(\s*)- ")
NUMBERED = re.compile(r"^\d+\. ")
LIST = re.compile(r"^\s*(?:-|\d+\.) ")
URL = r"https?://[A-Za-z0-9\-._~:/?#@!$&'*+,;=%|]*[A-Za-z0-9\-_~/#@$&*+=%]"
LINK_NAME = "관련 링크"
NAMED_URL = re.compile(rf"{LINK_NAME}\(({URL})\)")
# 이미 링크인 주소는 앞이 "](" 라서 걸리지 않음
BARE_URL = re.compile(rf"(?<!\]\()(?<![A-Za-z/<]){URL}")
# 기호로 끝난 굵은 글씨 뒤에 글자가 붙으면(**2.5%**예요) 화면에 **가 그대로 보임
BROKEN = re.compile(r"\*\*([^*]*[^\w\s*])\*\*(?=\w)")


def format_answer(text: str) -> str:
    formatter = AnswerFormatter()
    return formatter.feed(text) + formatter.close()


# 줄 전체를 봐야 표시를 정할 수 있어 완성된 줄만 내보냄. 어떻게 잘라 넣어도 모으면 format_answer와 같음
class AnswerFormatter:
    def __init__(self) -> None:
        self._rest = ""
        # 바로 앞에 내보낸 줄의 원문. 첫 줄 전에는 None
        self._previous: str | None = None
        # 하위 목록의 제목인지 다음 줄을 봐야 알 수 있는 줄
        self._held: str | None = None

    def feed(self, piece: str) -> str:
        *lines, self._rest = (self._rest + piece.replace("`", "")).split("\n")
        return "".join(self._push(line) for line in lines)

    def close(self) -> str:
        out = self._push(self._rest)
        self._rest = ""
        return out + self._release(None)

    def _push(self, line: str) -> str:
        out = self._release(line)
        if HEADING.match(line):
            self._held = line
            return out
        return out + self._emit(line, None)

    def _release(self, following: str | None) -> str:
        if self._held is None:
            return ""
        line, self._held = self._held, None
        return self._emit(line, following)

    def _emit(self, line: str, following: str | None) -> str:
        previous, self._previous = self._previous, line
        if previous is None:
            return _format_line(line, following)
        # 2번부터는 문단 바로 아래에 오면 목록으로 읽히지 않음
        gap = "\n\n" if NUMBERED.match(line) and previous.strip() and not LIST.match(previous) else "\n"
        return gap + _format_line(line, following)


def _format_line(line: str, following: str | None) -> str:
    if match := POLICY.match(line) or LABEL.match(line):
        line = f"{match[1]}**{match[2]}**{match[3]}"
    elif (match := HEADING.match(line)) and (child := BULLET.match(following or "")) and len(child[1]) > len(match[1]):
        line = f"{match[1]}- **{match[2].rstrip()}**"
    line = NAMED_URL.sub(rf"[{LINK_NAME}](\1)", BROKEN.sub(r"\1", line))
    return BARE_URL.sub(lambda url: f"[{LINK_NAME}]({url[0]})", line)
