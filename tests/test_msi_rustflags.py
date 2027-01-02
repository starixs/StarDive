"""The MSI build's remapping flags are temporary, even when Cargo fails."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from benchmark_checkout import stage_benchmark_checkout
from test_check_msi import pe

REPO = Path(__file__).resolve().parents[1]
SCRIPT = Path("clients/windows/packaging/build-msi.ps1")
# build-msi.ps1 runs this on the client it built, so the fake checkout needs it.
CHECK_MSI = Path("scripts/ci/check_msi.py")


@pytest.mark.skipif(sys.platform != "win32" and not shutil.which("pwsh"), reason="needs PowerShell")
@pytest.mark.parametrize("original", [None, "-C\x1fdebuginfo=2"])
@pytest.mark.parametrize("outcome", ["success", "failure", "throw"])
def test_msi_restores_rustflags(tmp_path, original, outcome):
    tmp_path = tmp_path / "checkout with spaces"
    script = tmp_path / SCRIPT
    script.parent.mkdir(parents=True)
    shutil.copyfile(REPO / SCRIPT, script)
    (tmp_path / CHECK_MSI).parent.mkdir(parents=True)
    shutil.copyfile(REPO / CHECK_MSI, tmp_path / CHECK_MSI)
    stage_benchmark_checkout(tmp_path)
    client = tmp_path / "clients/target/release/stardive-windows.exe"
    client.parent.mkdir(parents=True)
    client.write_bytes(pe(["KERNEL32.dll"]))  # a client the import check passes
    env = dict(os.environ, CARGO_OUTCOME=outcome, CARGO_HOME=str(tmp_path / "cargo home"))
    if original is None:
        env.pop("CARGO_ENCODED_RUSTFLAGS", None)
    else:
        env["CARGO_ENCODED_RUSTFLAGS"] = original

    command = r"""
    $ErrorActionPreference = 'Stop'
    $before = $env:CARGO_ENCODED_RUSTFLAGS
    function cargo {
        $global:observed = $env:CARGO_ENCODED_RUSTFLAGS
        if ($env:CARGO_OUTCOME -eq 'throw') { throw 'cannot start cargo' }
        $global:LASTEXITCODE = if ($env:CARGO_OUTCOME -eq 'failure') { 1 } else { 0 }
        $exe = Join-Path (Get-Location) 'clients\target\release\stardive-windows.exe'
        @{ reason = 'compiler-artifact'; target = @{ name = 'stardive-windows' }; executable = $exe } |
            ConvertTo-Json -Compress
    }
    function Invoke-WebRequest { throw 'stopped before download' }
    $expected = @{ success = 'stopped before download'; failure = 'cargo build failed'; throw = 'cannot start cargo' }
    try {
        & .\clients\windows\packaging\build-msi.ps1 -PythonSha256 ('0' * 64)
    } catch {
        if ($_.Exception.Message -ne $expected[$env:CARGO_OUTCOME]) { throw }
        $flags = $observed -split [char]31
        if ($flags.Count -ne 4 -or $flags[0] -ne '-C' -or $flags[1] -ne 'target-feature=+crt-static' -or
            $flags[2] -ne "--remap-path-prefix=$pwd=freefall" -or
            $flags[3] -ne "--remap-path-prefix=$env:CARGO_HOME=cargo") {
            throw 'incorrect compiler arguments'
        }
        if ($before -cne $env:CARGO_ENCODED_RUSTFLAGS) { throw 'CARGO_ENCODED_RUSTFLAGS changed' }
        exit 0
    }
    exit 1
    """
    subprocess.run(
        [shutil.which("pwsh") or "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=tmp_path,
        env=env,
        timeout=30,
        check=True,
    )


@pytest.mark.skipif(sys.platform != "win32" and not shutil.which("pwsh"), reason="needs PowerShell")
def test_desktop_build_scopes_debug_and_rustflags(tmp_path):
    # Run the actual build function without staging Python or downloading voice models.
    command = r"""
    $ErrorActionPreference = 'Stop'
    $script = Get-Command ./clients/windows-app/build.ps1
    $build = $script.ScriptBlock.Ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $node.Name -eq 'Build-DesktopComponent'
    }, $false)
    . ([scriptblock]::Create($build.Extent.Text))
    $repo = Join-Path $env:TEMP 'checkout with spaces'
    $root = Join-Path $repo 'output'
    $profileFlags = @()
    $Profile = 'debug'
    $env:CARGO_HOME = Join-Path $repo 'cargo home'
    $env:CARGO_ENCODED_RUSTFLAGS = 'original'
    $env:CARGO_PROFILE_DEV_DEBUG = '2'
    function cargo {
        $flags = $env:CARGO_ENCODED_RUSTFLAGS -split [char]31
        if ($flags.Count -ne 4 -or $flags[2] -ne "--remap-path-prefix=$repo=freefall" -or
            $flags[3] -ne "--remap-path-prefix=$env:CARGO_HOME=cargo") { throw 'incorrect remapping' }
        if ($env:CARGO_PROFILE_DEV_DEBUG -ne '0') { throw 'debug override missing' }
        throw 'simulated failure'
    }
    try { Build-DesktopComponent 'Cargo.toml' 'target' @() }
    catch {
        if ($_.Exception.Message -ne 'simulated failure') { throw }
        if ($env:CARGO_ENCODED_RUSTFLAGS -ne 'original') { throw 'compiler flags leaked' }
        if ($env:CARGO_PROFILE_DEV_DEBUG -ne '2') { throw 'debug override leaked' }
        exit 0
    }
    exit 1
    """
    subprocess.run(
        [shutil.which("pwsh") or "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=REPO,
        env={**os.environ, "TEMP": str(tmp_path)},
        timeout=30,
        check=True,
    )
