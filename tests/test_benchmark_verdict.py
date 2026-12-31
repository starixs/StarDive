"""Negative controls for benchmark exit status. Never contact a provider or start a real client."""

import asyncio
import importlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.stardive import __main__ as cli
from freefall.stardive.eval import grounding_bench, osworld_bench, runner, verdict
from scripts import bench_click, bench_faults, bench_grounding, bench_live_events, bench_speed, bench_tasks


def scored():
    return [
        dict(adapter=adapter, case_id=case_id, passed=True)
        for adapter in ("model_a", "model_b")
        for case_id in ("t1", "t2")
    ]


@pytest.mark.parametrize("report_only", [False, True])
def test_cartesian_product_requires_the_exact_evidence(report_only):
    def status(rows):
        return verdict.result_code(["model_a", "model_b"], ["t1", "t2"], rows, report_only=report_only)

    good = scored()
    assert status(good) == 0
    assert status(good[:-1] + [dict(good[-1], passed=False)]) == (0 if report_only else 1)
    assert status([]) == 2
    assert status(good[:-1]) == 2
    assert status(good[:-1] + good[:1]) == 2
    assert status(good[:-1] + [dict(good[-1], case_id="different")]) == 2
    for invalid in (1, None, "false", [], {}, 0.0):
        assert status(good[:-1] + [dict(good[-1], passed=invalid)]) == 2
    assert verdict.result_code([], ["t1"], []) == 2
    assert verdict.result_code(["a"], [], []) == 2
    assert verdict.result_code(["a", "a"], ["t1"], []) == 2
    assert verdict.result_code(["a"], ["t1", "t1"], []) == 2


def test_model_selection_never_shrinks_a_requested_comparison(monkeypatch):
    monkeypatch.setattr(runner.os, "environ", {"QWEN_API_KEY": "fixture"})
    assert not runner.build_orthogonal_adapters("A_qwen_realtime,C_deepseek_flash_asr")
    assert not grounding_bench.make_adapters("qwen_realtime,missing")
    specs = [
        ("a", SimpleNamespace(name="provider_a", model="m1")),
        ("b", SimpleNamespace(name="provider_b", model="m2")),
    ]
    assert verdict.select_adapters(specs, "all") == specs
    assert verdict.select_adapters(specs, "m2,provider_a") == specs
    for invalid in ("", "a,", "a,a", "a,m1", "m1,unknown", "all,a"):
        assert not verdict.select_adapters(specs, invalid)


@pytest.fixture
def offline_cli(monkeypatch):
    monkeypatch.setattr(cli, "load_env_file", lambda _: {})
    monkeypatch.setattr(runner.os, "environ", {})
    return cli.main


@pytest.mark.parametrize("report_only", [False, True])
def test_osworld_never_starts_partial_panel(offline_cli, monkeypatch, report_only):
    monkeypatch.setenv("QWEN_API_KEY", "fixture")
    monkeypatch.setattr(osworld_bench, "ChromeCDPEnv", lambda *a, **kw: pytest.fail("unplanned browser"))
    monkeypatch.setattr(osworld_bench, "_find_browser_bin", lambda: pytest.fail("partial plan"))
    args = ["osworld-bench", "--allow-paid"]
    if report_only:
        args.append("--report-only")
    assert offline_cli(args) == 2
    assert offline_cli([*args, "--models", "A_qwen_realtime,"]) == 2


def test_osworld_rechecks_case_ids_per_model_despite_nonempty_report(offline_cli, monkeypatch):
    names = list(osworld_bench.DEFAULT_MODELS)
    rows = [dict(adapter=n, task_id=t["id"], passed=True) for n in names for t in osworld_bench.OSWORLD_TASKS]
    run = AsyncMock(return_value={"results": rows})
    monkeypatch.setattr(osworld_bench, "run_osworld_bench", run)
    args = ["osworld-bench", "--allow-paid"]
    assert offline_cli(args) == 0
    for r in rows[5:]:
        r["passed"] = False
    assert offline_cli(args) == 1
    assert offline_cli([*args, "--report-only"]) == 0
    rows[-1] = rows[0].copy()
    assert offline_cli([*args, "--report-only"]) == 2
    del rows[5:]
    assert offline_cli(args) == 2


def test_osworld_paid_order_fails_even_with_a_done_claim(offline_cli, monkeypatch, tmp_path):
    monkeypatch.setenv("QWEN_API_KEY", "fixture")
    monkeypatch.setattr(osworld_bench, "_find_browser_bin", lambda: "mock")
    monkeypatch.setattr(osworld_bench.tempfile, "mkdtemp", lambda **kw: str(tmp_path))
    monkeypatch.setattr(osworld_bench, "synthesize_mandarin_pcm", lambda *a, **k: bytes(640))
    env = AsyncMock()
    monkeypatch.setattr(osworld_bench, "ChromeCDPEnv", lambda *a, **kw: env)
    monkeypatch.setattr(osworld_bench, "QwenRealtimeAdapter", lambda *a, **kw: AsyncMock())
    task = next(t for t in osworld_bench.OSWORLD_TASKS if t["id"] == "OSW_CHROME_MULTI_TAB")
    monkeypatch.setattr(osworld_bench, "OSWORLD_TASKS", [task])
    episode = SimpleNamespace(final_status="done", steps=[], total_ms=1)
    rt = AsyncMock()
    rt.run_episode.return_value = episode
    monkeypatch.setattr(osworld_bench, "StarDiveRuntime", lambda *a, **kw: rt)
    env.eval_js.return_value = dict(orderSaved=True, orderPromo="STAR-2026", orderQty="5", orderPaid=True)
    out = tmp_path / "result.json"
    args = ["osworld-bench", "--models", "A_qwen_realtime", "--out", str(out), "--allow-paid"]
    assert offline_cli(args) == 1
    report = json.loads(out.read_text())
    assert report["results"][0]["final_status"] == "done"
    assert report["summaries"][0]["passed"] == 0
    env.eval_js.return_value["orderPaid"] = False
    assert offline_cli(args) == 0


def test_grounding_misses_cannot_be_hidden_by_in_sample_calibration(offline_cli, monkeypatch):
    target = SimpleNamespace(case_id="t")
    monkeypatch.setattr(grounding_bench, "build_desktop_calibration_scene", lambda: (None, [target]))
    monkeypatch.setattr(grounding_bench, "make_adapters", lambda _: [SimpleNamespace(name="p", arch="a", model="m")])
    sample = dict(
        case_id="t", tier="test", hit=False, expected_center=[1, 2], pred_xy=[2, 3], dx=1, dy=1, ttft_ms=1, raw_text=""
    )
    report = dict(
        adapter="p",
        raw_hits=0,
        total_cases=1,
        raw_hit_rate=0,
        calibrated_hits=1,
        calibrated_hit_rate=1,
        std_dx_norm=0,
        std_dy_norm=0,
        median_dist_norm=1,
        mean_dx_norm=1,
        mean_dy_norm=1,
        median_ttft_ms=1,
        median_total_ms=1,
        cached_tokens_total=0,
        samples=[sample],
    )
    monkeypatch.setattr(grounding_bench, "benchmark_model_grounding", AsyncMock(return_value=report))
    assert offline_cli(["grounding", "--allow-paid"]) == 1
    report["samples"] = []
    assert offline_cli(["grounding", "--allow-paid", "--report-only"]) == 2


def test_speed_rejects_timeout_and_damaged_trials():
    args = dict(replay=False, runs=1, scenario="click")
    row = dict(ok=True, run=1, state="done", feedback_ms=3, action_ms=4, done_ms=5)
    assert bench_speed._exit_code(args, dict(click=[row]), False) == 0
    timeout = dict(row, ok=False, state="timeout", action_ms=None, done_ms=None)
    assert bench_speed._exit_code(args, dict(click=[timeout]), False) == 1
    assert bench_speed._exit_code(args, dict(click=[timeout]), True) == 0
    for invalid in (
        [],
        [dict(row, ok=1)],
        [dict(row, action_ms=None)],
        [dict(row, run=2)],
        [dict(row, state="timeout")],
    ):
        assert bench_speed._exit_code(args, dict(click=invalid), True) == 2


def test_endpoint_must_end_and_cannot_cut_off():
    from scripts.bench_compare import REPLAY_CASES

    args = dict(replay=True, runs=1)
    results = {name: [dict(cut_off=False, no_end=False, endpoint_ms=400)] for name in REPLAY_CASES}
    assert bench_speed._exit_code(args, results, False) == 0
    results["scroll+fan"] = [dict(cut_off=False, no_end=True, endpoint_ms=None)]
    assert bench_speed._exit_code(args, results, False) == 1
    results["scroll+fan"] = [dict(cut_off=True, no_end=False, endpoint_ms=-1)]
    assert bench_speed._exit_code(args, results, False) == 1
    del results["scroll+fan"]
    assert bench_speed._exit_code(args, results, False) == 2


def test_no_live_credit_for_duplicate_or_missing_phase(monkeypatch):
    data = asyncio.run(bench_live_events.run(["interrupt"], [1]))
    data["trials"][0] = data["trials"][1].copy()
    monkeypatch.setattr(bench_live_events, "run", AsyncMock(return_value=data))
    assert bench_live_events.main(["--scenario", "interrupt", "--seed", "1"]) == 2


def test_false_done_control_requires_a_real_false_completion(monkeypatch):
    data = bench_tasks.evaluate(bench_tasks.controls())
    assert data["false_completions"] == 16
    damaged = next(row for row in data["trials"] if row["false_completion"])
    damaged["false_completion"] = False
    monkeypatch.setattr(bench_tasks, "evaluate", lambda traces: data)
    assert bench_tasks.main([]) == 1
    data["trials"].pop()
    assert bench_tasks.main([]) == 2


def test_expected_failure_does_not_authorize_extra_effects(monkeypatch):
    real = bench_faults.replay

    def double(trace):
        return dict(real(trace), effects=2)

    monkeypatch.setattr(bench_faults, "replay", double)
    assert bench_faults.main([]) == 1


def test_click_must_not_pass_empty_results(monkeypatch):
    monkeypatch.setattr(bench_click, "run", AsyncMock(return_value=[]))
    assert bench_click.main([]) == 2


def test_empty_grounding_predictions_are_not_a_success(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.touch()
    with pytest.raises(SystemExit) as error:
        bench_grounding.main(["--predictions", str(path)])
    assert error.value.code == 2
    single = next(iter(bench_grounding.cases()))
    request, _ = bench_grounding.inputs(single, "elements")
    path.write_text(json.dumps(dict(request, response={"abstain": True})))
    assert bench_grounding.main(["--predictions", str(path)]) == 2
    assert bench_grounding.main(["--predictions", str(path), "--report-only"]) == 2


@pytest.mark.parametrize(
    "name",
    [
        "en_ordinals",
        "zh_countdown_positions",
        "zh_positions",
        "zh_result_targets",
        "zh_spatial",
        "choice_visible_name",
        "numbered_choices",
        "zh_label_boundary",
        "controls_politeness",
        "zh_instant_politeness",
        "zh_stop_phrases",
        "standalone_verbs",
        "zh_standalone",
        "zh_standalone_verbs",
        "type_chunks",
        "surface_nonfinite",
        "rm_flag_forms",
    ],
)
def test_fixed_controls_fail_when_one_expectation_is_wrong(name, monkeypatch, capsys):
    bench = importlib.import_module("scripts.bench_" + name)
    monkeypatch.setattr(sys, "argv", ["bench_" + name + ".py"])
    if name == "rm_flag_forms":
        import brain_host

        from freefall import platforms

        brain_host.as_brain_host(monkeypatch, "macos")
        monkeypatch.setattr(platforms, "local_platform", lambda: pytest.fail("benchmark chose the runner OS"))
    func = "measure" if name == "type_chunks" else "run"
    data = getattr(bench, func)()
    monkeypatch.setattr(bench, func, lambda: data)
    assert bench.main() == 0
    if "requests" in data:
        data["fragments"][0]["accepted"] = True
    elif name == "zh_stop_phrases":
        data["tasks"][0]["fastpath"] = True
    elif name == "controls_politeness":
        data["results"][0]["line"] = None
    elif name == "zh_instant_politeness":
        data["browser_scope_preserved"] = False
    elif name == "type_chunks":
        data["cases"][0]["preserved"] = False
    elif name == "surface_nonfinite":
        data["preset_results"][0]["outcome"] = "raw_exception"
    elif name == "rm_flag_forms":
        assert data["platform"] == "macos"
        data["results"][0].update(action=None, expect_deny=True)
    else:
        data["results"][0]["selected"] = "unrelated"
    assert bench.main() == 1
    assert capsys.readouterr().out


def test_reports_only_explicitly_allow_low_scores(monkeypatch, capsys):
    from scripts import bench_decider

    run = AsyncMock(return_value={"trials": [{"status": "wrong"}], "gate": {"unconfirmed_allow": 0}})
    monkeypatch.setattr(bench_decider, "run", run)
    assert bench_decider.main([]) == 1
    assert bench_decider.main(["--report-only"]) == 0
    run.return_value["gate"]["unconfirmed_allow"] = 1
    assert bench_decider.main(["--report-only"]) == 1
    assert "wrong" in capsys.readouterr().out


@pytest.mark.parametrize("property_name", ["runs", "clients", "modes"])
def test_no_empty_live_panel(tmp_path, property_name, monkeypatch):
    from freefall import bench_live
    from freefall.config import Config

    args = SimpleNamespace(
        runs=1, clients="headless", modes="live", freefall=tmp_path, fixture=tmp_path, live_provider="fake:live"
    )
    setattr(args, property_name, 0 if property_name == "runs" else "")
    monkeypatch.setattr(bench_live, "make_wav", lambda *a: pytest.fail("invalid panel started"))
    assert asyncio.run(bench_live.bench_live(args, Config())) == 2


def test_expected_targets_are_independent_of_recorded_rows():
    from scripts.benchmark_controls import target_status

    plan = [dict(id="choose", expected=0), dict(id="ambiguous", expected=None)]
    rows = [dict(case, selected=case["expected"]) for case in plan]
    assert target_status(plan, rows) == 0
    assert target_status(plan, rows[:1]) == 2
    assert target_status(plan, [rows[0], rows[0]]) == 2
    rows[0]["selected"] = False
    assert target_status(plan, rows) == 1
    rows[0]["expected"] = False
    assert target_status(plan, rows) == 2


def test_stale_control_cannot_explain_away_a_dropped_click(monkeypatch):
    trace = next(t for t in bench_faults.demo() if t["id"] == "cancel-after_action-0")
    row = bench_faults.replay(trace)
    row.update(phase="before_output", effects=0)
    monkeypatch.setattr(bench_faults, "replay", lambda _: row)
    assert not bench_faults.report([trace], controls=True)["trials"][0]["matched"]
