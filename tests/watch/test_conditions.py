"""조건 판정 테스트.

감시는 차단이 일어난 순간이 아니라 지금 상태를 읽어 조건을 계산한다. 그래야 한 번
놓쳐도 다음 점검에서 같은 조건이 다시 잡힌다.

판단할 수 없는 것을 "이상 없음"으로 내면 안 된다. 그리고 판정은 아무것도 만들거나
고치지 않아야 한다. 없는 창고를 만들어 버리면 "아무것도 없음"이 "이상 없음"이 된다.
"""

import datetime as dt
import os
from pathlib import Path

import duckdb
import pytest

from fingate.collect.series import SERIES, series_by_id
from fingate.contracts.quality import QualityFinding
from fingate.contracts.schema import Observation
from fingate.gate.ledger import ExceptionLedger
from fingate.warehouse.store import Warehouse
from fingate.watch.conditions import (
    KINDS,
    PENDING_APPROVAL,
    RUN_FAILED,
    RUN_MISSED,
    SERVING_NOT_CURRENT,
    SERVING_STALE,
    Alert,
    assess,
)
from fingate.watch.journal import RunJournal
from tests.support import run_pipeline

NOW = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)
HOUR = dt.timedelta(hours=1)
MINUTE = dt.timedelta(minutes=1)
FRESH = {spec.series_id: "fresh" for spec in SERIES}


def _load(data_dir, latest: dict[str, dt.date]) -> None:
    """계열마다 최신 관측 하나를 실제 창고에 적재한다."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with Warehouse(data_dir / "fingate.duckdb") as warehouse:
        warehouse.load_observations(
            [
                Observation(series_id, period, period.strftime("%Y%m%d"), 3.0, "u", "req-1")
                for series_id, period in latest.items()
            ],
            loaded_at=NOW,
        )


def _fresh_warehouse(data_dir, at: dt.datetime = NOW) -> None:
    _load(data_dir, {spec.series_id: at.date() - dt.timedelta(days=1) for spec in SERIES})


def _complete(data_dir, at: dt.datetime, states: dict[str, str] | None = None) -> None:
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.complete(journal.start(at), at, summary={}, serving_states=states or FRESH)


def _healthy(data_dir, at: dt.datetime = NOW) -> None:
    _fresh_warehouse(data_dir, at)
    _complete(data_dir, at)


def _keys(assessment) -> set[str]:
    return {alert.key for alert in assessment.alerts}


def _alert(assessment, key: str) -> Alert:
    return next(alert for alert in assessment.alerts if alert.key == key)


# --- 이상 없음 ---


def test_a_healthy_state_raises_nothing_and_is_not_unknown(tmp_path):
    _healthy(tmp_path / "data")
    assessment = assess(tmp_path / "data", NOW)
    assert assessment.alerts == ()
    assert assessment.unknown == ()
    assert assessment.skipped_kinds == frozenset()


def test_a_real_healthy_pipeline_run_raises_nothing(tmp_path):
    """거짓 양성도 잰다. 정상 실행 직후에 조건이 하나라도 뜨면 알림은 소음이 된다."""
    run_pipeline(tmp_path / "data", NOW, years=(2025,))
    assessment = assess(tmp_path / "data", NOW)
    assert assessment.alerts == ()
    assert assessment.unknown == ()


def test_alert_identity_is_kind_and_subject():
    alert = Alert(SERVING_STALE, "base_rate_daily", "요약", None, "조치")
    assert alert.key == "SERVING_STALE:base_rate_daily"


def test_judging_requires_a_timezone_aware_now(tmp_path):
    _healthy(tmp_path / "data")
    with pytest.raises(ValueError, match="timezone"):
        assess(tmp_path / "data", NOW.replace(tzinfo=None))


# --- RUN_MISSED ---


def test_no_completion_record_is_run_missed(tmp_path):
    _fresh_warehouse(tmp_path / "data")
    alert = _alert(assess(tmp_path / "data", NOW), "RUN_MISSED:pipeline")
    assert alert.since is None
    assert "uv run fingate-run" in alert.action


def test_a_completion_older_than_max_run_age_is_run_missed(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)

    just_inside = assess(data_dir, NOW + 26 * HOUR)
    assert "RUN_MISSED:pipeline" not in _keys(just_inside)

    just_outside = assess(data_dir, NOW + 26 * HOUR + MINUTE)
    alert = _alert(just_outside, "RUN_MISSED:pipeline")
    assert alert.since == NOW


def test_max_run_age_is_a_parameter(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)
    later = NOW + 2 * HOUR
    assert "RUN_MISSED:pipeline" not in _keys(assess(data_dir, later))
    assert "RUN_MISSED:pipeline" in _keys(assess(data_dir, later, max_run_age=HOUR))


def test_a_first_run_in_progress_is_not_run_missed(tmp_path):
    """첫 실행이 도는 중에 "돌지 않았다"고 알리면 틀린 알림이다."""
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    RunJournal(data_dir / "runs.jsonl").start(NOW)
    assert "RUN_MISSED:pipeline" not in _keys(assess(data_dir, NOW + 29 * MINUTE))
    assert "RUN_MISSED:pipeline" in _keys(assess(data_dir, NOW + 31 * MINUTE))


def test_a_run_in_progress_does_not_hide_an_old_last_completion(tmp_path):
    """마지막 완료가 오래됐다는 사실은 새 실행이 끝나기 전까지 그대로다."""
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)
    later = NOW + 30 * HOUR
    RunJournal(data_dir / "runs.jsonl").start(later)
    assert "RUN_MISSED:pipeline" in _keys(assess(data_dir, later + MINUTE))


# --- RUN_FAILED ---


def test_a_failed_latest_run_is_run_failed_with_the_exception_type(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.fail(journal.start(NOW + HOUR), NOW + HOUR, "SystemExit")

    alert = _alert(assess(data_dir, NOW + 2 * HOUR), "RUN_FAILED:pipeline")
    assert "SystemExit" in alert.summary
    assert alert.since == NOW + HOUR
    assert "uv run fingate-run" in alert.action


def test_a_run_that_never_finished_is_run_failed_only_after_the_grace_period(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)
    RunJournal(data_dir / "runs.jsonl").start(NOW + HOUR)

    assert "RUN_FAILED:pipeline" not in _keys(assess(data_dir, NOW + HOUR + 30 * MINUTE))
    alert = _alert(assess(data_dir, NOW + HOUR + 31 * MINUTE), "RUN_FAILED:pipeline")
    assert alert.since == NOW + HOUR


def test_a_later_successful_run_clears_run_failed(tmp_path):
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.fail(journal.start(NOW), NOW, "RuntimeError")
    _complete(data_dir, NOW + HOUR)
    assert "RUN_FAILED:pipeline" not in _keys(assess(data_dir, NOW + 2 * HOUR))


def test_a_truncated_last_journal_record_is_run_failed_without_waiting(tmp_path):
    """잘린 기록은 쓰다 죽은 프로세스다. 직전의 정상 실행 뒤에 숨으면 안 된다."""
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)
    with (data_dir / "runs.jsonl").open("ab") as handle:
        handle.write(b'{"event": "started", "run_id": "r-torn", "a')

    assessment = assess(data_dir, NOW + MINUTE)
    alert = _alert(assessment, "RUN_FAILED:pipeline")
    assert "잘려" in alert.summary
    assert alert.since == NOW


def test_a_truncated_completion_is_run_failed_even_inside_the_grace_period(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)
    run_id = RunJournal(data_dir / "runs.jsonl").start(NOW + HOUR)
    with (data_dir / "runs.jsonl").open("ab") as handle:
        handle.write(f'{{"event": "completed", "run_id": "{run_id}", "at"'.encode())

    alert = _alert(assess(data_dir, NOW + HOUR + MINUTE), "RUN_FAILED:pipeline")
    assert alert.since == NOW + HOUR


# --- SERVING_NOT_CURRENT ---


def test_only_states_other_than_fresh_and_approved_override_are_not_current(tmp_path):
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    _complete(
        data_dir,
        NOW,
        {
            "base_rate_daily": "fresh",
            "ktb_3y_daily": "approved_override",
            "ktb_10y_daily": "degraded",
            "call_rate_daily": "blocked",
            "bank_loan_avg_monthly": "blocked:INFO-200",
            "dart:00113058 2024Q3": "blocked:013",
            "dart:00126256 2025Q1": "blocked:quality",
        },
    )
    keys = {k for k in _keys(assess(data_dir, NOW)) if k.startswith(SERVING_NOT_CURRENT)}
    assert keys == {
        "SERVING_NOT_CURRENT:ktb_10y_daily",
        "SERVING_NOT_CURRENT:call_rate_daily",
        "SERVING_NOT_CURRENT:bank_loan_avg_monthly",
        "SERVING_NOT_CURRENT:dart:00113058 2024Q3",
        "SERVING_NOT_CURRENT:dart:00126256 2025Q1",
    }


def test_not_current_is_read_from_the_last_completed_run_only(tmp_path):
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    _complete(data_dir, NOW - HOUR, {**FRESH, "base_rate_daily": "degraded"})
    _complete(data_dir, NOW)
    assert not any(k.startswith(SERVING_NOT_CURRENT) for k in _keys(assess(data_dir, NOW)))


def test_not_current_says_since_which_run_and_names_the_block_code(tmp_path):
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    _complete(data_dir, NOW - 3 * HOUR)
    _complete(data_dir, NOW - 2 * HOUR, {**FRESH, "ktb_3y_daily": "blocked:INFO-100"})
    _complete(data_dir, NOW - HOUR, {**FRESH, "ktb_3y_daily": "blocked:INFO-100"})

    alert = _alert(assess(data_dir, NOW), "SERVING_NOT_CURRENT:ktb_3y_daily")
    assert alert.since == NOW - 2 * HOUR
    assert "INFO-100" in alert.summary
    assert "uv run fingate-run" in alert.action


def test_without_a_completed_run_not_current_is_skipped_rather_than_judged_empty(tmp_path):
    """마지막 완료 실행이 없으면 최신인지 아닌지를 읽을 곳이 없다. 본 적이 없는 것이지
    전부 최신이라는 뜻이 아니다. 판단 불가까지 낼 필요는 없다. RUN_MISSED 가 이미 말한다."""
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)

    assessment = assess(data_dir, NOW)
    assert SERVING_NOT_CURRENT in assessment.skipped_kinds
    assert assessment.unknown == ()
    assert _keys(assessment) == {"RUN_MISSED:pipeline"}

    _complete(data_dir, NOW)
    assert SERVING_NOT_CURRENT not in assess(data_dir, NOW).skipped_kinds


# --- PENDING_APPROVAL ---


def _finding(series_id: str) -> QualityFinding:
    return QualityFinding(series_id, "JUMP_EXCEEDED", "2.0 exceeds 0.75", NOW.date())


def test_pending_approvals_are_grouped_per_series_and_point_at_the_newest(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir)
    ledger = ExceptionLedger(data_dir / "audit.jsonl")
    ttl = dt.timedelta(days=2)
    ledger.stage("base_rate_daily", [_finding("base_rate_daily")], "req-1", NOW - 3 * HOUR, ttl)
    newest = ledger.stage(
        "base_rate_daily", [_finding("base_rate_daily")], "req-2", NOW - HOUR, ttl
    )
    other = ledger.stage("dart:00113058", [_finding("dart:00113058")], "req-3", NOW - HOUR, ttl)

    assessment = assess(data_dir, NOW)
    pending = {k for k in _keys(assessment) if k.startswith(PENDING_APPROVAL)}
    assert pending == {"PENDING_APPROVAL:base_rate_daily", "PENDING_APPROVAL:dart:00113058"}

    alert = _alert(assessment, "PENDING_APPROVAL:base_rate_daily")
    assert alert.since == NOW - 3 * HOUR
    assert "2건" in alert.summary
    audit = data_dir / "audit.jsonl"
    assert f"uv run fingate-gate --audit {audit} show {newest.exception_id}" in alert.action
    assert other.exception_id in _alert(assessment, "PENDING_APPROVAL:dart:00113058").action


def test_decided_and_expired_exceptions_are_not_pending(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir)
    ledger = ExceptionLedger(data_dir / "audit.jsonl")
    approved = ledger.stage(
        "ktb_3y_daily", [_finding("ktb_3y_daily")], "req-1", NOW - HOUR, dt.timedelta(days=2)
    )
    ledger.approve(approved.exception_id, "mason", "금통위 인상 확인", NOW)
    ledger.stage("ktb_10y_daily", [_finding("ktb_10y_daily")], "req-2", NOW - 3 * HOUR, HOUR)

    assert not any(k.startswith(PENDING_APPROVAL) for k in _keys(assess(data_dir, NOW)))


def test_the_default_data_directory_gives_the_plain_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _fresh_warehouse(tmp_path / "data")
    ledger = ExceptionLedger(tmp_path / "data" / "audit.jsonl")
    staged = ledger.stage(
        "base_rate_daily", [_finding("base_rate_daily")], "req-1", NOW, dt.timedelta(days=2)
    )

    assessment = assess(Path("data"), NOW)
    assert _alert(assessment, "RUN_MISSED:pipeline").action.endswith("uv run fingate-run")
    assert _alert(assessment, "PENDING_APPROVAL:base_rate_daily").action.endswith(
        f"uv run fingate-gate show {staged.exception_id}"
    )


def test_a_blocked_series_points_at_its_pending_exception_when_there_is_one(tmp_path):
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    _complete(data_dir, NOW, {**FRESH, "base_rate_daily": "degraded"})
    staged = ExceptionLedger(data_dir / "audit.jsonl").stage(
        "base_rate_daily", [_finding("base_rate_daily")], "req-1", NOW, dt.timedelta(days=2)
    )

    with_pending = _alert(assess(data_dir, NOW), "SERVING_NOT_CURRENT:base_rate_daily")
    assert f"show {staged.exception_id}" in with_pending.action

    after_expiry = _alert(
        assess(data_dir, NOW + dt.timedelta(days=3)), "SERVING_NOT_CURRENT:base_rate_daily"
    )
    assert staged.exception_id not in after_expiry.action
    assert "uv run fingate-run" in after_expiry.action


def test_a_blocked_series_does_not_claim_nothing_is_pending_when_the_ledger_is_unreadable(tmp_path):
    """대장을 못 읽은 것과 대기 건이 없는 것은 다르다. 없다고 말하고 재실행을 권하면,
    그 재실행은 같은 깨진 대장에서 죽는다."""
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    _complete(data_dir, NOW, {**FRESH, "base_rate_daily": "degraded"})
    ledger = ExceptionLedger(data_dir / "audit.jsonl")
    ledger.stage("base_rate_daily", [_finding("base_rate_daily")], "req-1", NOW, 2 * DAY)
    with (data_dir / "audit.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"action": "staged", "exception_id": "tor')

    assessment = assess(data_dir, NOW + HOUR)
    assert any("대장" in reason for reason in assessment.unknown)
    action = _alert(assessment, "SERVING_NOT_CURRENT:base_rate_daily").action
    assert "유효한 승인 대기 건이 없다" not in action
    assert "fingate-run" not in action
    assert "승인 대장을 읽을 수 없어" in action
    assert str(data_dir / "audit.jsonl") in action


def test_a_series_that_is_already_approved_is_told_to_rerun_not_to_decide_again(tmp_path):
    """실행마다 대기 건이 새로 오르므로, 하나를 승인해도 앞선 대기 건이 남는다.

    방금 승인한 운영자에게 그 계열의 다른 건을 다시 결정하라고 하면 틀린 안내다.
    승인된 값은 다음 실행에서 나간다.
    """
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    _complete(data_dir, NOW, {**FRESH, "ktb_3y_daily": "degraded"})
    ledger = ExceptionLedger(data_dir / "audit.jsonl")
    older = ledger.stage("ktb_3y_daily", [_finding("ktb_3y_daily")], "req-1", NOW - DAY, 2 * DAY)
    newest = ledger.stage("ktb_3y_daily", [_finding("ktb_3y_daily")], "req-2", NOW, 2 * DAY)
    ledger.approve(newest.exception_id, "mason", "금통위 인상 확인", NOW + HOUR)
    assert ledger.is_cleared("ktb_3y_daily", NOW + 2 * HOUR)

    action = _alert(assess(data_dir, NOW + 2 * HOUR), "SERVING_NOT_CURRENT:ktb_3y_daily").action
    assert older.exception_id not in action
    assert "유효한 승인이 있다" in action
    assert "uv run fingate-run" in action

    # 승인이 만료되면 다시 결정할 것이 생긴다. 남은 대기 건이 없으면 재실행이다.
    expired = _alert(assess(data_dir, NOW + 3 * DAY), "SERVING_NOT_CURRENT:ktb_3y_daily").action
    assert "유효한 승인 대기 건이 없다" in expired


def test_a_blocked_quarter_points_at_the_exception_staged_for_that_quarter(tmp_path):
    """재무는 한 회사의 네 분기가 같은 계열, 같은 시각으로 대장에 오른다.

    가장 최근 건을 고르면 네 분기가 전부 같은 건을 가리킨다. 3분기를 보라고 하면서
    1분기의 근거를 보여 주면, 그 승인 하나로 회사 전체가 풀린다.
    """
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    series_id = "dart:00113058"
    quarter_ends = {1: dt.date(2025, 3, 31), 2: dt.date(2025, 6, 30), 3: dt.date(2025, 9, 30)}
    ledger = ExceptionLedger(data_dir / "audit.jsonl")
    staged = {
        quarter: ledger.stage(
            series_id,
            [QualityFinding(series_id, "BALANCE_SHEET_BROKEN", "100 != 60 + 30", period)],
            f"req-{quarter}",
            NOW,
            2 * DAY,
        )
        for quarter, period in quarter_ends.items()
    }
    blocked = {f"{series_id} 2025Q{quarter}": "blocked:quality" for quarter in (1, 2, 3, 4)}
    _complete(data_dir, NOW, {**FRESH, **blocked})

    assessment = assess(data_dir, NOW + HOUR)
    for quarter, entry in staged.items():
        action = _alert(assessment, f"SERVING_NOT_CURRENT:{series_id} 2025Q{quarter}").action
        assert action.endswith(f"show {entry.exception_id}"), quarter
    # 그 분기의 건을 찾지 못하면 그 회사의 가장 최근 건이라도 가리킨다.
    fallback = _alert(assessment, f"SERVING_NOT_CURRENT:{series_id} 2025Q4").action
    assert any(fallback.endswith(f"show {entry.exception_id}") for entry in staged.values())


def test_reading_the_ledger_does_not_create_it(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir)
    assess(data_dir, NOW)
    assert not (data_dir / "audit.jsonl").exists()


# --- SERVING_STALE ---


def test_staleness_uses_the_same_sla_as_the_quality_contract(tmp_path):
    """기준이 두 곳에 있으면 어긋난다. SeriesSpec 의 freshness_sla_days 를 그대로 쓴다."""
    data_dir = tmp_path / "data"
    daily = series_by_id("base_rate_daily")
    monthly = series_by_id("bank_loan_avg_monthly")
    latest = {spec.series_id: NOW.date() - dt.timedelta(days=1) for spec in SERIES}
    latest[daily.series_id] = NOW.date() - dt.timedelta(days=daily.freshness_sla_days + 1)
    latest[monthly.series_id] = NOW.date() - dt.timedelta(days=monthly.freshness_sla_days)
    _load(data_dir, latest)
    _complete(data_dir, NOW)

    assessment = assess(data_dir, NOW)
    assert _keys(assessment) == {"SERVING_STALE:base_rate_daily"}
    alert = _alert(assessment, "SERVING_STALE:base_rate_daily")
    assert str(latest[daily.series_id]) in alert.summary
    assert "6일" in alert.summary and "5일" in alert.summary
    # SLA 를 넘긴 날이 문제의 시작이다.
    assert alert.since == NOW.replace(hour=0)
    assert "uv run fingate-run" in alert.action


def test_one_instant_gives_one_verdict_whatever_offset_it_is_written_in(tmp_path):
    """같은 순간을 UTC 로 적든 KST 로 적든 판정은 같아야 한다.

    적힌 시간대의 날짜로 경과일을 세면, 자정 근처에서 한쪽은 SLA 안이고 다른 쪽은 밖이다.
    한 표기에서 알린 조건이 다른 표기에서는 해소로 적힌다.
    """
    data_dir = tmp_path / "data"
    _load(data_dir, {spec.series_id: dt.date(2026, 12, 18) for spec in SERIES})
    _complete(data_dir, NOW)
    utc = dt.datetime(2026, 12, 23, 23, 59, tzinfo=dt.UTC)
    kst = utc.astimezone(dt.timezone(dt.timedelta(hours=9)))
    assert utc == kst and utc.date() != kst.date()

    in_utc = assess(data_dir, utc, max_run_age=30 * DAY)
    in_kst = assess(data_dir, kst, max_run_age=30 * DAY)
    assert in_utc.alerts == in_kst.alerts == ()

    # SLA 를 넘긴 뒤에는 언제부터인지도 같은 순간으로 적힌다.
    later = [assess(data_dir, at + DAY, max_run_age=30 * DAY) for at in (utc, kst)]
    assert later[0].alerts == later[1].alerts
    stale = _alert(later[0], "SERVING_STALE:base_rate_daily")
    assert stale.since == dt.datetime(2026, 12, 24, tzinfo=dt.UTC)


def test_a_series_missing_from_the_warehouse_is_stale(tmp_path):
    """모아서 없는 것도 신호다. 한 번도 적재되지 않은 계열을 조용히 넘기지 않는다."""
    data_dir = tmp_path / "data"
    _load(data_dir, {"base_rate_daily": NOW.date()})
    _complete(data_dir, NOW)

    stale = {k for k in _keys(assess(data_dir, NOW)) if k.startswith(SERVING_STALE)}
    assert stale == {f"SERVING_STALE:{spec.series_id}" for spec in SERIES[1:]}


# --- 판단 불가 ---


def _tree(root) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def test_a_missing_data_directory_is_unknown_and_is_not_created(tmp_path):
    before = _tree(tmp_path)
    assessment = assess(tmp_path / "data", NOW)
    assert assessment.alerts == ()
    assert len(assessment.unknown) == 1
    assert assessment.skipped_kinds == frozenset(KINDS)
    assert _tree(tmp_path) == before


def test_a_missing_warehouse_is_unknown_and_is_not_created(tmp_path):
    """DuckDB 는 없는 경로를 조용히 만든다(T-12). 만들어지면 빈 창고가 판정에 쓰인다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _complete(data_dir, NOW)
    before = _tree(tmp_path)

    assessment = assess(data_dir, NOW)
    assert any("창고" in reason for reason in assessment.unknown)
    assert SERVING_STALE in assessment.skipped_kinds
    assert not any(k.startswith(SERVING_STALE) for k in _keys(assessment))
    assert _tree(tmp_path) == before


def test_what_the_journal_can_answer_is_still_answered_without_a_warehouse(tmp_path):
    """첫 실행이 자격 증명 누락으로 죽으면 창고가 없다. 그래도 죽었다는 사실은 일지에 있다."""
    data_dir = tmp_path / "data"
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.fail(journal.start(NOW), NOW, "SystemExit")

    assessment = assess(data_dir, NOW + MINUTE)
    assert assessment.unknown
    assert "RUN_FAILED:pipeline" in _keys(assessment)


def test_a_file_that_is_not_a_warehouse_is_unknown_and_left_untouched(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _complete(data_dir, NOW)
    junk = b"this is not a database" * 64
    (data_dir / "fingate.duckdb").write_bytes(junk)

    assessment = assess(data_dir, NOW)
    assert any("창고" in reason for reason in assessment.unknown)
    assert SERVING_STALE in assessment.skipped_kinds
    assert (data_dir / "fingate.duckdb").read_bytes() == junk


def test_a_database_without_the_warehouse_schema_is_unknown(tmp_path):
    """DuckDB 가 조용히 만든 빈 파일(T-12)은 열리기는 한다. 조회에서야 실패한다.

    여는 데 실패한 것만 받으면 이 파일에서 감시가 죽는다.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _complete(data_dir, NOW)
    duckdb.connect(str(data_dir / "fingate.duckdb")).close()

    assessment = assess(data_dir, NOW)
    assert assessment.unknown == ("창고를 열 수 없다 (CatalogException)",)
    assert assessment.skipped_kinds == frozenset({SERVING_STALE})
    assert assessment.alerts == ()


def test_the_reason_a_warehouse_cannot_be_opened_is_the_error_type_and_nothing_else(tmp_path):
    """DuckDB 는 오류 메시지에 경로, 사용자 이름, 프로세스 번호를 싣는다. 판단 불가의
    이유는 웹훅으로도 나가므로 메시지를 옮기지 않는다."""
    junk = tmp_path / "junk" / "data"
    junk.mkdir(parents=True)
    _complete(junk, NOW)
    (junk / "fingate.duckdb").write_bytes(b"this is not a database" * 64)
    assert assess(junk, NOW).unknown == ("창고를 열 수 없다 (IOException)",)

    held = tmp_path / "held" / "data"
    _healthy(held, NOW)
    with Warehouse(held / "fingate.duckdb"):
        assert assess(held, NOW + MINUTE).unknown == ("창고를 열 수 없다 (ConnectionException)",)


def test_a_truncated_journal_is_never_a_run_in_progress(tmp_path):
    """잘린 마지막 줄은 죽은 실행이다. 방금 시작했다는 이유로 진행 중으로 보면, 완료
    기록이 없다는 사실과 창고를 못 연다는 사실을 "실행 중이라 그렇다"로 넘긴다."""
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    RunJournal(data_dir / "runs.jsonl").start(NOW)
    with (data_dir / "runs.jsonl").open("ab") as handle:
        handle.write(b'{"event": "completed", "run_id": "r-torn", "a')

    assessment = assess(data_dir, NOW + MINUTE)
    assert _keys(assessment) == {"RUN_FAILED:pipeline", "RUN_MISSED:pipeline"}

    with Warehouse(data_dir / "fingate.duckdb"):
        locked = assess(data_dir, NOW + MINUTE)
    assert locked.notes == ()
    assert locked.unknown == ("창고를 열 수 없다 (ConnectionException)",)


def test_a_warehouse_locked_by_a_run_in_progress_skips_staleness_only(tmp_path):
    """실행 중에는 창고가 잠겨 있다. 그것은 판단 불가가 아니라 잠깐 못 본 것이다."""
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW - 25 * HOUR)
    RunJournal(data_dir / "runs.jsonl").start(NOW)

    with Warehouse(data_dir / "fingate.duckdb"):
        assessment = assess(data_dir, NOW + MINUTE)

    assert assessment.unknown == ()
    assert assessment.skipped_kinds == frozenset({SERVING_STALE})
    assert not any(k.startswith(SERVING_STALE) for k in _keys(assessment))


def test_a_warehouse_that_cannot_be_opened_with_no_run_in_progress_is_unknown(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir, NOW)

    with Warehouse(data_dir / "fingate.duckdb"):
        assessment = assess(data_dir, NOW + MINUTE)

    assert any("창고" in reason for reason in assessment.unknown)
    assert assessment.skipped_kinds == frozenset({SERVING_STALE})


def test_an_unreadable_journal_is_unknown_and_skips_what_it_would_have_judged(tmp_path):
    """일지를 못 읽으면 실행이 돌았는지 죽었는지 모른다. 창고가 멀쩡해도 "이상 없음"이 아니다."""
    data_dir = tmp_path / "data"
    _fresh_warehouse(data_dir)
    (data_dir / "runs.jsonl").mkdir()  # 읽을 수 없다

    assessment = assess(data_dir, NOW)
    assert assessment.unknown == ("실행 일지를 읽을 수 없다 (IsADirectoryError)",)
    assert assessment.skipped_kinds == frozenset({RUN_FAILED, RUN_MISSED, SERVING_NOT_CURRENT})
    assert assessment.alerts == ()


def test_a_data_directory_that_cannot_be_searched_is_unknown_not_a_crash(tmp_path):
    """디렉터리는 있는데 감시의 사용자가 그 안을 볼 수 없다. 볼 수 없다고 말해야 한다.

    여기서 예외로 죽으면 종료 코드가 1 이 된다. 1 은 "조치가 필요한 조건이 있다"는
    뜻이지 "판단할 수 없다"가 아니다.
    """
    if os.geteuid() == 0:
        pytest.skip("root 는 권한 없는 디렉터리도 읽는다")
    data_dir = tmp_path / "data"
    _healthy(data_dir)
    data_dir.chmod(0o600)
    try:
        assessment = assess(data_dir, NOW)
    finally:
        data_dir.chmod(0o700)

    assert assessment.alerts == ()
    assert "창고를 열 수 없다 (PermissionError)" in assessment.unknown
    assert "실행 일지를 읽을 수 없다 (PermissionError)" in assessment.unknown
    assert SERVING_STALE in assessment.skipped_kinds


def test_an_unreadable_ledger_is_unknown_rather_than_no_pending_approvals(tmp_path):
    data_dir = tmp_path / "data"
    _healthy(data_dir)
    (data_dir / "audit.jsonl").write_text('{"action": "staged", "exce', encoding="utf-8")

    assessment = assess(data_dir, NOW)
    assert any("대장" in reason for reason in assessment.unknown)
    assert PENDING_APPROVAL in assessment.skipped_kinds


def test_judging_never_writes_to_the_data_directory(tmp_path):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    before = {path: path.stat().st_mtime_ns for path in data_dir.rglob("*")}
    assess(data_dir, NOW + dt.timedelta(days=40))
    assert {path: path.stat().st_mtime_ns for path in data_dir.rglob("*")} == before


def test_alerts_come_in_a_stable_order(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    Warehouse(data_dir / "fingate.duckdb").close()
    kinds = [alert.kind for alert in assess(data_dir, NOW).alerts]
    assert kinds == [RUN_MISSED] + [SERVING_STALE] * len(SERIES)
    assert KINDS.index(RUN_FAILED) < KINDS.index(RUN_MISSED) < KINDS.index(SERVING_STALE)
