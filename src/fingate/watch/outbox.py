"""발신 기록과 재알림 판단. `data/alerts.jsonl` 이 원본이다.

같은 문제를 점검마다 다시 보내면 알림은 소음이 되고, 소음이 된 채널은 아무도 보지
않는다. 그래서 무엇을 언제 보냈는지 남기고, 다음 점검이 그것을 읽어 보낼지 정한다.

| 상태 | 동작 |
|---|---|
| 처음 보는 조건, 또는 해소된 뒤 다시 나타난 조건 | 보낸다 (`new`) |
| 열려 있고, 직전 발신이 실패했다 | 다시 보낸다 (`retry`) |
| 열려 있고, 지금 설정된 채널 중 한 번도 받지 못한 채널이 있다 | 보낸다 (`new`) |
| 열려 있고, 마지막 발신 후 재알림 간격이 지났다 | 다시 보낸다 (`reminder`) |
| 열려 있고, 간격이 지나지 않았다 | 보내지 않는다 |
| 열려 있었는데 이번 판정에 없다 | 그 종류를 실제로 판정했을 때만 해소로 기록한다 |

"보냈다"는 채널마다 따로 센다. 웹훅 없이 화면에만 나간 조건은 웹훅에는 처음 보는
조건이다. 한데 묶어 세면, 주소를 나중에 넣었거나 감시 쪽에만 넣은 웹훅은 재알림
간격이 지날 때까지 그 조건을 받지 못한다.

승인 대장과 같이 append-only 이고 상태는 재생해서 얻는다.

읽을 수 없는 줄은 없는 기록으로 읽는다. 발신 기록이 잘렸으면 보내지 않은 것이 되어
같은 알림이 한 번 더 나간다. 해소 기록이 잘렸으면 조건이 열린 채로 남아 다음 점검이
해소를 다시 적는다. 반대로 읽으면(보낸 것으로, 해소된 것으로) 알림 하나가 사라진다.
중복은 불편이고 누락은 사고다.

이 모듈은 디렉터리를 만들지 않는다. 감시가 쓰는 파일이기 때문이다.
"""

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .conditions import Alert, Assessment
from .jsonl import append_line, parse_instant, read_lines
from .sinks import Delivery

OUTBOX_FILE = "alerts.jsonl"
# 설계 판단이다. 하루에 한 번은 열린 문제를 다시 떠올리게 한다.
DEFAULT_RENOTIFY = dt.timedelta(hours=24)


class Reason(StrEnum):
    NEW = "new"
    RETRY = "retry"
    REMINDER = "reminder"


@dataclass(frozen=True)
class OpenAlert:
    """재생으로 얻은, 아직 열려 있는 조건 하나."""

    key: str
    kind: str
    opened_at: dt.datetime
    last_notified_at: dt.datetime
    last_delivered: bool
    # 열린 뒤로 이 조건을 한 번이라도 받은 채널.
    delivered_to: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Plan:
    to_send: tuple[tuple[Alert, Reason], ...] = ()
    # 열려 있고 이번에는 보내지 않는 조건.
    quiet: tuple[Alert, ...] = ()
    resolved: tuple[str, ...] = ()
    # 이번에 판정하지 못한 종류라서 열린 채로 둔 조건. 보지 못한 것은 사라진 것이 아니다.
    carried: tuple[str, ...] = ()
    # carried 가운데 지금 설정된 채널에 전달된 적이 없는 것. 판정하지 못했으므로 다시
    # 보내지도 못한다. 이것이 남아 있으면 운영자가 아는 내용은 최신이 아니다.
    undelivered: tuple[str, ...] = ()


class AlertOutbox:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def open_alerts(self) -> dict[str, OpenAlert]:
        state: dict[str, OpenAlert] = {}
        for entry in read_lines(self._path):
            _apply(state, entry)
        return state

    def plan(
        self,
        assessment: Assessment,
        now: dt.datetime,
        renotify: dt.timedelta,
        sinks: Iterable[str] = (),
    ) -> Plan:
        """이번 점검에서 무엇을 보내고 무엇을 해소로 적을지 정한다. 아무것도 쓰지 않는다.

        `sinks` 는 지금 설정된 채널의 이름이다. 그중 하나라도 받은 적이 없는 조건은
        그 채널에는 새 조건이므로 보낸다.
        """
        configured = frozenset(sinks)
        open_alerts = self.open_alerts()
        to_send: list[tuple[Alert, Reason]] = []
        quiet: list[Alert] = []
        for alert in assessment.alerts:
            known = open_alerts.pop(alert.key, None)
            if known is None:
                to_send.append((alert, Reason.NEW))
            elif not known.last_delivered:
                to_send.append((alert, Reason.RETRY))
            elif not configured <= known.delivered_to:
                to_send.append((alert, Reason.NEW))
            elif now - known.last_notified_at >= renotify:
                to_send.append((alert, Reason.REMINDER))
            else:
                quiet.append(alert)

        # 남은 것은 열려 있었는데 이번 판정에 없는 조건이다.
        resolved = [k for k, v in open_alerts.items() if v.kind not in assessment.skipped_kinds]
        carried = [k for k, v in open_alerts.items() if v.kind in assessment.skipped_kinds]
        undelivered = [
            key
            for key in carried
            if not open_alerts[key].last_delivered
            or not configured <= open_alerts[key].delivered_to
        ]
        return Plan(
            tuple(to_send), tuple(quiet), tuple(resolved), tuple(carried), tuple(undelivered)
        )

    def record_notified(
        self,
        sent: Iterable[tuple[Alert, Reason]],
        deliveries: Iterable[Delivery],
        now: dt.datetime,
    ) -> None:
        """보낸 조건마다 한 줄을 남긴다. 한 번의 점검은 메시지 하나이므로 전달 결과는 같다."""
        results = [
            {"sink": delivery.sink, "ok": delivery.ok, "detail": delivery.detail}
            for delivery in deliveries
        ]
        for alert, reason in sent:
            append_line(
                self._path,
                {
                    "event": "notified",
                    "at": now.isoformat(),
                    "key": alert.key,
                    "kind": alert.kind,
                    "subject": alert.subject,
                    "reason": str(reason),
                    "summary": alert.summary,
                    "since": alert.since.isoformat() if alert.since else None,
                    "deliveries": results,
                },
            )

    def record_resolved(self, keys: Iterable[str], now: dt.datetime) -> None:
        for key in keys:
            append_line(self._path, {"event": "resolved", "at": now.isoformat(), "key": key})


def _apply(state: dict[str, OpenAlert], entry: dict | None) -> None:
    """사건 하나를 상태에 반영한다. 읽을 수 없으면 없는 기록으로 둔다."""
    if entry is None:
        return
    try:
        event = entry["event"]
        key = str(entry["key"])
        at = parse_instant(entry["at"])
        if event == "resolved":
            state.pop(key, None)
        elif event == "notified":
            deliveries = entry["deliveries"]
            previous = state.get(key)
            received = frozenset(str(d["sink"]) for d in deliveries if d["ok"])
            state[key] = OpenAlert(
                key=key,
                # subject 에 콜론이 들어갈 수 있으므로(dart:00113058) 기록된 종류를 쓴다.
                kind=str(entry.get("kind") or key.split(":", 1)[0]),
                opened_at=previous.opened_at if previous else at,
                last_notified_at=at,
                # 전달 결과가 하나도 없는 기록은 전달된 것으로 치지 않는다.
                last_delivered=bool(deliveries) and all(d["ok"] for d in deliveries),
                delivered_to=(previous.delivered_to if previous else frozenset()) | received,
            )
    except (KeyError, TypeError, ValueError, AttributeError):
        return
