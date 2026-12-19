"""실행 일지 테스트.

파이프라인이 언제 시작해 어떻게 끝났는지가 남아야 감시가 "돌지 않았다"와
"돌다가 죽었다"를 가를 수 있다. 일지는 로그가 원본이고 상태는 재생해서 얻는다.

예외 메시지는 남기지 않는다. 메시지에는 URL 이 들어갈 수 있고 URL 에는 인증키가 들어간다.
"""

import datetime as dt
import json

import pytest

from fingate.watch.journal import RunJournal, RunOutcome

NOW = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC)
LATER = NOW + dt.timedelta(minutes=2)


def _journal(tmp_path) -> RunJournal:
    return RunJournal(tmp_path / "runs.jsonl")


def _events(tmp_path) -> list[dict]:
    text = (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_opening_and_replaying_a_journal_creates_nothing(tmp_path):
    """감시가 일지를 읽는다. 읽는 것만으로 디렉터리가 생기면 안 된다."""
    journal = RunJournal(tmp_path / "missing" / "runs.jsonl")
    assert journal.runs() == ()
    assert not (tmp_path / "missing").exists()


def test_starting_a_run_creates_the_data_directory(tmp_path):
    """자격 증명 누락은 실행의 첫 줄에서 죽는다. 그 전에 시작이 기록돼 있어야 한다."""
    journal = RunJournal(tmp_path / "data" / "runs.jsonl")
    journal.start(NOW)
    assert (tmp_path / "data" / "runs.jsonl").exists()


def test_a_started_run_without_an_end_is_running(tmp_path):
    journal = _journal(tmp_path)
    run_id = journal.start(NOW)
    (run,) = journal.runs()
    assert run.run_id == run_id
    assert run.started_at == NOW
    assert run.outcome is RunOutcome.RUNNING
    assert run.ended_at is None


def test_a_completed_run_keeps_its_summary_and_serving_states(tmp_path):
    journal = _journal(tmp_path)
    run_id = journal.start(NOW)
    journal.complete(
        run_id,
        LATER,
        summary={"rate_rows": 12, "blocked_requests": 1},
        serving_states={"base_rate_daily": "fresh", "dart:00113058 2024Q3": "blocked:013"},
    )
    (run,) = journal.runs()
    assert run.outcome is RunOutcome.COMPLETED
    assert run.started_at == NOW
    assert run.ended_at == LATER
    assert run.summary == {"rate_rows": 12, "blocked_requests": 1}
    assert run.serving_states == {
        "base_rate_daily": "fresh",
        "dart:00113058 2024Q3": "blocked:013",
    }


def test_a_failed_run_records_the_exception_type_name(tmp_path):
    journal = _journal(tmp_path)
    run_id = journal.start(NOW)
    journal.fail(run_id, LATER, "SystemExit")
    (run,) = journal.runs()
    assert run.outcome is RunOutcome.FAILED
    assert run.error_type == "SystemExit"
    assert run.ended_at == LATER


def test_anything_that_is_not_a_type_name_is_refused_and_not_echoed(tmp_path):
    """메시지를 넘기는 실수가 일지에 인증키를 남기지 못하게 한다."""
    journal = _journal(tmp_path)
    run_id = journal.start(NOW)
    leaky = "URLError: https://ecos.bok.or.kr/api/StatisticSearch/SECRET_KEY/json"
    with pytest.raises(ValueError) as raised:
        journal.fail(run_id, LATER, leaky)
    assert "SECRET_KEY" not in str(raised.value)
    assert "SECRET_KEY" not in (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    assert journal.runs()[0].outcome is RunOutcome.RUNNING


def test_the_journal_is_append_only(tmp_path):
    journal = _journal(tmp_path)
    first = journal.start(NOW)
    journal.complete(first, LATER, summary={}, serving_states={})
    second = journal.start(LATER)
    journal.fail(second, LATER, "RuntimeError")
    assert [event["event"] for event in _events(tmp_path)] == [
        "started",
        "completed",
        "started",
        "failed",
    ]


def test_runs_replay_in_the_order_they_started_across_processes(tmp_path):
    first = _journal(tmp_path).start(NOW)
    second = _journal(tmp_path).start(LATER)
    assert [run.run_id for run in _journal(tmp_path).runs()] == [first, second]


def test_a_truncated_completion_does_not_make_the_run_look_completed(tmp_path):
    """끝난 기록을 쓰다 죽은 실행이다. 그 기록을 완료로 치면 죽은 실행이 정상으로 보인다."""
    journal = _journal(tmp_path)
    run_id = journal.start(NOW)
    with (tmp_path / "runs.jsonl").open("ab") as handle:
        handle.write(f'{{"event": "completed", "run_id": "{run_id}", "at": "2026-12'.encode())

    replay = journal.replay()
    assert replay.torn_tail is True
    assert replay.runs[0].outcome is RunOutcome.RUNNING


def test_a_truncated_line_followed_by_later_records_is_not_the_tail(tmp_path):
    journal = _journal(tmp_path)
    journal.start(NOW)
    with (tmp_path / "runs.jsonl").open("ab") as handle:
        handle.write(b'{"event": "comp')
    run_id = journal.start(LATER)
    journal.complete(run_id, LATER, summary={}, serving_states={})

    replay = journal.replay()
    assert replay.torn_tail is False
    assert [run.outcome for run in replay.runs] == [RunOutcome.RUNNING, RunOutcome.COMPLETED]


def test_a_record_with_missing_fields_is_treated_like_a_truncated_one(tmp_path):
    path = tmp_path / "runs.jsonl"
    path.write_text('{"event": "started", "run_id": "r1"}\n', encoding="utf-8")
    replay = RunJournal(path).replay()
    assert replay.runs == ()
    assert replay.torn_tail is True


def test_a_completion_whose_start_was_lost_still_counts_as_a_completed_run(tmp_path):
    path = tmp_path / "runs.jsonl"
    path.write_text(
        '{"event": "star\n'
        + json.dumps(
            {
                "event": "completed",
                "run_id": "r1",
                "at": LATER.isoformat(),
                "summary": {},
                "serving_states": {},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (run,) = RunJournal(path).runs()
    assert run.outcome is RunOutcome.COMPLETED
    assert run.started_at == LATER
