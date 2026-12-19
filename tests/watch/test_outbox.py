"""발신 기록과 재알림 판단 테스트.

같은 문제를 점검마다 다시 보내면 알림은 소음이 되고, 소음이 된 채널은 아무도 보지
않는다. 반대로 한 번 보내고 잊으면 실패한 전달과 오래 방치된 문제가 묻힌다.

발신 기록은 append-only 이고 상태는 재생해서 얻는다. 판정을 건너뛴 종류의 조건을
해소로 적으면 안 된다. 보지 못한 것과 사라진 것은 다르다.
"""

import datetime as dt
import json

from fingate.watch.conditions import (
    PENDING_APPROVAL,
    RUN_FAILED,
    RUN_MISSED,
    SERVING_STALE,
    Alert,
    Assessment,
)
from fingate.watch.outbox import AlertOutbox, Reason
from fingate.watch.sinks import Delivery

NOW = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC)
HOUR = dt.timedelta(hours=1)
DAY = dt.timedelta(hours=24)

MISSED = Alert(RUN_MISSED, "pipeline", "완료된 실행 기록이 없다", None, "uv run fingate-run")
STALE = Alert(SERVING_STALE, "base_rate_daily", "최신 관측이 오래됐다", NOW, "uv run fingate-run")
DELIVERED = (Delivery("console", True, ""), Delivery("webhook", True, "HTTP 200"))
WEBHOOK_DOWN = (Delivery("console", True, ""), Delivery("webhook", False, "HTTP 500"))
CONSOLE_ONLY = (Delivery("console", True, ""),)
BOTH_SINKS = ("console", "webhook")


def _outbox(tmp_path) -> AlertOutbox:
    return AlertOutbox(tmp_path / "alerts.jsonl")


def _check(tmp_path, alerts, at, *, deliveries=DELIVERED, skipped=frozenset(), sinks=()):
    """점검 한 번: 계획하고, 보낸 결과와 해소를 기록한다."""
    outbox = _outbox(tmp_path)
    plan = outbox.plan(Assessment(tuple(alerts), skipped_kinds=skipped), at, DAY, sinks=sinks)
    if plan.to_send:
        outbox.record_notified(plan.to_send, deliveries, at)
    if plan.resolved:
        outbox.record_resolved(plan.resolved, at)
    return plan


def _events(tmp_path) -> list[dict]:
    text = (tmp_path / "alerts.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def _reasons(plan) -> list[tuple[str, Reason]]:
    return [(alert.key, reason) for alert, reason in plan.to_send]


def test_planning_reads_without_creating_the_record(tmp_path):
    outbox = AlertOutbox(tmp_path / "missing" / "alerts.jsonl")
    plan = outbox.plan(Assessment((MISSED,)), NOW, DAY)
    assert _reasons(plan) == [("RUN_MISSED:pipeline", Reason.NEW)]
    assert not (tmp_path / "missing").exists()


def test_a_condition_seen_for_the_first_time_is_sent_as_new(tmp_path):
    plan = _check(tmp_path, [MISSED, STALE], NOW)
    assert _reasons(plan) == [
        ("RUN_MISSED:pipeline", Reason.NEW),
        ("SERVING_STALE:base_rate_daily", Reason.NEW),
    ]


def test_an_open_condition_is_not_sent_again_before_the_renotify_interval(tmp_path):
    _check(tmp_path, [MISSED], NOW)
    plan = _check(tmp_path, [MISSED], NOW + DAY - dt.timedelta(minutes=1))
    assert plan.to_send == ()
    assert plan.quiet == (MISSED,)
    assert plan.resolved == ()


def test_an_open_condition_is_sent_again_as_a_reminder_once_the_interval_has_passed(tmp_path):
    _check(tmp_path, [MISSED], NOW)
    plan = _check(tmp_path, [MISSED], NOW + DAY)
    assert _reasons(plan) == [("RUN_MISSED:pipeline", Reason.REMINDER)]


def test_the_reminder_interval_counts_from_the_last_notification(tmp_path):
    _check(tmp_path, [MISSED], NOW)
    _check(tmp_path, [MISSED], NOW + DAY)
    assert _check(tmp_path, [MISSED], NOW + DAY + HOUR).to_send == ()
    assert _reasons(_check(tmp_path, [MISSED], NOW + 2 * DAY)) == [
        ("RUN_MISSED:pipeline", Reason.REMINDER)
    ]


def test_a_failed_delivery_is_retried_at_the_next_check(tmp_path):
    _check(tmp_path, [MISSED], NOW, deliveries=WEBHOOK_DOWN)
    plan = _check(tmp_path, [MISSED], NOW + dt.timedelta(minutes=30))
    assert _reasons(plan) == [("RUN_MISSED:pipeline", Reason.RETRY)]


def test_a_retry_that_succeeds_is_not_retried_again(tmp_path):
    _check(tmp_path, [MISSED], NOW, deliveries=WEBHOOK_DOWN)
    _check(tmp_path, [MISSED], NOW + HOUR)
    assert _check(tmp_path, [MISSED], NOW + 2 * HOUR).to_send == ()


def test_a_condition_a_configured_sink_never_received_is_sent_as_new(tmp_path):
    """콘솔에만 나간 조건은 웹훅에는 처음 보는 조건이다.

    웹훅 없이 한 번 화면에 나갔다는 이유로 "이미 알린 조건"이 되면, 나중에 붙인 웹훅은
    재알림 간격이 지날 때까지 그 조건을 받지 못한다.
    """
    _check(tmp_path, [MISSED], NOW, deliveries=CONSOLE_ONLY, sinks=("console",))
    assert _check(tmp_path, [MISSED], NOW + HOUR, sinks=("console",)).to_send == ()

    plan = _check(tmp_path, [MISSED], NOW + 2 * HOUR, sinks=BOTH_SINKS)
    assert _reasons(plan) == [("RUN_MISSED:pipeline", Reason.NEW)]
    # 두 채널이 다 받은 뒤에는 다시 보내지 않는다.
    assert _check(tmp_path, [MISSED], NOW + 3 * HOUR, sinks=BOTH_SINKS).to_send == ()


def test_a_sink_that_received_the_condition_once_is_not_new_after_a_failed_reminder(tmp_path):
    """받은 적이 있는 채널의 전달 실패는 처음이 아니라 재전송이다."""
    _check(tmp_path, [MISSED], NOW, sinks=BOTH_SINKS)
    _check(tmp_path, [MISSED], NOW + DAY, deliveries=WEBHOOK_DOWN, sinks=BOTH_SINKS)
    plan = _check(tmp_path, [MISSED], NOW + DAY + HOUR, sinks=BOTH_SINKS)
    assert _reasons(plan) == [("RUN_MISSED:pipeline", Reason.RETRY)]
    assert _check(tmp_path, [MISSED], NOW + DAY + 2 * HOUR, sinks=BOTH_SINKS).to_send == ()


def test_a_reminder_through_fewer_sinks_does_not_forget_who_already_received_it(tmp_path):
    """웹훅 없이 돈 점검이 재알림을 콘솔로만 보내도, 웹훅이 이미 받았다는 사실은 남는다.

    마지막 기록만 보고 받은 채널을 정하면, 웹훅이 다시 붙은 다음 점검이 같은 조건을
    새 알림으로 또 보낸다.
    """
    _check(tmp_path, [MISSED], NOW, sinks=BOTH_SINKS)
    reminder = _check(tmp_path, [MISSED], NOW + DAY, deliveries=CONSOLE_ONLY, sinks=("console",))
    assert _reasons(reminder) == [("RUN_MISSED:pipeline", Reason.REMINDER)]
    assert _check(tmp_path, [MISSED], NOW + DAY + HOUR, sinks=BOTH_SINKS).to_send == ()
    received = _outbox(tmp_path).open_alerts()["RUN_MISSED:pipeline"].delivered_to
    assert received == frozenset(BOTH_SINKS)


def test_a_condition_that_disappears_is_recorded_as_resolved(tmp_path):
    _check(tmp_path, [MISSED, STALE], NOW)
    plan = _check(tmp_path, [MISSED], NOW + HOUR)
    assert plan.resolved == ("SERVING_STALE:base_rate_daily",)
    assert _events(tmp_path)[-1] == {
        "event": "resolved",
        "at": (NOW + HOUR).isoformat(),
        "key": "SERVING_STALE:base_rate_daily",
    }


def test_a_resolved_condition_that_comes_back_is_sent_as_new(tmp_path):
    _check(tmp_path, [STALE], NOW)
    _check(tmp_path, [], NOW + HOUR)
    plan = _check(tmp_path, [STALE], NOW + 2 * HOUR)
    assert _reasons(plan) == [("SERVING_STALE:base_rate_daily", Reason.NEW)]


def test_a_resolution_is_recorded_once(tmp_path):
    _check(tmp_path, [STALE], NOW)
    _check(tmp_path, [], NOW + HOUR)
    plan = _check(tmp_path, [], NOW + 2 * HOUR)
    assert plan.resolved == ()
    assert [event["event"] for event in _events(tmp_path)] == ["notified", "resolved"]


def test_a_condition_whose_kind_was_not_judged_is_carried_not_resolved(tmp_path):
    """창고가 잠겨 신선도를 못 본 점검에서, 열려 있던 신선도 조건이 사라진 것은 아니다."""
    _check(tmp_path, [MISSED, STALE], NOW)
    plan = _check(tmp_path, [], NOW + HOUR, skipped=frozenset({SERVING_STALE}))
    assert plan.resolved == ("RUN_MISSED:pipeline",)
    assert plan.carried == ("SERVING_STALE:base_rate_daily",)
    assert set(_outbox(tmp_path).open_alerts()) == {"SERVING_STALE:base_rate_daily"}


def test_a_notification_records_the_reason_and_each_sink_result(tmp_path):
    _check(tmp_path, [MISSED], NOW, deliveries=WEBHOOK_DOWN)
    (event,) = _events(tmp_path)
    assert event == {
        "event": "notified",
        "at": NOW.isoformat(),
        "key": "RUN_MISSED:pipeline",
        "kind": RUN_MISSED,
        "subject": "pipeline",
        "reason": "new",
        "summary": "완료된 실행 기록이 없다",
        "since": None,
        "deliveries": [
            {"sink": "console", "ok": True, "detail": ""},
            {"sink": "webhook", "ok": False, "detail": "HTTP 500"},
        ],
    }


def test_state_survives_a_new_outbox_instance(tmp_path):
    _check(tmp_path, [MISSED], NOW)
    state = AlertOutbox(tmp_path / "alerts.jsonl").open_alerts()["RUN_MISSED:pipeline"]
    assert state.opened_at == NOW
    assert state.last_notified_at == NOW
    assert state.last_delivered is True
    assert state.delivered_to == {"console", "webhook"}


def test_a_reminder_keeps_the_time_the_condition_first_opened(tmp_path):
    _check(tmp_path, [MISSED], NOW)
    _check(tmp_path, [MISSED], NOW + DAY)
    state = _outbox(tmp_path).open_alerts()["RUN_MISSED:pipeline"]
    assert state.opened_at == NOW
    assert state.last_notified_at == NOW + DAY


def test_a_truncated_notification_reads_as_not_sent_so_it_is_sent_again(tmp_path):
    """읽지 못한 발신을 보낸 것으로 치면 알림 하나가 사라진다. 중복은 불편이고 누락은 사고다."""
    with (tmp_path / "alerts.jsonl").open("ab") as handle:
        handle.write(b'{"event": "notified", "at": "2026-12-19T09:00:00+00:00", "key": "RUN_MI')
    plan = _check(tmp_path, [MISSED], NOW + HOUR)
    assert _reasons(plan) == [("RUN_MISSED:pipeline", Reason.NEW)]
    assert set(_outbox(tmp_path).open_alerts()) == {"RUN_MISSED:pipeline"}


def test_a_notification_with_no_delivery_results_reads_as_not_delivered(tmp_path):
    """어느 채널로도 갔다는 기록이 없으면 간 것이 아니다. 전달로 치면 재전송이 사라진다."""
    _check(tmp_path, [MISSED], NOW, deliveries=())
    assert _outbox(tmp_path).open_alerts()["RUN_MISSED:pipeline"].last_delivered is False
    plan = _check(tmp_path, [MISSED], NOW + HOUR)
    assert _reasons(plan) == [("RUN_MISSED:pipeline", Reason.RETRY)]


def test_a_truncated_resolution_leaves_the_condition_open(tmp_path):
    """해소를 쓰다 죽었으면 그 조건은 열린 채로 읽힌다. 다음 점검이 해소를 다시 적는다."""
    _check(tmp_path, [STALE], NOW)
    with (tmp_path / "alerts.jsonl").open("ab") as handle:
        handle.write(b'{"event": "resolved", "at": "2026-12-19T10:00')
    plan = _check(tmp_path, [], NOW + 2 * HOUR)
    assert plan.resolved == ("SERVING_STALE:base_rate_daily",)
    assert _outbox(tmp_path).open_alerts() == {}


def test_kinds_with_colons_in_the_subject_keep_their_kind(tmp_path):
    """재무 계열의 subject 에는 콜론이 있다 (dart:00113058). 종류를 잘못 읽으면 해소가 틀린다."""
    pending = Alert(PENDING_APPROVAL, "dart:00113058", "승인 대기 1건", NOW, "show")
    _check(tmp_path, [pending], NOW)
    plan = _check(tmp_path, [], NOW + HOUR, skipped=frozenset({RUN_FAILED, PENDING_APPROVAL}))
    assert plan.carried == ("PENDING_APPROVAL:dart:00113058",)
    assert plan.resolved == ()
