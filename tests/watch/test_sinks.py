"""알림 채널 테스트.

전달 실패는 예외가 되면 안 되고(알림이 파이프라인을 죽이면 안 된다) 숨겨져도 안 된다.
실패는 결과로 돌아와야 호출자가 기록하고 드러낼 수 있다.

웹훅 주소는 자격 증명이다. 결과 어디에도 주소가 들어가면 안 된다.

전송 계층을 주입하는 테스트는 분기를 확인하고, 로컬 서버 테스트는 실제 HTTP 왕복을
확인한다. 실제 알림 채널로는 검증하지 않는다.
"""

import json
import socket
import time
import urllib.error

import pytest

from fingate.watch.sinks import (
    DEFAULT_TIMEOUT_SECONDS,
    ConsoleSink,
    Delivery,
    WebhookSink,
    deliver,
    ping_heartbeat,
    urlopen_transport,
)

URL = "http://127.0.0.1:9/hook/SENTINEL-token"


def _recording(status: int = 200):
    calls: list[tuple[str, bytes | None, float]] = []

    def transport(url: str, body: bytes | None, timeout: float) -> int:
        calls.append((url, body, timeout))
        return status

    return transport, calls


def _raising(error: Exception):
    def transport(url: str, body: bytes | None, timeout: float) -> int:
        raise error

    return transport


def test_webhook_posts_the_text_as_json_with_the_default_timeout():
    transport, calls = _recording()
    result = WebhookSink(URL, transport).send("조치가 필요한 조건 1건")

    assert result == Delivery("webhook", True, "HTTP 200")
    ((url, body, timeout),) = calls
    assert url == URL
    assert json.loads(body) == {"text": "조치가 필요한 조건 1건"}
    assert timeout == DEFAULT_TIMEOUT_SECONDS == 5.0


@pytest.mark.parametrize("status", [200, 201, 204, 299])
def test_any_2xx_counts_as_delivered(status):
    transport, _ = _recording(status)
    assert WebhookSink(URL, transport).send("x").ok is True


@pytest.mark.parametrize("status", [199, 301, 302, 400, 403, 404, 429, 500, 503])
def test_anything_outside_2xx_is_a_failure_that_names_the_status(status):
    transport, _ = _recording(status)
    assert WebhookSink(URL, transport).send("x") == Delivery("webhook", False, f"HTTP {status}")


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (TimeoutError(f"timed out reading {URL}"), "timeout"),
        (urllib.error.URLError(TimeoutError("timed out")), "timeout"),
        (
            urllib.error.URLError(ConnectionRefusedError(61, "refused")),
            "URLError(ConnectionRefusedError)",
        ),
        (ValueError(f"unknown url type: {URL!r}"), "ValueError"),
        (RuntimeError(URL), "RuntimeError"),
    ],
)
def test_a_transport_failure_becomes_a_result_with_the_type_name_only(error, detail):
    result = WebhookSink(URL, _raising(error)).send("x")
    assert result == Delivery("webhook", False, detail)
    assert "SENTINEL" not in repr(result)


def test_an_address_that_is_not_http_is_refused_without_calling_out():
    """file:// 같은 주소를 열어 놓고 전달했다고 기록하면 안 된다."""
    transport, calls = _recording()
    for url in ("file:///etc/hosts", "127.0.0.1:9/hook/SENTINEL-token", ""):
        result = WebhookSink(url, transport).send("x")
        assert result.ok is False
        assert "SENTINEL" not in result.detail
    assert calls == []


def test_the_sink_does_not_show_its_address_when_printed():
    assert "SENTINEL" not in repr(WebhookSink(URL))
    assert "SENTINEL" not in str(WebhookSink(URL))


def test_heartbeat_is_a_get_and_reports_like_any_other_call():
    transport, calls = _recording(200)
    assert ping_heartbeat(URL, transport) == Delivery("heartbeat", True, "HTTP 200")
    assert calls == [(URL, None, DEFAULT_TIMEOUT_SECONDS)]

    assert ping_heartbeat(URL, _recording(503)[0]) == Delivery("heartbeat", False, "HTTP 503")
    failed = ping_heartbeat(URL, _raising(TimeoutError(URL)))
    assert failed == Delivery("heartbeat", False, "timeout")


def test_console_always_prints(capsys):
    assert ConsoleSink().send("콘솔로 가는 알림") == Delivery("console", True, "")
    assert "콘솔로 가는 알림" in capsys.readouterr().out


def test_one_failing_sink_does_not_stop_the_others(capsys):
    class Broken:
        name = "broken"

        def send(self, text: str) -> Delivery:
            raise RuntimeError(URL)

    results = deliver([Broken(), ConsoleSink()], "그래도 간다")
    assert results == (Delivery("broken", False, "RuntimeError"), Delivery("console", True, ""))
    assert "그래도 간다" in capsys.readouterr().out


# --- 실제 HTTP 왕복 ---


def test_a_real_2xx_round_trip_delivers_the_json_body(local_server):
    result = WebhookSink(local_server.url("/status/204/hook")).send("실제 왕복")

    assert result == Delivery("webhook", True, "HTTP 204")
    ((method, path, body),) = local_server.received
    assert (method, path) == ("POST", "/status/204/hook")
    assert json.loads(body) == {"text": "실제 왕복"}
    # 본문이 JSON 이라고 밝히지 않으면 받는 쪽이 폼으로 읽고 거부할 수 있다.
    assert local_server.content_types == ["application/json"]


@pytest.mark.parametrize("status", [400, 404, 500, 503])
def test_a_real_error_status_is_a_failure_not_an_exception(local_server, status):
    result = WebhookSink(local_server.url(f"/status/{status}/hook")).send("x")
    assert result == Delivery("webhook", False, f"HTTP {status}")


def test_a_real_server_that_never_answers_hits_the_timeout(local_server):
    result = WebhookSink(local_server.url("/hang/hook"), timeout=0.3).send("x")
    assert result == Delivery("webhook", False, "timeout")


def test_a_server_that_drips_its_answer_is_cut_off_at_the_deadline(local_server):
    """소켓 타임아웃은 읽기 한 번마다 새로 센다. 한 글자씩 흘리는 서버는 거기에 걸리지 않는다.

    시한이 전체 호출에 걸리지 않으면 감시는 생존 신호까지 가지 못하고, `fingate-run` 은
    적재를 끝내고도 끝나지 않아 다음 실행과 겹친다.
    """
    started = time.monotonic()
    result = WebhookSink(local_server.url("/drip/hook"), timeout=0.3).send("x")
    elapsed = time.monotonic() - started

    assert result == Delivery("webhook", False, "timeout")
    # 서버는 3초 동안 흘린다. 시한의 몇 배 안에 돌아오면 끊은 것이다.
    assert elapsed < 1.5


def test_a_redirect_is_not_followed(local_server):
    """urllib 은 POST 를 리다이렉트하면 본문을 버리고 GET 으로 바꾼다.

    따라가면 보내지 않은 알림이 전달된 것으로 기록된다.
    """
    result = WebhookSink(local_server.url("/redirect/hook")).send("x")
    assert result == Delivery("webhook", False, "HTTP 302")
    assert [path for _, path, _ in local_server.received] == ["/redirect/hook"]


def test_a_real_heartbeat_round_trip_is_a_get(local_server):
    assert ping_heartbeat(local_server.url("/status/200/beat")).ok is True
    assert local_server.received == [("GET", "/status/200/beat", b"")]
    assert local_server.content_types == [None]


def test_a_refused_connection_is_a_failure_not_an_exception():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    result = WebhookSink(f"http://127.0.0.1:{port}/hook").send("x")
    assert result.ok is False
    assert result.detail.startswith("URLError")


def test_the_default_transport_returns_the_status_for_error_responses(local_server):
    assert urlopen_transport(local_server.url("/status/503/x"), b"{}", 5.0) == 503
