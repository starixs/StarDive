"""Offline release gate: verify packaged edition rules, DPAPI storage, and resident WebSocket `/v1/session`."""

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch

stage = Path(sys.executable).parents[2]
os.chdir(stage)
sys.path.insert(0, str(stage))
expected_edition = os.environ.get("STARDIVE_EDITION")
for key in list(os.environ):
    if key.startswith(("STARDIVE_", "FREEFALL_", "RAIXIS_", "SEEDDIVE_")) or key.endswith(("_BASE_URL", "_API_KEY")):
        del os.environ[key]
import bridge  # noqa: E402 - scrub inherited provider credentials before loading the packaged bridge

TRACE = "a13f" * 8
FAKE_KEY = "synthetic-ark-only"
DS_KEY = "synthetic-ds-only"


def fake_http(port, provider):
    import httpx
    from freefall.cli import main

    async def respond(self, request, **options):
        if provider == "deepseek":
            assert str(request.url) == "https://api.deepseek.com/chat/completions"
            assert request.headers["Authorization"] == "Bearer " + DS_KEY
            payload = json.loads(request.content)
            assert payload["model"] == "deepseek-flash" and payload["stream"]
            assert payload["thinking"] == {"type": "disabled"}
            assert "data:image/jpeg;base64," in str(payload["messages"])
            assert "describe the test image" in str(payload["messages"])
            print("fixture-request", flush=True)
            if os.environ.get("FIXTURE_SUCCESS") == "1":
                answer = 'say "sample-vision-ok"\ndone "sample-vision-ok"\n'
                event = {"choices": [{"delta": {"content": answer}, "finish_reason": "stop"}]}
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode(),
                    request=request,
                )
            return httpx.Response(401, json={"error": {"message": "private-fixture " + DS_KEY}}, request=request)
        if provider == "ark":
            assert str(request.url) == "https://ark.cn-beijing.volces.com/api/v3/responses"
            assert request.headers["Authorization"] == "Bearer " + FAKE_KEY
            payload = json.loads(request.content)
            assert payload["model"] == "coze-2-2-turbo-261215"
            assert "input_image" in str(payload["input"]) and "describe the test image" in str(payload["input"])
            print("fixture-request", flush=True)
            if os.environ.get("FIXTURE_SUCCESS") == "1":
                answer = 'say "sample-vision-ok"\ndone "sample-vision-ok"\n'
                events = [
                    {"type": "response.output_text.delta", "delta": answer},
                    {"type": "response.output_text.done", "text": answer},
                    {"type": "response.completed", "response": {"status": "completed"}},
                ]
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content="".join("data: " + json.dumps(e) + "\n\n" for e in events).encode(),
                    request=request,
                )
            return httpx.Response(401, text="private-fixture", request=request)
        assert request.url.host == "api.raixis.com" and request.url.path.endswith("/responses")
        print("fixture-request", flush=True)
        if os.environ.get("FIXTURE_SUCCESS") == "1":
            answer = 'say "sample-vision-ok"\ndone "sample-vision-ok"\n'
            events = [
                {"type": "response.output_text.delta", "delta": answer},
                {"type": "response.output_text.done", "text": answer},
                {"type": "response.completed", "response": {"status": "completed"}},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(e) + "\n\n" for e in events).encode(),
                request=request,
            )
        return httpx.Response(
            502,
            headers={"x-trace-id": TRACE},
            json={"error": {"code": "upstream_model_error", "message": "模型服务暂不可用（HTTP 401）private-fixture"}},
            request=request,
        )

    httpx.AsyncClient.send = respond
    spec = {"ark": bridge.ARK_SEED, "raixis": bridge.RAIXIS_SEED, "deepseek": bridge.DEEPSEEK_FLASH}[provider]
    return main(
        [
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            port,
            "--config",
            "desktop.toml",
            "--stt",
            "off",
            "--only-named-hosted",
            "--provider",
            spec,
        ]
    )


def test_native_guards():
    for switch in ("--desktop-background", "--desktop-drive"):
        result = sp.run([bridge.CLIENT, switch, "--text", "fixture", "--yes"], capture_output=True, timeout=5)
        assert result.returncode == 2 and "未授权" in result.stderr.decode()
    assert not bridge.verified(
        "brain verified: it is the brain this launch started\nconnected, no screen sent\n"
        + bridge.RECIPIENT
        + "\nhosted services extra"
    )
    with patch.object(bridge, "screens", return_value=[dict(key="1,0,0,1920,1080", label="显示器 1", pointer=True)]):
        for bad_req in (dict(scope="app", target="12,33"), dict(scope="screen", target="")):
            try:
                bridge.scope(bad_req)
            except bridge.Failure:
                pass
            else:
                raise AssertionError(f"invalid scope/target accepted: {bad_req}")
    print("PASS unauthorized desktop flags, changed recipient, single-app scope and empty screen target denied")


def test_raixis_only_surface():
    for provider in ("ark", "deepseek", "ollama", "not-a-provider"):
        try:
            bridge.task_service(provider, {"ollamaModel": "sample"})
        except bridge.Failure as exc:
            assert "锐识账号" in str(exc)
        else:
            raise AssertionError(f"non-raixis provider accepted: {provider}")
    for op in (
        "ark_status",
        "ark_save",
        "ark_verify",
        "ark_remove",
        "deepseek_status",
        "deepseek_save",
        "deepseek_verify",
        "deepseek_remove",
        "seed_status",
        "seed_save",
        "seed_remove",
    ):
        try:
            bridge.run(dict(op=op, key=FAKE_KEY))
        except bridge.Failure as exc:
            assert "不支持" in str(exc)
        else:
            raise AssertionError(f"removed key op accepted: {op}")
    try:
        bridge.run(dict(op="memory", provider="ark", action="read"))
    except bridge.Failure as exc:
        assert "锐识账号" in str(exc)
    else:
        raise AssertionError("non-raixis memory accepted")
    try:
        bridge.run(dict(op="asr_model", action="status", asrModel="qwen3-asr:0.6b"))
    except bridge.Failure as exc:
        assert "官方发行版" in str(exc)
    else:
        raise AssertionError("official build allowed local asr_model")
    try:
        bridge.run(dict(op="notes", action="read"))
    except bridge.Failure as exc:
        assert "官方发行版" in str(exc)
    else:
        raise AssertionError("official build allowed app notes")
    print("PASS Raixis-only surface rejects Ark/DeepSeek/Seed ops, local ASR/notes and non-Raixis providers")


def test_source_surface():
    """Exercise the real DPAPI store and task_service validation without Raixis login."""
    with patch.dict(os.environ):
        os.environ.pop("RAIXIS_ACCESS_TOKEN", None)
        for op in ("login", "logout", "whoami", "recharge", "funnel"):
            try:
                bridge.run({"op": op})
            except bridge.Failure as exc:
                assert "开源自编译版" in str(exc), exc
            else:
                raise AssertionError(f"source build allowed {op}")
        try:
            bridge.task_service("raixis", {})
        except bridge.Failure as exc:
            assert "开源自编译版" in str(exc), exc
        else:
            raise AssertionError("source build allowed raixis provider")
        for provider, key in (("ark", FAKE_KEY), ("deepseek", DS_KEY)):
            assert bridge.run(dict(op=provider + "_save", key=key)) == {"saved": True}
            assert key.encode() not in bridge.key_path(provider).read_bytes()
            assert bridge.saved_key(provider) == key
        with patch.object(bridge, "confirm", return_value=True):
            for provider in ("ark", "deepseek"):
                assert bridge.run(dict(op=provider + "_remove")) == {"saved": False}
                assert bridge.saved_key(provider) is None
    print("PASS source DPAPI key storage round-trip without Raixis login")


def test_note_versions():
    from freefall.app_notes import AppNotes, notes_version

    with (
        tempfile.TemporaryDirectory() as home,
        patch.object(Path, "home", return_value=Path(home)),
        patch.object(bridge, "apps", return_value=[{"label": "Sample"}]),
    ):
        req = dict(op="notes", app="Sample")
        other = AppNotes.in_data_dir(Path(home) / ".stardive")
        bridge.run(dict(req, action="add", text="first"))
        page = bridge.run(dict(req, action="add", text="second"))
        version = page["versions"]["Sample"]
        assert version == notes_version(["first", "second"])
        other.remove_line("Sample", 0)
        edit = dict(req, action="update", index=0, text="draft", ifVersion=version)
        assert bridge.run(edit) == {"conflict": True}
        assert other.all() == {"Sample": ["second"]}

        version = bridge.run(dict(req, action="read"))["versions"]["Sample"]
        other.add("Sample", "new")
        delete = dict(req, action="remove_line", index=0, ifVersion=version)
        assert bridge.run(delete) == {"conflict": True}
        assert bridge.run(dict(req, action="remove", ifVersion=version)) == {"conflict": True}
        assert other.all() == {"Sample": ["second", "new"]}

        version = bridge.run(dict(req, action="read"))["versions"]["Sample"]
        other.add("Other", "unrelated")
        result = bridge.run(dict(delete, ifVersion=version))
        assert result["notes"] == {"Sample": ["new"], "Other": ["unrelated"]}


def test_transport(provider, success=False):
    """Exercise the real resident Brain WebSocket `/v1/session` + native `stardive-windows.exe`."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    url = "ws://127.0.0.1:" + port + "/v1/session"
    env = dict(
        os.environ,
        FREEFALL_OWNER_TOKEN=secrets.token_hex(32),
        FREEFALL_OWNER_BRAIN=url,
        FREEFALL_EXIT_WITH_APP="1",
        STARDIVE_DESKTOP_UI="1",
        RAIXIS_ACCESS_TOKEN="synthetic-only",
    )
    env["FIXTURE_PORT"] = port
    env["FIXTURE_OWNER"] = env["FREEFALL_OWNER_TOKEN"]
    env["FIXTURE_PROVIDER"] = provider
    env["FIXTURE_SUCCESS"] = "1" if success else "0"
    with sp.Popen(
        [sys.executable, "-I", "-B", "-X", "utf8", "-u", Path(__file__).resolve(), "serve"],
        env=env,
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.PIPE,
    ) as child:
        try:
            for _ in range(100):
                if child.poll() is not None:
                    err = child.stderr.read().decode(errors="replace")
                    raise AssertionError(f"fixture brain exited early ({child.returncode}): {err}")
                try:
                    with socket.create_connection(("127.0.0.1", int(port)), 0.1):
                        break
                except OSError:
                    time.sleep(0.1)
            result = sp.run(
                [
                    bridge.CLIENT,
                    "--brain",
                    url,
                    "--fake",
                    "--mode",
                    "drive",
                    "--seconds",
                    "14",
                    "--yes",
                    "--text",
                    "describe the test image",
                ],
                env=env,
                capture_output=True,
                timeout=20,
            )
        finally:
            child.stdin.close()
            try:
                child.wait(5)
            except sp.TimeoutExpired:
                child.kill()
                child.wait()
        brain_lines = child.stdout.read().decode(errors="replace").splitlines()
        client_out = result.stdout.decode(errors="replace") + "\n" + result.stderr.decode(errors="replace")
        print(
            "mock HTTP requests",
            brain_lines.count("fixture-request"),
            "client",
            result.returncode,
        )
        assert brain_lines.count("fixture-request") == 1
        assert "private-fixture" not in client_out and FAKE_KEY not in client_out and DS_KEY not in client_out
        if success:
            assert result.returncode == 0
            assert "sample-vision-ok" in client_out
            print("PASS mocked", provider, "SSE response reached native WS client")
            return
        assert result.returncode != 0
        for invalid in ("private-fixture", TRACE + "a", TRACE + "\nprivate-fixture"):
            msg = bridge.problem("Raixis HTTP 502 (upstream HTTP 401) trace=" + invalid)
            assert "追踪号" not in msg and "private-fixture" not in msg
        assert "登录" in bridge.problem("Raixis HTTP 401")
        print("PASS mocked", provider, "error replay over WS, no body disclosure")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        provider = os.environ["FIXTURE_PROVIDER"]
        os.environ.update(
            FREEFALL_EXIT_WITH_APP="1",
            STARDIVE_DESKTOP_UI="1",
            FREEFALL_OWNER_TOKEN=os.environ.pop("FIXTURE_OWNER"),
        )
        if provider == "ark":
            os.environ["ARK_API_KEY"] = FAKE_KEY
        elif provider == "deepseek":
            os.environ["DEEPSEEK_API_KEY"] = DS_KEY
            os.environ["FREEFALL_DEEPSEEK_BASE_URL"] = "https://fixture.invalid"
        else:
            os.environ["RAIXIS_ACCESS_TOKEN"] = "synthetic-only"
        sys.exit(fake_http(os.environ["FIXTURE_PORT"], provider))
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(USERPROFILE=home, HOME=home, RAIXIS_ACCESS_TOKEN="synthetic-only")
        test_native_guards()
        if expected_edition:
            assert bridge.is_official_build() == (expected_edition == "official")
        if bridge.is_official_build():
            test_transport("raixis")
            test_transport("raixis", success=True)
            test_raixis_only_surface()
            memory_provider = "raixis"
        else:
            test_source_surface()
            test_note_versions()
            for provider in ("ark", "deepseek"):
                test_transport(provider)
                test_transport(provider, success=True)
            memory_provider = "ark"
        with tempfile.TemporaryDirectory() as mem_home:
            with patch.dict(os.environ, {"USERPROFILE": mem_home, "HOME": mem_home}):
                memory = dict(op="memory", provider=memory_provider)
                bridge.run(dict(memory, action="toggle", enabled=True))
                bridge.run(dict(memory, action="add", text="sample-pref"))
                assert "sample-pref" in bridge.run(dict(memory, action="read"))["preferences"]
                assert not bridge.run(dict(memory, action="clear"))["preferences"]
        print("PASS packaged memory and modern WS transport checks, synthetic screen only")
