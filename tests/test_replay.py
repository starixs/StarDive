import asyncio
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, TextIOWrapper

import pytest

from freefall.cli import main
from freefall.telemetry import read_run
from test_routines import app


def test_replay_instant_commands_without_their_arguments(tmp_path, monkeypatch, capsys):
    async def run():
        async with app(tmp_path, monkeypatch) as client:
            await client.ask("type private words")
            client.reply = {"ok": False, "error": "private failure", "observed": {"via": "none", "posted": "0"}}
            await client.ask("scroll down")
            return client.session.telemetry.path, client.data("clock.report")

    path, reports = asyncio.run(run())
    events = read_run(path)
    timings = [e for e in events if e["type"] == "timing"]
    assert [e["command"] for e in timings] == ["type", "scroll"]
    assert [e["clocks"]["dispatch"] for e in timings] == [r["disp"] for r in reports]
    assert all(e["clocks"][k] is None for e in timings for k in ("transport", "inference", "line"))
    assert "private" not in path.read_text(encoding="utf-8")
    assert main(["replay", str(path)]) == 0
    output = capsys.readouterr().out
    assert "done: type" in output and "stopped: scroll" in output and "disp" in output


def test_replay_selects_latest_app_session_by_modification_time(tmp_path, capsys):
    old = tmp_path / "z-older.jsonl"
    new = tmp_path / "a-newer.jsonl"
    for path, summary, mtime_ns in (
        (old, "old run", 1_700_000_000_000_000_000),
        (new, "new run", 1_700_000_001_000_000_000),
    ):
        path.write_text(
            json.dumps({"type": "run_done", "t": 1.0, "status": "done", "summary": summary}) + "\n", encoding="utf-8"
        )
        os.utime(path, ns=(mtime_ns, mtime_ns))
    assert main(["replay", str(tmp_path)]) == 0
    assert "new run" in capsys.readouterr().out


@pytest.mark.parametrize("contents", [b"", b" \n\r\n", b"\xef\xbb\xbf", b"\xef\xbb\xbf\n"])
def test_replay_reports_empty_log_without_opening_an_older_session(tmp_path, capsys, contents):
    old = tmp_path / "older.jsonl"
    old.write_text('{"type":"run_done","status":"timeout","summary":"older-run-sentinel","t":3}\n')
    os.utime(old, (1_700_000_000, 1_700_000_000))
    newest = tmp_path / "latest.jsonl"
    newest.write_bytes(contents)
    for target in (tmp_path, newest):
        assert main(["replay", str(target)]) == 1
        captured = capsys.readouterr()
        assert not captured.out
        assert "latest.jsonl" in captured.err and "no events" in captured.err
        assert "older-run-sentinel" not in captured.err


def test_replay_lists_only_known_outcomes_newest_first(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tmp_path = tmp_path / "runs"
    tmp_path.mkdir()
    old = tmp_path / "older.jsonl"
    old.write_text(
        '{"type":"session","provider":"private-model","task":"private-request"}\n'
        '{"type":"turn_done","text":"private-reply"}\n'
        '{"type":"run_done","status":"timeout","summary":"private-summary","t":3}\n'
        '{"type":"run_done","status":"done","t":4}\n'
        '{"type":"run_done","status":"done","t":5}\n'
        '{"type":"run_done","status":"visual"}\n'
        '{"type":"run_done","status":"private-status"}\n'
        '{"type":"run_done","status":["private-value"]}\n'
    )
    os.utime(old, (1_700_000_000, 1_700_000_000))
    (tmp_path / "newest.jsonl").touch()
    (tmp_path / "directory.jsonl").mkdir()
    assert main(["replay", "--list"]) == 0
    result = capsys.readouterr()
    assert not result.err
    assert "private" not in result.out
    assert result.out.splitlines() == ["newest.jsonl  empty", "older.jsonl  done=2 other=2 timeout=1 visual=1"]


def test_listing_marks_partial_and_invalid_logs_and_keeps_scanning(tmp_path, capsys):
    (tmp_path / "empty.jsonl").touch()
    (tmp_path / "ongoing.jsonl").write_text('{"type":"session","provider":"private"}\n')
    (tmp_path / "partial.jsonl").write_text('{"type":"run_done","status":"done"}\n{"type":')
    (tmp_path / "bad.jsonl").write_text('{"type":"run_done","status":"done"}\ninvalid\n')
    assert main(["replay", "--list", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert set(output.out.splitlines()) == {
        "empty.jsonl  empty",
        "ongoing.jsonl  no recorded outcome",
        "partial.jsonl  incomplete",
        "bad.jsonl  invalid",
    }
    assert "private" not in output.err


def test_listing_keeps_going_after_a_read_error_and_explicit_replay_still_works(tmp_path, monkeypatch, capsys):
    from freefall import telemetry

    good = tmp_path / "good.jsonl"
    good.write_text('{"type":"run_done","status":"timeout","summary":"private","t":1}\n')
    bad = tmp_path / "bad.jsonl"
    bad.touch()
    real = telemetry.iter_run

    def read(path):
        if path == bad:
            raise PermissionError("private diagnostic")
        return real(path)

    monkeypatch.setattr(telemetry, "iter_run", read)
    assert main(["replay", "--list", str(tmp_path)]) == 1
    summary = capsys.readouterr()
    assert set(summary.out.splitlines()) == {"bad.jsonl  unreadable", "good.jsonl  timeout=1"}
    assert not summary.err
    assert main(["replay", str(good)]) == 0
    assert "timeout: private" in capsys.readouterr().out


def test_replay_list_orders_ties_and_escapes_a_name_on_a_narrow_stream(tmp_path):
    for name in ("alpha.jsonl", "中文.jsonl"):
        path = tmp_path / name
        path.write_bytes(b'\xef\xbb\xbf{"type":"run_done","status":"stopped"}')
        os.utime(path, ns=(1_700_000_000_000_000_000,) * 2)
    buf = BytesIO()
    with TextIOWrapper(buf, encoding="ascii", write_through=True) as out, redirect_stdout(out):
        assert main(["replay", str(tmp_path), "--list"]) == 0
        assert buf.getvalue().splitlines() == [rb"\u4e2d\u6587.jsonl  stopped=1", b"alpha.jsonl  stopped=1"]


def test_replay_list_needs_a_directory_and_at_least_one_log(tmp_path, capsys):
    other = tmp_path / "other.txt"
    other.write_text("private")
    (tmp_path / "archive.jsonl").mkdir()
    assert main(["replay", "--list", str(tmp_path)]) == 1
    assert "no runs in" in capsys.readouterr().out
    assert main(["replay", "--list", str(other)]) == 1
    result = capsys.readouterr()
    assert not result.out and "directory" in result.err and "private" not in result.err


def test_replay_list_keeps_readable_runs_when_a_stat_fails(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "missing.jsonl"
    missing.touch()
    (tmp_path / "ok.jsonl").write_bytes(b'{"type":"run_done","status":"asked"}')
    original = type(missing).lstat

    def stat(path):
        if path == missing:
            raise FileNotFoundError("private detail")
        return original(path)

    monkeypatch.setattr(type(missing), "lstat", stat)
    assert main(["replay", "--list", str(tmp_path)]) == 1
    result = capsys.readouterr()
    assert result.out.splitlines() == ["ok.jsonl  asked=1", "missing.jsonl  unreadable"]
    assert not result.err


def test_replay_ignores_directories_with_jsonl_suffix(tmp_path, capsys):
    (tmp_path / "archive.jsonl").mkdir()
    assert main(["replay", str(tmp_path)]) == 1
    assert "no runs" in capsys.readouterr().out


def test_replay_marks_the_skipped_repeat_instead_of_a_third_dispatch(tmp_path, capsys):
    """#2404: three planner lines, but the client only received two."""
    row = dict(
        type="timing",
        command='type "hello"',
        index=1,
        frame_t=0.0,
        request_t=0.1,
        headers_t=0.2,
        line_start_t=0.3,
        line_done_t=0.4,
        dispatched_t=0.5,
    )
    events = [
        dict(row, turn=1),  # older record without extra
        dict(row, turn=2, extra={"verdict": "allow"}),
        dict(row, turn=3, extra={"verdict": "deny", "repeat_skipped": True}),
    ]
    path = tmp_path / "run.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    assert main(["replay", str(path)]) == 0
    first, second, skipped = [line for line in capsys.readouterr().out.splitlines() if 'type "hello"' in line]
    for line in (first, second):
        assert "skipped" not in line and line.split()[-4:] == ["100", "-", "-", "500"]
    assert '[skipped repeat] type "hello"' in skipped
    assert skipped.split()[-8:] == ["100", "100", "100", "100", "-", "-", "-", "-"]


@pytest.mark.parametrize(
    "encoding, expected",
    [
        ("cp1252", "café " + r"\u4f60\u597d \U0001f600"),
        ("utf-8", "café 你好 😀"),
    ],
)
def test_replay_redirected_output(tmp_path, encoding, expected):
    path = tmp_path / "run.jsonl"
    text = "café 你好 😀"
    events = [
        {"type": "turn_done", "text": f'say "{text}"'},
        {"type": "timing", "turn": 1, "index": 1, "command": f'say "{text}"'},
        {"type": "run_done", "t": 1, "status": "done", "summary": text},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    buf = BytesIO()
    with TextIOWrapper(buf, encoding=encoding, write_through=True) as out, redirect_stdout(out):
        assert main(["replay", str(path)]) == 0
        assert out.encoding == encoding and out.errors == "strict"
        output = buf.getvalue().decode(encoding)
    assert output.count(f'say "{expected}"') == 2
    assert f"done: {expected}" in output


def test_replay_error_with_unencodable_path(tmp_path):
    path = tmp_path / "你好.jsonl"
    path.write_bytes(b"invalid\n")
    buf = BytesIO()
    with TextIOWrapper(buf, encoding="cp1252", write_through=True) as err, redirect_stderr(err):
        assert main(["replay", str(path)]) == 1
        message = buf.getvalue().decode("cp1252")
    assert r"\u4f60\u597d.jsonl" in message and "line 1" in message
