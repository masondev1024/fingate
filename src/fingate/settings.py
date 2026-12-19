"""설정 읽기 — 환경변수를 우선하고, 없으면 .env 를 읽는다.

수집기 자격 증명과 감시 설정이 같은 규칙으로 읽혀야 한다. 파서가 둘이면 한쪽만
고쳐졌을 때 같은 .env 가 명령마다 다르게 읽힌다.

값은 어디에도 출력하지 않는다. 웹훅 주소와 생존 신호 주소도 자격 증명이다.
주소를 아는 사람은 누구나 그 채널에 쓸 수 있다.
"""

import os
from pathlib import Path

ALERT_WEBHOOK = "FINGATE_ALERT_WEBHOOK"
HEARTBEAT_URL = "FINGATE_HEARTBEAT_URL"


def read_env_file(env_path: Path) -> dict[str, str]:
    """.env 를 이름과 값으로 읽는다. 파일이 없으면 빈 결과이고, 만들지 않는다.

    같은 이름이 두 번 나오면 먼저 나온 것을 쓴다.

    사람이 흔히 쓰는 꼴은 같은 뜻으로 읽는다. 셸에서 옮겨 온 `export NAME=...`, 값을
    감싼 따옴표, 편집기가 파일 앞에 붙인 BOM 이 그렇다. 이런 줄을 다른 이름이나 다른
    값으로 읽으면 설정이 조용히 빠진다. 웹훅 주소라면 알림이 화면에만 남는다.
    """
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        values.setdefault(_plain_name(name), _unquoted(value.strip()))
    return values


def _plain_name(name: str) -> str:
    parts = name.split()
    return parts[1] if len(parts) == 2 and parts[0] == "export" else name.strip()


def _unquoted(value: str) -> str:
    """양끝이 같은 따옴표일 때만 벗긴다. 값 안의 따옴표는 값이다."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def optional_settings(env_path: Path | None, names: tuple[str, ...]) -> dict[str, str]:
    """없어도 되는 설정을 읽는다. 값이 없는 이름은 결과에 넣지 않는다.

    수집기 인증키를 요구하지 않는다. 감시는 인증키가 없는 기계에서도 돌아야 한다.
    파이프라인이 인증키 누락으로 죽었을 때 감시까지 같은 이유로 죽으면 알릴 주체가 없다.

    `env_path` 가 None 이면 환경변수만 본다. 파일을 읽을 수 없을 때 호출자가 쓴다.
    """
    from_file = read_env_file(env_path) if env_path is not None else {}
    settings: dict[str, str] = {}
    for name in names:
        value = os.environ.get(name) or from_file.get(name, "")
        if value:
            settings[name] = value
    return settings
