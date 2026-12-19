"""사전 등록한 조용한 실패 시나리오 S1~S10.

적재 오류를 운영자가 아니라 고객이 먼저 알아챈 데서 나온 요구다. 그래서 여기서 재는
것은 "막았는가"가 아니라 "막았다는 사실이 운영자에게 갔는가"다. 시나리오마다 운영자가
받는 것 세 가지를 본다. 웹훅으로 나간 메시지, 종료 코드, 표준오류.

시나리오는 구현 전에 `docs/specs/2026-12-19-operator-first-alerts.md` 3장에 고정했다.
테스트 하나가 시나리오 하나다. 구현을 보고 시나리오를 고치면 측정이 무의미해진다.

상태는 실제 파이프라인과 실제 일지·승인 대장·창고로 만든다. 바꿔 끼우는 것은 수집기와
웹훅의 전송 계층뿐이다. 합성 시나리오이며 운영 실적이 아니다.
"""

import datetime as dt
import gc
import json

import pytest

from fingate.collect.series import SERIES
from fingate.gate.ledger import ExceptionLedger, ExceptionStatus
from fingate.pipeline import INSURERS
from fingate.settings import ALERT_WEBHOOK
from fingate.warehouse.store import Warehouse
from fingate.watch.journal import RunJournal, RunOutcome
from fingate.watch.outbox import AlertOutbox
from fingate.watch.sinks import urlopen_transport
from tests.support import (
    DART_INVALID_KEY,
    ECOS_INVALID_KEY,
    always,
    healthy_ecos,
    run_pipeline,
    write_env,
)
from tests.watch.harness import BEAT, BOTH, HOOK, HOOK_ONLY, Watch

NOW = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)
HOUR = dt.timedelta(hours=1)
MINUTE = dt.timedelta(minutes=1)
DAILY = [spec.series_id for spec in SERIES if spec.cycle == "D"]
MONTHLY = [spec.series_id for spec in SERIES if spec.cycle != "D"]


def _open(data_dir) -> set[str]:
    """발신 기록을 재생해 얻은, 지금 열려 있는 조건."""
    return set(AlertOutbox(data_dir / "alerts.jsonl").open_alerts())


def _events(data_dir) -> list[dict]:
    lines = (data_dir / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _dies(expected: type[BaseException], data_dir, now, **kwargs) -> None:
    """실행이 도중에 죽는다.

    죽은 프로세스는 창고를 쥐고 있지 않다. 테스트는 같은 프로세스에서 이어서 감시를
    돌리므로, 예외가 붙들고 있던 창고 연결을 놓아 줘야 실제 상황과 같아진다.
    """
    with pytest.raises(expected):
        run_pipeline(data_dir, now, **kwargs)
    gc.collect()


def test_s1_a_pipeline_that_stops_running_raises_run_missed(tmp_path, capsys):
    """v0.6.1 에서는 신호가 없었다. 신선도 계약이 파이프라인 안에서만 평가됐기 때문이다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    assert Watch(tmp_path, capsys, NOW + 25 * HOUR, env=HOOK_ONLY).code == 0

    # 스케줄러가 멈췄다. 아무 일도 일어나지 않고 시간만 간다.
    stopped = Watch(tmp_path, capsys, NOW + 27 * HOUR, env=HOOK_ONLY)
    assert stopped.code == 1
    assert "RUN_MISSED pipeline [새 알림]" in stopped.text
    assert f"uv run fingate-run --data-dir {data_dir}" in stopped.text
    assert _open(data_dir) == {"RUN_MISSED:pipeline"}

    # 완료 기록이 아예 없는 경우. 창고만 있고 일지가 없다.
    never = tmp_path / "never" / "data"
    never.mkdir(parents=True)
    with Warehouse(never / "fingate.duckdb"):
        pass
    unrun = Watch(tmp_path, capsys, NOW, env=HOOK_ONLY, data_dir=never)
    assert unrun.code == 1
    assert "RUN_MISSED pipeline [새 알림]" in unrun.text
    assert "완료된 실행 기록이 없다" in unrun.text


def test_s2_a_run_that_dies_midway_raises_run_failed(tmp_path, capsys):
    """죽은 파이프라인은 스스로 알릴 수 없다. 일지에 남은 것을 감시가 읽는다."""
    yesterday = NOW - DAY

    # 자격 증명 누락. SystemExit 은 Exception 이 아니지만 죽은 실행이다.
    no_keys = tmp_path / "no_keys" / "data"
    run_pipeline(no_keys, yesterday)
    _dies(SystemExit, no_keys, NOW, env_path=write_env(tmp_path / "empty.env", ""))
    watch = Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY, data_dir=no_keys)
    assert watch.code == 1
    assert "RUN_FAILED pipeline [새 알림]" in watch.text
    assert "SystemExit" in watch.text
    assert _open(no_keys) == {"RUN_FAILED:pipeline"}

    # 수집 중 예외.
    def reset(url: str) -> bytes:
        raise ConnectionResetError("peer reset")

    crashed = tmp_path / "crashed" / "data"
    run_pipeline(crashed, yesterday)
    _dies(ConnectionResetError, crashed, NOW, ecos=reset)
    watch = Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY, data_dir=crashed)
    assert watch.code == 1
    assert "RUN_FAILED pipeline [새 알림]" in watch.text
    assert "ConnectionResetError" in watch.text
    assert f"uv run fingate-run --data-dir {crashed}" in watch.text

    # 프로세스 종료. 실패를 적을 주체가 없어서 시작 기록만 남는다.
    killed = tmp_path / "killed" / "data"
    run_pipeline(killed, yesterday)
    RunJournal(killed / "runs.jsonl").start(NOW)
    in_progress = Watch(tmp_path, capsys, NOW + 29 * MINUTE, env=HOOK_ONLY, data_dir=killed)
    assert in_progress.code == 0
    assert in_progress.calls == []
    watch = Watch(tmp_path, capsys, NOW + 31 * MINUTE, env=HOOK_ONLY, data_dir=killed)
    assert watch.code == 1
    assert "RUN_FAILED pipeline [새 알림]" in watch.text
    assert NOW.isoformat(timespec="minutes") in watch.text


def test_s3_series_blocked_by_the_response_contract_raise_serving_not_current(tmp_path, capsys):
    """두 API 모두 오류를 HTTP 200 으로 돌려준다. 실행은 성공으로 끝나고 값만 비어 있다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - DAY)
    summary = run_pipeline(
        data_dir,
        NOW,
        ecos=always(ECOS_INVALID_KEY),
        dart=always(DART_INVALID_KEY),
        years=(2025,),
    )
    (_, last) = RunJournal(data_dir / "runs.jsonl").runs()
    assert last.outcome is RunOutcome.COMPLETED
    assert summary.blocked_requests == 26

    watch = Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY)
    assert watch.code == 1
    assert watch.urls == [HOOK]
    assert "SERVING_NOT_CURRENT base_rate_daily [새 알림]" in watch.text
    assert "코드 INFO-100" in watch.text
    # v0.6.1 은 DART 차단을 건수로만 셌다. 어느 회사 어느 분기인지 나와야 한다.
    assert "SERVING_NOT_CURRENT dart:00113058 2025Q1 [새 알림]" in watch.text
    assert "코드 010" in watch.text
    assert _open(data_dir) == {
        *(f"SERVING_NOT_CURRENT:{spec.series_id}" for spec in SERIES),
        *(
            f"SERVING_NOT_CURRENT:dart:{corp_code} 2025Q{quarter}"
            for corp_code in INSURERS
            for quarter in (1, 2, 3, 4)
        ),
    }


def test_s4_serving_the_last_good_value_raises_not_current_and_pending_approval(tmp_path, capsys):
    """직전 정상값이 나가는 동안 고객 화면은 멀쩡해 보인다. 그래서 운영자가 먼저 알아야 한다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - DAY)
    summary = run_pipeline(data_dir, NOW, ecos=healthy_ecos(NOW.date(), jump=["ktb_3y_daily"]))
    assert summary.serving_states["ktb_3y_daily"] == "degraded"
    (pending,) = ExceptionLedger(data_dir / "audit.jsonl").list(status=ExceptionStatus.PENDING)

    watch = Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY)
    assert watch.code == 1
    assert "SERVING_NOT_CURRENT ktb_3y_daily [새 알림]" in watch.text
    assert "PENDING_APPROVAL ktb_3y_daily [새 알림]" in watch.text
    assert "JUMP_EXCEEDED" in watch.text
    # 받은 사람이 다른 화면을 열지 않고 다음 명령을 알 수 있어야 한다.
    show = f"uv run fingate-gate --audit {data_dir / 'audit.jsonl'} show {pending.exception_id}"
    assert watch.text.count(show) == 2
    assert _open(data_dir) == {"SERVING_NOT_CURRENT:ktb_3y_daily", "PENDING_APPROVAL:ktb_3y_daily"}


def test_s5_a_stalled_warehouse_past_its_sla_raises_serving_stale(tmp_path, capsys):
    """파이프라인이 돌지 않으면 파이프라인 안의 신선도 계약은 평가되지 않는다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)  # 일별 계열의 최신 관측은 전날이다
    latest = NOW.date() - DAY

    # 일별 SLA 는 5일이다. 5일째까지는 신선하고 6일째부터 넘는다.
    within = Watch(tmp_path, capsys, NOW + 4 * DAY, env=HOOK_ONLY)
    assert "SERVING_STALE" not in within.text
    assert _open(data_dir) == {"RUN_MISSED:pipeline"}

    stale = Watch(tmp_path, capsys, NOW + 5 * DAY, env=HOOK_ONLY)
    assert stale.code == 1
    for series_id in DAILY:
        assert f"SERVING_STALE {series_id} [새 알림]" in stale.text
    assert f"최신 관측이 {latest.isoformat()} 이다. 6일 지났고 SLA 는 5일이다" in stale.text
    # 월별 계열의 SLA 는 95일이다. 기준이 계열마다 다르다는 것을 한 기준으로 뭉개지 않는다.
    for series_id in MONTHLY:
        assert f"SERVING_STALE {series_id}" not in stale.text
    assert _open(data_dir) == {"RUN_MISSED:pipeline", *(f"SERVING_STALE:{s}" for s in DAILY)}


def test_s6_a_failing_alert_channel_is_recorded_shown_and_retried(tmp_path, capsys):
    """알림이 조용히 사라지면 감시가 없는 것과 같다. 실패는 세 곳에 남는다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - HOUR)
    _dies(SystemExit, data_dir, NOW, env_path=write_env(tmp_path / "empty.env", ""))
    key = "RUN_FAILED:pipeline"

    failures = [
        (404, "HTTP 404"),
        (503, "HTTP 503"),
        (TimeoutError("timed out"), "timeout"),
    ]
    for step, (answer, detail) in enumerate(failures, start=1):
        at = NOW + step * 30 * MINUTE
        watch = Watch(tmp_path, capsys, at, env=BOTH, status={HOOK: answer, BEAT: 200})
        # 표준오류와 종료 코드로 드러난다.
        assert watch.code == 1
        assert f"알림 전달 실패: webhook ({detail})" in watch.err
        # 매번 다시 보낸다. 재알림 간격을 기다리지 않는다.
        assert watch.urls == [HOOK]
        # 발신 기록에 남는다.
        recorded = _events(data_dir)[-1]
        assert recorded["key"] == key
        assert recorded["reason"] == ("new" if step == 1 else "retry")
        assert {"sink": "webhook", "ok": False, "detail": detail} in recorded["deliveries"]
        assert AlertOutbox(data_dir / "alerts.jsonl").open_alerts()[key].last_delivered is False

    # 채널이 돌아오면 그때 전달되고, 그 뒤로는 반복하지 않는다.
    recovered = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=BOTH)
    assert recovered.urls == [HOOK, BEAT]
    assert "RUN_FAILED pipeline [재전송, 직전 전달 실패]" in recovered.text
    assert recovered.err == ""
    assert Watch(tmp_path, capsys, NOW + 3 * HOUR, env=BOTH).urls == [BEAT]


def test_s6_against_a_real_local_http_server(tmp_path, capsys, local_server):
    """주입한 전송 계층은 분기만 확인한다. 실제 HTTP 왕복은 여기서 확인한다.

    확인하는 범위는 127.0.0.1 의 서버까지다. 실제 알림 채널로는 검증하지 않았다.
    """
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - HOUR)
    _dies(SystemExit, data_dir, NOW, env_path=write_env(tmp_path / "empty.env", ""))
    key = "RUN_FAILED:pipeline"

    def impatient(url: str, body: bytes | None, timeout: float) -> int:
        # 기본 타임아웃 5초를 테스트마다 기다리지 않는다. 나머지는 실제 전송 계층이다.
        return urlopen_transport(url, body, 0.3)

    def check(path: str, minutes: int) -> Watch:
        env = f"{ALERT_WEBHOOK}={local_server.url(path)}\n"
        return Watch(tmp_path, capsys, NOW + minutes * MINUTE, env=env, transport=impatient)

    def last_delivery() -> dict:
        (webhook,) = [d for d in _events(data_dir)[-1]["deliveries"] if d["sink"] == "webhook"]
        return webhook

    # 5xx 는 실패로 기록된다.
    failed = check("/status/500/hook", 30)
    assert failed.code == 1
    assert "알림 전달 실패: webhook (HTTP 500)" in failed.err
    assert last_delivery() == {"sink": "webhook", "ok": False, "detail": "HTTP 500"}

    # 답하지 않는 서버는 타임아웃에 걸린다. 감시가 매달려 있지 않는다.
    hung = check("/hang/hook", 60)
    assert hung.code == 1
    assert "알림 전달 실패: webhook (timeout)" in hung.err
    assert last_delivery() == {"sink": "webhook", "ok": False, "detail": "timeout"}

    # 2xx 는 전달이다. 서버가 실제로 받은 본문을 본다.
    delivered = check("/status/200/hook", 90)
    assert delivered.err == ""
    assert last_delivery() == {"sink": "webhook", "ok": True, "detail": "HTTP 200"}
    method, path, body = local_server.received[-1]
    assert (method, path) == ("POST", "/status/200/hook")
    assert "RUN_FAILED pipeline [재전송, 직전 전달 실패]" in json.loads(body)["text"]
    assert AlertOutbox(data_dir / "alerts.jsonl").open_alerts()[key].last_delivered is True

    # 전달된 뒤에는 다시 보내지 않는다.
    assert check("/status/200/hook", 120).calls == []
    assert len(local_server.received) == 3


def test_s7_a_watch_that_cannot_judge_does_not_report_all_clear(tmp_path, capsys):
    """모으지 못한 것과 모아서 없는 것은 다르다. 볼 수 없으면 볼 수 없다고 말한다."""
    # 데이터 디렉터리가 없다.
    missing = tmp_path / "missing" / "data"
    watch = Watch(tmp_path, capsys, NOW, env=BOTH, data_dir=missing)
    assert watch.code == 2
    assert "판단 불가" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert watch.calls == []  # 생존 신호도 보내지 않는다
    assert not missing.parent.exists()  # 만들면 다음 점검부터 "이상 없음"으로 읽힌다

    # 일지는 정상 완료를 말하는데 창고 파일이 없다.
    no_warehouse = tmp_path / "no_warehouse" / "data"
    journal = RunJournal(no_warehouse / "runs.jsonl")
    journal.complete(
        journal.start(NOW), NOW, summary={}, serving_states={s.series_id: "fresh" for s in SERIES}
    )
    watch = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH, data_dir=no_warehouse)
    assert watch.code == 2
    assert "판단 불가: 창고 파일이 없다" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert watch.calls == []
    assert sorted(path.name for path in no_warehouse.iterdir()) == ["runs.jsonl"]

    # 창고 파일은 있는데 열 수 없다.
    broken = tmp_path / "broken" / "data"
    journal = RunJournal(broken / "runs.jsonl")
    journal.complete(journal.start(NOW), NOW, summary={}, serving_states={})
    (broken / "fingate.duckdb").write_bytes(b"not a warehouse")
    watch = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH, data_dir=broken)
    assert watch.code == 2
    assert "판단 불가: 창고를 열 수 없다" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert (broken / "fingate.duckdb").read_bytes() == b"not a warehouse"


def test_s8_a_problem_that_persists_is_not_sent_again_at_every_check(tmp_path, capsys):
    """점검마다 같은 알림이 오면 채널은 소음이 되고, 소음이 된 채널은 아무도 보지 않는다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - HOUR)
    _dies(SystemExit, data_dir, NOW, env_path=write_env(tmp_path / "empty.env", ""))
    first_check = NOW + 30 * MINUTE

    first = Watch(tmp_path, capsys, first_check, env=HOOK_ONLY)
    assert "RUN_FAILED pipeline [새 알림]" in first.text

    # 30분마다 점검한다. 24시간이 되기 전까지 47번, 한 번도 다시 보내지 않는다.
    for tick in range(1, 48):
        quiet = Watch(tmp_path, capsys, first_check + tick * 30 * MINUTE, env=HOOK_ONLY)
        assert quiet.calls == [], f"{tick}번째 점검에서 다시 보냈다"
        # 보내지 않아도 문제는 그대로다. 화면과 종료 코드는 계속 말한다.
        assert quiet.code == 1
        assert "RUN_FAILED:pipeline" in quiet.out

    reminder = Watch(tmp_path, capsys, first_check + 24 * HOUR, env=HOOK_ONLY)
    assert reminder.urls == [HOOK]
    assert "RUN_FAILED pipeline [재알림]" in reminder.text
    assert [event["reason"] for event in _events(data_dir)] == ["new", "reminder"]


def test_s9_a_problem_that_is_resolved_and_comes_back_is_sent_as_new(tmp_path, capsys):
    """재발을 "이미 알린 문제"로 묻으면 운영자는 고쳐졌다고 믿는 채로 남는다."""
    data_dir = tmp_path / "data"
    empty_env = write_env(tmp_path / "empty.env", "")
    key = "RUN_FAILED:pipeline"
    run_pipeline(data_dir, NOW - HOUR)

    _dies(SystemExit, data_dir, NOW, env_path=empty_env)
    first = Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY)
    assert "RUN_FAILED pipeline [새 알림]" in first.text

    # 다시 돌려서 고쳤다.
    run_pipeline(data_dir, NOW + 2 * HOUR)
    resolved = Watch(tmp_path, capsys, NOW + 3 * HOUR, env=HOOK_ONLY)
    assert resolved.code == 0
    assert resolved.calls == []
    assert "해소된 조건" in resolved.out
    assert _events(data_dir)[-1] == {
        "event": "resolved",
        "at": (NOW + 3 * HOUR).isoformat(),
        "key": key,
    }
    assert _open(data_dir) == set()

    # 재발. 첫 알림에서 24시간이 지나지 않았지만 새 문제로 나간다.
    _dies(SystemExit, data_dir, NOW + 4 * HOUR, env_path=empty_env)
    again = Watch(tmp_path, capsys, NOW + 5 * HOUR, env=HOOK_ONLY)
    assert again.code == 1
    assert "RUN_FAILED pipeline [새 알림]" in again.text
    assert [event["event"] for event in _events(data_dir)] == ["notified", "resolved", "notified"]
    assert AlertOutbox(data_dir / "alerts.jsonl").open_alerts()[key].opened_at == NOW + 5 * HOUR


def test_s10_a_pending_approval_that_expires_undecided_leaves_the_signal_open(tmp_path, capsys):
    """승인 대기에만 알림을 걸면 만료와 함께 신호도 사라진다. 값은 여전히 최신이 아니다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - DAY)
    run_pipeline(data_dir, NOW, ecos=healthy_ecos(NOW.date(), jump=["ktb_3y_daily"]))
    (pending,) = ExceptionLedger(data_dir / "audit.jsonl").list(status=ExceptionStatus.PENDING)
    not_current = "SERVING_NOT_CURRENT:ktb_3y_daily"

    before = Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY)
    assert f"show {pending.exception_id}" in before.text
    assert _open(data_dir) == {not_current, "PENDING_APPROVAL:ktb_3y_daily"}

    # 아무도 결정하지 않은 채 만료 시각이 지난다.
    after_expiry = pending.expires_at + HOUR
    assert pending.is_expired(after_expiry)
    after = Watch(tmp_path, capsys, after_expiry, env=HOOK_ONLY)

    assert after.code == 1
    assert not_current in _open(data_dir)
    assert "PENDING_APPROVAL:ktb_3y_daily" not in _open(data_dir)
    assert "SERVING_NOT_CURRENT ktb_3y_daily [재알림]" in after.text
    # 만료된 건을 보라고 안내하면 운영자는 막다른 길에 선다. 다음 행동이 바뀌어야 한다.
    assert "유효한 승인 대기 건이 없다" in after.text
    assert f"show {pending.exception_id}" not in after.text
    assert f"uv run fingate-run --data-dir {data_dir}" in after.text
