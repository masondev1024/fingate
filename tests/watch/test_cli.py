"""fingate-watch 명령 테스트.

감시의 출력은 두 곳으로 간다. 사람은 화면을 보고, cron 같은 실행기는 종료 코드를 본다.
둘 다 "조치할 것이 없다 / 조치가 필요하다 / 판단할 수 없다"를 같은 뜻으로 말해야 한다.

모든 호출은 --now 로 시각을 고정한다. 실제 시계에 기대는 테스트는 어느 날 조용히 깨진다.
"""

import datetime as dt
import io
import os
import sys
import tomllib
from pathlib import Path

import duckdb
import pytest

from fingate.collect.pacing import Pacer
from fingate.collect.series import SERIES
from fingate.contracts.quality import QualityFinding
from fingate.gate.ledger import ExceptionLedger, ExceptionStatus
from fingate.pipeline import main as fingate_run
from fingate.settings import ALERT_WEBHOOK, HEARTBEAT_URL
from fingate.warehouse.store import Warehouse
from fingate.watch.cli import main as fingate_watch
from fingate.watch.journal import RunJournal
from fingate.watch.outbox import AlertOutbox
from tests.support import (
    DART_OK,
    DART_UNBALANCED,
    always,
    healthy_ecos,
    run_pipeline,
    write_env,
)
from tests.watch.harness import BEAT, BOTH, HOOK, HOOK_ONLY, Watch

NOW = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC)
HOUR = dt.timedelta(hours=1)
MINUTE = dt.timedelta(minutes=1)


def _tree(root) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def _fail_latest_run(data_dir, at) -> None:
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.fail(journal.start(at), at, "ConnectionResetError")


def _block(message: str, heading: str) -> str:
    """메시지에서 조건 하나의 네 줄(제목, 무엇, 언제부터, 조치)을 떼어 낸다."""
    lines = message.splitlines()
    (start,) = [index for index, line in enumerate(lines) if heading in line]
    return "\n".join(lines[start : start + 4])


# --- 종료 코드 ---


def test_a_healthy_state_exits_0_and_says_there_is_nothing_to_do(tmp_path, capsys):
    run_pipeline(tmp_path / "data", NOW)
    watch = Watch(tmp_path, capsys, NOW + HOUR)
    assert watch.code == 0
    assert "조치할 것이 없다" in watch.out
    assert watch.err == ""
    assert not (tmp_path / "data" / "alerts.jsonl").exists()


def test_an_open_condition_exits_1_and_tells_what_since_when_and_what_to_run(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)

    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR)
    assert watch.code == 1
    assert "RUN_FAILED pipeline" in watch.out
    assert "ConnectionResetError" in watch.out
    assert (NOW + HOUR).isoformat(timespec="minutes") in watch.out
    assert f"uv run fingate-run --data-dir {data_dir}" in watch.out
    assert "조치할 것이 없다" not in watch.out


def test_a_missing_data_directory_exits_2_and_touches_nothing(tmp_path, capsys):
    """없는 디렉터리를 만들면 다음 점검부터는 "아무것도 없음"이 "이상 없음"으로 읽힌다."""
    before = _tree(tmp_path)
    watch = Watch(tmp_path, capsys, NOW, env=BOTH)

    assert watch.code == 2
    assert "판단 불가" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert watch.calls == []
    assert _tree(tmp_path) == before + ["watch.env"]
    assert not (tmp_path / "data").exists()


def test_a_missing_warehouse_exits_2_and_is_not_created(tmp_path, capsys):
    data_dir = tmp_path / "data"
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.complete(journal.start(NOW), NOW, summary={}, serving_states={})

    watch = Watch(tmp_path, capsys, NOW + HOUR)
    assert watch.code == 2
    assert "판단 불가" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert not (data_dir / "fingate.duckdb").exists()


def test_an_unreadable_journal_exits_2_and_is_not_reported_as_all_clear(tmp_path, capsys):
    """창고와 대장이 멀쩡해도 일지를 못 읽으면 파이프라인이 돌았는지 알 수 없다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    (data_dir / "runs.jsonl").unlink()
    (data_dir / "runs.jsonl").mkdir()  # 읽을 수 없다

    watch = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH)
    assert watch.code == 2
    assert "판단 불가: 실행 일지를 읽을 수 없다 (IsADirectoryError)" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert watch.calls == []  # 생존 신호도 보내지 않는다


def test_an_unreadable_journal_does_not_resolve_an_open_run_failure(tmp_path, capsys):
    """보지 못한 것은 사라진 것이 아니다. 일지를 못 읽은 점검이 열린 조건을 닫으면 안 된다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    assert Watch(tmp_path, capsys, NOW + 2 * HOUR, env=HOOK_ONLY).urls == [HOOK]

    (data_dir / "runs.jsonl").rename(data_dir / "runs.jsonl.bak")
    (data_dir / "runs.jsonl").mkdir()
    watch = Watch(tmp_path, capsys, NOW + 3 * HOUR, env=HOOK_ONLY)
    assert watch.code == 2
    assert "해소된 조건" not in watch.out
    assert "RUN_FAILED:pipeline" in AlertOutbox(data_dir / "alerts.jsonl").open_alerts()


def test_a_data_directory_that_cannot_be_searched_exits_2(tmp_path, capsys):
    """볼 권한이 없는 것도 판단 불가다. 예외로 죽어 종료 코드 1 이 되면 뜻이 달라진다."""
    if os.geteuid() == 0:
        pytest.skip("root 는 권한 없는 디렉터리도 읽는다")
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    data_dir.chmod(0o600)
    try:
        watch = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH)
    finally:
        data_dir.chmod(0o700)

    assert watch.code == 2
    assert "판단 불가: 창고를 열 수 없다 (PermissionError)" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert watch.calls == []


def test_a_database_without_the_warehouse_schema_exits_2(tmp_path, capsys):
    """S7 의 한 갈래다. 창고 파일이 있고 열리기도 하지만 안에 아무것도 없다(T-12)."""
    data_dir = tmp_path / "data"
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.complete(
        journal.start(NOW), NOW, summary={}, serving_states={s.series_id: "fresh" for s in SERIES}
    )
    duckdb.connect(str(data_dir / "fingate.duckdb")).close()

    watch = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH)
    assert watch.code == 2
    assert "판단 불가: 창고를 열 수 없다 (CatalogException)" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert watch.calls == []


def test_unknown_outranks_open_conditions_but_they_are_still_reported(tmp_path, capsys):
    """창고가 없어도 일지가 말해 주는 것은 말한다. 다만 전체 판정은 "판단 불가"다."""
    data_dir = tmp_path / "data"
    _fail_latest_run(data_dir, NOW)

    watch = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH)
    assert watch.code == 2
    assert "RUN_FAILED pipeline" in watch.text
    assert "판단하지 못한 것" in watch.text
    assert watch.urls == [HOOK]


def test_a_financial_quality_block_names_the_quarter_and_what_to_decide(tmp_path, capsys):
    """S4 의 재무 쪽이다. 대차가 맞지 않는 공시는 적재되지 않고 분기별로 승인 대기에 오른다.

    어느 회사 어느 분기가 왜 막혔고 무엇을 보고 결정하면 되는지가 운영자에게 가야 한다.
    """
    data_dir = tmp_path / "data"
    summary = run_pipeline(data_dir, NOW, dart=always(DART_UNBALANCED), years=(2025,))
    assert summary.blocked_financials == 20
    assert summary.serving_states["dart:00113058 2025Q3"] == "blocked:quality"
    pending = [
        entry
        for entry in ExceptionLedger(data_dir / "audit.jsonl").list(status=ExceptionStatus.PENDING)
        if entry.series_id == "dart:00113058"
    ]
    assert len(pending) == 4

    watch = Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY)
    assert watch.code == 1
    block = _block(watch.text, "SERVING_NOT_CURRENT dart:00113058 2025Q3 [새 알림]")
    assert "무엇: 재무 품질 위반으로 적재되지 않았다 (blocked:quality)" in block
    assert "조치: 근거를 보고 결정한다" in block
    # 네 분기가 같은 계열, 같은 시각으로 올라온다. 그래도 그 분기의 건을 가리켜야 한다.
    (third_quarter,) = [e for e in pending if e.findings[0].period == dt.date(2025, 9, 30)]
    assert f"show {third_quarter.exception_id}" in block
    grouped = _block(watch.text, "PENDING_APPROVAL dart:00113058 [새 알림]")
    assert "승인 대기 4건 (BALANCE_SHEET_BROKEN)" in grouped


# --- 채널 ---


def test_without_a_webhook_the_output_says_only_this_screen_knows(tmp_path, capsys):
    run_pipeline(tmp_path / "data", NOW)
    watch = Watch(tmp_path, capsys, NOW + HOUR)
    assert ALERT_WEBHOOK in watch.out
    assert "설정되지 않았다" in watch.out
    assert watch.calls == []


def test_a_webhook_configured_after_the_first_check_receives_the_open_condition(tmp_path, capsys):
    """웹훅 없이 먼저 돌려 본 뒤 주소를 넣는 것이 처음 쓰는 사람의 순서다.

    화면에만 나간 조건을 "이미 알린 조건"으로 치면 웹훅은 24시간 동안 조용하다.
    """
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    first = Watch(tmp_path, capsys, NOW + 2 * HOUR)
    assert first.code == 1
    assert first.calls == []

    configured = Watch(tmp_path, capsys, NOW + 2 * HOUR + 30 * MINUTE, env=HOOK_ONLY)
    assert configured.urls == [HOOK]
    assert "RUN_FAILED pipeline [새 알림]" in configured.text
    # 웹훅이 받은 뒤에는 다시 보내지 않는다.
    assert Watch(tmp_path, capsys, NOW + 3 * HOUR, env=HOOK_ONLY).calls == []


def test_what_fingate_run_showed_on_its_own_console_still_reaches_the_watch_webhook(
    tmp_path, capsys
):
    """웹훅 주소가 감시 쪽에만 있을 수 있다. 실행이 화면에 먼저 냈다고 감시가 입을 닫으면,
    실행만이 만들 수 있는 조건(최신 아님, 승인 대기)은 웹훅으로 가지 못한다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - 24 * HOUR)
    code = fingate_run(
        ["--data-dir", str(data_dir), "--env", str(write_env(tmp_path / "pipeline.env"))]
        + ["--years", "2025", "--now", NOW.isoformat()],
        ecos_fetch=healthy_ecos(NOW.date(), jump=["ktb_3y_daily"]),
        dart_fetch=always(DART_OK),
        pacer=Pacer(0),
    )
    assert code == 0
    assert "SERVING_NOT_CURRENT ktb_3y_daily" in capsys.readouterr().out

    watch = Watch(tmp_path, capsys, NOW + 10 * MINUTE, env=HOOK_ONLY)
    assert watch.urls == [HOOK]
    assert "SERVING_NOT_CURRENT ktb_3y_daily [새 알림]" in watch.text
    assert "PENDING_APPROVAL ktb_3y_daily [새 알림]" in watch.text


def test_everything_to_send_in_one_check_goes_out_as_a_single_message(tmp_path, capsys):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    Warehouse(data_dir / "fingate.duckdb").close()

    watch = Watch(tmp_path, capsys, NOW, env=HOOK_ONLY)
    assert watch.code == 1
    assert watch.urls == [HOOK]
    assert "RUN_MISSED pipeline" in watch.text
    for spec in SERIES:
        assert f"SERVING_STALE {spec.series_id}" in watch.text
    assert "7건" in watch.text
    assert "uv run fingate-run" in watch.text


def test_settings_come_from_the_env_file_without_collector_credentials(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=BOTH)
    assert watch.urls == [HOOK, BEAT]


def test_the_environment_wins_over_the_env_file(tmp_path, capsys, monkeypatch):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    other = "http://127.0.0.1:9/from-env"
    monkeypatch.setenv(ALERT_WEBHOOK, other)

    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=HOOK_ONLY, status={other: 200})
    assert watch.urls == [other]


def test_an_env_file_that_cannot_be_decoded_does_not_stop_the_watch(tmp_path, capsys, monkeypatch):
    """한글 주석을 CP949 로 저장한 .env 는 파이프라인을 죽인다. 감시까지 같은 파일로
    죽으면 그 죽음을 알릴 주체가 없다. 환경변수로 받은 주소만으로 끝까지 간다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    monkeypatch.setenv(ALERT_WEBHOOK, HOOK)
    monkeypatch.setenv(HEARTBEAT_URL, BEAT)
    cp949 = "# 한국은행 ECOS 인증키\nECOS_API_KEY=a\nDART_API_KEY=b\n".encode("cp949")

    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=cp949)
    assert watch.code == 1
    assert "RUN_FAILED pipeline [새 알림]" in watch.text
    assert "설정 파일을 읽을 수 없다 (UnicodeDecodeError)" in watch.err
    assert "Traceback" not in watch.err
    # 웹훅은 환경변수에서 찾았고 전달됐다. 운영자가 아는 내용은 최신이다.
    assert watch.urls == [HOOK, BEAT]


def test_an_unreadable_env_file_is_not_silent_even_on_a_healthy_state(
    tmp_path, capsys, monkeypatch
):
    """파일을 못 읽으면 그 안에 웹훅 주소가 있었는지 알 수 없다. 알릴 곳을 모르는 채로
    "조치할 것이 없다"와 생존 신호를 내면, 깨진 설정이 정상으로 보인다."""
    run_pipeline(tmp_path / "data", NOW)
    monkeypatch.setenv(HEARTBEAT_URL, BEAT)
    (tmp_path / "broken.env").mkdir()  # 읽을 수 없다

    watch = Watch(tmp_path, capsys, NOW + HOUR, extra=("--env", str(tmp_path / "broken.env")))
    assert watch.code == 1
    assert "설정 파일을 읽을 수 없다 (IsADirectoryError)" in watch.err
    assert "조치할 것이 없다" not in watch.out
    assert watch.calls == []


def test_an_address_that_cannot_be_used_is_reported_before_there_is_anything_to_send(
    tmp_path, capsys
):
    """주소가 틀렸다는 사실이 첫 알림을 보내는 날에야 드러나면 그날의 알림이 실패한다.

    보낼 것이 없는 날에도 표준오류와 종료 코드로 드러낸다. 주소 자체는 적지 않는다.
    """
    run_pipeline(tmp_path / "data", NOW)
    cases = {
        f"{ALERT_WEBHOOK}={HOOK} # 운영 채널\n": f"{ALERT_WEBHOOK}: 주소에 공백이 있다",
        f"{ALERT_WEBHOOK}=127.0.0.1:9/hook\n": f"{ALERT_WEBHOOK}: 주소가 http(s) 가 아니다",
        f"{HEARTBEAT_URL}=ftp://127.0.0.1:9/beat\n": f"{HEARTBEAT_URL}: 주소가 http(s) 가 아니다",
    }
    for minutes, (env, problem) in enumerate(cases.items(), start=1):
        watch = Watch(tmp_path, capsys, NOW + minutes * MINUTE, env=env)
        assert watch.code == 1, env
        assert problem in watch.err
        assert "조치할 것이 없다" not in watch.out
        assert "127.0.0.1" not in watch.out + watch.err
        assert watch.calls == []

    # 따옴표로 감싼 주소는 쓸 수 있는 주소다.
    quoted = Watch(tmp_path, capsys, NOW + HOUR, env=f'{ALERT_WEBHOOK}="{HOOK}"\n')
    assert quoted.code == 0
    assert quoted.err == ""


def test_a_quoted_or_exported_address_in_the_env_file_is_delivered_to(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    env = f"export {ALERT_WEBHOOK}='{HOOK}'\n{HEARTBEAT_URL}=\"{BEAT}\"\n"
    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=env)
    assert watch.urls == [HOOK, BEAT]
    assert watch.err == ""


def _ascii_stdout(monkeypatch) -> io.BytesIO:
    """한글을 실을 수 없는 표준출력. PYTHONIOENCODING=ascii 나 Latin-1 로케일이 이렇다."""
    written = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(written, encoding="ascii"))
    return written


def test_a_console_that_cannot_show_korean_does_not_stop_the_webhook(tmp_path, monkeypatch):
    """콘솔 문제가 다른 채널까지 막으면 안 된다. 첫 줄을 찍다 죽으면 웹훅은 불리지도 않는다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    env_path = write_env(tmp_path / "watch.env", BOTH)
    calls: list[str] = []

    def transport(url: str, body: bytes | None, timeout: float) -> int:
        calls.append(url)
        return 200

    written = _ascii_stdout(monkeypatch)
    code = fingate_watch(
        ["--data-dir", str(data_dir), "--env", str(env_path)]
        + ["--now", (NOW + 2 * HOUR).isoformat()],
        transport=transport,
    )
    sys.stdout.flush()

    assert code == 1
    assert calls == [HOOK, BEAT]
    # 실을 수 없는 글자는 깨진 채로라도 나간다. 조건의 이름은 읽을 수 있다.
    assert b"RUN_FAILED pipeline" in written.getvalue()
    assert b"\\uc6b4" in written.getvalue()


def test_fingate_run_on_a_console_that_cannot_show_korean_still_tells_the_operator(
    tmp_path, monkeypatch
):
    """적재를 끝낸 실행이 요약을 찍다 죽으면, 종료 코드가 실패로 바뀌고 끝의 판정도 돌지 않는다."""
    env_path = write_env(tmp_path / "pipeline.env", f"ECOS_API_KEY=a\nDART_API_KEY=b\n{HOOK_ONLY}")
    calls: list[str] = []

    def transport(url: str, body: bytes | None, timeout: float) -> int:
        calls.append(url)
        return 200

    written = _ascii_stdout(monkeypatch)
    code = fingate_run(
        ["--data-dir", str(tmp_path / "data"), "--env", str(env_path)]
        + ["--years", "2025", "--now", NOW.isoformat()],
        ecos_fetch=healthy_ecos(NOW.date(), jump=["ktb_3y_daily"]),
        dart_fetch=always(DART_OK),
        pacer=Pacer(0),
        transport=transport,
    )
    sys.stdout.flush()

    assert code == 0
    assert calls == [HOOK]
    assert b"SERVING_NOT_CURRENT ktb_3y_daily" in written.getvalue()


def test_the_addresses_never_appear_in_the_output(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=BOTH, status={HOOK: 500, BEAT: 200})
    assert "127.0.0.1" not in watch.out + watch.err


# --- 같은 문제를 반복해 보내지 않는다 ---


def test_a_second_check_shows_the_open_condition_without_sending_it_again(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    env = HOOK_ONLY

    first = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=env)
    second = Watch(tmp_path, capsys, NOW + 2 * HOUR + 30 * MINUTE, env=env)

    assert first.urls == [HOOK]
    assert second.calls == []
    assert second.code == 1
    assert "RUN_FAILED:pipeline" in second.out
    assert "이미 알린" in second.out


def test_a_message_says_how_many_already_notified_conditions_are_still_open(tmp_path, capsys):
    """새 조건만 적힌 메시지를 받으면 앞서 알린 문제는 끝난 것으로 읽힌다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    Watch(tmp_path, capsys, NOW + 3 * HOUR, env=HOOK_ONLY)

    # 마지막 완료에서 26시간이 지났고, 첫 알림에서는 아직 24시간이 지나지 않았다.
    later = Watch(tmp_path, capsys, NOW + 26 * HOUR + 30 * MINUTE, env=HOOK_ONLY)
    assert "RUN_MISSED pipeline [새 알림]" in later.text
    assert "RUN_FAILED" not in later.text
    assert "이미 알린 조건 1건도 그대로 열려 있다." in later.text


def test_the_console_only_says_delivered_when_the_webhook_took_it(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)

    failed = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=HOOK_ONLY, status=503)
    assert "웹훅: 전달했다" not in failed.out
    sent = Watch(tmp_path, capsys, NOW + 3 * HOUR, env=HOOK_ONLY)
    assert "웹훅: 전달했다." in sent.out
    # 보낼 것이 없던 점검은 전달했다고도 하지 않는다.
    quiet = Watch(tmp_path, capsys, NOW + 4 * HOUR, env=HOOK_ONLY)
    assert "웹훅: 전달했다" not in quiet.out


def test_renotify_hours_sets_the_reminder_interval(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    env = HOOK_ONLY
    Watch(tmp_path, capsys, NOW + 2 * HOUR, env=env)

    short = ("--renotify-hours", "1")
    assert Watch(tmp_path, capsys, NOW + 2.5 * HOUR, env=env, extra=short).calls == []
    reminded = Watch(tmp_path, capsys, NOW + 3 * HOUR, env=env, extra=short)
    assert reminded.urls == [HOOK]
    assert "재알림" in reminded.text


def test_max_run_age_hours_sets_when_a_run_counts_as_missed(tmp_path, capsys):
    run_pipeline(tmp_path / "data", NOW)
    assert Watch(tmp_path, capsys, NOW + 3 * HOUR).code == 0
    strict = Watch(tmp_path, capsys, NOW + 3 * HOUR, extra=("--max-run-age-hours", "2"))
    assert strict.code == 1
    assert "RUN_MISSED pipeline" in strict.out


def test_a_resolved_condition_is_reported_once_and_the_exit_code_returns_to_0(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    Watch(tmp_path, capsys, NOW + 2 * HOUR)
    run_pipeline(data_dir, NOW + 3 * HOUR)

    resolved = Watch(tmp_path, capsys, NOW + 4 * HOUR)
    assert resolved.code == 0
    assert "해소" in resolved.out
    assert "RUN_FAILED:pipeline" in resolved.out
    assert AlertOutbox(data_dir / "alerts.jsonl").open_alerts() == {}

    again = Watch(tmp_path, capsys, NOW + 5 * HOUR)
    assert again.code == 0
    assert "RUN_FAILED" not in again.out


def test_a_condition_whose_kind_was_skipped_stays_open_and_keeps_exit_1(tmp_path, capsys):
    """실행 중이라 창고를 못 본 점검에서 신선도 조건이 사라진 것으로 적으면 안 된다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    stale_at = NOW + dt.timedelta(days=10)
    run_at = stale_at + HOUR
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.complete(
        journal.start(stale_at), stale_at, summary={}, serving_states={"base_rate_daily": "fresh"}
    )
    assert Watch(tmp_path, capsys, stale_at + MINUTE).code == 1

    journal.start(run_at)
    with Warehouse(data_dir / "fingate.duckdb"):
        during = Watch(tmp_path, capsys, run_at + MINUTE)

    assert during.code == 1
    assert "건너뛰었다" in during.out
    assert "판단 불가" not in during.err
    still_open = AlertOutbox(data_dir / "alerts.jsonl").open_alerts()
    assert "SERVING_STALE:base_rate_daily" in still_open
    # 열린 채로 둔 조건은 화면에 이름으로 나온다. 건수만 보이면 무엇인지 알 수 없다.
    assert "이번에 판정하지 못해 열린 채로 둔 조건:" in during.out
    assert "  - SERVING_STALE:base_rate_daily" in during.out


def test_losing_the_journal_does_not_resolve_an_open_not_current_condition(tmp_path, capsys):
    """일지가 지워지거나 잘려 완료 기록이 없어지면 "최신 아님"은 판정할 수 없게 된다.

    그것을 해소로 적으면 직전 정상값이 나가고 있다는 신호가 닫히고 재알림도 멈춘다.
    """
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW - 24 * HOUR)
    run_pipeline(data_dir, NOW, ecos=healthy_ecos(NOW.date(), jump=["ktb_3y_daily"]))
    Watch(tmp_path, capsys, NOW + HOUR, env=HOOK_ONLY)
    (data_dir / "runs.jsonl").unlink()

    after = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=HOOK_ONLY)
    assert "RUN_MISSED pipeline [새 알림]" in after.text
    assert "해소된 조건" not in after.out
    assert "SERVING_NOT_CURRENT:ktb_3y_daily" in after.out
    still_open = AlertOutbox(data_dir / "alerts.jsonl").open_alerts()
    assert "SERVING_NOT_CURRENT:ktb_3y_daily" in still_open


def test_an_unusable_outbox_on_a_healthy_state_is_not_exit_0(tmp_path, capsys):
    """발신 기록을 못 쓰면 다음에 생길 조건을 보냈는지 남길 수 없다. 열린 조건이 없어도
    사람이 고쳐야 하는 상태이므로 "조치할 것이 없다"로 끝나지 않는다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    (data_dir / "alerts.jsonl").mkdir()

    watch = Watch(tmp_path, capsys, NOW + HOUR)
    assert watch.code == 1
    assert "발신 기록을 읽을 수 없다 (IsADirectoryError)" in watch.err
    assert "조치할 것이 없다" not in watch.out


def test_a_journal_record_without_a_timezone_does_not_kill_the_watch(tmp_path, capsys):
    """손으로 고친 한 줄에 시간대가 빠져 있어도 감시는 돈다. 시간대가 있는 시각과 없는
    시각은 비교할 수 없어서, 그대로 읽으면 그 한 줄이 모든 신호를 막는다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    with (data_dir / "runs.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"event": "started", "run_id": "hand-edited", "at": "2026-12-19T10:00:00"}\n')

    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR)
    assert watch.code == 1
    assert "RUN_FAILED pipeline" in watch.out
    assert "언제부터: 2026-12-19T10:00+00:00" in watch.out


def test_an_unusable_outbox_does_not_stop_the_alert_and_says_so(tmp_path, capsys):
    """발신 기록이 깨졌다고 알림까지 멈추면 기록 파일 하나가 모든 신호를 막는다.

    기록을 못 읽으면 보내지 않은 것으로 읽는다. 같은 알림이 다시 나가는 쪽이 낫다.
    """
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    (data_dir / "alerts.jsonl").mkdir()  # 읽을 수도 쓸 수도 없다

    first = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=HOOK_ONLY)
    assert first.code == 1
    assert "RUN_FAILED pipeline" in first.text
    assert "발신 기록을 읽을 수 없다 (IsADirectoryError)" in first.err
    assert "발신 기록을 쓸 수 없다 (IsADirectoryError)" in first.err

    again = Watch(tmp_path, capsys, NOW + 2 * HOUR + 30 * MINUTE, env=HOOK_ONLY)
    assert again.urls == [HOOK]


# --- 생존 신호 ---


def test_the_heartbeat_is_sent_when_the_check_finished_and_nothing_failed(tmp_path, capsys):
    run_pipeline(tmp_path / "data", NOW)
    healthy = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH)
    assert healthy.code == 0
    assert healthy.urls == [BEAT]


def test_the_heartbeat_is_sent_even_when_conditions_are_open_if_they_were_delivered(
    tmp_path, capsys
):
    """생존 신호는 "문제 없음"이 아니라 "감시가 돌고 있고 운영자가 최신 내용을 안다"는 뜻이다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=BOTH)
    assert watch.code == 1
    assert watch.urls == [HOOK, BEAT]


def test_the_heartbeat_is_withheld_when_delivery_failed(tmp_path, capsys):
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    _fail_latest_run(data_dir, NOW + HOUR)
    watch = Watch(tmp_path, capsys, NOW + 2 * HOUR, env=BOTH, status={HOOK: 503, BEAT: 200})
    assert watch.code == 1
    assert watch.urls == [HOOK]
    assert "알림 전달 실패" in watch.err
    assert "HTTP 503" in watch.err


def test_the_heartbeat_is_withheld_while_a_carried_condition_was_never_delivered(tmp_path, capsys):
    """전달에 실패한 조건의 종류를 다음 점검이 판정하지 못하면 재전송도 하지 못한다.

    그 점검에서 새로 실패한 전달이 없다는 이유로 생존 신호를 보내면, 운영자가 받은 적
    없는 조건을 두고 "운영자가 최신 내용을 안다"고 말하는 것이 된다.
    """
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    stale_at = NOW + dt.timedelta(days=10)
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.complete(journal.start(stale_at), stale_at, summary={}, serving_states={})
    failed = Watch(tmp_path, capsys, stale_at + MINUTE, env=BOTH, status={HOOK: 500, BEAT: 200})
    assert failed.urls == [HOOK]

    # 다음 점검은 실행 도중에 걸렸다. 창고가 잠겨 있어 신선도를 판정하지 못한다.
    journal.start(stale_at + HOUR)
    with Warehouse(data_dir / "fingate.duckdb"):
        during = Watch(tmp_path, capsys, stale_at + HOUR + MINUTE, env=BOTH)

    state = AlertOutbox(data_dir / "alerts.jsonl").open_alerts()
    assert state and not any(alert.last_delivered for alert in state.values())
    assert during.code == 1
    assert during.calls == []
    assert "아직 전달하지 못한 조건" in during.out
    assert "SERVING_STALE:base_rate_daily" in during.out
    assert "생존 신호: 보내지 않았다" in during.out


def test_a_message_does_not_count_an_undelivered_carried_condition_as_already_notified(
    tmp_path, capsys
):
    """웹훅이 받은 적 없는 조건을 "이미 알린 조건"으로 세면 받는 사람은 그것을 찾지 못한다."""
    data_dir = tmp_path / "data"
    run_pipeline(data_dir, NOW)
    stale_at = NOW + dt.timedelta(days=10)
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.complete(journal.start(stale_at), stale_at, summary={}, serving_states={})
    Watch(tmp_path, capsys, stale_at + MINUTE, env=HOOK_ONLY, status=500)
    stale = len([spec for spec in SERIES if spec.cycle == "D"])

    # 다음 점검은 실행 도중에 걸렸고, 그 실행이 승인 대기 건을 하나 올렸다.
    journal.start(stale_at + HOUR)
    finding = QualityFinding("base_rate_daily", "JUMP_EXCEEDED", "2.0 exceeds 0.75", None)
    ExceptionLedger(data_dir / "audit.jsonl").stage(
        "base_rate_daily", [finding], "req-1", stale_at + HOUR, dt.timedelta(days=2)
    )
    with Warehouse(data_dir / "fingate.duckdb"):
        during = Watch(tmp_path, capsys, stale_at + HOUR + MINUTE, env=HOOK_ONLY)

    assert "PENDING_APPROVAL base_rate_daily [새 알림]" in during.text
    assert "이미 알린 조건" not in during.text
    assert f"아직 전달하지 못한 조건 {stale}건" in during.text


def test_the_heartbeat_is_withheld_when_the_watch_cannot_judge(tmp_path, capsys):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    watch = Watch(tmp_path, capsys, NOW, env=f"{HEARTBEAT_URL}={BEAT}\n")
    assert watch.code == 2
    assert BEAT not in watch.urls


def test_a_failed_heartbeat_is_reported_on_stderr_without_changing_the_exit_code(tmp_path, capsys):
    run_pipeline(tmp_path / "data", NOW)
    watch = Watch(tmp_path, capsys, NOW + HOUR, env=BOTH, status={HOOK: 200, BEAT: 500})
    assert watch.code == 0
    assert "생존 신호" in watch.err
    assert "HTTP 500" in watch.err


def test_without_a_heartbeat_address_the_output_says_the_watch_itself_is_unwatched(
    tmp_path, capsys
):
    run_pipeline(tmp_path / "data", NOW)
    watch = Watch(tmp_path, capsys, NOW + HOUR)
    assert HEARTBEAT_URL in watch.out


# --- 시각과 등록 ---


def test_a_now_without_a_timezone_is_read_as_utc(tmp_path, capsys):
    """일지의 시각에는 시간대가 있다. 시간대 없는 --now 와는 비교할 수 없다."""
    run_pipeline(tmp_path / "data", NOW)
    naive = (NOW + HOUR).replace(tzinfo=None)
    assert Watch(tmp_path, capsys, naive).code == 0


@pytest.mark.parametrize(
    ("now", "extra"),
    [
        ("garbage", []),
        # 빈 값을 "주지 않음"으로 읽으면 시각을 고정하려던 호출이 조용히 실제 시계로 돈다.
        ("", []),
        (NOW.isoformat(), ["--max-run-age-hours", "inf"]),
        (NOW.isoformat(), ["--renotify-hours", "inf"]),
        # 0 이면 점검마다 다시 보낸다. 같은 알림을 반복하지 않는다는 약속이 깨진다.
        (NOW.isoformat(), ["--renotify-hours", "0"]),
        (NOW.isoformat(), ["--max-run-age-hours", "-1"]),
    ],
)
def test_an_argument_that_cannot_be_read_is_a_usage_error_not_a_traceback(
    tmp_path, capsys, now, extra
):
    """읽을 수 없는 인자로 죽으면 종료 코드가 1 이 된다. 1 은 "조치가 필요하다"는 뜻이다.

    판정을 시작하지도 못한 것이므로 종료 코드 2 로 끝난다.
    """
    run_pipeline(tmp_path / "data", NOW)
    with pytest.raises(SystemExit) as stopped:
        fingate_watch(["--data-dir", str(tmp_path / "data"), "--now", now, *extra])
    assert stopped.value.code == 2
    assert "조치할 것이 없다" not in capsys.readouterr().out


def test_the_console_script_is_registered():
    root = Path(__file__).resolve().parents[2]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["scripts"]["fingate-watch"] == "fingate.watch.cli:main"
