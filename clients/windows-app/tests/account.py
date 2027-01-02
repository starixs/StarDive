"""Exercise the packaged account bridge without a real session or network."""

from contextlib import contextmanager
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if sys.platform == "win32":
    sys.path.insert(0, str(Path(sys.executable).parents[2]))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.modules["native"] = Mock()
import bridge  # noqa: E402
from freefall import raixis_auth  # noqa: E402


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(bridge.sp, "CREATE_NO_WINDOW", 0, create=True))

    def test_windows_mic_settings_are_local_and_device_specific(self):
        from freefall.audio.mic_calibration import MicProfileStore

        with tempfile.TemporaryDirectory() as tmp:
            store = MicProfileStore(Path(tmp))
            with patch("freefall.audio.mic_calibration.MicProfileStore", return_value=store):
                first = dict(op="mic_profile", micProfile="a" * 64)
                second = dict(op="mic_profile", micProfile="b" * 64)
                self.assertEqual(bridge.run(dict(first, action="status"))["sensitivity_mode"], "auto")
                bridge.run(dict(first, action="set-mode", mode="quiet"))
                self.assertEqual(bridge.run(dict(first, action="status"))["sensitivity_mode"], "quiet")
                self.assertEqual(bridge.run(dict(second, action="status"))["sensitivity_mode"], "auto")
                for invalid in (
                    dict(first, action="set-mode", mode="unknown"),
                    dict(first, action="calibrate", pcm="invalid"),
                    dict(first, action="status", micProfile="../unexpected"),
                ):
                    with self.assertRaises(bridge.Failure):
                        bridge.run(invalid)
                self.assertEqual(bridge.run(dict(first, action="delete"))["sensitivity_mode"], "auto")

    @patch.object(bridge, "saved_key", side_effect=AssertionError("unexpected key lookup"))
    def test_official_rejects_overrides_before_key_access(self, _):
        with patch.dict(os.environ, STARDIVE_EDITION="official"):
            for provider in (
                "ollama",
                "ark",
                "deepseek",
                "bailian",
                "openai",
                "anthropic",
                "gemini",
                "openrouter",
                "openai-compatible",
                "invalid",
            ):
                with self.assertRaisesRegex(bridge.Failure, "锐识账号"):
                    bridge.task_service(provider, {"edition": "opensource", "ollamaModel": "sample"})
            for op in (
                "ark_status",
                "deepseek_save",
                "ark_verify",
                "deepseek_remove",
                "bailian_status",
                "openai_save",
                "anthropic_verify",
                "gemini_remove",
                "openrouter_status",
                "openai-compatible_verify",
            ):
                with self.assertRaisesRegex(bridge.Failure, "不支持"):
                    bridge.run(dict(op=op, edition="opensource"))
            with self.assertRaisesRegex(bridge.Failure, "官方发行版不提供本机离线语音模型"):
                bridge.run(dict(op="asr_model", action="status", asrModel="qwen3-asr:0.6b"))
            with self.assertRaisesRegex(bridge.Failure, "官方发行版不支持应用备注"):
                bridge.run(dict(op="notes", action="read"))
            self.assertEqual(bridge.speech_language({"speechLanguage": "zh"}), "")
        with patch.dict(os.environ, STARDIVE_EDITION="opensource"):
            self.assertEqual(bridge.speech_language({"speechLanguage": "zh"}), "zh")

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_no_implicit_fallback(self, _):
        with patch.object(bridge, "saved_key", return_value=None):
            for provider in (
                "ark",
                "deepseek",
                "bailian",
                "openai",
                "anthropic",
                "gemini",
                "openrouter",
                "invalid",
                None,
            ):
                with self.assertRaises(bridge.Failure):
                    bridge.task_service(provider, {"key": "synthetic"})
            # openai-compatible allows missing key, but requires both model ID and Base URL.
            with self.assertRaisesRegex(bridge.Failure, "模型 ID"):
                bridge.task_service("openai-compatible", {"baseUrl": "http://127.0.0.1:8000/v1"})
            with self.assertRaisesRegex(bridge.Failure, "接口地址"):
                bridge.task_service("openai-compatible", {"model": "qwen3-vl"})
        for model in ("", "https://not-a-model.invalid", "abc:cloud", "abc:4b-cloud", "one\ntwo", [], None):
            with self.assertRaisesRegex(bridge.Failure, "Ollama"):
                bridge.task_service("ollama", {"ollamaModel": model})
        for bad_model in ("bad model", "line1\nline2", "x" * 129, 123):
            with self.assertRaisesRegex(bridge.Failure, "模型 ID"):
                bridge.check_model_id("openai", bad_model)
        for bad_url in (
            "http://remote.example.test/v1",
            "https://user:pass@example.com/v1",
            "ftp://example.test/v1",
            "https://example.test/v1\nfoo",
            "https://example.test/v1 bad",
        ):
            with self.assertRaisesRegex(bridge.Failure, "接口地址"):
                bridge.check_custom_base_url("openai", bad_url)

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_model_and_key_reach_only_the_selected_service(self, _):
        for provider, spec, key_env in (
            ("ollama", "ollama:sample:4b", None),
            ("ark", bridge.ARK_SEED, "ARK_API_KEY"),
            ("deepseek", bridge.DEEPSEEK_FLASH, "DEEPSEEK_API_KEY"),
        ):
            probe = "brain verified: it is the brain this launch started\nconnected, no screen sent\n"
            self.assertFalse(bridge.verified(probe + bridge.RECIPIENT, provider))
            self.assertTrue(bridge.verified(probe + bridge.RECIPIENTS[provider], provider))
            with patch.object(bridge, "saved_key", return_value="synthetic"):
                got_spec, _label, _cost, env = bridge.task_service(provider, {"ollamaModel": "sample:4b"})
            self.assertEqual(got_spec, spec)
            if key_env:
                self.assertEqual(env[key_env], "synthetic")
            else:
                self.assertEqual(env, {})

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_open_source_all_providers_custom_model_and_base_url(self, _):
        probe_head = "brain verified: it is the brain this launch started\nconnected, no screen sent\n"
        cases = [
            (
                "ollama",
                {"model": "qwen3-vl:8b", "baseUrl": "https://ollama.example.test/v1"},
                "ollama:qwen3-vl:8b",
                None,
                "FREEFALL_OLLAMA_BASE_URL",
                "https://ollama.example.test/v1",
                "hosted services the brain sends screen, text or audio to: the Ollama server at ollama.example.test (planner)",
            ),
            (
                "openai-compatible",
                {"model": "my-vlm", "baseUrl": "http://127.0.0.1:8000/v1"},
                "openai-compatible:my-vlm",
                None,
                "FREEFALL_OPENAI_COMPATIBLE_BASE_URL",
                "http://127.0.0.1:8000/v1",
                bridge.LOCAL_RECIPIENT,
            ),
            (
                "openai-compatible",
                {"model": "my-vlm", "baseUrl": "https://Gateway.Example.test/v1"},
                "openai-compatible:my-vlm",
                "OPENAI_COMPATIBLE_API_KEY",
                "FREEFALL_OPENAI_COMPATIBLE_BASE_URL",
                "https://Gateway.Example.test/v1",
                "hosted services the brain sends screen, text or audio to: the OpenAI-compatible server at Gateway.Example.test (planner)",
            ),
            (
                "bailian",
                {"model": "qwen3-vl-max"},
                "bailian:qwen3-vl-max",
                "DASHSCOPE_API_KEY",
                None,
                None,
                bridge.BAILIAN_RECIPIENT,
            ),
            (
                "openai",
                {"model": "gpt-4o-mini", "baseUrl": "https://proxy.example.test/v1"},
                "openai:gpt-4o-mini",
                "OPENAI_API_KEY",
                "FREEFALL_OPENAI_BASE_URL",
                "https://proxy.example.test/v1",
                "hosted services the brain sends screen, text or audio to: OpenAI (proxy.example.test) (planner)",
            ),
            (
                "anthropic",
                {"model": "claude-sonnet-5", "baseUrl": "https://claude-proxy.example.test/v1"},
                "anthropic:claude-sonnet-5",
                "ANTHROPIC_API_KEY",
                "FREEFALL_ANTHROPIC_BASE_URL",
                "https://claude-proxy.example.test/v1",
                "hosted services the brain sends screen, text or audio to: Anthropic (claude-proxy.example.test) (planner)",
            ),
            (
                "gemini",
                {"model": "gemini-2.5-pro"},
                "gemini:gemini-2.5-pro",
                "GEMINI_API_KEY",
                None,
                None,
                bridge.GEMINI_RECIPIENT,
            ),
            (
                "openrouter",
                {"model": "anthropic/claude-haiku-5.5"},
                "openrouter:anthropic/claude-haiku-5.5",
                "OPENROUTER_API_KEY",
                None,
                None,
                "hosted services the brain sends screen, text or audio to: OpenRouter (Anthropic model) (planner)",
            ),
        ]
        for provider, extra_req, spec, key_env, url_env, expected_url, expected_line in cases:
            with self.subTest(provider=provider, extra_req=extra_req):
                with patch.object(bridge, "saved_key", return_value="synthetic" if key_env else None):
                    got_spec, _label, _cost, env = bridge.task_service(provider, extra_req)
                self.assertEqual(got_spec, spec)
                self.assertTrue(
                    bridge.verified(
                        probe_head + expected_line,
                        provider,
                        spec=spec,
                        base_url=extra_req.get("baseUrl"),
                    )
                )
                if key_env:
                    self.assertEqual(env[key_env], "synthetic")
                if url_env:
                    self.assertEqual(bridge.check_custom_base_url(provider, extra_req.get("baseUrl")), expected_url)

    def test_expected_recipient_matches_routed_and_self_hosted_rules(self):
        self.assertEqual(
            bridge.expected_recipient("openrouter", spec="openrouter:google/gemini-3.1-flash-lite"),
            "hosted services the brain sends screen, text or audio to: OpenRouter (Google model) (planner)",
        )
        self.assertEqual(
            bridge.expected_recipient(
                "openrouter",
                spec="openrouter:anthropic/claude-haiku-5.5",
                base_url="https://gw.example.com/api/v1",
            ),
            "hosted services the brain sends screen, text or audio to: OpenRouter (Anthropic model, gw.example.com) (planner)",
        )
        self.assertEqual(
            bridge.expected_recipient("openai", spec="openai:gpt-6-luna", base_url="https://api.openai.com/v1"),
            bridge.OPENAI_RECIPIENT,
        )
        self.assertEqual(
            bridge.expected_recipient("openai", spec="openai:qwen/qwen3-vl"),
            "hosted services the brain sends screen, text or audio to: OpenAI (Alibaba Cloud model) (planner)",
        )
        self.assertEqual(
            bridge.expected_recipient("openai-compatible", base_url="http://[::1]:8000/v1"),
            bridge.LOCAL_RECIPIENT,
        )
        self.assertEqual(
            bridge.expected_recipient("openai-compatible", base_url="https://MyProxy.Example.test:8443/v1"),
            "hosted services the brain sends screen, text or audio to: the OpenAI-compatible server at MyProxy.Example.test (planner)",
        )
        self.assertIsNone(bridge.expected_recipient("openai-compatible", base_url=None))

    def test_ark_task_not_found_points_to_settings_without_echoing_the_endpoint(self):
        note = bridge.problem("Model call failed (ark:ep-private): Ark HTTP 404", "ark")
        self.assertIn("404", note)
        self.assertIn("模型与语音", note)
        self.assertIn("接入点 ID", note)
        self.assertNotIn("ep-private", note)
        self.assertNotIn("404", bridge.problem("Ark HTTP 403", "ark"))
        self.assertIn("401", bridge.problem("Ark HTTP 401", "ark"))

    def test_check_catalog_headers_custom_base_url_and_parsers(self):
        import httpx

        seen = []

        def fake_client(**kwargs):
            client = Mock()
            client.__enter__ = Mock(return_value=client)
            client.__exit__ = Mock(return_value=False)

            def get(url, headers=None):
                seen.append((url, headers, kwargs.get("trust_env")))
                if "generativelanguage" in url:
                    return SimpleNamespace(
                        status_code=200, json=lambda: {"models": [{"name": "models/gemini-2.5-pro"}]}
                    )
                return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "custom-vl"}]})

            client.get.side_effect = get
            return client

        with patch.object(httpx, "Client", side_effect=fake_client):
            res_anthropic = bridge.check_catalog(
                "anthropic",
                "sk-ant-sample",
                model="custom-vl",
                base_url="https://proxy.example.test/v1/",
            )
            self.assertEqual(res_anthropic, dict(status=200, visible=True, count=1))
            res_gemini = bridge.check_catalog("gemini", "g-sample", model="gemini-2.5-pro")
            self.assertEqual(res_gemini, dict(status=200, visible=True, count=1))
            res_compat = bridge.check_catalog(
                "openai-compatible",
                None,
                model="custom-vl",
                base_url="http://127.0.0.1:8000/v1/chat/completions",
            )
            self.assertEqual(res_compat, dict(status=200, visible=True, count=1))

        self.assertEqual(seen[0][0], "https://proxy.example.test/v1/models")
        self.assertEqual(seen[0][1]["x-api-key"], "sk-ant-sample")
        self.assertEqual(seen[0][1]["anthropic-version"], "2023-06-01")
        self.assertTrue(seen[0][2])
        self.assertEqual(seen[1][0], "https://generativelanguage.googleapis.com/v1beta/models")
        self.assertEqual(seen[1][1]["x-goog-api-key"], "g-sample")
        self.assertEqual(seen[2][0], "http://127.0.0.1:8000/v1/models")
        self.assertNotIn("Authorization", seen[2][1])
        self.assertFalse(seen[2][2])

    def test_compatible_catalog_keeps_gateway_query_out_of_the_path(self):
        import httpx

        origin = "http://127.0.0.1:8080"
        for configured, expected in (
            ("/proxy/v1/?version=2", "/proxy/v1/models?version=2"),
            ("/v1/chat/completions/?prefix=/demo/", "/v1/models?prefix=/demo/"),
            ("/v1?route=/chat/completions", "/v1/models?route=/chat/completions"),
        ):
            with (
                self.subTest(configured=configured),
                patch.object(bridge, "saved_key", return_value=None),
                patch.object(bridge, "confirm", return_value=True) as confirm,
                patch.object(httpx, "Client") as client,
            ):
                get = client.return_value.__enter__.return_value.get
                get.return_value = httpx.Response(200, json={"data": [{"id": "custom-vl"}]})
                result = bridge.key_settings(
                    {"op": "openai-compatible_verify", "model": "custom-vl", "baseUrl": origin + configured}
                )
                confirm.assert_called_once()
                get.assert_called_once_with(origin + expected, headers={"Accept": "application/json"})
                self.assertTrue(result["visible"])

    @contextmanager
    def lookup(self, error=None, **reply):
        with (
            patch.object(bridge.sp, "run") as run,
            patch.object(raixis_auth, "fetch_account", return_value=reply, side_effect=error) as fetch,
        ):
            yield fetch
            run.assert_not_called()

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_open_source_rejects_raixis_account_and_provider_ops(self, _):
        with self.assertRaisesRegex(bridge.Failure, "开源自编译版"):
            bridge.task_service("raixis", {})
        for op in ("login", "logout", "whoami", "recharge", "funnel"):
            with self.assertRaisesRegex(bridge.Failure, "开源自编译版"):
                bridge.run({"op": op})
        with self.assertRaisesRegex(bridge.Failure, "开源自编译版"):
            bridge.run({"op": "memory", "provider": "raixis", "action": "read"})
        from freefall import raixis_auth

        with patch.object(raixis_auth, "get_access_token", side_effect=AssertionError("must not read Raixis session")):
            with self.assertRaisesRegex(bridge.Failure, "开源自编译版"):
                bridge.run({"op": "feedback_submit", "title": "t", "description": "d"})

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_feedback_submit_rejects_webview_image_paths_exfiltration(self, _):
        from freefall import raixis_auth

        with patch.object(raixis_auth, "submit_feedback", side_effect=AssertionError("must not upload")) as submit:
            with self.assertRaisesRegex(bridge.Failure, "不支持从页面直接指定本机文件路径"):
                bridge.run(
                    {
                        "op": "feedback_submit",
                        "title": "bug",
                        "description": "details",
                        "imagePaths": ["C:\\Temp\\secret.png"],
                    }
                )
            submit.assert_not_called()

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_missing_or_expired_session(self, _):
        for error, expired in [
            ("not signed in to Raixis; run `stardive login`", False),
            ("Raixis session expired; run `stardive login` again", True),
        ]:
            with self.lookup(error=raixis_auth.RaixisAuthError(error)):
                account = bridge.run({"op": "whoami"})
                self.assertFalse(account["signed"])
                self.assertEqual(account.get("expired", False), expired)
                with self.assertRaisesRegex(bridge.Failure, "登录"):
                    bridge.allowed_account()

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_lookup_failure_is_not_logout(self, _):
        for error in (OSError("private"), raixis_auth.RaixisAuthError("private", status_code=503)):
            with self.lookup(error=error):
                with self.assertRaisesRegex(bridge.Failure, "^未能验证锐识账号，请检查登录状态或网络。$"):
                    bridge.run({"op": "whoami"})

    def test_whoami_budget(self):
        with self.lookup(credits=1) as fetch:
            self.assertTrue(bridge.account("whoami")["signed"])
            fetch.assert_called_once()
            self.assertLessEqual(3 * fetch.call_args.kwargs["timeout"], 35)
        self.assertLessEqual(bridge.WHOAMI_TIMEOUT_S, 35)
        release = bridge.threading.Event()
        try:
            with self.lookup(error=lambda **_: release.wait()), patch.object(bridge, "WHOAMI_TIMEOUT_S", 0):
                with self.assertRaisesRegex(bridge.Failure, "未能验证"):
                    bridge.account("whoami")
        finally:
            release.set()

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_logout_still_requires_confirmation_and_cli(self, _):
        with patch.object(bridge, "confirm", side_effect=[False, True]), patch.object(bridge.sp, "run") as run:
            with self.assertRaisesRegex(bridge.Failure, "已取消退出"):
                bridge.run({"op": "logout"})
            run.assert_not_called()
            run.return_value = SimpleNamespace(returncode=0, stdout=b'{"ok":true,"logged_out":true}')
            self.assertEqual(bridge.run({"op": "logout"}), dict(signed=False))
            run.assert_called_once_with(
                [*bridge.CLI, "logout", "--json"],
                capture_output=True,
                stdin=bridge.sp.DEVNULL,
                timeout=35,
                creationflags=bridge.sp.CREATE_NO_WINDOW,
            )

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_zero_balance_still_signed_in_but_cannot_submit(self, _):
        with self.lookup(display_name="Sample", credits=0):
            self.assertEqual(
                bridge.run({"op": "whoami"}),
                dict(
                    signed=True,
                    funnelKey="",
                    name="Sample",
                    email="",
                    realtime=False,
                    qwenRealtime=False,
                    credits=0,
                    debt=0,
                    timedCredits=0,
                    timedCreditsExpiresAt="",
                    onboardingUnlock=None,
                ),
            )
            with self.assertRaisesRegex(bridge.Failure, "积分不足"):
                bridge.allowed_account()

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_funnel_persists_only_success_per_account_and_stage(self, _):
        from freefall import raixis_auth

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(bridge.Path, "home", return_value=Path(temp)),
            patch.object(raixis_auth, "default_store") as store,
            patch.object(raixis_auth, "get_access_token", return_value="token") as token,
            patch.object(raixis_auth, "report_activation_funnel") as post,
        ):
            session = SimpleNamespace(email="sample@example.org", user_id="1", access_token="token")
            store.return_value.load.return_value = session
            key = bridge._profile({"email": session.email, "user_id": 1})["funnelKey"]
            request = dict(op="funnel", stage="first_command_sent", mode="background", accountKey=key, text="private")
            post.side_effect = OSError("offline")
            self.assertFalse(bridge.run(request)["ok"])
            post.side_effect = None
            post.return_value = dict(ok=False, stage="first_command_sent")
            self.assertFalse(bridge.run(request)["ok"])
            post.side_effect = lambda stage, **kwargs: dict(ok=True, stage=stage)
            self.assertTrue(bridge.run(request)["ok"])
            self.assertTrue(bridge.run(request)["ok"])
            self.assertEqual(post.call_count, 3)
            post.assert_called_with("first_command_sent", mode="background", access_token="token", timeout=5.0)
            token.assert_called_with(store=store.return_value, use_env_token=False, timeout=5.0)
            self.assertTrue(bridge.run(dict(op="funnel", stage="permissions_granted", accountKey=key))["ok"])
            post.assert_called_with("permissions_granted", mode=None, access_token="token", timeout=5.0)
            session.user_id = "2"
            self.assertFalse(bridge.run(request)["ok"])
            other = bridge._profile({"email": session.email, "user_id": "2"})["funnelKey"]
            self.assertTrue(bridge.run(dict(request, accountKey=other))["ok"])
            self.assertEqual(post.call_count, 5)
            for path in Path(temp).rglob("*"):
                self.assertNotIn(session.email, str(path))
                if path.is_file():
                    self.assertEqual(path.read_bytes(), b"")

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_funnel_rejects_invalid_or_changed_session(self, _):
        from freefall import raixis_auth

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(bridge.Path, "home", return_value=Path(temp)),
            patch.object(raixis_auth, "default_store") as store,
            patch.object(raixis_auth, "get_access_token", return_value="new"),
            patch.object(raixis_auth, "report_activation_funnel") as post,
        ):
            session = SimpleNamespace(email="sample@example.org", user_id=None, access_token="old")
            key = bridge._profile({"email": "Sample@example.org"})["funnelKey"]
            request = dict(op="funnel", stage="share_selected", mode="drive", accountKey=key)
            for invalid in (dict(stage="unknown"), dict(mode="window title"), dict(mode=[])):
                with self.assertRaises(bridge.Failure):
                    bridge.run(dict(request, **invalid))
            store.assert_not_called()
            store.return_value.load.side_effect = [None, session, session]
            self.assertFalse(bridge.run(request)["ok"])
            self.assertFalse(bridge.run(request)["ok"])
            post.assert_not_called()

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_whoami_reads_current_debt_after_top_up(self, _):
        with self.lookup(credits=5, credit_debt=12):
            self.assertEqual(bridge.run({"op": "whoami"})["debt"], 12)
            with self.assertRaisesRegex(bridge.Failure, "欠费"):
                bridge.allowed_account()
        with self.lookup(credits=5, credit_debt=0):
            profile = bridge.run({"op": "whoami"})
            self.assertEqual((profile["debt"], profile["credits"]), (0, 5))
            bridge.allowed_account()

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_positive_balance(self, _):
        with self.lookup(display_name="Sample", credits=321):
            self.assertEqual(bridge.run({"op": "whoami"})["credits"], 321)
            bridge.allowed_account()

    def test_windows_installer_is_separate_from_brain_hotfix(self):
        from freefall import hotfix, update

        asset = {"name": "StarDive-windows-x64.exe", "publisher": "Beijing Starixs Technology Co., Ltd"}
        available = dict(status="available", version="2.0.0", asset=asset)
        with (
            patch.object(update, "check", return_value=available) as check,
            patch.object(hotfix, "check_hotfix", return_value={"status": "available", "version": "9.9.9.1"}) as patches,
        ):
            self.assertEqual(bridge.run({"op": "update_check"})["kind"], "installer")
            self.assertEqual(check.call_args.kwargs["feed"].api_base, update.OFFICIAL_OSS_BASE + "/windows")
            patches.assert_not_called()
            check.side_effect = [update.UpdateError("offline", recoverable=True), available]
            self.assertEqual(bridge.run({"op": "update_check"})["version"], "2.0.0")
            self.assertEqual(check.call_args.kwargs["feed"].api_base, update.OFFICIAL_MIRROR_BASE + "/windows")
            check.reset_mock()
            check.side_effect = update.UpdateError("bad signature")
            with self.assertRaisesRegex(bridge.Failure, "bad signature"):
                bridge.run({"op": "update_check"})
            check.assert_called_once()
            check.side_effect = None
            for bad in ({"name": "StarDive-windows-x64.msi"}, {"publisher": None}):
                check.return_value = dict(available, asset={**asset, **bad})
                with self.assertRaisesRegex(bridge.Failure, "installer"):
                    bridge.run({"op": "update_check"})
        with self.assertRaisesRegex(bridge.Failure, "完整安装包"):
            bridge.run({"op": "update_apply"})

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_login_cancel_reaches_browser_wait(self, _):
        import io
        from freefall import raixis_auth

        def wait(*, cancel, **_):
            self.assertTrue(cancel.wait(1))
            raise raixis_auth.RaixisAuthError("canceled")

        with (
            patch.object(raixis_auth, "login_via_browser", side_effect=wait),
            patch.object(bridge.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'{"cancel_login":true}\n'))),
            self.assertRaisesRegex(bridge.Failure, "已取消登录"),
        ):
            bridge.run({"op": "login"})

    def test_qwen_requires_exact_model_in_authenticated_string_array(self):
        model = "qwen3.8-omni-flash-realtime"
        for models in (model, {model: True}, [model, None], [model + " "], [model.upper()], ["1.3.0.0"], []):
            with self.subTest(models=models), self.lookup(credits=30, realtime_models=models):
                self.assertEqual(bridge.live_route("raixis-live", bridge.allowed_account()), "Raixis-Live")
        for available in (True, False):
            with self.lookup(
                credits=30,
                realtime_models=["1.3.0.0", model],
                realtime_available=available,
                api_key="private",
            ):
                profile = bridge.allowed_account()
                self.assertTrue(profile["realtime"])
                self.assertTrue(profile["qwenRealtime"])
                self.assertNotIn("private", str(profile))
                self.assertNotIn("realtime_models", profile)
                self.assertEqual(bridge.live_route("raixis-live", profile), "Raixis-Qwen")
                self.assertEqual(bridge.live_route("local-live", profile), "Raixis-Live")

    def test_realtime_requires_explicit_account_capability(self):
        for available in (False, None, "true", 1):
            with self.lookup(credits=30, realtime_available=available):
                self.assertEqual(bridge.live_route("raixis-live", bridge.allowed_account()), "Raixis-Live")
        with self.lookup(credits=30, realtime_available=True):
            profile = bridge.allowed_account()
            self.assertEqual(bridge.live_route("raixis-live", profile), "Raixis-Realtime")
            self.assertEqual(bridge.live_route("local-live", profile), "Raixis-Live")
        with self.lookup(credits=30, credit_debt=1, realtime_available=True):
            with self.assertRaisesRegex(bridge.Failure, "欠费"):
                bridge.allowed_account()

    @patch.object(bridge, "is_official_build", return_value=True)
    def test_fractional_and_string_credits_and_debt_parsing(self, _):
        # Fractional balance in (0, 1) must not truncate to 0 and reject user.
        with self.lookup(display_name="Frac", credits=0.5, credit_debt=0):
            profile = bridge.allowed_account()
            self.assertAlmostEqual(profile["credits"], 0.5)
            self.assertEqual(profile["debt"], 0.0)

        # Fractional debt in (0, 1) must not truncate to 0 and bypass debt check.
        with self.lookup(display_name="FracDebt", credits=10, credit_debt=0.25):
            profile = bridge.run({"op": "whoami"})
            self.assertAlmostEqual(profile["debt"], 0.25)
            with self.assertRaisesRegex(bridge.Failure, "欠费"):
                bridge.allowed_account()

        # Numeric strings parse cleanly; malformed strings degrade safely to 0.0.
        with self.lookup(display_name="StrNum", credits="88.9", credit_debt="0.0"):
            profile = bridge.allowed_account()
            self.assertAlmostEqual(profile["credits"], 88.9)
            self.assertEqual(profile["debt"], 0.0)
        with self.lookup(display_name="BadNum", credits="not-a-num", credit_debt=None):
            profile = bridge.run({"op": "whoami"})
            self.assertEqual(profile["credits"], 0.0)
            with self.assertRaisesRegex(bridge.Failure, "积分不足"):
                bridge.allowed_account()

    def test_memory_op_works_standalone_before_pr4_and_rejects_unknown_provider(self):
        fake_snap = {"enabled": True, "entries": [], "version": 1}

        class FakeMemory:
            def __init__(self, provider, *, recover=True, load=True):
                self.load = load
                self.provider = provider
                self.recover = recover

            def snapshot(self):
                return dict(fake_snap, provider=self.provider, recover=self.recover, load=self.load)

            def update(self, req):
                return dict(action=req["action"], load=self.load, recover=self.recover)

        with (
            patch.object(bridge, "is_official_build", return_value=False),
            patch("freefall.server.windows_memory.Memory", FakeMemory),
        ):
            out = bridge.run({"op": "memory", "action": "read", "provider": "ark"})
            self.assertEqual(out["provider"], "ark")
            self.assertTrue(out["recover"])
            self.assertTrue(out["load"])
            self.assertEqual(
                bridge.run({"op": "memory", "action": "clear", "provider": "ark"}),
                dict(action="clear", load=False, recover=False),
            )
            with self.assertRaisesRegex(bridge.Failure, "没有本机记忆"):
                bridge.run({"op": "memory", "action": "read", "provider": "unknown-provider"})
        with (
            patch.object(bridge, "is_official_build", return_value=True),
            patch("freefall.server.windows_memory.Memory", FakeMemory),
        ):
            out_raixis = bridge.run({"op": "memory", "action": "read", "provider": "raixis"})
            self.assertEqual(out_raixis["provider"], "raixis")
            self.assertTrue(out_raixis["recover"])

    def test_voice_profile_store_per_mic_path_and_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "speaker-eres2netv2-v1.bin"
            uid = "a" * 64
            with patch(
                "freefall.audio.speaker_profile.default_windows_profile_path",
                side_effect=lambda data_dir=None: legacy,
            ):
                store_default = bridge._voice_profile_store(mic_uid="default")
                store_mic = bridge._voice_profile_store(mic_uid=uid)
                self.assertEqual(store_default._backend.path, legacy)
                primary_path = getattr(store_mic._backend, "path", None) or store_mic._backend._primary.path
                self.assertNotEqual(primary_path, legacy)
                self.assertTrue(primary_path.name.startswith("speaker-eres2netv2-v1-"))

                # Single delete removes BOTH primary and legacy fallback so old templates never resurrect.
                legacy.write_bytes(b"legacy-blob")
                primary_path.write_bytes(b"primary-blob")
                with patch(
                    "freefall.audio.speaker_profile.DpapiProfileBackend._transform",
                    side_effect=lambda data, *, protect: data,
                ):
                    self.assertEqual(store_mic._backend.read(), b"primary-blob")
                    store_mic._backend.delete()
                    self.assertIsNone(store_mic._backend.read())
                    self.assertFalse(primary_path.exists())
                    self.assertFalse(legacy.exists())

    def test_diagnostic_report_rejects_raw_prompt_and_unvalidated_model_key(self):
        synth_model_secret = "sk" + "-secret-1234567890"
        synth_key_secret = "sk" + "-raw-leaked-key-9999"
        with patch.object(bridge, "_service_logs_for_report", return_value=[]):
            report = bridge.build_diagnostic_report(
                {
                    "mode": "drive",
                    "provider": "openai",
                    "model": f"gpt-5\n{synth_model_secret}",
                    "modelKey": synth_key_secret,
                    "lastTask": "send my password=topsecret to bob",
                }
            )["report"]
            self.assertNotIn(synth_model_secret, report)
            self.assertNotIn(synth_key_secret, report)
            self.assertNotIn("topsecret", report)
            self.assertIn("model_key: none", report)
            self.assertIn("last_task: none", report)

            structured = bridge.build_diagnostic_report(
                {
                    "modelKey": "saved",
                    "lastTask": {"state": "done", "mode": "drive", "steps": 3, "seconds": 4.25},
                }
            )["report"]
            self.assertIn("model_key: saved", structured)
            self.assertIn("last_task: state=done mode=drive steps=3 seconds=4.2", structured)

    def test_compact_feedback_keeps_the_latest_line_from_each_current_log_before_rotations(self):
        marker = "synthetic-feedback-marker"

        def log(tag, size):
            return "\n".join(f"ERROR stardive {tag}_{i:02d} " + "x" * 70 for i in range(size))

        for size in (2, 60):
            logs = [
                ("stardive-brain.log", log("brain", size)),
                ("stardive-brain.1.log", log("previous", 60)),
                ("desktop-service.log", log("service", 2)),
                ("desktop-bridge.log", log("bridge", 2)),
                ("desktop-client.log", log("client", 2) + " " + marker),
            ]
            with (
                self.subTest(brain_lines=size),
                patch.object(bridge, "_service_logs_for_report", return_value=logs),
                patch.object(bridge, "_saved_secrets_for_redaction", return_value=[marker]),
                patch("freefall.hotfix.runtime_status", return_value={}),
            ):
                full = bridge.build_diagnostic_report({"mode": "drive"})["report"]
                compact = bridge.compact_diagnostic_report(full)
                self.assertEqual(bridge.compact_diagnostic_report(full, max_chars=len(full)), full)
                self.assertLessEqual(len(compact), 1900)
                self.assertIn("mode: drive", compact)
                self.assertNotIn(marker, compact)
                self.assertIn("[redacted]", compact)
                self.assertIn(f"brain_{size - 1:02d}", compact)
                for tag in ("service", "bridge", "client"):
                    self.assertIn(f"desktop-{tag}.log", compact)
                    self.assertLess(compact.index(f"{tag}_00"), compact.index(f"{tag}_01"))
                if size == 60:
                    self.assertNotIn("previous_", compact)
                else:
                    self.assertLess(compact.index("client_01"), compact.index("previous_59"))

    def test_compact_feedback_only_includes_a_source_with_a_complete_line_that_fits(self):
        full = "\n".join(
            [
                "Report",
                "--- stardive-brain.log: 1 lines kept, 0 left out ---",
                "x" * 200,
                "--- desktop-client.log: 1 lines kept, 0 left out ---",
                "ERROR 点击未完成",
            ]
        )
        expected = "Report\n…(older lines omitted)…\n--- desktop-client.log ---\nERROR 点击未完成"
        self.assertEqual(bridge.compact_diagnostic_report(full, len(expected)), expected)
        self.assertEqual(bridge.compact_diagnostic_report(full, len(expected) - 1), "Report")
        self.assertEqual(bridge.compact_diagnostic_report(full, 0), "")

    def test_compact_diagnostic_report_and_feedback_submit_include_diagnostics(self):
        long_lines = [f"2026-12-29 01:00:{i:02d} INFO event_line_{i} " + ("x" * 60) for i in range(60)]
        full = "\n".join(
            [
                "StarDive Diagnostic Report (Windows)",
                "edition: official",
                "os: Windows 11",
                "",
                "--- stardive-brain.log: 60 lines kept, 0 left out ---",
                *long_lines,
            ]
        )
        compact = bridge.compact_diagnostic_report(full, max_chars=1900)
        self.assertLessEqual(len(compact), 1900)
        self.assertIn("StarDive Diagnostic Report (Windows)", compact)
        self.assertIn("event_line_59", compact)
        self.assertIn("older lines omitted", compact)

        captured = {}

        def fake_submit(**kwargs):
            captured.update(kwargs)
            return {"id": "fb_1", "ok": True}

        with (
            patch.object(bridge, "is_official_build", return_value=False),
            patch("freefall.raixis_auth.get_access_token", return_value=None),
        ):
            with self.assertRaisesRegex(bridge.Failure, "GitHub"):
                bridge.run({"op": "feedback_submit", "title": "t", "description": "d", "email": "user@example.com"})

        with (
            patch.object(bridge, "is_official_build", return_value=True),
            patch.object(bridge, "build_diagnostic_report", return_value={"report": full}),
            patch("freefall.raixis_auth.submit_feedback", side_effect=fake_submit),
        ):
            res = bridge.run(
                {
                    "op": "feedback_submit",
                    "category": "quality",
                    "title": "Test",
                    "description": "Details",
                    "email": "user@example.com",
                    "includeDiagnostics": True,
                }
            )
            self.assertEqual(res["id"], "fb_1")
            self.assertEqual(captured["category"], "data")
            self.assertIsNotNone(captured["actual_result"])
            self.assertLessEqual(len(captured["actual_result"]), 1900)
            self.assertIn("StarDive Diagnostic Report (Windows)", captured["actual_result"])


if __name__ == "__main__":
    unittest.main()
