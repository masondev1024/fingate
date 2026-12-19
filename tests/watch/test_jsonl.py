"""append-only 로그 읽고 쓰기 테스트.

프로세스가 쓰는 도중 죽으면 마지막 줄이 잘린 채 남는다. 그 한 줄 때문에 재생이
죽으면 감시 전체가 멈추고, 잘린 줄 하나가 모든 신호를 막는다.

읽기는 아무것도 만들지 않아야 한다. 감시가 없는 파일을 만들면 "아무것도 없음"이
"이상 없음"으로 읽힌다.
"""

import datetime as dt

from fingate.watch.jsonl import append_line, parse_instant, read_lines


def test_a_missing_log_reads_as_empty_and_is_not_created(tmp_path):
    path = tmp_path / "missing" / "log.jsonl"
    assert read_lines(path) == []
    assert not path.parent.exists()


def test_appended_entries_come_back_in_order(tmp_path):
    path = tmp_path / "log.jsonl"
    append_line(path, {"n": 1, "text": "한글"})
    append_line(path, {"n": 2})
    assert read_lines(path) == [{"n": 1, "text": "한글"}, {"n": 2}]


def test_a_truncated_last_line_is_reported_as_unreadable_instead_of_crashing(tmp_path):
    path = tmp_path / "log.jsonl"
    append_line(path, {"n": 1})
    with path.open("ab") as handle:
        handle.write(b'{"n": 2, "te')
    assert read_lines(path) == [{"n": 1}, None]


def test_a_line_cut_inside_a_multibyte_character_does_not_crash(tmp_path):
    """한글은 여러 바이트다. 글자 중간에서 잘리면 디코딩부터 실패한다."""
    path = tmp_path / "log.jsonl"
    append_line(path, {"n": 1})
    whole = '{"text": "한글"}'.encode()
    with path.open("ab") as handle:
        handle.write(whole[: whole.index("한".encode()) + 1])
    assert read_lines(path) == [{"n": 1}, None]


def test_a_line_that_is_not_an_object_is_unreadable(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_text('[1, 2]\n"text"\n{"n": 1}\n', encoding="utf-8")
    assert read_lines(path) == [None, None, {"n": 1}]


def test_blank_lines_are_not_entries(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_text('\n{"n": 1}\n\n', encoding="utf-8")
    assert read_lines(path) == [{"n": 1}]


def test_appending_after_a_truncated_line_starts_on_a_new_line(tmp_path):
    """잘린 줄 뒤에 그대로 이어 쓰면 다음 기록까지 같은 줄에 붙어 함께 읽을 수 없게 된다."""
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"n": 1}\n{"n": 2, "te')
    append_line(path, {"n": 3})
    assert read_lines(path) == [{"n": 1}, None, {"n": 3}]


def test_appending_does_not_create_a_missing_directory(tmp_path):
    """디렉터리를 만들지는 쓰는 쪽이 정한다. 감시는 만들면 안 되고 파이프라인은 만들어야 한다."""
    path = tmp_path / "missing" / "log.jsonl"
    try:
        append_line(path, {"n": 1})
    except FileNotFoundError:
        pass
    assert not path.parent.exists()


def test_an_instant_recorded_without_a_timezone_is_read_as_utc():
    """시간대가 있는 시각과 없는 시각은 비교할 수 없다. 그대로 돌려주면 비교하는 곳에서 죽는다."""
    naive = parse_instant("2026-12-19T10:00:00")
    assert naive == dt.datetime(2026, 12, 19, 10, 0, tzinfo=dt.UTC)
    kst = parse_instant("2026-12-19T19:00:00+09:00")
    assert kst == naive
    assert kst.utcoffset() == dt.timedelta(hours=9)
