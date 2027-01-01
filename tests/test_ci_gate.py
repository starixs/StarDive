"""The CI gate's own checks (scripts/ci/gate.py) and the Windows skip list (tests/conftest.py)."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GATE_PATH = ROOT / "scripts" / "ci" / "gate.py"

pytestmark = pytest.mark.skipif(sys.version_info < (3, 11), reason="gate.py needs tomllib")


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("ci_gate", GATE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GOOD = """\
name: x
on:
  pull_request:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - run: echo ok
"""


def problems_of(gate, tmp_path, text):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    path = wf / "w.yml"
    path.write_text(text)
    gate.ROOT = tmp_path
    try:
        return gate.workflow_problems(path)
    finally:
        gate.ROOT = ROOT


def test_a_clean_workflow_passes(gate, tmp_path):
    assert problems_of(gate, tmp_path, GOOD) == []


@pytest.mark.parametrize(
    "change, expected",
    [
        (("  pull_request:", "  pull_request_target:"), "pull_request_target"),
        (("@3d3c42e5aac5ba805825da76410c181273ba90b1", "@v7"), "not pinned by full commit SHA"),
        (("    timeout-minutes: 5\n", ""), "has no timeout-minutes"),
        (("  contents: read", "  contents: write"), "top-level permissions must be read-only"),
        (("permissions:\n  contents: read\n", ""), "no top-level permissions"),
        (("    timeout-minutes: 5\n", "    timeout-minutes: 5\n    continue-on-error: true\n"), "continue-on-error"),
    ],
)
def test_each_policy_rule_is_enforced(gate, tmp_path, change, expected):
    problems = problems_of(gate, tmp_path, GOOD.replace(*change))
    assert any(expected in p for p in problems), problems


def test_local_actions_need_no_pin(gate, tmp_path):
    assert (
        problems_of(
            gate,
            tmp_path,
            GOOD.replace("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "./.github/actions/local"),
        )
        == []
    )


def test_the_repo_workflows_pass_the_policy(gate):
    assert gate.workflows() == []


def test_every_python_dependency_is_pinned_exactly(gate, tmp_path):
    out = tmp_path / "pins.txt"
    assert gate.pins(out) == []
    lines = out.read_text().splitlines()
    assert lines and all("==" in line and ";" not in line for line in lines)


@pytest.mark.parametrize("failing", [None, 0, 1])
def test_all_python_marker_variants_are_audited_and_fail_closed(gate, tmp_path, monkeypatch, failing):
    out = tmp_path / "pins.txt"
    assert gate.pins(out) == []
    pins = out.read_text().splitlines()
    assert {"numpy==2.4.6", "numpy==2.5.5"} <= set(pins)
    pins.extend(["Other.Name==1", "other_name==2"])
    out.write_text("\n".join(pins))
    seen = []

    def audit(command):
        assert command[:3] == [sys.executable, "-m", "pip_audit"]
        assert {"--no-deps", "--strict", "--disable-pip", "--ignore-vuln", "reviewed-existing-exception"} <= set(
            command
        )
        assert command[-2] == "-r"
        group = Path(command[-1]).read_text().splitlines()
        names = [v.split("==")[0].lower().replace("_", "-").replace(".", "-") for v in group]
        assert group and len(set(names)) == len(names)
        rc = 1 if len(seen) == failing else 0
        seen.append(group)
        return subprocess.CompletedProcess(command, rc)

    monkeypatch.setattr(gate.subprocess, "run", audit)
    result = gate.audit_pins(out, ["reviewed-existing-exception"])
    assert bool(result) == (failing is not None)
    assert sorted(item for group in seen for item in group) == sorted(pins)
    assert len(seen) >= 2 and out.read_text().splitlines() == pins


def test_empty_or_invalid_audit_manifest_never_succeeds(gate, tmp_path):
    for content in ("", "unpinned", "other>=2"):
        path = tmp_path / "pins.txt"
        path.write_text(content)
        assert gate.audit_pins(path, [])


def test_leak_patterns(gate):
    home = "/" + "Users/" + "someone/project"
    assert gate.MACHINE_PATH.search(home)
    assert gate.MACHINE_PATH.search("/" + "home/" + "someone")
    assert not gate.MACHINE_PATH.search("/" + "Users/" + "Shared/x")
    mail = "someone" + "@" + "mail.test"
    assert gate.EMAIL.search(mail) and not gate.EMAIL_OK.search(mail)
    for ok in ("a" + "@" + "example.com", "1+a" + "@" + "users.noreply.github.com"):
        assert gate.EMAIL_OK.search(gate.EMAIL.search(ok).group(0))
    assert not gate.EMAIL.search("cargo-deny" + "@" + "0.22.1")  # a version, not an address


@pytest.mark.parametrize(
    "page",
    [
        "website/index.html",
        "website/download/index.html",
        "website/opensource/index.html",
        "website/product/index.html",
    ],
)
def test_public_contact_is_limited_to_one_exact_footer_line(gate, tmp_path, monkeypatch, page):
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    address = "contact" + "@" + "starixs.com"
    line = f'          <div class="footer-contact">{address}</div>'
    footer = f'  <footer class="site-footer">\n{line}\n  </footer>\n'
    assert not gate.EMAIL_OK.search(address)

    def scan(text, path=page):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        monkeypatch.setattr(gate, "tracked_text_files", lambda: [file])
        return [problem.split(": ")[1] for problem in gate.leaks()]

    assert scan(footer) == []
    assert scan(footer, "website/other/index.html") == ["email"]
    assert scan(footer, "other/" + page) == ["email"]
    assert scan(line) == ["email"]
    assert scan(footer + line) == ["email"]
    assert scan(footer.replace(line, line + "\n" + line)) == ["email"]
    assert scan(footer.replace("contact@", "staff@")) == ["email"]
    assert scan(footer.replace("starixs.com", "mail.test")) == ["email"]
    assert scan(footer.replace(line, line.strip())) == ["email"]
    assert scan(footer.replace(line, line + " extra")) == ["email"]
    assert scan(footer.replace(line, line + " " + address)) == ["email", "email"]
    assert scan(footer + "/" + "Users/" + "someone/project") == ["machine path"]


def test_iter_emails_matches_finditer_and_stays_linear(gate):
    import random
    import time

    def spans(fn, text):
        return [(m.start(), m.end(), m.group(0)) for m in fn(text)]

    at = "@"
    edge_cases = [
        "",
        "plain words without an at sign",
        f"{at}example.com",
        f"a{at}b.com+x{at}y.org",
        f"1+a{at}users.noreply.github.com+real{at}mail.test",
        f"a{at}bad{at}good.org",
        f"a{at}b.com.x{at}y.org",
        f"cargo-deny{at}0.22.1",
        f"caf\u00e9\u203fname{at}sub.mail.test",
        f"{at}{at}a{at}b.c{at}{at}d{at}e.f{at}",
    ]
    for sample in edge_cases:
        assert spans(gate._iter_emails, sample) == spans(gate.EMAIL.finditer, sample), sample

    rng = random.Random(1090)
    alphabet = list(f"ab12._+-{at}{at}! \u00e9\u203f")
    for _ in range(1500):
        sample = "".join(rng.choices(alphabet, k=rng.randint(0, 48)))
        assert spans(gate._iter_emails, sample) == spans(gate.EMAIL.finditer, sample), sample

    # Linear time on multi-million-character lines (public #1090).
    big_lines = [
        "a" * 1_000_000,
        "a" * 1_000_000 + f"{at}bad",
        ("a" * 1000 + f"{at}0.1 ") * 1000,
        "a" * 999_980 + f" user{at}mail.test",
    ]
    t0 = time.perf_counter()
    found = [m.group(0) for line in big_lines for m in gate._iter_emails(line)]
    elapsed = time.perf_counter() - t0
    assert found == [f"user{at}mail.test"]
    assert elapsed < 1.0, f"took {elapsed:.3f}s"


def test_conflict_markers_are_found(gate, tmp_path):
    ours, base, mid, theirs = "<" * 7, "|" * 7, "=" * 7, ">" * 7
    text = f"intro\n{ours} HEAD\nmine\n{base} base\nold\n{mid}\nyours\n{theirs} origin/main\nend\n"
    found = gate.conflict_problems(text, "docs/safety.md")
    assert [p.split(": ", 1)[0] for p in found] == ["docs/safety.md:2", "docs/safety.md:4", "docs/safety.md:8"]
    # A bare marker line with nothing after it counts too.
    assert gate.conflict_problems(f"{ours}\nx\n{theirs}\n", "a.py") != []
    # Markdown headings, diff hunks in prose and arrows are not markers.
    clean = f"Title\n{mid}\n\n    {ours} indented in a code block\nx <<<<<<<< y\n{'>' * 8} eight\n-> and >> stay\n"
    assert gate.conflict_problems(clean, "README.md") == []


def test_the_repo_has_no_conflict_markers(gate):
    assert gate.conflicts() == []


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_release_fills_the_cask_version_and_sha256():
    fill = load_script("fill_cask").fill
    cask = 'cask "freefall" do\n  version "0.0.0"\n  sha256 "' + "0" * 64 + '"\nend\n'
    out = fill(cask, "1.2.3", "ab" * 32)
    assert '  version "1.2.3"' in out and '  sha256 "' + "ab" * 32 + '"' in out
    for bad in (("v1.2.3", "ab" * 32), ("1.2.3", "xyz"), ("1.2.3", "AB" * 32)):
        with pytest.raises(SystemExit):
            fill(cask, *bad)
    with pytest.raises(SystemExit):
        fill(cask.replace('  version "0.0.0"\n', ""), "1.2.3", "ab" * 32)


def test_the_real_cask_can_be_filled():
    cask = ROOT / "packaging" / "homebrew" / "stardive.rb"
    if not cask.is_file():
        pytest.skip("no Homebrew cask in this tree")
    out = load_script("fill_cask").fill(cask.read_text(), "1.2.3", "cd" * 32)
    assert 'version "1.2.3"' in out and "0" * 64 not in out


def test_windows_skip_list_names_only_tests_that_exist():
    """A stale entry would silently skip nothing; a typo would never skip. Both fail here."""
    conftest = ROOT / "tests" / "conftest.py"
    spec = importlib.util.spec_from_file_location("tests_conftest", conftest)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    missing = []
    for node_id, reason in mod.WINDOWS_KNOWN_FAILURES.items():
        assert reason.strip(), node_id
        rel, name = node_id.split("::")
        tree = ast.parse((ROOT / rel).read_text())
        names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if name not in names:
            missing.append(node_id)
    assert missing == []


@pytest.mark.parametrize("key", ["  a:  # the only job\n", "  a :\n"])
def test_a_job_key_written_plainly_still_needs_a_timeout(gate, tmp_path, key):
    """YAML lets a job key carry a comment or a space before the colon. The gate
    must still see the job, or a missing timeout hides behind that spelling."""
    text = GOOD.replace("  a:\n", key).replace("    timeout-minutes: 5\n", "")
    problems = problems_of(gate, tmp_path, text)
    assert any("job a has no timeout-minutes" in p for p in problems), problems


def test_detect_changes_full_matrix_when_paths_none():
    detect = load_script("detect_changes")
    res = detect.classify(None)
    assert res["schema"] is True
    assert res["swift"] is True
    assert res["install"] is True
    assert res["linux_e2e"] is True
    assert res["msi"] is True
    assert res["audit"] is True
    assert res["workflows"] is True
    assert res["skip_rust_backtracking"] is False
    assert [m["name"] for m in res["python_matrix"]] == ["macos", "ubuntu", "windows"]
    assert [m["name"] for m in res["rust_matrix"]] == ["macos", "ubuntu", "windows"]


def test_detect_changes_swift_only_uses_single_macos_slot_and_ubuntu_python():
    detect = load_script("detect_changes")
    res = detect.classify(["app/Sources/FreefallApp/AppState.swift", "app/Tests/FreefallAppTests/FooTests.swift"])
    assert res["swift"] is True
    assert res["install"] is False
    assert res["has_rust"] is False
    assert res["linux_e2e"] is False
    assert res["msi"] is False
    assert res["schema"] is False
    # Static Python tests inspect app/Sources/*.swift on ubuntu without taking a macOS slot.
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu"]


def test_detect_changes_protocol_swift_triggers_schema():
    detect = load_script("detect_changes")
    res = detect.classify(["app/Sources/FreefallCore/Protocol.swift"])
    assert res["schema"] is True
    assert res["swift"] is True


def test_detect_changes_src_or_tests_pr_runs_fast_ubuntu_only_without_macos_slots():
    detect = load_script("detect_changes")
    res = detect.classify(["src/freefall/cli.py", "tests/test_http_client_loops.py"])
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu"]
    assert res["has_rust"] is False
    assert res["swift"] is False
    assert res["install"] is False
    assert res["linux_e2e"] is False
    assert res["msi"] is False
    assert res["schema"] is True


def test_detect_changes_windows_client_skips_macos_and_linux_e2e():
    detect = load_script("detect_changes")
    res = detect.classify(["clients/windows/src/lib.rs"])
    assert [m["name"] for m in res["rust_matrix"]] == ["ubuntu", "windows"]
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu", "windows"]
    assert res["skip_rust_backtracking"] is True
    assert res["msi"] is True
    assert res["linux_e2e"] is False
    assert res["swift"] is False
    assert res["install"] is False


def test_detect_changes_rust_gate_change_enables_backtracking():
    detect = load_script("detect_changes")
    res = detect.classify(["clients/brain/gate/src/deny.rs"])
    assert [m["name"] for m in res["rust_matrix"]] == ["ubuntu", "windows"]
    assert res["skip_rust_backtracking"] is False


def test_detect_changes_docs_only_skips_all_heavy_jobs():
    detect = load_script("detect_changes")
    res = detect.classify(["README.md", "docs/index.md"])
    assert res["has_python"] is False
    assert res["has_rust"] is False
    assert res["swift"] is False
    assert res["install"] is False
    assert res["linux_e2e"] is False
    assert res["msi"] is False
    assert res["audit"] is False
    assert res["workflows"] is False


def test_detect_changes_ci_workflow_triggers_pr_checks_without_macos_python_or_rust():
    detect = load_script("detect_changes")
    for path in (".github/workflows/ci.yml", "./.github/workflows/ci.yml"):
        res = detect.classify([path])
        assert res["workflows"] is True
        assert res["audit"] is True
        assert res["swift"] is True
        assert res["install"] is True
        assert res["skip_rust_backtracking"] is False
        assert [m["name"] for m in res["python_matrix"]] == ["ubuntu", "windows"]
        assert [m["name"] for m in res["rust_matrix"]] == ["ubuntu", "windows"]


def test_detect_changes_aux_workflow_runs_only_workflows():
    detect = load_script("detect_changes")
    res = detect.classify([".github/workflows/cancel-closed-pr-ci.yml"])
    assert res["workflows"] is True
    assert res["has_python"] is False
    assert res["has_rust"] is False
    assert res["swift"] is False
    assert res["install"] is False


def test_detect_changes_falls_back_to_full_matrix_without_merge_parents(tmp_path):
    detect = load_script("detect_changes")
    # make ci puts tmp_path inside the checkout, whose HEAD can be a merge.
    # Give this case its own empty repository with no parents to compare.
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    assert detect.changed_paths_from_git(tmp_path) is None


def test_run_python_tests_partition_covers_every_file_once():
    runner = load_script("run_python_tests")
    files = runner.discover_test_files(ROOT / "tests")
    assert len(files) >= 100
    shards = runner.partition_files(files, 4)
    assert len(shards) == 4
    flattened = [p for shard in shards for p in shard]
    assert sorted(flattened) == files
    assert len(set(flattened)) == len(files)


@pytest.mark.parametrize(
    ("codes", "expected"),
    [((0, 5, 5, 5), 0), ((5, 5, 5, 5), 5), ((0, 1, 5, 5), 1), ((0, 2, 5, 5), 1)],
)
def test_python_shards_handle_empty_selections_together(tmp_path, monkeypatch, capsys, codes, expected):
    runner = load_script("run_python_tests")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    tests = tmp_path / "tests"
    tests.mkdir()
    for i in range(len(codes)):
        (tests / f"test_{i}.py").touch()

    def shard(idx, files, **kwargs):
        return idx, 0.0, subprocess.CompletedProcess([], codes[idx - 1], "recorded result", "")

    monkeypatch.setattr(runner, "_run_shard", shard)
    assert runner.main(["--workers", "4"]) == expected
    output = capsys.readouterr()
    assert output.out.count("EMPTY") == codes.count(5)
    if expected == 1:
        assert f"exit {codes[1]}" in output.err


@pytest.mark.parametrize(("times", "message"), [((2.0, 0.0), "enqueue"), ((0.0, 2.0), "callback")])
def test_each_write_latency_limit_is_strict(tmp_path, monkeypatch, times, message):
    import test_lane_c_write_latency as latency

    monkeypatch.setattr(latency, "_exercise_25_frame_writes", lambda *_: times)
    with pytest.raises(AssertionError, match=message):
        latency.test_25_frame_encrypted_async_write_event_loop_jitter_under_2ms(tmp_path, monkeypatch)


@pytest.mark.parametrize("failed_shard", [None, 1, 2, 3])
def test_timing_files_run_alone_once_and_still_block_ci(tmp_path, monkeypatch, failed_shard):
    runner = load_script("run_python_tests")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    tests = tmp_path / "tests"
    tests.mkdir()
    timing = tests / "test_lane_c_write_latency.py"
    observed = [
        tests / "test_gate_backtracking.py",
        tests / "test_configurable_token_limit.py",
        tests / "test_realtime_inspect_roi.py",
        tests / "test_fastbrain_post_wait_and_roi.py",
    ]
    other = tests / "test_lane_c_readonly_and_memory.py"
    for path in [timing, *observed, other]:
        path.touch()
    seen = []

    def record(idx, files, **kwargs):
        assert files == [[timing], observed, [other]][idx - 1]
        if idx == 1:
            assert kwargs["coverage_dir"] is None
        else:
            assert seen == [[timing], observed][: idx - 1]
            assert kwargs["coverage_dir"] == tmp_path / "cov"
            (kwargs["coverage_dir"] / f".coverage.shard{idx}").write_bytes(b"covered")
        seen.append(files)
        return idx, 0.0, subprocess.CompletedProcess([], int(idx == failed_shard), "", "")

    monkeypatch.setattr(runner, "_run_shard", record)
    reports = []

    def report(cmd, **kwargs):
        reports.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(runner.subprocess, "run", report)
    args = ["--workers", "4", "--coverage", "--coverage-dir", str(tmp_path / "cov")]
    assert runner.main(args) == int(failed_shard is not None)
    assert seen == [[timing], observed, [other]]
    if failed_shard is not None:
        assert not reports
    else:
        assert len(reports) == 2 and "combine" in reports[0] and "report" in reports[1]
        assert [Path(path).name for path in reports[0][-2:]] == [".coverage.shard2", ".coverage.shard3"]


def test_python_shards_accept_relative_test_directory(tmp_path, monkeypatch):
    from types import SimpleNamespace

    runner = load_script("run_python_tests")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    tests = tmp_path / "tests"
    tests.mkdir()
    assert runner.main([]) == 5
    (tests / "test_one.py").touch()

    def record(cmd, **kwargs):
        assert cmd[-1] == str(Path("tests/test_one.py"))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(run=record))
    assert runner.main(["--tests-dir", "tests"]) == 0
    with pytest.raises(SystemExit, match="2"):
        runner.main(["--tests-dir", ".."])


@pytest.mark.parametrize(("code", "expected"), [(0, 0), (5, 5), (2, 1)])
def test_python_shards_keep_statistics_separate_from_stderr(tmp_path, monkeypatch, capsys, code, expected):
    from types import SimpleNamespace

    runner = load_script("run_python_tests")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_one.py").touch()
    summary = {0: "1 passed", 5: "1 deselected", 2: "1 error"}[code]
    stdout = f"progress\n\x1b[32m{summary} in 0.01s\x1b[0m\n\x1b[0m\n"
    stderr = "server warning\nlate diagnostic\n"
    result = subprocess.CompletedProcess([], code, stdout, stderr)
    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(run=lambda *args, **kwargs: result))

    assert runner.main([]) == expected
    output = capsys.readouterr()
    assert f" — {summary} in 0.01s\n" in output.out
    assert "late diagnostic" not in output.out
    if code == 2:
        assert stdout in output.err and output.err.count(stderr) == 1
    else:
        assert "[shard 1/1] stderr (2 line(s)) — late diagnostic" in output.err
        assert "server warning" not in output.err


def test_python_shards_decode_utf8_child_output(tmp_path, monkeypatch):
    runner = load_script("run_python_tests")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    test_file = tests / "test_chinese.py"
    test_file.write_text(
        "def test_x():\n    print('中文输出🚀', flush=True)\n    assert False, '中文断言🚀'\n",
        encoding="utf-8",
    )

    _, _, proc = runner._run_shard(
        1,
        [test_file],
        python=sys.executable,
        basetemp_root=tmp_path / "temps",
        coverage_dir=None,
    )

    assert proc.returncode == 1
    assert "中文输出🚀" in proc.stdout
    assert "中文断言🚀" in proc.stdout
    assert "1 failed" in runner._summary(proc.stdout)


def test_python_shards_resolve_output_paths_from_the_callers_cwd(tmp_path, monkeypatch):
    from types import SimpleNamespace

    runner = load_script("run_python_tests")
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests/test_one.py").touch()
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "ROOT", repo)
    monkeypatch.chdir(caller)

    def shard(idx, files, **kwargs):
        basetemp_root = kwargs["basetemp_root"]
        coverage_dir = kwargs["coverage_dir"]
        assert basetemp_root.is_absolute() and basetemp_root.parent == caller
        assert coverage_dir.is_absolute() and coverage_dir.parent == caller
        coverage_dir.mkdir(parents=True, exist_ok=True)
        (coverage_dir / ".coverage.shard1").write_bytes(b"data")
        return idx, 0.0, subprocess.CompletedProcess([], 0, "1 passed", "")

    monkeypatch.setattr(runner, "_run_shard", shard)
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )

    assert runner.main(["--coverage", "--basetemp", "rel-base", "--coverage-dir", "rel-cov"]) == 0
    assert (caller / "rel-cov/.coverage").read_bytes() == b"data"


def _extract_embedded_python(workflow_name: str) -> str:
    import textwrap

    text = (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    _, _, tail = text.partition("python3 - <<'PY'\n")
    body, sep, _ = tail.partition("\n          PY")
    assert sep, f"embedded python block not found in {workflow_name}"
    return textwrap.dedent(body)


def _run_embedded_python(script: str, env: dict[str, str], gh_handler, monkeypatch):
    import io

    calls = []

    def fake_run(cmd, **kwargs):
        assert cmd[:2] == ["gh", "api"]
        calls.append(cmd)
        return gh_handler(cmd)

    out, err = io.StringIO(), io.StringIO()
    for key in (
        "GH_TOKEN",
        "GH_REPO",
        "EVENT_NAME",
        "REF_TYPE",
        "REF_NAME",
        "RUN_ID",
        "RUN_BRANCH",
        "RUN_HEAD_REPO",
        "PR_NUMBER",
        "PR_HEAD_REF",
        "CLOSED_PR_NUMBER",
        "CLOSED_PR_HEAD_SHA",
        "CLOSED_PR_HEAD_REF",
        "GITHUB_STEP_SUMMARY",
    ):
        monkeypatch.delenv(key, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    code = 0
    try:
        exec(compile(script, "<workflow>", "exec"), {"__name__": "__main__"})
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue(), calls


@pytest.mark.parametrize(
    ("ref_type", "ref_name", "pulls", "expected_code", "expected_msg"),
    [
        (
            "branch",
            "feat/ready-pr",
            [
                {
                    "number": 600,
                    "state": "open",
                    "draft": False,
                    "head": {"ref": "feat/ready-pr", "repo": {"full_name": "acme/repo"}},
                }
            ],
            0,
            "open ready PR: #600",
        ),
        (
            "branch",
            "codex/main-ci-repair-520",
            [
                {
                    "number": 525,
                    "state": "open",
                    "draft": True,
                    "head": {"ref": "codex/main-ci-repair-520", "repo": {"full_name": "acme/repo"}},
                }
            ],
            1,
            "Draft PR #525",
        ),
        (
            "branch",
            "codex/verify-520-525-stress",
            [],
            1,
            "no open ready-for-review PR",
        ),
        (
            "tag",
            "v0.0.25",
            [],
            1,
            "got tag='v0.0.25'",
        ),
    ],
)
def test_ci_dispatch_guard_blocks_draft_and_untracked_branches(
    monkeypatch, ref_type, ref_name, pulls, expected_code, expected_msg
):
    import json

    script = _extract_embedded_python("ci.yml")

    def fake_gh(cmd):
        return subprocess.CompletedProcess(cmd, 0, json.dumps(pulls), "")

    code, out, _err, calls = _run_embedded_python(
        script,
        {"GH_TOKEN": "tok", "GH_REPO": "acme/repo", "REF_TYPE": ref_type, "REF_NAME": ref_name},
        fake_gh,
        monkeypatch,
    )
    assert code == expected_code
    assert expected_msg in out
    if ref_type == "tag":
        assert calls == []
    else:
        assert len(calls) == 1
        assert "head=acme%3A" in calls[0][-1]


@pytest.mark.parametrize(
    ("branch", "pulls", "expect_cancel"),
    [
        ("main", [], False),
        (
            "feat/ready",
            [
                {
                    "number": 601,
                    "state": "open",
                    "draft": False,
                    "head": {"ref": "feat/ready", "repo": {"full_name": "acme/repo"}},
                }
            ],
            False,
        ),
        (
            "codex/main-ci-repair-520",
            [
                {
                    "number": 525,
                    "state": "open",
                    "draft": True,
                    "head": {"ref": "codex/main-ci-repair-520", "repo": {"full_name": "acme/repo"}},
                }
            ],
            True,
        ),
        ("codex/verify-temp", [], True),
    ],
)
def test_guard_ci_dispatch_workflow_run_cancels_disallowed_runs(monkeypatch, tmp_path, branch, pulls, expect_cancel):
    import json

    script = _extract_embedded_python("guard-ci-dispatch.yml")
    summary = tmp_path / "summary.md"

    def fake_gh(cmd):
        if "--method" in cmd and cmd[cmd.index("--method") + 1] == "POST":
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(pulls), "")

    code, out, _err, calls = _run_embedded_python(
        script,
        {
            "GH_TOKEN": "tok",
            "GH_REPO": "acme/repo",
            "EVENT_NAME": "workflow_run",
            "RUN_ID": "999001",
            "RUN_BRANCH": branch,
            "RUN_HEAD_REPO": "acme/repo",
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        fake_gh,
        monkeypatch,
    )
    assert code == 0
    post_calls = [c for c in calls if "--method" in c and c[c.index("--method") + 1] == "POST"]
    if expect_cancel:
        assert len(post_calls) == 1
        assert post_calls[0][-1] == "repos/acme/repo/actions/runs/999001/cancel"
        assert "cancelled run 999001" in out
        assert "cancelled run 999001" in summary.read_text(encoding="utf-8")
    else:
        assert post_calls == []
        assert "allow run 999001" in out


def test_guard_ci_dispatch_converted_to_draft_cancels_active_dispatch_runs(monkeypatch):
    import json

    script = _extract_embedded_python("guard-ci-dispatch.yml")

    def fake_gh(cmd):
        path = cmd[-1]
        if "--method" in cmd and cmd[cmd.index("--method") + 1] == "POST":
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        if "/pulls?" in path:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    [
                        {
                            "number": 525,
                            "state": "open",
                            "draft": True,
                            "head": {"ref": "codex/main-ci-repair-520", "repo": {"full_name": "acme/repo"}},
                        }
                    ]
                ),
                "",
            )
        if "status=in_progress" in path:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "workflow_runs": [
                            {"id": 111, "head_branch": "codex/main-ci-repair-520"},
                            {"id": 222, "head_branch": "main"},
                        ]
                    }
                ),
                "",
            )
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"workflow_runs": []}), "")

    code, out, _err, calls = _run_embedded_python(
        script,
        {
            "GH_TOKEN": "tok",
            "GH_REPO": "acme/repo",
            "EVENT_NAME": "pull_request",
            "PR_NUMBER": "525",
            "PR_HEAD_REF": "codex/main-ci-repair-520",
        },
        fake_gh,
        monkeypatch,
    )
    assert code == 0
    cancelled = [c[-1] for c in calls if "--method" in c and c[c.index("--method") + 1] == "POST"]
    assert cancelled == ["repos/acme/repo/actions/runs/111/cancel"]
    assert "converted to draft" in out


def test_detect_changes_guard_workflow_runs_only_workflows():
    detect = load_script("detect_changes")
    res = detect.classify([".github/workflows/guard-ci-dispatch.yml"])
    assert res["workflows"] is True
    assert res["has_python"] is False
    assert res["has_rust"] is False
    assert res["swift"] is False
    assert res["install"] is False


def test_cancel_closed_pr_ci_sweeps_workflow_dispatch_without_touching_main(monkeypatch):
    import json

    script = _extract_embedded_python("cancel-closed-pr-ci.yml")

    def fake_gh(cmd):
        path = cmd[-1]
        if "--method" in cmd and cmd[cmd.index("--method") + 1] == "POST":
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        if "event=workflow_dispatch&status=in_progress" in path:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "workflow_runs": [
                            {
                                "id": 301,
                                "run_number": 10,
                                "head_branch": "feat/closed",
                                "head_sha": "abc",
                                "pull_requests": [],
                            },
                            {
                                "id": 302,
                                "run_number": 11,
                                "head_branch": "main",
                                "head_sha": "abc",
                                "pull_requests": [],
                            },
                        ]
                    }
                ),
                "",
            )
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"workflow_runs": []}), "")

    code, out, _err, calls = _run_embedded_python(
        script,
        {
            "GH_TOKEN": "tok",
            "GH_REPO": "acme/repo",
            "EVENT_NAME": "pull_request",
            "CLOSED_PR_NUMBER": "555",
            "CLOSED_PR_HEAD_SHA": "abc",
            "CLOSED_PR_HEAD_REF": "feat/closed",
        },
        fake_gh,
        monkeypatch,
    )
    assert code == 0
    cancelled = [c[-1] for c in calls if "--method" in c and c[c.index("--method") + 1] == "POST"]
    assert cancelled == ["repos/acme/repo/actions/runs/301/cancel"]
    assert "cancelled run #10 (301, branch=feat/closed)" in out


def test_detect_changes_windows_tauri_cargo_triggers_audit_and_rust_windows():
    detect = load_script("detect_changes")
    for rel in ("clients/windows-app/src-tauri/Cargo.toml", "clients/windows-app/src-tauri/Cargo.lock"):
        res = detect.classify([rel])
        assert res["audit"] is True, rel
        assert res["has_rust"] is True, rel
        assert any(entry["name"] == "windows" for entry in res["rust_matrix"]), rel


def test_packaging_and_installer_hardening_invariants():
    appimage = (ROOT / "clients/linux/packaging/build-appimage.sh").read_text(encoding="utf-8")
    assert "PIP_CONFIG_FILE=/dev/null" in appimage
    assert "ImageMath.py" in appimage
    assert "-I -m pip check" in appimage

    bundle = (ROOT / "app/scripts/bundle.sh").read_text(encoding="utf-8")
    assert "trap 'restore_keychains' EXIT" in bundle
    assert "trap 'restore_keychains; exit 130' INT" in bundle
    assert "trap 'restore_keychains; exit 143' TERM" in bundle

    check_dmg = (ROOT / "scripts/check_dmg.sh").read_text(encoding="utf-8")
    assert 'mktemp -d "$MNT_BASE/mnt.XXXXXX"' in check_dmg
    assert "trap 'cleanup_mnt' EXIT" in check_dmg
    assert "trap 'cleanup_mnt; exit 130' INT" in check_dmg
    assert "trap 'cleanup_mnt; exit 143' TERM" in check_dmg

    build_ps1 = (ROOT / "clients/windows-app/build.ps1").read_text(encoding="utf-8")
    assert "sys.argv[1]" in build_ps1
    assert "r'$repo/pyproject.toml'" not in build_ps1

    nsi = (ROOT / "windows-ui/Setup.nsi").read_text(encoding="utf-8")
    assert '"StarDiveIslandTest007"' in nsi
    assert '"${APP_DIR}"' in nsi
    assert "manifest.txt" in nsi
    assert 'RMDir "$INSTDIR\\.stardive-rollback"' in nsi

    pkg_ps1 = (ROOT / "windows-ui/package.ps1").read_text(encoding="utf-8")
    assert "rollback-manifest.txt" in pkg_ps1
    assert "brain-prev" in pkg_ps1


def test_ci_downstream_jobs_handle_skipped_dispatch_guard_ancestor():
    """GitHub Actions skips downstream jobs whose `if:` omits a status check function
    whenever any transitive `needs:` ancestor (`dispatch-guard` on `main`) is skipped."""
    import re

    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    jobs: dict[str, dict[str, object]] = {}
    in_jobs = False
    current: str | None = None
    in_needs_list = False
    for raw_line in text.splitlines():
        if raw_line.startswith("jobs:"):
            in_jobs = True
            current = None
            in_needs_list = False
            continue
        if not in_jobs:
            continue
        if raw_line and not raw_line[0].isspace():
            break
        m_job = re.match(r"^  ([A-Za-z0-9_-]+)\s*:", raw_line)
        if m_job:
            current = m_job.group(1)
            jobs[current] = {"needs": [], "if": ""}
            in_needs_list = False
            continue
        if current is None:
            continue
        if in_needs_list:
            m_item = re.match(r"^      -\s*([A-Za-z0-9_-]+)", raw_line)
            if m_item:
                jobs[current]["needs"].append(m_item.group(1))
                continue
            in_needs_list = False
        m_needs = re.match(r"^    needs:\s*(.*)$", raw_line)
        if m_needs:
            val = m_needs.group(1).split("#", 1)[0].strip()
            if not val:
                in_needs_list = True
            elif val.startswith("[") and val.endswith("]"):
                jobs[current]["needs"].extend(p.strip().strip("'\"") for p in val[1:-1].split(",") if p.strip())
            else:
                jobs[current]["needs"].append(val.strip("'\""))
            continue
        m_if = re.match(r"^    if:\s*(.+)$", raw_line)
        if m_if:
            jobs[current]["if"] = m_if.group(1).strip()

    assert "dispatch-guard" in jobs and jobs["dispatch-guard"]["if"]

    def _reaches(job_name: str, target: str) -> bool:
        seen: set[str] = set()
        stack = list(jobs[job_name]["needs"])
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            if cur not in seen and cur in jobs:
                seen.add(cur)
                stack.extend(jobs[cur]["needs"])
        return False

    checked = []
    for name, job in jobs.items():
        if name == "dispatch-guard" or not _reaches(name, "dispatch-guard"):
            continue
        checked.append(name)
        cond = str(job["if"])
        assert any(fn in cond for fn in ("cancelled()", "always()")), (
            f"CI job {name!r} transitively depends on skipped-on-main dispatch-guard "
            f"without an explicit status check function in `if: {cond}`"
        )
        for parent in job["needs"]:
            assert f"needs.{parent}.result" in cond, (
                f"CI job {name!r} uses a status check function but does not verify needs.{parent}.result"
            )
    assert {"changes", "schema", "python", "rust", "linux-e2e", "swift", "install", "audit", "workflows", "msi"} <= set(
        checked
    )
