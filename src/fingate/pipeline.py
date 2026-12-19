"""파이프라인 실행 진입점.

수집 → 응답 계약 → 원본 보존 → 스키마 계약 → 품질 계약 → 승인 게이트 →
서빙 판정 → 적재를 한 번에 실행한다.

이 진입점이 없으면 저장소를 받은 사람이 README의 산출물을 재현할 수 없다.

실행은 일지로 감싸고, 끝나면 감시와 같은 판정을 한 번 돌려 운영자에게 알린다.
막았다는 사실이 이 명령을 띄운 터미널에만 남으면 무인 실행에서는 아무에게도 닿지 않는다.
"""

import argparse
import datetime as dt
import os
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .collect.dart import DartCollector, ReportCode
from .collect.ecos import ContractViolation, EcosCollector, EcosRequest
from .collect.pacing import Pacer
from .collect.raw_store import RawStore
from .collect.series import SERIES
from .contracts.financial_quality import check_financial_quality, financial_series_id
from .contracts.quality import check_quality
from .contracts.schema import normalize_ecos_rows
from .gate.ledger import ExceptionLedger
from .serve.snapshot import ServingStore, decide_serving
from .settings import ALERT_WEBHOOK, optional_settings, read_env_file
from .warehouse.indicators import resolve_indicators
from .warehouse.periods import quarter_of
from .warehouse.store import Warehouse, open_for_writing
from .watch.cli import check, parse_now, tolerate_console_encoding
from .watch.journal import JOURNAL_FILE, RunJournal
from .watch.sinks import Transport, urlopen_transport

Fetch = Callable[[str], bytes]

# 보험 5사. 수익 구조가 금리에 직결되어 두 소스의 조인이 의미를 갖는다.
INSURERS = {
    "00113058": "한화생명",
    "00135917": "한화손해보험",
    "00126256": "삼성생명",
    "00159102": "DB손해보험",
    "00164973": "현대해상",
}
REPORTS = (ReportCode.Q1, ReportCode.HALF, ReportCode.Q3, ReportCode.ANNUAL)

# DART 가 돌려준 적이 없는 공시. 5사 모두 2023년 1분기·반기 보고서에 013(조회된 데이타가
# 없습니다)을 돌려준다. 2026-09-07·08 에 보존한 원본 응답 52건에서 예외가 없었다. 이유는
# 확인하지 않았다. 매번 물으면 정상 실행에도 차단 10건이 남아 운영자 알림이 항상 켜져
# 있게 되고, 항상 켜진 알림은 아무도 보지 않는다. 묻지 않을 대상을 여기 선언한다.
# 선언하지 않은 공시의 013 은 전과 같이 차단으로 남는다.
ABSENT_FILINGS = frozenset({(2023, ReportCode.Q1), (2023, ReportCode.HALF)})
EXCEPTION_TTL = dt.timedelta(days=2)


@dataclass
class RunSummary:
    rate_rows: int = 0
    financial_rows: int = 0
    unmapped_rows: int = 0
    blocked_requests: int = 0
    blocked_financials: int = 0
    staged_exceptions: int = 0
    serving_states: dict[str, str] = field(default_factory=dict)


def _fetch_option(fetch: Fetch | None) -> dict[str, Fetch]:
    """주입받은 전송 계층만 넘긴다. 없으면 수집기가 자기 기본값(실제 호출)을 쓴다."""
    return {"fetch": fetch} if fetch is not None else {}


def load_credentials(env_path: Path) -> dict[str, str]:
    """환경변수를 우선하고, 없으면 .env를 읽는다. 값은 로그에 남기지 않는다."""
    credentials = {
        name: os.environ[name] for name in ("ECOS_API_KEY", "DART_API_KEY") if os.environ.get(name)
    }
    for name, value in read_env_file(env_path).items():
        credentials.setdefault(name, value)
    missing = [n for n in ("ECOS_API_KEY", "DART_API_KEY") if not credentials.get(n)]
    if missing:
        raise SystemExit(f"missing credentials: {missing} (see .env.example)")
    return credentials


def run(
    data_dir: Path,
    env_path: Path,
    rate_start: str,
    rate_end: str,
    years: tuple[int, ...],
    now: dt.datetime,
    *,
    ecos_fetch: Fetch | None = None,
    dart_fetch: Fetch | None = None,
    pacer: Pacer | None = None,
) -> RunSummary:
    """파이프라인을 한 번 돌리고, 시작과 끝을 실행 일지에 남긴다.

    죽은 파이프라인은 스스로 알릴 수 없다. 그래서 시작을 먼저 적고, 끝나면 결과를,
    죽으면 예외 타입 이름을 적는다. 감시는 이 기록으로 "돌지 않았다"와 "돌다가
    죽었다"를 가른다. 자격 증명 누락(SystemExit)과 중단(KeyboardInterrupt)도
    죽은 실행이므로 Exception 이 아니라 BaseException 을 받는다. 삼키지 않고 다시 올린다.

    `ecos_fetch`, `dart_fetch`, `pacer` 는 수집기의 전송 계층과 페이싱을 바꿔 끼운다.
    주지 않으면 실제 API 를 실제 간격으로 호출한다.
    """
    journal = RunJournal(data_dir / JOURNAL_FILE)
    run_id = journal.start(now)
    try:
        summary = _collect_and_load(
            data_dir, env_path, rate_start, rate_end, years, now, ecos_fetch, dart_fetch, pacer
        )
    except BaseException as error:
        try:
            journal.fail(run_id, now, type(error).__name__)
        except OSError:
            # 일지를 못 써도 원래 예외를 가리지 않는다. 시작 기록만 남은 실행은
            # 감시가 30분 뒤 실패로 본다.
            pass
        raise
    counts = asdict(summary)
    serving_states = counts.pop("serving_states")
    journal.complete(run_id, now, summary=counts, serving_states=serving_states)
    return summary


def _collect_and_load(
    data_dir: Path,
    env_path: Path,
    rate_start: str,
    rate_end: str,
    years: tuple[int, ...],
    now: dt.datetime,
    ecos_fetch: Fetch | None,
    dart_fetch: Fetch | None,
    pacer: Pacer | None,
) -> RunSummary:
    credentials = load_credentials(env_path)
    summary = RunSummary()

    raw = RawStore(data_dir / "raw")
    # 감시가 창고를 읽는 순간과 겹쳐도 죽지 않게, 잠겨 있으면 잠깐 기다렸다가 연다.
    warehouse = open_for_writing(data_dir / "fingate.duckdb")
    serving = ServingStore(data_dir / "serving")
    ledger = ExceptionLedger(data_dir / "audit.jsonl")
    as_of = now.date()

    ecos = EcosCollector(credentials["ECOS_API_KEY"], raw, pacer=pacer, **_fetch_option(ecos_fetch))
    monthly_start, monthly_end = rate_start[:6], rate_end[:6]

    for spec in SERIES:
        start, end = (rate_start, rate_end) if spec.cycle == "D" else (monthly_start, monthly_end)
        try:
            collected = ecos.collect(
                EcosRequest(
                    spec.stat_code,
                    spec.cycle,
                    start,
                    end,
                    item_code=spec.item_code,
                    end_row=5000,
                )
            )
        except ContractViolation as violation:
            summary.blocked_requests += 1
            summary.serving_states[spec.series_id] = f"blocked:{violation.code}"
            continue

        normalized = normalize_ecos_rows(spec, collected.rows, request_id=collected.raw.request_id)
        report = check_quality(spec, normalized.observations, as_of=as_of)
        decision = decide_serving(spec, report, normalized.observations, serving, ledger, now)
        summary.serving_states[spec.series_id] = str(decision.state)

        # 위반은 자동으로 막되, 사람이 판단할 수 있도록 대장에 올린다.
        if report.findings and not ledger.is_cleared(spec.series_id, now):
            ledger.stage(
                spec.series_id, report.findings, collected.raw.request_id, now, EXCEPTION_TTL
            )
            summary.staged_exceptions += 1

        if decision.is_current:
            summary.rate_rows += warehouse.load_observations(
                decision.observations, loaded_at=now
            ).inserted

    dart = DartCollector(credentials["DART_API_KEY"], raw, pacer=pacer, **_fetch_option(dart_fetch))
    for corp_code, corp_name in INSURERS.items():
        for year in years:
            for report_code in REPORTS:
                if (year, report_code) in ABSENT_FILINGS:
                    continue
                try:
                    financials = dart.collect_financials(corp_code, year, report_code)
                except ContractViolation as violation:
                    summary.blocked_requests += 1
                    # 건수만 세면 어느 회사 어느 분기가 막혔는지 운영자가 알 수 없다.
                    summary.serving_states[
                        f"{financial_series_id(corp_code)} {year}Q{quarter_of(report_code.value)}"
                    ] = f"blocked:{violation.code}"
                    continue

                # 재무도 금리와 같은 규율을 받는다. 서빙 테이블을 구동하는 쪽이
                # 이쪽이므로, 여기가 열려 있으면 게이트 전체가 반쪽이다.
                series_id = financial_series_id(corp_code)
                resolved, _ = resolve_indicators(report_code.value, financials.rows)
                report = check_financial_quality(
                    corp_code,
                    year,
                    report_code.value,
                    resolved,
                    previous_total_assets=warehouse.previous_total_assets(
                        corp_code, year, quarter_of(report_code.value)
                    ),
                )

                if not report.ok and not ledger.is_cleared(series_id, now):
                    ledger.stage(
                        series_id, report.findings, financials.raw.request_id, now, EXCEPTION_TTL
                    )
                    summary.staged_exceptions += 1
                    summary.blocked_financials += 1
                    summary.serving_states[
                        f"{series_id} {year}Q{quarter_of(report_code.value)}"
                    ] = "blocked:quality"
                    continue

                loaded = warehouse.load_financials(
                    corp_code=corp_code,
                    corp_name=corp_name,
                    bsns_year=year,
                    report_code=report_code.value,
                    rows=financials.rows,
                    request_id=financials.raw.request_id,
                    loaded_at=now,
                )
                summary.financial_rows += loaded.inserted
                summary.unmapped_rows += len(loaded.unmapped)

    # 끝에서 하는 판정은 창고를 읽기 전용으로 다시 연다. 쓰기 연결이 열려 있으면 열 수 없다(T-11).
    warehouse.close()
    return summary


def main(
    argv: list[str] | None = None,
    *,
    ecos_fetch: Fetch | None = None,
    dart_fetch: Fetch | None = None,
    pacer: Pacer | None = None,
    transport: Transport = urlopen_transport,
) -> int:
    # 적재를 끝낸 실행이 요약을 찍다 죽으면 종료 코드가 바뀌고 끝의 판정도 돌지 않는다.
    tolerate_console_encoding()
    parser = argparse.ArgumentParser(prog="fingate-run")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--rate-start", default="20230101")
    parser.add_argument("--rate-end", default=None, help="YYYYMMDD. 주지 않으면 오늘")
    parser.add_argument("--years", default="2023,2024,2025")
    parser.add_argument("--now", type=parse_now, default=None, help="ISO8601, 테스트용")
    args = parser.parse_args(argv)

    now = args.now or parse_now(None)
    # 시각을 고정했으면 수집 구간의 끝도 그 시각에서 나온다. 고정하지 않았을 때는
    # 전과 같이 이 기계의 오늘 날짜다.
    today = now.date() if args.now else dt.date.today()
    summary = run(
        data_dir=args.data_dir,
        env_path=args.env,
        rate_start=args.rate_start,
        rate_end=args.rate_end or today.strftime("%Y%m%d"),
        years=tuple(int(y) for y in args.years.split(",")),
        now=now,
        ecos_fetch=ecos_fetch,
        dart_fetch=dart_fetch,
        pacer=pacer,
    )

    print(f"금리 적재      {summary.rate_rows:>7,}행")
    print(f"재무지표 적재  {summary.financial_rows:>7,}행")
    print(f"미매핑 기록    {summary.unmapped_rows:>7,}건")
    print(f"계약 차단      {summary.blocked_requests:>7,}건")
    print(f"재무 품질 차단 {summary.blocked_financials:>7,}건")
    print(f"승인 대기 생성 {summary.staged_exceptions:>7,}건")
    print("서빙 상태:")
    for series_id, state in sorted(summary.serving_states.items()):
        print(f"  {series_id:<30}{state}")

    # 세는 것은 읽기다. 쓰기용으로 열면 감시가 창고를 읽는 순간에 거부당해, 적재를 끝낸
    # 실행이 실패로 끝나고 아래 판정도 돌지 않는다. 아래 판정도 창고를 읽기 전용으로
    # 다시 열므로 이 연결은 닫아 둔다.
    with Warehouse(args.data_dir / "fingate.duckdb", read_only=True) as warehouse:
        print(f"\n서빙 테이블 {len(warehouse.serving_rows()):,}행")

    print()
    _tell_operator(args.data_dir, args.env, now, transport)
    return 0


def _tell_operator(data_dir: Path, env_path: Path, now: dt.datetime, transport: Transport) -> None:
    """감시와 같은 판정을 한 번 돌리고 필요한 알림을 보낸다.

    종료 코드에는 반영하지 않는다. 틀린 값을 막은 실행은 성공한 실행이다. 조치가
    필요하다는 사실은 출력과 알림으로 가고, 놓쳐도 다음 `fingate-watch` 가 같은
    상태를 다시 읽는다. 같은 이유로 판정이 실패해도 실행을 실패로 만들지 않는다.

    생존 신호는 보내지 않는다. 그것은 감시가 돌고 있다는 신호이므로, 파이프라인이
    대신 보내면 감시가 죽은 것을 가린다.
    """
    try:
        webhook_url = optional_settings(env_path, (ALERT_WEBHOOK,)).get(ALERT_WEBHOOK, "")
        check(data_dir, now, webhook_url=webhook_url, transport=transport)
    except Exception as error:  # noqa: BLE001 - 알림이 파이프라인을 죽이면 안 된다
        print(f"운영자 판정을 끝내지 못했다 ({type(error).__name__})", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
