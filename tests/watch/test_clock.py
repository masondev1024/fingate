"""감시 코드가 시계를 직접 읽지 않는지 구조로 확인한다.

판정이 시계를 직접 읽으면 두 가지가 깨진다. 테스트가 실행한 날짜에 따라 결과가 달라지고,
한 번의 점검 안에서 "지금"이 여러 개가 된다. 26시간을 넘겼는지와 24시간이 지났는지를
서로 다른 지금으로 재면 경계에서 어긋난다.

그래서 시계를 읽는 곳은 명령 진입점의 `parse_now` 하나다. 나머지는 시각을 인자로 받는다.
이 규칙은 리뷰로는 지켜지지 않는다. 한 줄만 새로 들어와도 테스트는 계속 통과한다.
그래서 소스를 직접 읽어 확인한다.

파이프라인도 같이 본다. `fingate-run` 은 끝에서 같은 판정을 돌리므로, 진입점 `main`
아래에서 시계를 읽으면 실행과 판정이 서로 다른 지금을 쓴다. 그런 한 줄은 테스트의
고정 시각이 실제 날짜와 가까운 동안에는 통과하고, 며칠 뒤에 깨진다.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WATCH = ROOT / "src" / "fingate" / "watch"
PIPELINE = ROOT / "src" / "fingate" / "pipeline.py"
# 시계를 읽어도 되는 곳. 감시는 `parse_now` 하나, 파이프라인은 진입점 `main` 하나다.
ALLOWED = {("cli.py", "parse_now"), ("pipeline.py", "main")}
# datetime.now / datetime.utcnow / date.today / datetime.today.
CLOCK_ATTRIBUTES = {"now", "utcnow", "today"}
# time.time 은 이름이 흔해서 속성으로 잡지 않는다. 모듈을 들여오는 것 자체를 막는다.
CLOCK_MODULES = {"time"}


def clock_reads(source: str, filename: str) -> list[str]:
    """소스에서 시계를 읽는 곳을 `파일:줄 함수 이름` 으로 돌려준다."""
    found: list[str] = []

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Attribute) and node.attr in CLOCK_ATTRIBUTES:
            if (filename, function) not in ALLOWED:
                found.append(f"{filename}:{node.lineno} {function or '<module>'} .{node.attr}")
        if isinstance(node, ast.Import):
            modules = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [(node.module or "").split(".")[0]]
        else:
            modules = []
        for module in modules:
            if module in CLOCK_MODULES:
                found.append(f"{filename}:{node.lineno} import {module}")
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), "")
    return found


def test_only_the_cli_entry_point_reads_the_clock():
    sources = [*sorted(WATCH.rglob("*.py")), PIPELINE]
    assert {path.name for path in sources} >= {
        "journal.py",
        "conditions.py",
        "outbox.py",
        "sinks.py",
        "cli.py",
        "pipeline.py",
    }
    found = [
        read
        for path in sources
        for read in clock_reads(path.read_text(encoding="utf-8"), path.name)
    ]
    assert found == []


def test_the_entry_point_does_read_the_clock_so_the_check_is_not_vacuous():
    for entry_point in (WATCH / "cli.py", PIPELINE):
        source = entry_point.read_text(encoding="utf-8")
        assert clock_reads(source, "other.py") != [], entry_point.name


def test_the_check_catches_each_way_of_reading_the_clock():
    """검사가 아무것도 잡지 못하면 통과는 아무 뜻이 없다."""
    samples = {
        "import datetime as dt\ndef f():\n    return dt.datetime.now(dt.UTC)\n": ".now",
        "from datetime import datetime\ndef f():\n    return datetime.utcnow()\n": ".utcnow",
        "import datetime\ndef f():\n    return datetime.date.today()\n": ".today",
        "import time\ndef f():\n    return time.time()\n": "import time",
        "from time import time\n": "import time",
        "import datetime as dt\nSTARTED = dt.datetime.now()\n": "<module> .now",
        "import datetime as dt\ndef f(clock=dt.datetime.now):\n    return clock()\n": ".now",
    }
    for source, expected in samples.items():
        (found,) = clock_reads(source, "sample.py")
        assert expected in found, source

    # 같은 이름이어도 진입점의 그 함수 안에서만 허용된다.
    in_parse_now = "import datetime as dt\ndef parse_now(v):\n    return dt.datetime.now()\n"
    assert clock_reads(in_parse_now, "cli.py") == []
    assert clock_reads(in_parse_now, "conditions.py") != []
    assert clock_reads("def f(now):\n    return now.date()\n", "sample.py") == []

    # 파이프라인은 진입점에서만 읽는다. 실행과 그 끝의 판정은 받은 시각을 쓴다.
    in_main = "import datetime as dt\ndef main():\n    return dt.date.today()\n"
    assert clock_reads(in_main, "pipeline.py") == []
    assert clock_reads(in_main, "conditions.py") != []
    below_main = "import datetime as dt\ndef _tell_operator():\n    return dt.datetime.now()\n"
    assert clock_reads(below_main, "pipeline.py") != []


COMMANDS = {"main", "fingate_run", "fingate_watch"}


def _main_calls(path: Path) -> list[ast.Call]:
    """명령을 부르는 곳. `main(...)` 뿐 아니라 `cli.main(...)` 처럼 속성으로 부른 것도 본다."""
    calls = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Name):
            name = function.id
        elif isinstance(function, ast.Attribute):
            name = function.attr
        else:
            continue
        if name in COMMANDS:
            calls.append(node)
    return calls


def _fixes_the_clock(call: ast.Call) -> bool:
    """인자 목록에 --now 가 글자 그대로 적혀 있는가.

    인자 목록은 첫 위치 인자이거나 `argv=` 다. 인자 목록이 없으면 명령은 sys.argv 를
    읽고, 변수로 넘겼으면 이 자리에서는 무엇이 들었는지 알 수 없다. 어느 쪽도 고정했다고
    보지 않는다. 못 본 것을 통과시키면 이 검사가 지키는 것이 없다.
    """
    if call.args:
        argv = call.args[0]
    else:
        argv = next((keyword.value for keyword in call.keywords if keyword.arg == "argv"), None)
    if argv is None:
        return False
    return any(isinstance(node, ast.Constant) and node.value == "--now" for node in ast.walk(argv))


def test_every_command_invocation_in_these_tests_fixes_the_clock():
    """--now 를 빼먹은 호출은 오늘은 통과하고, 날짜가 바뀐 어느 날 깨진다."""
    files = [*sorted((ROOT / "tests" / "watch").glob("*.py")), ROOT / "tests" / "test_pipeline.py"]
    calls = [(path.name, call) for path in files for call in _main_calls(path)]
    assert len(calls) >= 6, "명령 호출을 찾지 못했다. 이 검사는 공허하다"
    for name, call in calls:
        assert _fixes_the_clock(call), f"{name}:{call.lineno} 이 --now 없이 명령을 부른다"


def test_the_invocation_check_sees_every_way_of_calling_a_command(tmp_path):
    """검사가 못 보는 호출 꼴이 있으면, 그 꼴로 쓴 테스트는 실제 시계로 돌면서도 통과한다."""

    def only_call(source: str) -> ast.Call:
        path = tmp_path / "sample.py"
        path.write_text(source, encoding="utf-8")
        (call,) = _main_calls(path)
        return call

    unpinned = [
        'main(["--data-dir", "data"])',
        'cli.main(["--data-dir", "data"])',
        'main(argv=["--data-dir", "data"])',
        'fingate_watch(argv=["--data-dir", "data"], transport=transport)',
        # 인자 목록이 없으면 sys.argv 를 읽는다.
        "main()",
        # 변수로 넘긴 인자 목록은 이 자리에서 읽을 수 없다.
        "pipeline.main(arguments)",
    ]
    for source in unpinned:
        assert not _fixes_the_clock(only_call(source)), source

    pinned = [
        'main(["--now", at])',
        'cli.main(["--data-dir", "data", "--now", at])',
        'main(argv=[*arguments, "--now", at])',
        'fingate_run(["--years", "2025"] + ["--now", at], pacer=pacer)',
    ]
    for source in pinned:
        assert _fixes_the_clock(only_call(source)), source
