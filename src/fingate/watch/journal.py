"""실행 일지. 파이프라인이 언제 시작해 어떻게 끝났는지 남긴다.

일지가 없으면 감시는 "돌지 않았다"와 "돌다가 죽었다"를 구분할 수 없고, 죽은
파이프라인은 스스로 알릴 수도 없다. 그래서 실행의 시작과 끝을 파일에 남기고
감시가 그것을 읽는다.

승인 대장과 같은 이유로 로그가 원본이고 상태는 재생해서 얻는다.

- `started` 만 있고 끝난 기록이 없는 실행은 "진행 중"이다. 프로세스가 죽으면
  `failed` 를 쓸 주체가 없으므로, 얼마나 기다린 뒤 실패로 볼지는 판정하는 쪽이 정한다.
- `failed` 에는 예외 타입 이름만 남긴다. 메시지에는 URL 이 들어갈 수 있고 URL 에는
  인증키가 들어간다.
- 읽을 수 없는 줄은 쓰다가 죽은 기록이다. 없는 기록으로 읽는다. 끝난 기록이 잘렸으면
  그 실행은 끝나지 않은 실행으로 남는다. 잘린 기록을 완료로 치면 죽은 실행이 정상으로
  보인다. 마지막 줄이 잘려 있는지는 `torn_tail` 로 따로 알린다.

시각은 호출자가 준다. 파이프라인은 실행 하나를 기준 시각 하나로 움직이므로(적재 시각,
승인 대기 생성 시각이 모두 같다) 시작과 끝에 같은 시각이 적힌다. 소요 시간은 이 일지에서
읽을 수 없다.
"""

import datetime as dt
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from .jsonl import append_line, parse_instant, read_lines

JOURNAL_FILE = "runs.jsonl"


class RunOutcome(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    started_at: dt.datetime
    outcome: RunOutcome = RunOutcome.RUNNING
    ended_at: dt.datetime | None = None
    summary: Mapping[str, int] = field(default_factory=dict)
    serving_states: Mapping[str, str] = field(default_factory=dict)
    error_type: str = ""


@dataclass(frozen=True)
class JournalReplay:
    runs: tuple[RunRecord, ...]
    # 마지막 줄을 읽을 수 없다. 그 줄을 쓰던 프로세스가 죽었다는 뜻이다.
    torn_tail: bool


class RunJournal:
    """`data/runs.jsonl` 을 쓰고 재생한다.

    여는 것과 재생하는 것은 아무것도 만들지 않는다. 감시가 이 클래스로 일지를 읽기
    때문이다. 디렉터리는 쓸 때만 만든다. 자격 증명 누락은 실행의 첫 줄에서 죽으므로,
    그 전에 시작을 기록할 수 있어야 한다.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def _append(self, entry: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        append_line(self._path, entry)

    def start(self, now: dt.datetime) -> str:
        run_id = str(uuid.uuid4())
        self._append({"event": "started", "run_id": run_id, "at": now.isoformat()})
        return run_id

    def complete(
        self,
        run_id: str,
        now: dt.datetime,
        summary: Mapping[str, int],
        serving_states: Mapping[str, str],
    ) -> None:
        self._append(
            {
                "event": "completed",
                "run_id": run_id,
                "at": now.isoformat(),
                "summary": dict(summary),
                "serving_states": dict(serving_states),
            }
        )

    def fail(self, run_id: str, now: dt.datetime, error_type: str) -> None:
        """실패를 남긴다. 타입 이름이 아닌 것은 받지 않고, 받은 값을 되읊지도 않는다."""
        if not error_type.isidentifier():
            raise ValueError("error_type must be an exception type name, not a message")
        self._append(
            {"event": "failed", "run_id": run_id, "at": now.isoformat(), "error_type": error_type}
        )

    def replay(self) -> JournalReplay:
        runs: dict[str, RunRecord] = {}
        torn_tail = False
        for entry in read_lines(self._path):
            torn_tail = not _apply(runs, entry)
        return JournalReplay(tuple(runs.values()), torn_tail)

    def runs(self) -> tuple[RunRecord, ...]:
        """시작한 순서대로 재생한 실행 목록."""
        return self.replay().runs


def _apply(runs: dict[str, RunRecord], entry: dict | None) -> bool:
    """사건 하나를 상태에 반영한다. 읽을 수 없으면 반영하지 않고 False 를 돌려준다."""
    if entry is None:
        return False
    try:
        event = entry["event"]
        run_id = str(entry["run_id"])
        at = parse_instant(entry["at"])
        if event == "started":
            record = RunRecord(run_id, at)
        elif event == "completed":
            record = RunRecord(
                run_id,
                _started_at(runs, run_id, at),
                RunOutcome.COMPLETED,
                at,
                summary=dict(entry["summary"]),
                serving_states={str(k): str(v) for k, v in entry["serving_states"].items()},
            )
        elif event == "failed":
            record = RunRecord(
                run_id,
                _started_at(runs, run_id, at),
                RunOutcome.FAILED,
                at,
                error_type=str(entry["error_type"]),
            )
        else:
            return False
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    runs[run_id] = record
    return True


def _started_at(runs: dict[str, RunRecord], run_id: str, at: dt.datetime) -> dt.datetime:
    # 시작 기록이 잘려 사라졌어도 끝난 기록은 유효하다. 시작 시각을 모르므로 끝난 시각을 쓴다.
    return runs[run_id].started_at if run_id in runs else at
