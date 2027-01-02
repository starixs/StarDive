"""Only inspect planner provenance here. No permission, device, account or model probes."""

import pytest

from freefall import cli, config


@pytest.fixture(autouse=True)
def local_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FREEFALL_PROVIDER", raising=False)
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "user.toml", config.CWD_CONFIG])

    def unexpected(*args, **kwargs):
        pytest.fail("source-only diagnosis must not run a probe")

    for name in ("_host_app", "_perm_checks", "_local_servers", "_port_open", "_ping", "app_selection"):
        monkeypatch.setattr(cli, name, unexpected)
    monkeypatch.setattr(cli.raixis_auth, "is_logged_in", unexpected)
    monkeypatch.setattr(config.Config, "api_key", unexpected)
    return tmp_path / "user.toml"


@pytest.mark.parametrize(
    ("file", "environment", "expected"),
    [
        (False, False, "built-in default"),
        (True, False, "user config"),
        (False, True, "FREEFALL_PROVIDER"),
        (True, True, "FREEFALL_PROVIDER (overrides user config)"),
    ],
)
def test_sources_are_labels_only(file, environment, expected, local_config, monkeypatch, capsys):
    if file:
        local_config.write_text('provider = "ollama:private-model"\n', encoding="utf-8")
    if environment:
        monkeypatch.setenv("FREEFALL_PROVIDER", "ollama:private-model")
    assert cli.main(["doctor", "--provider-source", "--ping"]) == 0
    output = capsys.readouterr()
    assert output.out == f"CLI planner source: {expected}\n"
    assert not output.err


def test_same_value_still_overrides_edits_and_keeps_the_planner_local(local_config, monkeypatch, capsys):
    monkeypatch.setenv("FREEFALL_PROVIDER", "ollama:original")
    for model in ("original", "edited"):
        local_config.write_text(f'provider = "ollama:{model}"\ndecider = "local"\n', encoding="utf-8")
        cfg = config.load_config(local_config)
        assert cfg.provider == "ollama:original"
        assert cfg.provider_source == "FREEFALL_PROVIDER (overrides --config)"
        assert any(cfg.provider_source in note and "Unset FREEFALL_PROVIDER" in note for note in cli.doctor_notes(cfg))
        assert "provider_source" not in cfg.public_dict()
        assert "provider_source" not in cfg.named
    assert cli.main(["doctor", "--config", str(local_config), "--provider-source"]) == 0
    assert capsys.readouterr().out == "CLI planner source: FREEFALL_PROVIDER (overrides --config)\n"


def test_untrusted_working_file_cannot_create_a_planner_or_source(monkeypatch, capsys):
    config.CWD_CONFIG.write_text('provider = "ollama:untrusted"\nprovider-source = "invented"\n', encoding="utf-8")
    monkeypatch.setenv("FREEFALL_PROVIDER_SOURCE", "invented")
    assert cli.main(["doctor", "--provider-source"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "CLI planner source: built-in default\n"
    assert not captured.err
    assert cli.main(["doctor", "--provider-source", "--config", str(config.CWD_CONFIG)]) == 0
    assert capsys.readouterr().out == "CLI planner source: --config\n"


def test_override_and_desktop_winners_are_not_attributed_to_the_environment(local_config, monkeypatch):
    monkeypatch.setenv("FREEFALL_PROVIDER", "ollama:from-env")
    override = config.load_config(overrides={"provider": "ollama:flag"})
    assert (override.provider, override.provider_source) == ("ollama:flag", "--provider")
    app = config.load_config(app_provider="fake:example")
    assert (app.provider, app.provider_source) == ("fake:example", "app")
    same = config.load_config(app_provider="ollama:app")
    assert (same.provider, same.provider_source) == ("ollama:from-env", "FREEFALL_PROVIDER")
    monkeypatch.setenv("FREEFALL_PROVIDER", "ark:custom")
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    args = cli.build_parser().parse_args(["serve", "--app-provider", "ark:desktop"])
    desktop = cli._config_from_args(args)
    assert (desktop.provider, desktop.provider_source) == ("ark:desktop", "app")
    for cfg in (override, app, desktop):
        cfg.decider = "local"
        assert all("FREEFALL_PROVIDER" not in note for note in cli.doctor_notes(cfg))


def test_only_print_source_or_generic_error(local_config, monkeypatch, capsys):
    args = ["doctor", "--config", str(local_config), "--provider-source"]
    monkeypatch.setenv("FREEFALL_PROVIDER", "ollama:local-only")
    assert cli.main(args) == 2
    output = capsys.readouterr()
    assert not output.out and output.err == "error: selected config file is missing\n"
    local_config.write_text(
        'provider = "ollama:private"\n[base_urls]\nollama = "https://fixture:sample@[::1]/v1?q=private"\n',
        encoding="utf-8",
    )
    assert cli.main(args) == 0
    output = capsys.readouterr()
    assert not output.err and output.out == "CLI planner source: FREEFALL_PROVIDER (overrides --config)\n"
    for contents in ['provider = ["private"]', "secret = invalid", 'provider = "ollama:private"']:
        local_config.write_text(contents, encoding="utf-8")
        if contents.startswith('provider = "'):
            monkeypatch.setenv("FREEFALL_FPS", "private")
        assert cli.main(args) == 2
        output = capsys.readouterr()
        assert not output.out and output.err == "error: cannot determine planner source. Check the configuration.\n"


def test_official_config_source_does_not_authorize_a_local_provider(local_config, monkeypatch, capsys):
    monkeypatch.setenv("STARDIVE_EDITION", "official")
    monkeypatch.setenv("FREEFALL_PROVIDER", "ollama:local-only")
    assert cli.main(["doctor", "--provider-source"]) == 0
    output = capsys.readouterr()
    assert output.out == "CLI planner source: FREEFALL_PROVIDER\n" and not output.err
    args = cli.build_parser().parse_args(["run", "--text", "offline"])
    with pytest.raises(config.ConfigError):
        cli._command_config(args)
