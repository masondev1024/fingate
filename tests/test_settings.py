"""설정 읽기 테스트.

감시는 수집기 자격 증명이 없는 기계에서도 돌아야 한다. 파이프라인이 죽은 이유가
인증키 누락일 때, 같은 이유로 감시까지 죽으면 알릴 주체가 없다.

.env 를 읽는 규칙은 한 곳에만 둔다. 파서가 둘이면 같은 파일이 명령마다 다르게 읽힌다.
"""

from pathlib import Path

import pytest

from fingate.pipeline import load_credentials
from fingate.settings import ALERT_WEBHOOK, HEARTBEAT_URL, optional_settings, read_env_file

NAMES = (ALERT_WEBHOOK, HEARTBEAT_URL)


@pytest.fixture(autouse=True)
def _no_ambient_settings(monkeypatch):
    for name in (*NAMES, "ECOS_API_KEY", "DART_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def _env_file(tmp_path, text: str):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_env_file_skips_comments_blank_lines_and_lines_without_a_value(tmp_path):
    path = _env_file(tmp_path, "# 주석\n\nNOT_A_SETTING\nA=1\n  B = two words \n")
    assert read_env_file(path) == {"A": "1", "B": "two words"}


def test_env_file_keeps_everything_after_the_first_equals_sign(tmp_path):
    """웹훅 주소에는 = 가 들어갈 수 있다. 첫 = 에서만 나눈다."""
    path = _env_file(tmp_path, f"{ALERT_WEBHOOK}=http://127.0.0.1:9/hook?token=abc=def\n")
    assert read_env_file(path)[ALERT_WEBHOOK] == "http://127.0.0.1:9/hook?token=abc=def"


def test_env_file_reads_the_forms_people_actually_write(tmp_path):
    """셸에서 옮겨 온 `export`, 따옴표, 편집기가 붙인 BOM 은 흔하다.

    이런 줄을 다른 이름으로 읽으면 웹훅이 "설정되지 않았다"가 되고 알림은 화면에만 남는다.
    조용한 실패를 알리려는 설정이 조용히 빠지는 것이다.
    """
    path = tmp_path / ".env"
    path.write_bytes(
        b"\xef\xbb\xbf"
        + f"{ALERT_WEBHOOK}=http://127.0.0.1:9/bom\n"
        f"export {HEARTBEAT_URL}=http://127.0.0.1:9/exported\n"
        'DOUBLE="http://127.0.0.1:9/double"\n'
        "SINGLE='http://127.0.0.1:9/single'\n"
        "export  SPACED = spaced \n".encode()
    )
    assert read_env_file(path) == {
        ALERT_WEBHOOK: "http://127.0.0.1:9/bom",
        HEARTBEAT_URL: "http://127.0.0.1:9/exported",
        "DOUBLE": "http://127.0.0.1:9/double",
        "SINGLE": "http://127.0.0.1:9/single",
        "SPACED": "spaced",
    }


def test_env_file_only_strips_a_matching_pair_of_quotes(tmp_path):
    """값 안의 따옴표는 값이다. 양끝이 같은 따옴표일 때만 감싼 것으로 본다."""
    path = _env_file(tmp_path, 'A="left\nB=it\'s\nC=\'mixed"\nD=""\nE=\'\nexporter=1\n')
    assert read_env_file(path) == {
        "A": '"left',
        "B": "it's",
        "C": "'mixed\"",
        "D": "",
        "E": "'",
        "exporter": "1",
    }


def test_missing_env_file_reads_as_empty_and_is_not_created(tmp_path):
    path = tmp_path / "nowhere" / ".env"
    assert read_env_file(path) == {}
    assert not path.parent.exists()


def test_optional_settings_do_not_require_collector_credentials(tmp_path):
    path = _env_file(tmp_path, f"{ALERT_WEBHOOK}=http://127.0.0.1:9/hook\n")
    assert optional_settings(path, NAMES) == {ALERT_WEBHOOK: "http://127.0.0.1:9/hook"}


def test_optional_settings_prefer_the_environment_over_the_file(tmp_path, monkeypatch):
    path = _env_file(tmp_path, f"{ALERT_WEBHOOK}=http://127.0.0.1:9/from-file\n")
    monkeypatch.setenv(ALERT_WEBHOOK, "http://127.0.0.1:9/from-env")
    assert optional_settings(path, NAMES)[ALERT_WEBHOOK] == "http://127.0.0.1:9/from-env"


def test_an_empty_environment_value_falls_back_to_the_file(tmp_path, monkeypatch):
    path = _env_file(tmp_path, f"{HEARTBEAT_URL}=http://127.0.0.1:9/beat\n")
    monkeypatch.setenv(HEARTBEAT_URL, "")
    assert optional_settings(path, NAMES)[HEARTBEAT_URL] == "http://127.0.0.1:9/beat"


def test_an_unset_optional_setting_is_absent_rather_than_empty(tmp_path):
    path = _env_file(tmp_path, f"{ALERT_WEBHOOK}=\n")
    assert optional_settings(path, NAMES) == {}


def test_credentials_still_prefer_the_environment_and_read_the_same_file(tmp_path, monkeypatch):
    path = _env_file(tmp_path, "ECOS_API_KEY=from-file\nDART_API_KEY=dart-from-file\n")
    monkeypatch.setenv("ECOS_API_KEY", "from-env")
    credentials = load_credentials(path)
    assert credentials["ECOS_API_KEY"] == "from-env"
    assert credentials["DART_API_KEY"] == "dart-from-file"


def test_missing_credentials_name_the_variable_but_never_a_value(tmp_path):
    path = _env_file(tmp_path, "ECOS_API_KEY=present-value\n")
    with pytest.raises(SystemExit) as raised:
        load_credentials(path)
    message = str(raised.value)
    assert "DART_API_KEY" in message
    assert "present-value" not in message


def test_the_template_names_both_settings_without_setting_them():
    """템플릿을 그대로 복사한 .env 가 빈 주소를 설정으로 읽으면 안 된다."""
    template = Path(__file__).resolve().parents[1] / ".env.example"
    text = template.read_text(encoding="utf-8")
    for name in NAMES:
        assert f"# {name}=" in text
    assert optional_settings(template, NAMES) == {}
