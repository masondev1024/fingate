"""파이프라인 실행 테스트.

실행은 일지로 감싸여 있어야 한다. 파이프라인이 죽으면 스스로 알릴 수 없으므로,
죽었다는 사실은 파일에 남은 시작 기록과 끝난 기록으로만 알 수 있다.

두 소스의 응답 계약 차단은 건수가 아니라 어느 것이 막혔는지로 남아야 한다.
건수만 있으면 운영자는 무엇을 봐야 할지 모른다.
"""

import contextlib
import datetime as dt
import json

import pytest

from fingate import pipeline
from fingate.collect.pacing import Pacer
from fingate.gate.ledger import ExceptionLedger, ExceptionStatus
from fingate.pipeline import main
from fingate.settings import ALERT_WEBHOOK, HEARTBEAT_URL
from fingate.warehouse.store import Warehouse
from fingate.watch.journal import RunJournal, RunOutcome
from tests.support import (
    DART_INVALID_KEY,
    DART_NO_DATA,
    DART_OK,
    ECOS_INVALID_KEY,
    always,
    healthy_ecos,
    reader_in_another_process,
    run_pipeline,
    write_env,
)

NOW = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)
SECRET = "SENTINEL-ecos-key-9f3a"


@pytest.fixture(autouse=True)
def _no_ambient_settings(monkeypatch):
    for name in ("ECOS_API_KEY", "DART_API_KEY", ALERT_WEBHOOK, HEARTBEAT_URL):
        monkeypatch.delenv(name, raising=False)


def _runs(data_dir):
    return RunJournal(data_dir / "runs.jsonl").runs()


def test_error_payloads_returned_with_http_200_are_recorded_as_blocked_with_their_codes(tmp_path):
    """ECOS INFO-100 과 DART 010 은 둘 다 HTTP 200 으로 온다. 어느 것이 왜 막혔는지 남아야 한다."""
    data_dir = tmp_path / "data"
    summary = run_pipeline(
        data_dir,
        NOW,
        ecos=always(ECOS_INVALID_KEY),
        dart=always(DART_INVALID_KEY),
        years=(2024, 2025),
    )

    ecos_states = {k: v for k, v in summary.serving_states.items() if not k.startswith("dart:")}
    dart_states = {k: v for k, v in summary.serving_states.items() if k.startswith("dart:")}
    assert len(ecos_states) == 6
    assert set(ecos_states.values()) == {"blocked:INFO-100"}
    # 5사 x 2년 x 4분기. 건수만 세던 때에는 이 40건이 어느 회사 어느 분기인지 남지 않았다.
    assert len(dart_states) == 40
    assert set(dart_states.values()) == {"blocked:010"}
    assert dart_states["dart:00113058 2024Q3"] == "blocked:010"
    assert summary.blocked_requests == 46
    assert summary.rate_rows == 0
    assert summary.financial_rows == 0

    (recorded,) = _runs(data_dir)
    assert recorded.outcome is RunOutcome.COMPLETED
    assert recorded.serving_states == summary.serving_states
    assert recorded.summary["blocked_requests"] == 46


def test_filings_declared_absent_are_not_requested_or_reported_as_blocked(tmp_path):
    """5사 모두 2023년 1분기·반기 보고서에는 013 을 돌려준다. 매번 물으면 정상 실행에도
    차단 10건이 남고, 운영자는 그것을 막힌 공시와 구분할 수 없다."""
    asked: list[str] = []

    def dart(url: str) -> bytes:
        asked.append(url)
        return DART_OK

    summary = run_pipeline(tmp_path / "data", NOW, dart=dart, years=(2023,))

    # 5사 x 2개 보고서(3분기, 사업). 1분기와 반기는 묻지 않는다.
    assert len(asked) == 10
    assert not any("reprt_code=11013" in url or "reprt_code=11012" in url for url in asked)
    assert summary.blocked_requests == 0
    # 통과한 공시는 서빙 상태에 남지 않는다. 막힌 것으로 남은 재무 항목이 없어야 한다.
    assert not any(key.startswith("dart:") for key in summary.serving_states)
    assert summary.financial_rows == 40


def test_no_data_for_a_filing_that_should_exist_is_still_blocked(tmp_path):
    """선언한 것만 건너뛴다. 있어야 할 공시가 013 이면 전과 같이 막힌 것으로 남는다."""
    summary = run_pipeline(tmp_path / "data", NOW, dart=always(DART_NO_DATA), years=(2023, 2024))

    dart_states = {k: v for k, v in summary.serving_states.items() if k.startswith("dart:")}
    # 2023년은 3분기와 사업보고서(5사 x 2), 2024년은 전부(5사 x 4).
    assert len(dart_states) == 30
    assert set(dart_states.values()) == {"blocked:013"}
    assert dart_states["dart:00113058 2024Q1"] == "blocked:013"
    assert "dart:00113058 2023Q1" not in dart_states
    assert summary.blocked_requests == 30


def test_a_completed_run_is_journaled_with_its_summary_and_serving_states(tmp_path):
    data_dir = tmp_path / "data"
    summary = run_pipeline(data_dir, NOW, years=(2025,))

    (recorded,) = _runs(data_dir)
    assert recorded.outcome is RunOutcome.COMPLETED
    assert recorded.started_at == NOW
    assert recorded.ended_at == NOW
    assert set(summary.serving_states.values()) == {"fresh"}
    assert recorded.serving_states == summary.serving_states
    assert recorded.summary == {
        "rate_rows": summary.rate_rows,
        "financial_rows": summary.financial_rows,
        "unmapped_rows": 0,
        "blocked_requests": 0,
        "blocked_financials": 0,
        "staged_exceptions": 0,
    }
    assert summary.rate_rows == 18
    assert summary.financial_rows == 80


def test_a_run_keeps_loading_what_it_loaded_before_the_journal_existed(tmp_path):
    """일지로 감싼 뒤에도 실행의 결과물은 그대로여야 한다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW, years=(2025,))
    with Warehouse(data_dir / "fingate.duckdb", read_only=True) as warehouse:
        assert warehouse.count("bronze_rate_observation") == 18
        assert warehouse.count("bronze_financial_indicator") == 80
        assert len(warehouse.serving_rows()) == 20


def test_missing_credentials_are_journaled_as_a_failed_run_and_still_exit(tmp_path):
    """SystemExit 은 Exception 이 아니다. 그래도 죽은 실행으로 남아야 한다."""
    data_dir = tmp_path / "data"
    with pytest.raises(SystemExit, match="missing credentials"):
        run_pipeline(data_dir, NOW, env_path=write_env(tmp_path / "empty.env", ""))

    (recorded,) = _runs(data_dir)
    assert recorded.outcome is RunOutcome.FAILED
    assert recorded.error_type == "SystemExit"


def test_an_exception_is_journaled_by_type_name_only_and_reraised(tmp_path):
    """예외 메시지에는 URL 이, URL 에는 인증키가 들어간다. 타입 이름만 남긴다."""
    data_dir = tmp_path / "data"

    def broken(url: str) -> bytes:
        raise ConnectionResetError(f"connection reset while fetching {url}")

    env_path = write_env(tmp_path / "keys.env", f"ECOS_API_KEY={SECRET}\nDART_API_KEY={SECRET}\n")
    with pytest.raises(ConnectionResetError):
        run_pipeline(data_dir, NOW, ecos=broken, env_path=env_path)

    (recorded,) = _runs(data_dir)
    assert recorded.outcome is RunOutcome.FAILED
    assert recorded.error_type == "ConnectionResetError"
    assert SECRET not in (data_dir / "runs.jsonl").read_text(encoding="utf-8")


def test_an_interrupted_run_is_journaled_as_failed_and_the_interrupt_propagates(tmp_path):
    data_dir = tmp_path / "data"

    def interrupted(url: str) -> bytes:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_pipeline(data_dir, NOW, ecos=interrupted)

    (recorded,) = _runs(data_dir)
    assert recorded.outcome is RunOutcome.FAILED
    assert recorded.error_type == "KeyboardInterrupt"


def test_a_journal_that_cannot_record_the_failure_does_not_mask_the_original_error(
    tmp_path, monkeypatch
):
    """실패를 적다가 난 오류가 올라오면 운영자는 일지 오류만 보고, 실행이 왜 죽었는지는
    보지 못한다. 시작 기록만 남은 실행은 감시가 30분 뒤 실패로 본다."""

    def unwritable(self, run_id, now, error_type):
        raise PermissionError("runs.jsonl")

    monkeypatch.setattr(RunJournal, "fail", unwritable)

    def reset(url: str) -> bytes:
        raise ConnectionResetError("peer reset")

    with pytest.raises(ConnectionResetError):
        run_pipeline(tmp_path / "data", NOW, ecos=reset)
    (recorded,) = _runs(tmp_path / "data")
    assert recorded.outcome is RunOutcome.RUNNING


def test_a_quality_violation_still_stages_an_exception_and_serves_last_known_good(tmp_path):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    later = NOW + dt.timedelta(days=1)
    summary = run_pipeline(
        data_dir, later, ecos=healthy_ecos(later.date(), jump=["base_rate_daily"])
    )

    assert summary.serving_states["base_rate_daily"] == "degraded"
    assert summary.staged_exceptions == 1
    (pending,) = ExceptionLedger(data_dir / "audit.jsonl").list(status=ExceptionStatus.PENDING)
    assert pending.series_id == "base_rate_daily"
    assert [run.outcome for run in _runs(data_dir)] == [RunOutcome.COMPLETED] * 2


def _fingate_run(tmp_path, capsys, *, ecos=None, dart=None, transport=None):
    """`fingate-run` 을 시각을 고정해 끝까지 돈다. 주입하는 것은 전송 계층뿐이다."""
    env_path = tmp_path / "pipeline.env"
    if not env_path.exists():
        write_env(env_path)
    code = main(
        [
            "--data-dir",
            str(tmp_path / "data"),
            "--env",
            str(env_path),
            "--years",
            "2025",
            "--now",
            NOW.isoformat(),
        ],
        ecos_fetch=ecos or healthy_ecos(NOW.date()),
        dart_fetch=dart or always(DART_OK),
        pacer=Pacer(0),
        **({"transport": transport} if transport else {}),
    )
    return code, capsys.readouterr()


def test_fingate_run_ends_with_the_operator_assessment_instead_of_a_one_line_hint(tmp_path, capsys):
    code, output = _fingate_run(
        tmp_path, capsys, ecos=always(ECOS_INVALID_KEY), dart=always(DART_INVALID_KEY)
    )

    assert code == 0
    assert "서빙 테이블 0행" in output.out
    assert "fingate.gate.cli list" not in output.out
    assert "SERVING_NOT_CURRENT base_rate_daily" in output.out
    # 요약 표에도 "blocked:INFO-100" 이 나온다. 판정이 한 말인지는 판정의 문장으로 본다.
    assert "무엇: 응답 계약에서 차단됐다. 원천이 코드 INFO-100 를 돌려줬다" in output.out
    assert "SERVING_NOT_CURRENT dart:00113058 2025Q1" in output.out
    assert "uv run fingate-run --data-dir" in output.out


def test_fingate_run_exit_code_stays_zero_when_bad_data_was_blocked(tmp_path, capsys):
    """틀린 값을 막은 실행은 성공한 실행이다. 조치가 필요하다는 사실은 출력과 알림으로 간다."""
    code, output = _fingate_run(
        tmp_path, capsys, ecos=healthy_ecos(NOW.date(), jump=["ktb_3y_daily"])
    )
    assert code == 0
    assert "승인 대기 생성       1건" in output.out
    assert "SERVING_NOT_CURRENT ktb_3y_daily" in output.out
    assert "PENDING_APPROVAL ktb_3y_daily" in output.out
    (pending,) = ExceptionLedger(tmp_path / "data" / "audit.jsonl").list()
    assert f"show {pending.exception_id}" in output.out


def test_fingate_run_on_a_healthy_run_reports_nothing_to_act_on(tmp_path, capsys):
    code, output = _fingate_run(tmp_path, capsys)
    assert code == 0
    assert "조치할 것이 없다" in output.out
    assert not (tmp_path / "data" / "alerts.jsonl").exists()


def test_fingate_run_sends_the_assessment_to_the_webhook_once(tmp_path, capsys):
    write_env(
        tmp_path / "pipeline.env",
        f"ECOS_API_KEY=a\nDART_API_KEY=b\n{ALERT_WEBHOOK}=http://127.0.0.1:9/hook\n"
        f"{HEARTBEAT_URL}=http://127.0.0.1:9/beat\n",
    )
    calls: list[tuple[str, bytes | None]] = []

    def transport(url: str, body: bytes | None, timeout: float) -> int:
        calls.append((url, body))
        return 200

    code, _ = _fingate_run(tmp_path, capsys, ecos=always(ECOS_INVALID_KEY), transport=transport)

    assert code == 0
    # 생존 신호는 감시의 것이다. 파이프라인이 대신 보내면 감시가 죽은 것을 가린다.
    assert [url for url, _ in calls] == ["http://127.0.0.1:9/hook"]
    assert "SERVING_NOT_CURRENT base_rate_daily" in json.loads(calls[0][1])["text"]


def test_an_assessment_that_crashes_does_not_change_the_fingate_run_exit_code(
    tmp_path, capsys, monkeypatch
):
    """끝에서 하는 판정이 어떻게 죽든 적재를 끝낸 실행은 성공으로 끝난다.

    전송 계층의 오류는 채널이 결과로 바꾸므로 여기까지 오지 않는다. 판정 자체가 예외를
    올리는 경우를 따로 본다. 예외 메시지는 옮기지 않는다. 주소가 실려 있을 수 있다.
    """

    def crash(*args, **kwargs):
        raise RuntimeError("http://127.0.0.1:9/hook/SENTINEL")

    monkeypatch.setattr(pipeline, "check", crash)
    code, output = _fingate_run(tmp_path, capsys)

    assert code == 0
    assert "운영자 판정을 끝내지 못했다 (RuntimeError)" in output.err
    assert "SENTINEL" not in output.out + output.err
    (recorded,) = _runs(tmp_path / "data")
    assert recorded.outcome is RunOutcome.COMPLETED


def test_fingate_run_derives_the_collection_window_from_now(tmp_path, capsys):
    """시각을 고정했으면 수집 구간의 끝도 그 시각에서 나온다. 여기만 실제 시계를 읽으면
    고정한 실행이 날마다 다른 구간을 묻는다."""
    requested: list[str] = []
    healthy = healthy_ecos(dt.date(2025, 3, 10))

    def recording(url: str) -> bytes:
        requested.append(url)
        return healthy(url)

    code = main(
        ["--data-dir", str(tmp_path / "data"), "--env", str(write_env(tmp_path / "p.env"))]
        + ["--years", "2025", "--now", "2025-03-10T09:00:00+00:00"],
        ecos_fetch=recording,
        dart_fetch=always(DART_OK),
        pacer=Pacer(0),
    )
    capsys.readouterr()

    assert code == 0
    assert len(requested) == 6
    daily = [url for url in requested if "/D/" in url]
    monthly = [url for url in requested if "/M/" in url]
    assert daily and all("/20230101/20250310/" in url for url in daily)
    assert monthly and all("/202301/202503/" in url for url in monthly)


def test_a_failing_alert_channel_does_not_fail_the_run(tmp_path, capsys):
    """알림이 파이프라인을 죽이면 안 된다. 실패는 표준오류로 드러난다."""
    write_env(
        tmp_path / "pipeline.env",
        f"ECOS_API_KEY=a\nDART_API_KEY=b\n{ALERT_WEBHOOK}=http://127.0.0.1:9/hook\n",
    )

    def transport(url: str, body: bytes | None, timeout: float) -> int:
        raise OSError("network is unreachable")

    code, output = _fingate_run(
        tmp_path, capsys, ecos=always(ECOS_INVALID_KEY), transport=transport
    )
    assert code == 0
    assert "알림 전달 실패" in output.err
    (recorded,) = _runs(tmp_path / "data")
    assert recorded.outcome is RunOutcome.COMPLETED


# --- 감시와 같은 순간에 시작한 실행 ---


def test_a_run_that_starts_while_the_watch_holds_the_warehouse_still_completes(tmp_path):
    """감시는 신선도를 읽는 동안 창고를 쥔다. DuckDB 는 그동안 쓰기 연결을 거부한다.

    스케줄러가 둘을 같은 순간에 띄웠다는 이유로 그날의 적재가 통째로 죽으면, 장애를
    알리려고 붙인 감시가 장애를 만든 것이다.
    """
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - DAY)

    with reader_in_another_process(data_dir / "fingate.duckdb", seconds=0.3):
        summary = run_pipeline(data_dir, NOW)

    assert summary.rate_rows == 18
    assert [run.outcome for run in _runs(data_dir)] == [RunOutcome.COMPLETED] * 2


def test_fingate_run_counts_serving_rows_while_the_watch_holds_the_warehouse(
    tmp_path, capsys, monkeypatch
):
    """적재가 끝난 뒤 서빙 행을 세는 것은 읽기다. 쓰기 잠금을 요구하면 감시가 읽는
    순간에 죽는다. 그러면 일지에는 완료로 남았는데 종료 코드는 실패이고, 끝에서 하는
    판정도 돌지 않는다."""
    data_dir = tmp_path / "data"
    real_run = pipeline.run

    with contextlib.ExitStack() as held:

        def run_then_the_watch_arrives(**kwargs):
            summary = real_run(**kwargs)
            held.enter_context(reader_in_another_process(data_dir / "fingate.duckdb", seconds=30))
            return summary

        monkeypatch.setattr(pipeline, "run", run_then_the_watch_arrives)
        code, output = _fingate_run(tmp_path, capsys)

    assert code == 0
    assert "서빙 테이블 20행" in output.out
    assert "운영자 판정" in output.out
