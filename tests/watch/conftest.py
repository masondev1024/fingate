"""감시 테스트가 함께 쓰는 준비물.

두 가지를 한다. 테스트가 이 기계의 환경에 기대지 않게 하고, 실제 HTTP 왕복을
확인할 로컬 서버를 띄운다.
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fingate.settings import ALERT_WEBHOOK, HEARTBEAT_URL


@pytest.fixture(autouse=True)
def _no_ambient_settings(monkeypatch):
    """개발자 셸에 웹훅 주소나 인증키가 잡혀 있어도 테스트가 그것을 쓰지 않게 한다.

    잡혀 있으면 테스트가 실제 채널로 나가거나, 자격 증명 누락 시나리오가 누락으로
    보이지 않는다.
    """
    for name in ("ECOS_API_KEY", "DART_API_KEY", ALERT_WEBHOOK, HEARTBEAT_URL):
        monkeypatch.delenv(name, raising=False)


class _Handler(BaseHTTPRequestHandler):
    """경로가 동작을 정한다.

    /status/<코드>/...  그 상태 코드로 답한다
    /redirect/...       /status/200/moved 로 302 를 보낸다
    /hang/...           테스트가 끝날 때까지 답하지 않는다
    /drip/...           응답을 끝내지 않고 3초 동안 헤더를 한 글자씩 흘린다
    """

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.received.append((self.command, self.path, body))
        self.server.content_types.append(self.headers.get("Content-Type"))
        parts = self.path.strip("/").split("/")
        if parts[0] == "hang":
            self.server.release.wait(30)
            return
        if parts[0] == "drip":
            # 글자 사이의 간격(0.05초)은 테스트가 쓰는 소켓 타임아웃보다 짧다. 읽기 한 번
            # 한 번은 제때 끝나므로 소켓 타임아웃만으로는 이 응답을 끊지 못한다.
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            for _ in range(60):
                if self.server.release.wait(0.05):
                    break
                self.wfile.write(b"x")
                self.wfile.flush()
            return
        if parts[0] == "redirect":
            self.send_response(302)
            self.send_header("Location", "/status/200/moved")
        else:
            self.send_response(int(parts[1]))
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = _serve
    do_POST = _serve

    def log_message(self, *args) -> None:
        # 기본 구현은 요청 경로를 표준오류에 쓴다. 경로에 토큰이 들어가는 테스트가 있다.
        pass


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        # 포트 0 은 운영체제가 빈 포트를 고르게 한다. 고정 포트는 병렬 실행에서 부딪힌다.
        super().__init__(("127.0.0.1", 0), _Handler)
        self.received: list[tuple[str, str, bytes]] = []
        # 요청마다 본문을 무엇이라고 밝혔는지. 본문이 없는 요청은 None 이다.
        self.content_types: list[str | None] = []
        self.release = threading.Event()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}{path}"

    def handle_error(self, request, client_address) -> None:
        # 타임아웃으로 끊은 연결에 뒤늦게 쓰다 나는 오류다. 테스트가 의도한 상황이다.
        pass


@pytest.fixture
def local_server():
    """127.0.0.1 의 임시 포트에서 도는 실제 HTTP 서버."""
    server = LocalServer()
    # 기본 폴링 간격(0.5초)은 종료할 때마다 그만큼 기다리게 한다.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
