"""웹훅 주소와 생존 신호 주소는 어디에도 남지 않아야 한다.

두 주소는 자격 증명이다. 주소를 아는 사람은 누구나 그 채널에 쓸 수 있다. 그런데 주소는
새기 쉽다. urllib 은 주소 형식이 틀리면 주소 전체를 예외 메시지에 싣고, 로그와 발신
기록은 저장소 밖으로 복사되기 쉽다.

그래서 두 주소에 표식을 심고, 성공·HTTP 실패·타임아웃·전송 계층 예외를 전부 돌린 뒤
표식이 표준출력, 표준오류, `alerts.jsonl`, `runs.jsonl`, 올라온 예외의 메시지 어디에도
없는지 본다. 한 군데만 보면 다른 군데로 샌다.
"""

import datetime as dt
import traceback

import pytest

from fingate.collect.pacing import Pacer
from fingate.pipeline import main as fingate_run
from fingate.settings import ALERT_WEBHOOK, HEARTBEAT_URL
from fingate.watch.cli import main as fingate_watch
from fingate.watch.journal import RunJournal
from fingate.watch.sinks import urlopen_transport
from tests.support import DART_OK, always, healthy_ecos, run_pipeline, write_env

NOW = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC)
HOUR = dt.timedelta(hours=1)
SENTINEL = "S3NT1NEL-do-not-leak"
HOOK = f"http://127.0.0.1:9/hook/{SENTINEL}"
BEAT = f"http://127.0.0.1:9/beat/{SENTINEL}?token={SENTINEL}"


def _answering(status: int):
    def transport(url: str, body: bytes | None, timeout: float) -> int:
        return status

    return transport


def _raising(error: Exception):
    def transport(url: str, body: bytes | None, timeout: float) -> int:
        raise error

    return transport


# 전송 계층이 겪을 수 있는 일. 예외 메시지에는 일부러 주소를 넣었다. urllib 이 실제로 그렇게 한다.
TRANSPORTS = {
    "success": _answering(200),
    "http failure": _answering(500),
    "timeout": _raising(TimeoutError(f"timed out: {HOOK}")),
    "exception inside the transport": _raising(ValueError(f"unknown url type: {HOOK!r} {BEAT!r}")),
}


def _failed_state(data_dir) -> None:
    """알릴 것이 있는 상태. 보낼 것이 없으면 웹훅은 불리지도 않는다."""
    run_pipeline(data_dir, NOW - HOUR)
    journal = RunJournal(data_dir / "runs.jsonl")
    journal.fail(journal.start(NOW), NOW, "ConnectionResetError")


def _configure(tmp_path, monkeypatch, source: str, hook: str = HOOK, beat: str = BEAT):
    """주소를 환경변수나 .env 로 준다. 어느 쪽으로 받았든 새면 안 된다."""
    env_path = tmp_path / "watch.env"
    if source == "environment":
        monkeypatch.setenv(ALERT_WEBHOOK, hook)
        monkeypatch.setenv(HEARTBEAT_URL, beat)
        return write_env(env_path, "")
    return write_env(env_path, f"{ALERT_WEBHOOK}={hook}\n{HEARTBEAT_URL}={beat}\n")


def _everything_written(data_dir, capsys, command) -> str:
    """명령을 돌리고, 운영자와 디스크에 남은 것을 전부 모은다."""
    raised = ""
    try:
        command()
    except AssertionError:
        # 명령 안에서 한 검사는 검사다. 같이 삼키면 그 assert 는 아무것도 지키지 못한다.
        raise
    except BaseException as error:  # noqa: BLE001 - 올라온 예외의 메시지도 검사 대상이다
        raised = "".join(traceback.format_exception(error)) + repr(error)
    captured = capsys.readouterr()
    files = "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(data_dir.rglob("*.jsonl"))
    )
    assert (data_dir / "runs.jsonl").is_file()
    assert (data_dir / "alerts.jsonl").is_file(), "알림이 나가지 않았다. 이 검사는 공허하다"
    return captured.out + captured.err + files + raised


def test_an_assertion_inside_the_command_is_not_swallowed(tmp_path, capsys):
    """올라온 예외의 메시지를 검사하려고 전부 받는다. 그렇다고 명령 안의 assert 까지
    삼키면 그 assert 는 무엇으로 바꿔 써도 통과한다."""

    def command() -> None:
        raise AssertionError("종료 코드가 기대와 다르다")

    with pytest.raises(AssertionError, match="종료 코드가 기대와 다르다"):
        _everything_written(tmp_path, capsys, command)


@pytest.mark.parametrize("source", ["environment", "env file"])
@pytest.mark.parametrize("outcome", TRANSPORTS)
def test_fingate_watch_never_writes_the_addresses_anywhere(
    tmp_path, capsys, monkeypatch, source, outcome
):
    data_dir = tmp_path / "data"
    _failed_state(data_dir)
    env_path = _configure(tmp_path, monkeypatch, source)
    seen: list[str] = []

    def transport(url: str, body: bytes | None, timeout: float) -> int:
        seen.append(url)
        return TRANSPORTS[outcome](url, body, timeout)

    def command() -> None:
        argv = ["--data-dir", str(data_dir), "--env", str(env_path)]
        # 두 번 돈다. 두 번째는 발신 기록을 다시 읽어 재전송을 판단한다.
        fingate_watch([*argv, "--now", (NOW + HOUR).isoformat()], transport=transport)
        fingate_watch([*argv, "--now", (NOW + 2 * HOUR).isoformat()], transport=transport)

    written = _everything_written(data_dir, capsys, command)
    assert HOOK in seen, "웹훅이 불리지 않았다. 이 검사는 공허하다"
    if outcome == "success":
        assert BEAT in seen
    assert SENTINEL not in written


@pytest.mark.parametrize("outcome", TRANSPORTS)
def test_fingate_run_never_writes_the_webhook_address_anywhere(
    tmp_path, capsys, monkeypatch, outcome
):
    """파이프라인도 끝에서 같은 알림을 보낸다. 같은 주소를 쓰므로 같은 검사를 받는다."""
    data_dir = tmp_path / "data"
    monkeypatch.setenv(ALERT_WEBHOOK, HOOK)
    monkeypatch.setenv(HEARTBEAT_URL, BEAT)
    env_path = write_env(tmp_path / "pipeline.env")
    seen: list[str] = []

    def transport(url: str, body: bytes | None, timeout: float) -> int:
        seen.append(url)
        return TRANSPORTS[outcome](url, body, timeout)

    def command() -> None:
        fingate_run(
            ["--data-dir", str(data_dir), "--env", str(env_path), "--years", "2025"]
            + ["--now", NOW.isoformat()],
            ecos_fetch=healthy_ecos(NOW.date(), jump=["ktb_3y_daily"]),
            dart_fetch=always(DART_OK),
            pacer=Pacer(0),
            transport=transport,
        )

    written = _everything_written(data_dir, capsys, command)
    assert seen == [HOOK]
    assert SENTINEL not in written


@pytest.mark.parametrize(
    "hook",
    [
        # http.client 는 이 주소를 거부하면서 경로 전체를 예외 메시지에 싣는다.
        f"http://127.0.0.1:9/hook/{SENTINEL} with-space",
        # 듣는 쪽이 없는 포트.
        f"http://127.0.0.1:9/hook/{SENTINEL}",
        # 스킴이 틀렸다. urllib 은 "unknown url type" 뒤에 주소를 그대로 붙인다.
        f"htps://127.0.0.1:9/hook/{SENTINEL}",
        # 주소로 읽을 수조차 없다.
        f"http://[::1/hook/{SENTINEL}",
    ],
)
def test_real_urllib_failures_do_not_leak_the_addresses(tmp_path, capsys, monkeypatch, hook):
    """주입한 예외가 아니라 urllib 이 실제로 내는 예외로 확인한다. 밖으로 나가는 호출은 없다."""
    data_dir = tmp_path / "data"
    _failed_state(data_dir)
    env_path = _configure(tmp_path, monkeypatch, "env file", hook=hook, beat=hook)

    def command() -> None:
        code = fingate_watch(
            ["--data-dir", str(data_dir), "--env", str(env_path)]
            + ["--now", (NOW + HOUR).isoformat()],
            transport=urlopen_transport,
        )
        assert code == 1

    written = _everything_written(data_dir, capsys, command)
    assert "알림 전달 실패: webhook" in written
    assert SENTINEL not in written


def test_a_real_server_error_and_timeout_do_not_leak_the_addresses(
    tmp_path, capsys, monkeypatch, local_server
):
    data_dir = tmp_path / "data"
    _failed_state(data_dir)

    def impatient(url: str, body: bytes | None, timeout: float) -> int:
        return urlopen_transport(url, body, 0.3)

    def command() -> None:
        for minutes, path in enumerate(["/status/500", "/hang", "/redirect", "/status/200"], 1):
            env_path = _configure(
                tmp_path,
                monkeypatch,
                "env file",
                hook=local_server.url(f"{path}/{SENTINEL}"),
                beat=local_server.url(f"/status/503/{SENTINEL}"),
            )
            fingate_watch(
                ["--data-dir", str(data_dir), "--env", str(env_path)]
                + ["--now", (NOW + HOUR + minutes * dt.timedelta(minutes=30)).isoformat()],
                transport=impatient,
            )

    written = _everything_written(data_dir, capsys, command)
    # 서버는 주소를 받았다. 요청은 실제로 나갔고, 그런데도 남은 것이 없다.
    assert sum(SENTINEL in path for _, path, _ in local_server.received) == 5
    assert "생존 신호 전송 실패 (HTTP 503)" in written
    assert SENTINEL not in written
