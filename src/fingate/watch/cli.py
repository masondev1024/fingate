"""fingate-watch — 지금 상태를 판정하고, 운영자가 알아야 할 것을 알린다.

파이프라인과 프로세스를 공유하지 않는다. 파이프라인이 죽어도, 아예 돌지 않아도
감시는 돈다. 그래서 스케줄러가 이 명령을 따로 실행해야 한다.

종료 코드가 계약이다.

| 코드 | 의미 |
|---|---|
| 0 | 조치할 것이 없다 |
| 1 | 조치가 필요하다. 열린 조건이 있거나 알림 전달에 실패했다 |
| 2 | 판단할 수 없다. "이상 없음"이 아니다 |

전달 실패는 예외로 올리지 않는다. 대신 숨기지도 않는다. 발신 기록에 남기고,
표준오류에 쓰고, 종료 코드를 1 로 한다.

시계를 직접 읽는 곳은 이 파일의 `parse_now` 하나다. 나머지는 전부 시각을 인자로 받는다.
"""

import argparse
import datetime as dt
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..settings import ALERT_WEBHOOK, HEARTBEAT_URL, optional_settings
from .conditions import (
    DEFAULT_DATA_DIR,
    DEFAULT_MAX_RUN_AGE,
    DEFAULT_RUN_GRACE,
    Assessment,
    assess,
)
from .outbox import DEFAULT_RENOTIFY, OUTBOX_FILE, AlertOutbox, Plan, Reason
from .sinks import (
    ConsoleSink,
    Sink,
    Transport,
    WebhookSink,
    address_problem,
    deliver,
    ping_heartbeat,
)
from .sinks import urlopen_transport as default_transport

EXIT_OK = 0
EXIT_ACTION_NEEDED = 1
EXIT_UNKNOWN = 2

_REASON_LABEL = {
    Reason.NEW: "새 알림",
    Reason.RETRY: "재전송, 직전 전달 실패",
    Reason.REMINDER: "재알림",
}


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    # 판정을 끝냈고, 운영자에게 가야 할 알림 가운데 전달되지 않은 것이 없다. 운영자가
    # 아는 내용이 최신이다.
    operator_is_current: bool


def parse_now(value: str | None) -> dt.datetime:
    """시각을 정한다. 주지 않으면(None) 지금이고, 시간대가 없으면 UTC 로 읽는다.

    일지와 대장의 시각에는 시간대가 있다. 시간대 없는 시각과는 비교할 수 없다.

    `--now` 의 값도 argparse 가 이 함수로 읽는다. 읽을 수 없는 값은 ValueError 이고
    argparse 가 사용법 오류(종료 코드 2)로 바꾼다. 빈 문자열도 읽을 수 없는 값이다.
    "주지 않음"으로 읽으면 시각을 고정하려던 호출이 조용히 실제 시계로 돈다.
    """
    if value is None:
        return dt.datetime.now(dt.UTC)
    now = dt.datetime.fromisoformat(value)
    return now if now.tzinfo else now.replace(tzinfo=dt.UTC)


def tolerate_console_encoding() -> None:
    """표준출력이 실을 수 없는 글자를 만나도 죽지 않게 한다.

    출력은 한글이다. 표준출력이 ASCII 나 Latin-1 이면 첫 줄을 찍다가 죽고, 그 뒤에 있는
    웹훅과 생존 신호는 불리지도 않는다. 콘솔 문제가 다른 채널을 막으면 안 된다. 실을 수
    없는 글자는 `\\uXXXX` 로 바꿔 내보낸다. 표준오류는 원래 그렇게 동작한다.
    """
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="backslashreplace")


def _when(instant: dt.datetime | None) -> str:
    return instant.isoformat(timespec="minutes") if instant else "알 수 없다"


def render_message(plan: Plan, assessment: Assessment, now: dt.datetime) -> str:
    """한 번의 점검에서 보낼 조건을 메시지 하나로 묶는다.

    조건마다 무엇이, 언제부터, 무엇을 실행하면 되는지를 적는다. 받은 사람이 다른
    화면을 열지 않고도 다음 행동을 알 수 있어야 한다.
    """
    lines = [f"[FinGate] 조치가 필요한 조건 {len(plan.to_send)}건 ({_when(now)} 점검)"]
    for index, (alert, reason) in enumerate(plan.to_send, start=1):
        lines += [
            "",
            f"{index}. {alert.kind} {alert.subject} [{_REASON_LABEL[reason]}]",
            f"   무엇: {alert.summary}",
            f"   언제부터: {_when(alert.since)}",
            f"   조치: {alert.action}",
        ]
    still_open = len(plan.quiet) + len(plan.carried) - len(plan.undelivered)
    if still_open:
        lines += ["", f"이미 알린 조건 {still_open}건도 그대로 열려 있다."]
    if plan.undelivered:
        # 받은 적 없는 조건을 "이미 알린 조건"으로 세면 받는 사람은 그것을 찾지 못한다.
        lines += [
            "",
            f"아직 전달하지 못한 조건 {len(plan.undelivered)}건도 열려 있다. "
            "이번 점검에서 판정하지 못해 다시 보내지 못했다.",
        ]
    if assessment.unknown:
        lines.append("")
        lines += [f"판단하지 못한 것: {reason}" for reason in assessment.unknown]
    return "\n".join(lines)


def _print_standing(plan: Plan) -> None:
    """이번에 보내지 않은 것도 화면에는 보인다. 콘솔은 항상 전체 상태를 낸다."""
    if plan.quiet:
        print("이미 알린 조건 (재알림 간격 전이라 다시 보내지 않았다):")
        for alert in plan.quiet:
            print(f"  - {alert.key}  {alert.summary}")
            print(f"    조치: {alert.action}")
    delivered = [key for key in plan.carried if key not in plan.undelivered]
    if delivered:
        print("이번에 판정하지 못해 열린 채로 둔 조건:")
        for key in delivered:
            print(f"  - {key}")
    if plan.undelivered:
        print("아직 전달하지 못한 조건 (이번에 판정하지 못해 다시 보내지도 못했다):")
        for key in plan.undelivered:
            print(f"  - {key}")
    if plan.resolved:
        print("해소된 조건:")
        for key in plan.resolved:
            print(f"  - {key}")


def check(
    data_dir: Path,
    now: dt.datetime,
    *,
    webhook_url: str = "",
    transport: Transport = default_transport,
    max_run_age: dt.timedelta = DEFAULT_MAX_RUN_AGE,
    renotify: dt.timedelta = DEFAULT_RENOTIFY,
    run_grace: dt.timedelta = DEFAULT_RUN_GRACE,
    problems: Sequence[str] = (),
) -> Outcome:
    """판정하고, 필요한 알림을 보내고, 결과를 화면에 낸다.

    `fingate-watch` 와 `fingate-run` 의 끝이 같은 함수를 쓴다. 판정이 두 벌이면
    두 명령이 같은 상태를 다르게 말한다.

    `problems` 는 호출자가 판정 전에 이미 알게 된 문제다(예: 설정 파일을 읽지 못했다).
    조건은 아니지만 사람이 고쳐야 하므로 표준오류에 쓰고 종료 코드를 1 이상으로 한다.
    """
    data_dir = Path(data_dir)
    assessment = assess(data_dir, now, max_run_age=max_run_age, run_grace=run_grace)
    print(f"운영자 판정 ({_when(now)} 점검)")
    for reason in assessment.unknown:
        print(f"판단 불가: {reason}", file=sys.stderr)
    for note in assessment.notes:
        print(f"참고: {note}")

    sinks: list[Sink] = [ConsoleSink()]
    if webhook_url:
        sinks.append(WebhookSink(webhook_url, transport))

    # 디렉터리가 없으면 판정한 종류가 없으므로 보낼 것도 적을 것도 없다. 발신 기록은
    # 읽기만 하고, 읽기는 아무것도 만들지 않는다.
    outbox = AlertOutbox(data_dir / OUTBOX_FILE)
    outbox_problems: list[str] = list(problems)
    try:
        plan = outbox.plan(assessment, now, renotify, sinks=[sink.name for sink in sinks])
    except OSError as error:
        # 발신 기록을 읽지 못하면 무엇을 보냈는지 모른다. 보내지 않은 것으로 읽는다.
        # 기록 파일 하나가 깨졌다고 알림까지 멈추면 그 파일이 모든 신호를 막는다.
        plan = Plan(to_send=tuple((alert, Reason.NEW) for alert in assessment.alerts))
        outbox_problems.append(
            f"발신 기록을 읽을 수 없다 ({type(error).__name__}). 전부 새 알림으로 보낸다."
        )

    failures = []
    deliveries = ()
    if plan.to_send:
        deliveries = deliver(sinks, render_message(plan, assessment, now))
        failures = [delivery for delivery in deliveries if not delivery.ok]
    try:
        if plan.to_send:
            outbox.record_notified(plan.to_send, deliveries, now)
        if plan.resolved:
            outbox.record_resolved(plan.resolved, now)
    except OSError as error:
        outbox_problems.append(
            f"발신 기록을 쓸 수 없다 ({type(error).__name__}). "
            "다음 점검에서 같은 알림이 다시 나간다."
        )
    _print_standing(plan)

    if not webhook_url:
        print(f"웹훅: 설정되지 않았다 ({ALERT_WEBHOOK}). 이 출력을 보는 사람만 안다.")
    elif plan.to_send and not failures:
        print("웹훅: 전달했다.")
    for failure in failures:
        print(
            f"알림 전달 실패: {failure.sink} ({failure.detail}). 다음 점검에서 다시 보낸다.",
            file=sys.stderr,
        )
    for problem in outbox_problems:
        print(problem, file=sys.stderr)

    open_count = len(assessment.alerts) + len(plan.carried)
    if assessment.unknown:
        print("결과: 판단할 수 없다. 이상이 없다는 뜻이 아니다.")
        exit_code = EXIT_UNKNOWN
    elif open_count or failures or outbox_problems:
        print(f"결과: 조치가 필요하다. 열린 조건 {open_count}건.")
        exit_code = EXIT_ACTION_NEEDED
    else:
        print("결과: 조치할 것이 없다.")
        exit_code = EXIT_OK
    return Outcome(
        exit_code,
        operator_is_current=not assessment.unknown and not failures and not plan.undelivered,
    )


def _beat(outcome: Outcome, heartbeat_url: str, transport: Transport) -> None:
    """감시가 돌고 있다는 신호를 바깥에 보낸다.

    감시가 죽으면 감시 스스로는 알릴 수 없다. 신호가 끊긴 것을 알아채는 일은 바깥의
    서비스가 한다. 그래서 판단하지 못했거나 전달되지 않은 알림이 남아 있으면 보내지
    않는다. 그때는 운영자가 아는 내용이 최신이 아니므로, 바깥에서도 끊긴 것으로 보여야 한다.
    """
    if not heartbeat_url:
        print(f"생존 신호: 설정되지 않았다 ({HEARTBEAT_URL}). 감시가 멈춰도 알 방법이 없다.")
        return
    if not outcome.operator_is_current:
        print("생존 신호: 보내지 않았다. 판단하지 못했거나 전달되지 않은 알림이 있다.")
        return
    result = ping_heartbeat(heartbeat_url, transport)
    if result.ok:
        print("생존 신호: 보냈다.")
    else:
        print(f"생존 신호 전송 실패 ({result.detail}).", file=sys.stderr)


def _hours(value: str) -> dt.timedelta:
    hours = float(value)
    if hours <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    try:
        return dt.timedelta(hours=hours)
    except OverflowError:
        # inf 는 float 로는 읽히지만 기간이 되지 못한다. argparse 는 이 예외를 사용법
        # 오류로 바꿔 주지 않는다.
        raise argparse.ArgumentTypeError("is too large") from None


def main(argv: list[str] | None = None, *, transport: Transport = default_transport) -> int:
    tolerate_console_encoding()
    parser = argparse.ArgumentParser(
        prog="fingate-watch",
        description="지금 상태를 판정하고 필요한 알림을 보낸다. 종료 코드: 0 조치 없음, "
        "1 조치 필요, 2 판단 불가.",
    )
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument(
        "--max-run-age-hours",
        type=_hours,
        default=DEFAULT_MAX_RUN_AGE,
        help="마지막 완료가 이보다 오래되면 RUN_MISSED (기본 26)",
    )
    parser.add_argument(
        "--renotify-hours",
        type=_hours,
        default=DEFAULT_RENOTIFY,
        help="열린 조건을 다시 알리는 간격 (기본 24)",
    )
    parser.add_argument("--now", dest="at", type=parse_now, default=None, help="ISO8601, 테스트용")
    args = parser.parse_args(argv)

    # 수집기 인증키는 읽지 않는다. 감시는 인증키가 없는 기계에서도 돌아야 한다.
    names = (ALERT_WEBHOOK, HEARTBEAT_URL)
    problems: list[str] = []
    env_unreadable = False
    try:
        settings = optional_settings(args.env, names)
    except (OSError, UnicodeDecodeError) as error:
        # 읽을 수 없는 .env 는 파이프라인도 죽인다. 감시까지 같은 파일로 죽으면 그 죽음을
        # 알릴 주체가 없다. 환경변수만으로 끝까지 가고, 파일이 깨졌다는 사실은 숨기지 않는다.
        env_unreadable = True
        settings = optional_settings(None, names)
        problems.append(f"설정 파일을 읽을 수 없다 ({type(error).__name__}). 환경변수만 쓴다.")
    for name in names:
        # 보낼 것이 없는 날에도 틀린 주소는 드러낸다. 이름만 적고 주소는 적지 않는다.
        problem = address_problem(settings[name]) if name in settings else ""
        if problem:
            problems.append(f"{name}: {problem}. 이 주소로는 아무것도 가지 않는다.")
    outcome = check(
        args.data_dir,
        args.at or parse_now(None),
        webhook_url=settings.get(ALERT_WEBHOOK, ""),
        transport=transport,
        max_run_age=args.max_run_age_hours,
        renotify=args.renotify_hours,
        problems=problems,
    )
    if env_unreadable and ALERT_WEBHOOK not in settings:
        # 파일 안에 웹훅 주소가 있었는지 알 수 없다. 알릴 곳을 모르는 채로 보낸 생존
        # 신호는 "운영자가 최신 내용을 안다"는 뜻이 되지 못한다.
        outcome = Outcome(outcome.exit_code, operator_is_current=False)
    _beat(outcome, settings.get(HEARTBEAT_URL, ""), transport)
    return outcome.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
