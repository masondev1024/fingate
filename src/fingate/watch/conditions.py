"""조건 판정. 지금 상태를 읽어 운영자가 알아야 할 것을 계산한다.

차단이 일어난 순간에 알림을 보내는 방식은 그 순간 알림이 실패하면 사건을 잃는다.
파이프라인이 죽으면 보낼 주체도 없다. 그래서 사건이 아니라 상태에서 판정한다.
실행 일지, 승인 대장, 창고가 입력이고, 한 번 놓쳐도 다음 점검에서 같은 조건이
다시 잡힌다.

조건의 정체는 `kind:subject` 다. 같은 정체는 같은 문제다.

판단 불가는 조건이 아니라 별도 결과다. 모으지 못한 것과 모아서 없는 것은 다르다
(엔지니어링 기록 T-12). 데이터 디렉터리가 없으면 아무것도 판정하지 않는다. 디렉터리는
있는데 입력 하나를 읽지 못하면, 읽을 수 있는 입력으로 판정할 수 있는 것은 판정하고
못한 종류는 `skipped_kinds` 에 남긴다. 일지에 죽은 실행이 적혀 있는데 창고가 없다는
이유로 그것까지 말하지 않으면 신호를 하나 더 잃는다. 어느 쪽이든 `unknown` 이 비어
있지 않으면 "이상 없음"이 아니다.

판정은 아무것도 만들거나 고치지 않는다. 없는 창고를 만들면 "아무것도 없음"이
"이상 없음"으로 읽힌다. 창고는 파일이 있는지 확인한 뒤 읽기 전용으로 연다.

원인은 묶지 않는다. 한 원인이 여러 조건으로 보여도 감시는 원인을 추정하지 않는다.

모든 함수는 시각을 인자로 받는다.
"""

import datetime as dt
import shlex
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from ..collect.series import SERIES
from ..gate.ledger import ExceptionLedger, ExceptionStatus, StagedException
from ..serve.snapshot import ServingState
from ..warehouse.store import Warehouse
from .journal import JOURNAL_FILE, JournalReplay, RunJournal, RunOutcome, RunRecord

RUN_FAILED = "RUN_FAILED"
RUN_MISSED = "RUN_MISSED"
SERVING_NOT_CURRENT = "SERVING_NOT_CURRENT"
PENDING_APPROVAL = "PENDING_APPROVAL"
SERVING_STALE = "SERVING_STALE"
# 알림에 나오는 순서이기도 하다. 파이프라인 자체의 문제를 먼저 보인다.
KINDS = (RUN_FAILED, RUN_MISSED, SERVING_NOT_CURRENT, PENDING_APPROVAL, SERVING_STALE)

PIPELINE = "pipeline"
LEDGER_FILE = "audit.jsonl"
WAREHOUSE_FILE = "fingate.duckdb"
DEFAULT_DATA_DIR = Path("data")

# 하루 한 번 실행에 2시간 여유를 둔 값이다. 실행 주기가 다르면 바꿔야 한다.
DEFAULT_MAX_RUN_AGE = dt.timedelta(hours=26)
# 전체 실행 실측이 1분 41초다. 30분이 지나도 끝난 기록이 없으면 죽은 것으로 본다.
DEFAULT_RUN_GRACE = dt.timedelta(minutes=30)

_CURRENT_STATES = frozenset({str(ServingState.FRESH), str(ServingState.APPROVED_OVERRIDE)})
# 품질 위반에서 나오는 상태. 사람의 결정이 있어야 풀린다.
_GATED_STATES = frozenset(
    {str(ServingState.DEGRADED), str(ServingState.BLOCKED), "blocked:quality"}
)


@dataclass(frozen=True)
class Alert:
    """운영자에게 갈 조건 하나. 무엇이, 언제부터, 무엇을 하면 되는지를 담는다."""

    kind: str
    subject: str
    summary: str
    # 언제부터인지 알 수 없으면 None 이다. 지어내지 않는다.
    since: dt.datetime | None
    action: str

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.subject}"


@dataclass(frozen=True)
class Assessment:
    alerts: tuple[Alert, ...] = ()
    # 판단하지 못한 이유. 비어 있지 않으면 이 판정은 "이상 없음"이 될 수 없다.
    unknown: tuple[str, ...] = ()
    # 이번에 판정하지 못한 종류. 이 종류의 열린 조건은 해소로 처리하면 안 된다.
    skipped_kinds: frozenset[str] = frozenset()
    # 판단 불가는 아니지만 운영자가 알아야 할 것. 예: 실행 중이라 신선도를 건너뜀.
    notes: tuple[str, ...] = ()


def assess(
    data_dir: Path,
    now: dt.datetime,
    *,
    max_run_age: dt.timedelta = DEFAULT_MAX_RUN_AGE,
    run_grace: dt.timedelta = DEFAULT_RUN_GRACE,
) -> Assessment:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    # 신선도는 날짜로 센다. 받은 시간대의 날짜를 쓰면 같은 순간이 표기에 따라 다른
    # 날이 되고, 자정 근처에서 판정이 갈린다. 파이프라인의 시각이 UTC 이므로 UTC 로 맞춘다.
    now = now.astimezone(dt.UTC)
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        return Assessment(
            unknown=(f"데이터 디렉터리가 없다: {data_dir}",), skipped_kinds=frozenset(KINDS)
        )

    alerts: list[Alert] = []
    unknown: list[str] = []
    skipped: set[str] = set()
    notes: list[str] = []
    commands = _Commands(data_dir)

    try:
        replay: JournalReplay | None = RunJournal(data_dir / JOURNAL_FILE).replay()
    except OSError as error:
        replay = None
        unknown.append(f"실행 일지를 읽을 수 없다 ({type(error).__name__})")
        skipped.update({RUN_FAILED, RUN_MISSED, SERVING_NOT_CURRENT})

    try:
        approvals = _read_ledger(data_dir / LEDGER_FILE, now)
    except Exception as error:  # noqa: BLE001 - 대장이 어떻게 깨졌든 판단 불가로 남긴다
        approvals = _Approvals(unreadable=True)
        unknown.append(f"승인 대장을 읽을 수 없다 ({type(error).__name__})")
        skipped.add(PENDING_APPROVAL)

    if replay is not None:
        alerts += _run_conditions(replay, now, max_run_age, run_grace, commands)
        if _completed(replay):
            alerts += _not_current_conditions(replay, approvals, commands)
        else:
            # 완료된 실행이 없으면 무엇이 최신이 아닌지 읽을 곳이 없다. 본 적이 없는 것을
            # "전부 최신"으로 읽으면 열려 있던 조건이 해소로 적힌다. 판단 불가까지는
            # 아니다. 완료 기록이 없다는 사실은 RUN_MISSED 가 말한다.
            skipped.add(SERVING_NOT_CURRENT)
    alerts += _pending_conditions(approvals.pending, commands)

    warehouse_path = data_dir / WAREHOUSE_FILE
    try:
        # 파일이 있는지 보는 것부터 실패할 수 있다. 디렉터리 안을 볼 권한이 없을 때다.
        # 그것도 창고를 못 본 것이므로 같은 자리에서 받는다.
        freshness = _read_freshness(warehouse_path, now)
    except (duckdb.Error, OSError) as error:
        skipped.add(SERVING_STALE)
        if replay is not None and _in_progress(replay, now, run_grace):
            notes.append("실행이 진행 중이라 창고가 잠겨 있다. 신선도 판정만 건너뛰었다")
        else:
            # 메시지는 옮기지 않는다. DuckDB 는 잠금 오류에 경로와 사용자 이름을 싣는다.
            unknown.append(f"창고를 열 수 없다 ({type(error).__name__})")
    else:
        if freshness is None:
            unknown.append(f"창고 파일이 없다: {warehouse_path}")
            skipped.add(SERVING_STALE)
        else:
            alerts += _stale_conditions(freshness, now, commands)

    alerts.sort(key=lambda alert: (KINDS.index(alert.kind), alert.subject))
    return Assessment(tuple(alerts), tuple(unknown), frozenset(skipped), tuple(notes))


def _read_freshness(warehouse_path: Path, now: dt.datetime) -> list[dict] | None:
    """창고의 계열별 신선도. 창고 파일이 없으면 None 이다.

    파일이 있는지 먼저 본다. DuckDB 는 없는 경로를 조용히 만들기도 하고(T-12), 없는
    것과 열 수 없는 것은 운영자가 할 일이 다르다.
    """
    if not warehouse_path.is_file():
        return None
    with Warehouse(warehouse_path, read_only=True) as warehouse:
        return warehouse.freshness(as_of=now.date())


class _Commands:
    """운영자가 그대로 붙여 넣을 명령. 기본 경로가 아니면 경로까지 넣는다."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir

    @property
    def run(self) -> str:
        if self._data_dir == DEFAULT_DATA_DIR:
            return "uv run fingate-run"
        return f"uv run fingate-run --data-dir {shlex.quote(str(self._data_dir))}"

    @property
    def ledger(self) -> str:
        return shlex.quote(str(self._data_dir / LEDGER_FILE))

    def show(self, exception_id: str) -> str:
        if self._data_dir == DEFAULT_DATA_DIR:
            return f"uv run fingate-gate show {exception_id}"
        return f"uv run fingate-gate --audit {self.ledger} show {exception_id}"


@dataclass(frozen=True)
class _Approvals:
    """승인 대장에서 판정에 쓰는 것만 읽어 둔 결과."""

    # 만료되지 않은 승인 대기 건. 계열별로 모은다.
    pending: dict[str, list[StagedException]] = field(default_factory=dict)
    # 지금 유효한 승인이 있는 계열.
    cleared: frozenset[str] = frozenset()
    # 대장을 읽지 못했다. 위 둘이 비어 있어도 "없다"는 뜻이 아니다.
    unreadable: bool = False


def _in_progress(replay: JournalReplay, now: dt.datetime, run_grace: dt.timedelta) -> bool:
    """가장 최근 실행이 아직 도는 중으로 볼 수 있는가."""
    if replay.torn_tail or not replay.runs:
        return False
    latest = replay.runs[-1]
    return latest.outcome is RunOutcome.RUNNING and now - latest.started_at <= run_grace


def _completed(replay: JournalReplay) -> list[RunRecord]:
    return [run for run in replay.runs if run.outcome is RunOutcome.COMPLETED]


def _run_conditions(
    replay: JournalReplay,
    now: dt.datetime,
    max_run_age: dt.timedelta,
    run_grace: dt.timedelta,
    commands: _Commands,
) -> list[Alert]:
    alerts: list[Alert] = []
    latest = replay.runs[-1] if replay.runs else None
    rerun = f"원인을 확인하고 다시 실행한다: {commands.run}"
    # 돌지 않은 것은 한 번 돌려서 끝나지 않는다. 돌리는 쪽이 멈춰 있으면 내일도 돌지 않는다.
    restart = f"스케줄러가 멈췄는지 확인하고 실행한다: {commands.run}"

    if replay.torn_tail:
        # 잘린 마지막 줄은 그 줄을 쓰던 프로세스가 죽었다는 뜻이다. 기다리지 않는다.
        # 직전의 정상 실행 뒤에 숨기면 죽은 실행이 정상으로 보인다.
        since = None
        if latest is not None:
            since = latest.started_at if latest.ended_at is None else latest.ended_at
        alerts.append(
            Alert(
                RUN_FAILED,
                PIPELINE,
                "실행 일지의 마지막 기록이 잘려 있다. 기록을 쓰던 실행이 도중에 죽었다",
                since,
                rerun,
            )
        )
    elif latest is not None and latest.outcome is RunOutcome.FAILED:
        alerts.append(
            Alert(
                RUN_FAILED,
                PIPELINE,
                f"가장 최근 실행이 {latest.error_type} 로 죽었다",
                latest.ended_at,
                rerun,
            )
        )
    elif latest is not None and latest.outcome is RunOutcome.RUNNING:
        if now - latest.started_at > run_grace:
            alerts.append(
                Alert(
                    RUN_FAILED,
                    PIPELINE,
                    f"가장 최근 실행이 시작한 지 {_span(now - latest.started_at)}이 지났는데 "
                    f"끝난 기록이 없다 (기준 {_span(run_grace)})",
                    latest.started_at,
                    rerun,
                )
            )

    completed = _completed(replay)
    if not completed:
        # 첫 실행이 도는 중이면 "돌지 않았다"가 아니다.
        if not _in_progress(replay, now, run_grace):
            alerts.append(Alert(RUN_MISSED, PIPELINE, "완료된 실행 기록이 없다", None, restart))
    else:
        last_completed = completed[-1].ended_at
        if now - last_completed > max_run_age:
            alerts.append(
                Alert(
                    RUN_MISSED,
                    PIPELINE,
                    f"마지막 완료가 {_span(now - last_completed)} 전이다 "
                    f"(기준 {_span(max_run_age)})",
                    last_completed,
                    restart,
                )
            )
    return alerts


def _not_current_conditions(
    replay: JournalReplay, approvals: _Approvals, commands: _Commands
) -> list[Alert]:
    completed = _completed(replay)
    if not completed:
        return []
    alerts: list[Alert] = []
    for key, state in completed[-1].serving_states.items():
        if state in _CURRENT_STATES:
            continue
        alerts.append(
            Alert(
                SERVING_NOT_CURRENT,
                key,
                _state_meaning(state),
                _not_current_since(completed, key),
                _not_current_action(key, state, approvals, commands),
            )
        )
    return alerts


def _state_meaning(state: str) -> str:
    if state == ServingState.DEGRADED:
        return "품질 위반으로 막혔다. 직전 정상값을 내보내는 중이다 (degraded)"
    if state == ServingState.BLOCKED:
        return "품질 위반으로 막혔고 직전 정상값도 없다. 내보낼 값이 없다 (blocked)"
    if state == "blocked:quality":
        return "재무 품질 위반으로 적재되지 않았다 (blocked:quality)"
    if state.startswith("blocked:"):
        code = state.split(":", 1)[1]
        return f"응답 계약에서 차단됐다. 원천이 코드 {code} 를 돌려줬다 ({state})"
    return f"최신 값을 내보내고 있지 않다 ({state})"


def _not_current_since(completed: list[RunRecord], key: str) -> dt.datetime | None:
    """이 항목이 연속으로 최신이 아니었던 첫 완료 실행의 시각."""
    since = None
    for run in reversed(completed):
        state = run.serving_states.get(key)
        if state is None or state in _CURRENT_STATES:
            break
        since = run.ended_at
    return since


def _not_current_action(key: str, state: str, approvals: _Approvals, commands: _Commands) -> str:
    """품질 위반으로 막힌 항목에서 운영자가 다음에 할 일.

    대장의 상태에 따라 할 일이 다르다. 틀린 안내는 안내가 없는 것보다 나쁘다. 운영자는
    적힌 명령을 그대로 실행한다.
    """
    if state not in _GATED_STATES:
        return f"차단 코드를 확인하고 다시 수집한다: {commands.run}"
    if approvals.unreadable:
        # 못 읽은 것을 "대기 건이 없다"고 하면 재실행을 권하게 되고, 그 실행은 같은
        # 대장에서 죽는다.
        return (
            "승인 대장을 읽을 수 없어 대기 건을 확인하지 못했다. "
            f"대장부터 고친다: {commands.ledger}"
        )
    # 재무 항목의 키는 "dart:00113058 2024Q3" 이고 대장의 계열은 그 앞부분이다.
    series_id, _, quarter = key.partition(" ")
    if series_id in approvals.cleared:
        # 실행마다 대기 건이 새로 오르므로 승인한 뒤에도 앞선 대기 건이 남는다. 방금
        # 승인한 사람에게 그것을 다시 결정하라고 하지 않는다.
        return f"유효한 승인이 있다. 다시 실행하면 승인한 값이 반영된다: {commands.run}"
    waiting = approvals.pending.get(series_id)
    if waiting:
        exception_id = _for_quarter(waiting, quarter).exception_id
        return f"근거를 보고 결정한다: {commands.show(exception_id)}"
    return (
        "유효한 승인 대기 건이 없다 (만료됐거나 이미 결정됐다). "
        f"다시 실행해 근거를 새로 올린다: {commands.run}"
    )


def _read_ledger(audit_path: Path, now: dt.datetime) -> _Approvals:
    """만료되지 않은 승인 대기 건과, 유효한 승인이 있는 계열을 읽는다.

    대장 파일이 있을 때만 연다. ExceptionLedger 는 열면서 디렉터리를 만든다.
    승인이 유효한지는 대장에 묻는다. 파이프라인이 통과 여부를 정하는 것과 같은 규칙이어야
    감시의 안내가 다음 실행의 결과와 어긋나지 않는다.
    """
    if not audit_path.is_file():
        return _Approvals()
    ledger = ExceptionLedger(audit_path)
    pending: dict[str, list[StagedException]] = {}
    for entry in ledger.list(status=ExceptionStatus.PENDING):
        if not entry.is_expired(now):
            pending.setdefault(entry.series_id, []).append(entry)
    cleared = frozenset(
        entry.series_id
        for entry in ledger.list(status=ExceptionStatus.APPROVED)
        if ledger.is_cleared(entry.series_id, now)
    )
    return _Approvals(pending, cleared)


def _newest(entries: list[StagedException]) -> StagedException:
    return max(entries, key=lambda entry: entry.created_at)


def _for_quarter(entries: list[StagedException], quarter: str) -> StagedException:
    """그 분기의 공시로 오른 대기 건. 찾지 못하면 가장 최근 건이다.

    재무는 한 회사의 네 분기가 같은 계열, 같은 시각으로 대장에 오른다. 가장 최근 건만
    고르면 네 분기가 전부 같은 건을 가리킨다. 위반의 시점은 분기말이므로 그것으로 가른다.
    `quarter` 는 "2025Q3" 꼴이고, 금리 계열에서는 빈 문자열이다.
    """
    matching = [
        entry
        for entry in entries
        if quarter and any(_quarter_of(finding.period) == quarter for finding in entry.findings)
    ]
    return _newest(matching or entries)


def _quarter_of(period: dt.date | None) -> str:
    return f"{period.year}Q{(period.month + 2) // 3}" if period else ""


def _pending_conditions(
    pending: dict[str, list[StagedException]], commands: _Commands
) -> list[Alert]:
    alerts: list[Alert] = []
    for series_id, entries in pending.items():
        newest = _newest(entries)
        rules = ", ".join(sorted({finding.rule for finding in newest.findings}))
        alerts.append(
            Alert(
                PENDING_APPROVAL,
                series_id,
                f"승인 대기 {len(entries)}건 ({rules}). 가장 최근 건은 "
                f"{newest.expires_at.isoformat(timespec='minutes')} 에 만료된다",
                min(entry.created_at for entry in entries),
                f"근거를 보고 승인하거나 반려한다: {commands.show(newest.exception_id)}",
            )
        )
    return alerts


def _stale_conditions(freshness: list[dict], now: dt.datetime, commands: _Commands) -> list[Alert]:
    """창고의 최신 관측이 SLA 를 넘겼는지 본다.

    기준은 품질 계약과 같은 `SeriesSpec.freshness_sla_days` 다. 기준이 두 곳에 있으면
    어긋난다. 경과일도 품질 계약과 같이 기준일에서 최신 기간을 뺀 날수다.
    """
    by_series = {row["series_id"]: row for row in freshness}
    action = f"수집을 다시 돌린다: {commands.run}"
    alerts: list[Alert] = []
    for spec in SERIES:
        row = by_series.get(spec.series_id)
        if row is None:
            alerts.append(
                Alert(SERVING_STALE, spec.series_id, "창고에 이 계열의 관측이 없다", None, action)
            )
            continue
        if row["age_days"] <= spec.freshness_sla_days:
            continue
        crossed = row["latest_period"] + dt.timedelta(days=spec.freshness_sla_days + 1)
        alerts.append(
            Alert(
                SERVING_STALE,
                spec.series_id,
                f"최신 관측이 {row['latest_period']} 이다. {row['age_days']}일 지났고 "
                f"SLA 는 {spec.freshness_sla_days}일이다",
                dt.datetime.combine(crossed, dt.time(), tzinfo=now.tzinfo),
                action,
            )
        )
    return alerts


def _span(delta: dt.timedelta) -> str:
    """사람이 읽는 기간. 가장 큰 두 단위까지만 쓴다."""
    minutes = int(delta.total_seconds() // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = [f"{days}일"] if days else []
    if hours:
        parts.append(f"{hours}시간")
    if minutes and not days:
        parts.append(f"{minutes}분")
    return " ".join(parts) or "0분"
