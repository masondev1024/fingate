"""테스트가 함께 쓰는 재료. 네트워크 없이 실제 파이프라인을 끝까지 돌린다.

수집기는 전송 계층을 주입받는다. 여기서 바꿔 끼우는 것은 응답 본문뿐이다. 계약,
게이트, 적재, 일지는 전부 실제 코드가 돈다. 우리 코드를 흉내 내는 것은 없다.

오류 본문은 2026-09-07 에 실제로 받은 것이다. 두 API 모두 HTTP 200 으로 돌려준다.
"""

import contextlib
import datetime as dt
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import fingate
from fingate.collect.pacing import Pacer
from fingate.collect.series import SERIES, SeriesSpec
from fingate.pipeline import RunSummary, run

Fetch = Callable[[str], bytes]

ECOS_INVALID_KEY = json.dumps(
    {
        "RESULT": {
            "CODE": "INFO-100",
            "MESSAGE": "인증키가 유효하지 않습니다. 인증키를 확인하십시오! "
            "인증키가 없는 경우 인증키를 신청하십시오!",
        }
    },
    ensure_ascii=False,
).encode("utf-8")
DART_INVALID_KEY = json.dumps(
    {"status": "010", "message": "등록되지 않은 인증키입니다."}, ensure_ascii=False
).encode("utf-8")
DART_NO_DATA = json.dumps(
    {"status": "013", "message": "조회된 데이타가 없습니다."}, ensure_ascii=False
).encode("utf-8")

# 대차가 맞고(100 = 60 + 40) 필수 지표가 다 있는 보고서. 분기마다 같은 값이라 급변도 없다.
DART_OK = json.dumps(
    {
        "status": "000",
        "message": "정상",
        "list": [
            {"sj_div": "BS", "fs_div": "CFS", "account_nm": "자산총계", "thstrm_amount": "100"},
            {"sj_div": "BS", "fs_div": "CFS", "account_nm": "부채총계", "thstrm_amount": "60"},
            {"sj_div": "BS", "fs_div": "CFS", "account_nm": "자본총계", "thstrm_amount": "40"},
            {"sj_div": "IS", "fs_div": "CFS", "account_nm": "당기순이익", "thstrm_amount": "5"},
        ],
    },
    ensure_ascii=False,
).encode("utf-8")

# 자산(100)이 부채(60) + 자본(30)과 맞지 않는 보고서. 재무 품질 계약에서 막힌다.
DART_UNBALANCED = json.dumps(
    {
        "status": "000",
        "message": "정상",
        "list": [
            {"sj_div": "BS", "fs_div": "CFS", "account_nm": "자산총계", "thstrm_amount": "100"},
            {"sj_div": "BS", "fs_div": "CFS", "account_nm": "부채총계", "thstrm_amount": "60"},
            {"sj_div": "BS", "fs_div": "CFS", "account_nm": "자본총계", "thstrm_amount": "30"},
            {"sj_div": "IS", "fs_div": "CFS", "account_nm": "당기순이익", "thstrm_amount": "5"},
        ],
    },
    ensure_ascii=False,
).encode("utf-8")

BASE_VALUE = 3.0
# 모든 계열의 급변 임계(0.75, 1.0)를 넘고 값 범위 안에 있는 변화폭.
JUMP = 2.0


def always(body: bytes) -> Fetch:
    return lambda url: body


def _spec_of(url: str) -> SeriesSpec:
    """ECOS 요청 경로에서 어느 계열을 물었는지 되찾는다."""
    parts = url.split("/StatisticSearch/", 1)[1].split("/")
    stat_code, cycle, item_code = parts[5], parts[6], parts[9]
    return next(
        spec
        for spec in SERIES
        if (spec.stat_code, spec.cycle, spec.item_code) == (stat_code, cycle, item_code)
    )


def _periods(spec: SeriesSpec, as_of: dt.date) -> list[str]:
    """신선도 SLA 안에 드는 최근 세 기간."""
    if spec.cycle == "D":
        return [(as_of - dt.timedelta(days=back)).strftime("%Y%m%d") for back in (3, 2, 1)]
    months = []
    year, month = as_of.year, as_of.month
    for _ in range(3):
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
        months.append(f"{year}{month:02d}")
    return sorted(months)


def healthy_ecos(as_of: dt.date, *, jump: Iterable[str] = ()) -> Fetch:
    """계약을 전부 통과하는 ECOS 응답. `jump` 에 든 계열만 마지막 값이 급변한다."""
    jumping = set(jump)

    def fetch(url: str) -> bytes:
        spec = _spec_of(url)
        periods = _periods(spec, as_of)
        values = [BASE_VALUE] * len(periods)
        if spec.series_id in jumping:
            values[-1] = BASE_VALUE + JUMP
        rows = [
            {
                "STAT_CODE": spec.stat_code,
                "ITEM_CODE1": spec.item_code,
                "UNIT_NAME": spec.source_unit,
                "TIME": period,
                "DATA_VALUE": str(value),
            }
            for period, value in zip(periods, values, strict=True)
        ]
        payload = {"StatisticSearch": {"list_total_count": len(rows), "row": rows}}
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    return fetch


def write_env(path: Path, text: str = "ECOS_API_KEY=test-ecos\nDART_API_KEY=test-dart\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_pipeline(
    data_dir: Path,
    now: dt.datetime,
    *,
    ecos: Fetch | None = None,
    dart: Fetch | None = None,
    years: tuple[int, ...] = (),
    env_path: Path | None = None,
) -> RunSummary:
    """실제 `run()` 을 돈다. 기본값은 전부 정상인 응답이다.

    기본으로는 재무 연도를 주지 않아 금리만 돈다. 재무 적재는 행마다 느려서, 재무가
    관심사가 아닌 테스트까지 그 시간을 내게 하지 않는다. 재무를 볼 테스트는 `years` 를 준다.
    """
    return run(
        data_dir=data_dir,
        env_path=env_path or write_env(data_dir.parent / "pipeline.env"),
        rate_start="20230101",
        rate_end=now.strftime("%Y%m%d"),
        years=years,
        now=now,
        ecos_fetch=ecos or healthy_ecos(now.date()),
        dart_fetch=dart or always(DART_OK),
        pacer=Pacer(0),
    )


_HOLD_THE_WAREHOUSE = """
import sys
import time

from fingate.warehouse.store import Warehouse

with Warehouse(sys.argv[1], read_only=True):
    print("holding", flush=True)
    time.sleep(float(sys.argv[2]))
"""


@contextlib.contextmanager
def reader_in_another_process(warehouse_path: Path, seconds: float) -> Iterator[None]:
    """다른 프로세스가 창고를 읽기 전용으로 쥔다. 감시가 신선도를 읽는 동안의 상태다.

    DuckDB 의 파일 잠금은 프로세스 사이에서만 걸린다. 같은 프로세스 안의 연결로는
    이 상황이 만들어지지 않으므로 실제 프로세스를 띄운다. `seconds` 가 지나면 스스로
    놓고, 그 전에 블록을 벗어나면 끝낸다.
    """
    # 띄운 프로세스도 지금 테스트하는 소스를 읽어야 한다.
    env = {**os.environ, "PYTHONPATH": str(Path(fingate.__file__).resolve().parents[1])}
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLD_THE_WAREHOUSE, str(warehouse_path), str(seconds)],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "holding", "창고를 쥐지 못했다"
        yield
    finally:
        process.kill()
        process.wait()
        process.stdout.close()
