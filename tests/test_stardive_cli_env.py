"""A benchmark env file belongs to one CLI invocation."""

import os

import pytest

from freefall.stardive import __main__ as cli
from freefall.stardive.eval import runner


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_eval_env_accepts_utf8_with_or_without_bom(tmp_path, encoding):
    path = tmp_path / "bench.env"
    path.write_text("BENCH_FIXTURE=示例=1\n# comment\n", encoding=encoding)
    assert cli.load_env_file(path) == {"BENCH_FIXTURE": "示例=1"}


@pytest.mark.parametrize("first_fails", [False, True])
def test_scoped_eval_env_keeps_shell_precedence_across_runs(monkeypatch, tmp_path, first_fails):
    monkeypatch.delenv("BENCH_FIXTURE", raising=False)
    monkeypatch.setenv("BENCH_SHELL", "shell")
    observed = []

    async def simulate(args):
        observed.append((os.environ["BENCH_FIXTURE"], os.environ["BENCH_SHELL"]))
        if first_fails and len(observed) == 1:
            raise RuntimeError("test failure")
        return 0

    monkeypatch.setattr(runner, "run_eval_cli", simulate)
    for i, name in enumerate(("first", "second")):
        path = tmp_path / f"{name}.env"
        path.write_text(f"BENCH_FIXTURE={name}\nBENCH_SHELL=ignored\n", encoding="utf-8")
        args = ["eval", "--allow-paid", "--env-file", str(path)]
        if i == 0 and first_fails:
            with pytest.raises(RuntimeError, match="test failure"):
                cli.main(args)
        else:
            assert cli.main(args) == 0
        assert os.environ["BENCH_SHELL"] == "shell"
        leftover = os.getenv("BENCH_FIXTURE")
        assert leftover is None
    assert observed == [("first", "shell"), ("second", "shell")]
