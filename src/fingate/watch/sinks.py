"""알림 채널. 콘솔, 웹훅, 그리고 감시의 생존 신호.

웹훅 주소와 생존 신호 주소는 자격 증명으로 다룬다. 주소를 아는 사람은 누구나 그
채널에 쓸 수 있다. 그래서 전달 결과에는 HTTP 상태나 예외 타입 이름만 남기고, 예외
메시지는 옮기지 않는다. urllib 은 주소 형식이 틀리면 주소 전체를 메시지에 싣는다.

전달 실패는 예외로 올리지 않는다. 알림이 파이프라인을 죽이면 안 된다. 대신 실패를
`Delivery` 로 돌려줘서 호출자가 기록하고 드러낼 수 있게 한다.

전송 계층은 수집기와 같이 주입받는다. 테스트가 실제 채널로 나가지 않게 하기 위해서다.
"""

import json
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

# (주소, 본문, 타임아웃 초) -> HTTP 상태. 본문이 None 이면 GET 이다.
Transport = Callable[[str, bytes | None, float], int]

# 설계 판단이다. 알림 한 건을 5초 넘게 기다릴 이유가 없고, 감시는 30분마다 다시 돈다.
# 호출 하나 전체에 거는 시한이다. 소켓 타임아웃으로만 두면 읽기 한 번마다 새로 센다.
DEFAULT_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class Delivery:
    """채널 하나에 보낸 결과. `detail` 에는 주소가 들어가지 않는다."""

    sink: str
    ok: bool
    detail: str


class Sink(Protocol):
    name: str

    def send(self, text: str) -> Delivery: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """리다이렉트를 따라가지 않는다.

    urllib 은 POST 를 리다이렉트하면 본문을 버리고 GET 으로 바꾼다. 그 GET 이 200 을
    받으면 보내지 않은 알림이 전달된 것으로 기록된다.
    """

    def redirect_request(self, *args, **kwargs):
        return None


def urlopen_transport(url: str, body: bytes | None, timeout: float) -> int:
    request = urllib.request.Request(url, data=body, method="GET" if body is None else "POST")
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        # 4xx·5xx 도 응답이다. 상태를 돌려줘서 실패 사유로 기록되게 한다.
        return error.code


def _failure(error: Exception) -> str:
    """실패 사유. 타입 이름만 쓴다."""
    reason = getattr(error, "reason", None)
    if isinstance(error, TimeoutError) or isinstance(reason, TimeoutError):
        return "timeout"
    if isinstance(reason, Exception):
        return f"{type(error).__name__}({type(reason).__name__})"
    return type(error).__name__


_NOT_HTTP = "주소가 http(s) 가 아니다"


def _is_http(url: str) -> bool:
    try:
        scheme = urllib.parse.urlsplit(url).scheme
    except ValueError:
        scheme = ""
    return scheme in ("http", "https")


def address_problem(url: str) -> str:
    """이 주소로 보낼 수 없는 이유. 보낼 수 있어 보이면 빈 문자열이다.

    주소가 틀렸다는 사실이 첫 알림을 보내는 날에야 드러나면 그날의 알림이 실패한다.
    그래서 명령이 시작할 때 미리 본다. 형식만 본다. 실제로 닿는지는 보내 봐야 안다.
    주소는 자격 증명이므로 이유에 싣지 않는다.
    """
    if not _is_http(url):
        return _NOT_HTTP
    if any(character.isspace() for character in url):
        # 값 뒤에 주석을 붙인 줄이 이렇게 읽힌다. urllib 은 보낼 때에야 거부한다.
        return "주소에 공백이 있다"
    return ""


def _within(timeout: float, transport: Transport, url: str, body: bytes | None) -> int:
    """전송을 시한 안에 끝낸다. 넘기면 기다리기를 그만두고 TimeoutError 를 올린다.

    전송 계층에 넘기는 타임아웃은 소켓 동작 하나하나에 걸린다. 응답을 한 글자씩 흘리는
    서버나 그 앞의 프록시는 거기에 걸리지 않고 호출을 얼마든지 붙들 수 있다. 그러면
    감시는 생존 신호까지 가지 못하고, `fingate-run` 은 적재를 끝내고도 끝나지 않는다.

    전송은 따로 돌리고 여기서는 시한까지만 기다린다. 버려둔 전송은 데몬 스레드라서
    명령이 끝나는 것을 막지 않는다.
    """
    outcome: list[int | BaseException] = []

    def attempt() -> None:
        try:
            outcome.append(transport(url, body, timeout))
        except BaseException as error:  # noqa: BLE001 - 기다리던 쪽에서 다시 올린다
            outcome.append(error)

    worker = threading.Thread(target=attempt, daemon=True)
    worker.start()
    worker.join(timeout)
    if not outcome:
        raise TimeoutError
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    return outcome[0]


def _call(
    sink: str, url: str, body: bytes | None, transport: Transport, timeout: float
) -> Delivery:
    if not _is_http(url):
        # file:// 같은 주소를 열어 놓고 전달했다고 기록하지 않는다.
        return Delivery(sink, False, _NOT_HTTP)
    try:
        status = int(_within(timeout, transport, url, body))
    except Exception as error:  # noqa: BLE001 - 어떤 실패도 알림을 보내는 쪽을 죽이지 않는다
        return Delivery(sink, False, _failure(error))
    # 성공 판정은 2xx 다. 설계 판단이며 실제 채널로 검증하지 않았다.
    return Delivery(sink, 200 <= status < 300, f"HTTP {status}")


class ConsoleSink:
    """항상 출력한다. 다만 이 출력을 보는 사람만 안다."""

    name = "console"

    def send(self, text: str) -> Delivery:
        try:
            print(text, file=sys.stdout)
        except OSError as error:
            return Delivery(self.name, False, type(error).__name__)
        return Delivery(self.name, True, "")


class WebhookSink:
    """`{"text": ...}` 를 POST 한다."""

    name = "webhook"

    def __init__(
        self,
        url: str,
        transport: Transport = urlopen_transport,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._url = url
        self._transport = transport
        self._timeout = timeout

    def __repr__(self) -> str:
        # 기본 repr 이 주소를 드러내지 않게 한다. 주소는 자격 증명이다.
        return "WebhookSink(url=<redacted>)"

    def send(self, text: str) -> Delivery:
        body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
        return _call(self.name, self._url, body, self._transport, self._timeout)


def ping_heartbeat(
    url: str,
    transport: Transport = urlopen_transport,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Delivery:
    """감시가 살아 있다는 신호를 바깥에 보낸다.

    감시가 죽으면 감시 스스로는 알릴 수 없다. 신호가 오지 않는 것을 감지하는 일은
    감시 바깥에 있어야 한다. 언제 보낼지는 호출자가 정한다.
    """
    return _call("heartbeat", url, None, transport, timeout)


def deliver(sinks: Iterable[Sink], text: str) -> tuple[Delivery, ...]:
    """모든 채널에 보낸다. 한 채널의 실패가 다른 채널을 막지 않는다."""
    results: list[Delivery] = []
    for sink in sinks:
        try:
            results.append(sink.send(text))
        except Exception as error:  # noqa: BLE001 - 채널 구현이 예외를 올려도 나머지는 보낸다
            results.append(Delivery(sink.name, False, type(error).__name__))
    return tuple(results)
