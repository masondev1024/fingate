"""`fingate-watch` 를 테스트에서 한 번 돌리는 틀.

명령을 실제 진입점으로 부른다. 바꿔 끼우는 것은 전송 계층 하나다. 판정, 발신 기록,
출력, 종료 코드는 전부 실제 코드가 낸다.

모든 호출에 --now 를 준다. 실제 시계에 기대는 테스트는 어느 날 조용히 깨진다.
"""

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path

from fingate.settings import ALERT_WEBHOOK, HEARTBEAT_URL
from fingate.watch.cli import main

# 9번 포트(discard)는 아무도 듣지 않는다. 주입을 빠뜨린 테스트가 있어도 밖으로 나가지 않는다.
HOOK = "http://127.0.0.1:9/hook"
BEAT = "http://127.0.0.1:9/beat"
HOOK_ONLY = f"{ALERT_WEBHOOK}={HOOK}\n"
BOTH = f"{ALERT_WEBHOOK}={HOOK}\n{HEARTBEAT_URL}={BEAT}\n"

Transport = Callable[[str, bytes | None, float], int]


class Watch:
    """`fingate-watch` 를 한 번 돌린 결과.

    `status` 는 주소별 응답이다. 정수면 그 HTTP 상태를 돌려주고, 예외면 그것을 올린다.
    `transport` 를 주면 그것이 실제로 보낸다. 어느 쪽이든 호출은 기록한다.
    """

    def __init__(
        self,
        tmp_path: Path,
        capsys,
        now: dt.datetime,
        *,
        env: str | bytes = "",
        status: int | Exception | dict[str, int | Exception] = 200,
        transport: Transport | None = None,
        extra: tuple[str, ...] = (),
        data_dir: Path | None = None,
    ) -> None:
        self.calls: list[tuple[str, bytes | None]] = []
        statuses = status if isinstance(status, dict) else {HOOK: status, BEAT: status}

        def recording(url: str, body: bytes | None, timeout: float) -> int:
            self.calls.append((url, body))
            if transport is not None:
                return transport(url, body, timeout)
            answer = statuses[url]
            if isinstance(answer, Exception):
                raise answer
            return answer

        env_path = tmp_path / "watch.env"
        # 바이트로 주면 그대로 쓴다. UTF-8 이 아닌 .env 를 만들 때 쓴다.
        env_path.write_bytes(env if isinstance(env, bytes) else env.encode("utf-8"))
        self.code = main(
            [
                "--data-dir",
                str(data_dir or tmp_path / "data"),
                "--env",
                str(env_path),
                "--now",
                now.isoformat(),
                *extra,
            ],
            transport=recording,
        )
        captured = capsys.readouterr()
        self.out, self.err = captured.out, captured.err

    @property
    def urls(self) -> list[str]:
        return [url for url, _ in self.calls]

    @property
    def text(self) -> str:
        """웹훅으로 나간 메시지. 나간 것이 정확히 하나가 아니면 실패한다."""
        (body,) = [body for _, body in self.calls if body is not None]
        return json.loads(body)["text"]
