"""append-only 로그 읽고 쓰기. 실행 일지와 발신 기록이 같은 규칙을 쓴다.

한 줄이 한 사건이다. 쓰는 도중 프로세스가 죽으면 마지막 줄이 잘린 채 남는다.
그 줄에서 재생이 죽으면 감시 전체가 멈추고, 잘린 줄 하나가 모든 신호를 막는다.
그래서 읽을 수 없는 줄은 건너뛰되 `None` 으로 자리를 남긴다. 그 줄이 무엇을
뜻하는지는 읽는 쪽이 정한다. 조용히 지우면 읽는 쪽이 정할 기회가 없다.

읽기는 아무것도 만들지 않는다. 쓰기도 디렉터리는 만들지 않는다. 감시가 없는
디렉터리를 만들면 "아무것도 없음"이 "이상 없음"으로 읽히기 때문이다. 디렉터리를
만들어도 되는 쪽(파이프라인)은 스스로 만든다.
"""

import datetime as dt
import json
import os
from pathlib import Path


def read_lines(path: Path) -> list[dict | None]:
    """줄마다 사건 하나를 돌려준다. 읽을 수 없는 줄은 `None` 이다.

    줄 단위로 디코딩한다. 한글은 여러 바이트라서 글자 중간에서 잘리면 파일 전체를
    한 번에 디코딩하는 방식은 그 한 줄 때문에 전부 실패한다.
    """
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return []
    entries: list[dict | None] = []
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            entries.append(None)
            continue
        entries.append(parsed if isinstance(parsed, dict) else None)
    return entries


def _ends_mid_line(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                return False
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except FileNotFoundError:
        return False


def append_line(path: Path, entry: dict) -> None:
    """사건 하나를 덧붙인다.

    앞선 기록이 줄 중간에서 끊겨 있으면 새 줄에서 시작한다. 그대로 이어 쓰면
    이번 기록까지 같은 줄에 붙어 함께 읽을 수 없게 된다.
    """
    path = Path(path)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    if _ends_mid_line(path):
        line = "\n" + line
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def parse_instant(text: str) -> dt.datetime:
    """기록된 시각을 읽는다. 시간대가 없으면 UTC 로 읽는다.

    시간대가 있는 시각과 없는 시각은 비교할 수 없다. 손으로 고친 한 줄 때문에
    감시가 죽는 것보다 UTC 로 읽는 편이 낫다.
    """
    instant = dt.datetime.fromisoformat(text)
    return instant if instant.tzinfo else instant.replace(tzinfo=dt.UTC)
