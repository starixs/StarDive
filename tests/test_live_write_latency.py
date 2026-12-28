"""Control the slow path directly. The 25-frame wall-clock contract remains a separate test."""

import asyncio
import os
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

import freefall.redact as redaction
from freefall.config import Config
from freefall.server.session import Session
from test_lane_c_readonly_and_memory import _frame, _new_hosted_agent, _RecordingWS, _table_counts


def _agent(tmp_path):
    ws = _RecordingWS()
    session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
    session.owner = True
    session.memory = "offline"
    session.platform = "macos"
    session.live = _new_hosted_agent(session)
    return session.live


def test_no_os_proxy_discovery_during_enqueue_or_compaction(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    loop_thread = threading.get_ident()
    lookups = []
    active = False
    password = "synthetic-proxy-pass"

    def settings():
        lookups.append((threading.get_ident() == loop_thread, active))
        return {"https": "http://demo:" + password + "@localhost:8000"}

    monkeypatch.setattr(urllib.request, "getproxies", settings)

    async def run():
        nonlocal active
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        try:
            # Cross two full windows even when the live policy retains more turns.
            turns = max(25, 2 * ctx.policy.max_turns_before_compact + 1)
            for i in range(turns):
                active = True
                turn = ctx.start_turn(user_text=f"step {i} {password}", frame=None)
                ctx.queue_turn(turn, f"click {i} 10", "ok")
                ctx.queue_note(f"step {i} {password}")
                active = False
                assert password not in turn.user_text
                assert password not in ctx._live_notes
                await asyncio.sleep(0)
            await ctx.writes.join()
            assert agent.stats["write_failures"] == 0
            assert ctx.compactions >= 2
            assert lookups.count((True, True)) == 0
            assert any(not on_loop for on_loop, _ in lookups)
        finally:
            await agent.close()
        assert _table_counts(tmp_path / "stardive-memory.sqlite")["history_items"] == turns

    asyncio.run(run())


def test_live_summary_filters_unexecuted_steps_without_rediscovering_proxies(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    password = "synthetic-compaction-password"
    owner = threading.get_ident()
    lookups = []

    def settings():
        lookups.append(threading.get_ident())
        return {"https": f"http://demo:{password}@localhost:8000"}

    monkeypatch.setattr(urllib.request, "getproxies", settings)

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        try:
            lookups.clear()
            ctx._compacted_summary = "ge\n- step 1: act=none | receipt="
            header = ctx._compact_header(
                f"- step 2: act=click | receipt=click->scheduled_inspect\n- step 3: act=click | receipt=ok {password}"
            )
            assert owner not in lookups
            assert ctx._compacted_summary.startswith("- step 3:")
            assert "- step 2:" not in header
            assert "scheduled_inspect" not in header
            assert "- step 3:" in header
            assert password not in header
            await ctx.writes.join()
            assert agent.stats["write_failures"] == 0
            note = ctx.store.read_file(ctx._prefix + "vfs/compacted.md")
            assert note and "- step 3:" in note and password not in note
        finally:
            await agent.close()

    asyncio.run(run())


def test_live_redaction_refreshes_credentials_and_keeps_producer_and_writer_independent(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    os_password = "system-pass-alpha"
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": "http://demo:" + os_password + "@localhost"})

    async def run():
        nonlocal os_password
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        try:
            # Rotation in the same task, without yielding or changing the number of env names.
            for index, suffix in enumerate(["alpha", "beta"], 1):
                api_value = "fixture-rotating-" + suffix
                raw = "fixture/" + suffix
                encoded = raw.replace("/", "%2F")
                monkeypatch.setenv("TEST_WRITE_API_KEY", " '" + api_value + "' ")
                monkeypatch.setenv("https_proxy", "http://demo:" + encoded + "@localhost")
                text = f"fixture {os_password} {api_value} {raw} {encoded}"
                ctx.queue_goal(text, "active")
                rec = ctx.start_turn(user_text=text, frame=None)
                ctx.queue_turn(rec, text, text)
                ctx.queue_note(text)
                ctx.remember_action(text, text)
                ctx.queue_failure("click", text, text)
                state = [rec.user_text, rec.assistant_text, rec.receipt, ctx._live_notes, ctx.checkpoint_payload()]
                for secret in (api_value, raw, encoded, os_password):
                    assert all(secret not in field for field in state)
                assert all("[redacted]" in field for field in state)
                assert rec.step_id == index

            monkeypatch.delenv("TEST_WRITE_API_KEY")
            monkeypatch.delenv("https_proxy")
            safe = "fixture-rotating-beta"
            assert ctx._memory_scrubber()(safe) == safe
            os_password = "system-pass-next"
            await agent._prepare_memory_redaction()
            ctx.queue_note(os_password)
            assert os_password not in ctx._live_notes

            # A write already queued must also honor a secret registered before
            # persistence, independently of the producer's earlier snapshot.
            fresh = "newly-configured-secret"
            rec = ctx.start_turn(user_text=fresh, frame=None)
            ctx.queue_turn(rec, "click 5 6", "ok")
            monkeypatch.setenv("TEST_WRITE_API_KEY", fresh)
            await ctx.writes.join()
            assert agent.stats["write_failures"] == 0
            history = ctx.store.list_history(prefix=ctx._prefix)
            assert len(history) == 3
            assert fresh not in str(history)
        finally:
            await agent.close()
        assert ctx._proxy_snapshot is None

    asyncio.run(run())


def test_delayed_lookup_cannot_restore_a_revoked_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        loop_thread = threading.get_ident()

        def blocked_settings():
            if threading.get_ident() == loop_thread:
                raise AssertionError("OS proxy lookup must run off the event loop")
            loop.call_soon_threadsafe(entered.set)
            release.wait(5)
            return {"https": "http://demo:discard-this-fixture@localhost"}

        try:
            with monkeypatch.context() as m:
                m.setattr(urllib.request, "getproxies", blocked_settings)
                task = asyncio.create_task(agent._prepare_memory_redaction())
                try:
                    async with asyncio.timeout(5):
                        await entered.wait()
                    agent.context.revoke_all(writer_active=True)
                finally:
                    release.set()
                    await task
                assert agent.context._proxy_snapshot is None
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("revoke_on_ack", [False, True])
def test_first_typed_local_action_does_not_query_proxies_before_dispatch_or_on_loop(
    tmp_path, monkeypatch, revoke_on_ack
):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        session = agent.s
        session.mode = "drive"
        session.modes.add("drive")
        session.state["frontmost_app"] = "Safari"
        session.ring.push(_frame())
        loop_thread = threading.get_ident()
        events = []

        async def dispatch(lines, *, step):
            events.append("dispatch")
            step.sent = True
            step.acknowledged_at = 1.0
            if revoke_on_ack:
                agent.context.revoke_all(writer_active=True)
            return ["ok"]

        def lookup():
            events.append("loop" if threading.get_ident() == loop_thread else "worker")
            return {}

        monkeypatch.setattr(session, "live_act", dispatch)
        monkeypatch.setattr(urllib.request, "getproxies", lookup)
        try:
            await agent.run_text_once("往下滑")
            assert agent.stats["local_fast_lane_hits"] == 1
            if revoke_on_ack:
                assert not agent.context._live_actions
                assert agent.context._proxy_snapshot is None
                assert events == ["dispatch"]
            else:
                assert len(agent.context._live_actions) == 1
                assert events == ["dispatch", "worker"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_late_transcript_uses_live_scrubber(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    password = "synthetic-transcript-secret"
    on_loop = []
    owner = threading.get_ident()

    def lookup():
        if threading.get_ident() == owner:
            on_loop.append(True)
        return {"https": "http://demo:" + password + "@localhost"}

    monkeypatch.setattr(urllib.request, "getproxies", lookup)

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        try:
            ctx = agent.context
            turn = ctx.start_turn(user_text="original", frame=None)
            on_loop.clear()
            ctx.append_turn_user_text(f"transcript {password}")
            assert password not in turn.user_text
            assert "transcript [redacted]" in turn.user_text
            assert not on_loop
        finally:
            await agent.close()

    asyncio.run(run())


def test_reuse_name_classification_but_reread_values_and_notice_same_size_changes(monkeypatch):
    """Repeated writes can share name matching, never a credential value."""
    scans = []

    class Name(str):
        def upper(self):
            scans.append(str(self))
            return super().upper()

    name = Name("LIVE_WRITE_FIXTURE_KEY")
    other = Name("LIVE_WRITE_CUSTOM_NAME")
    env = {name: "original-value", other: "custom-value"}
    monkeypatch.setattr(redaction, "os", SimpleNamespace(environ=env, name=os.name))
    monkeypatch.setattr(redaction, "_extra_envs", set())

    def scrub(text):
        return redaction.batch_redactor(proxy_snapshot=())(text)

    assert scrub("original-value custom-value") == "[redacted] custom-value"
    first = len(scans)
    env[name] = "rotated-value"
    assert scrub("original-value rotated-value") == "original-value [redacted]"
    assert len(scans) == first
    del env[name]
    env[Name("live_write_fixture_token")] = "another-value"
    assert scrub("rotated-value another-value") == "rotated-value [redacted]"
    redaction.remember_env(other)
    assert scrub("custom-value") == "[redacted]"


def test_live_scrubber_decodes_non_ascii_names_and_respects_custom_environments(monkeypatch):
    name = "回合_测试_TOKEN"
    first, next_value = "offline-first-value", "offline-next-value"
    monkeypatch.setenv(name, first)

    def scrub(text):
        return redaction.batch_redactor(proxy_snapshot=())(text)

    assert scrub(first) == "[redacted]"
    monkeypatch.setenv(name, next_value)
    assert scrub(next_value) == "[redacted]"
    if hasattr(os, "environb"):
        raw_name = b"TEST_\xff_SECRET"
        monkeypatch.setitem(os.environb, raw_name, first.encode())
        assert scrub(first) == "[redacted]"
        with monkeypatch.context() as m:
            m.setattr(os, "environb", {})
            assert scrub(next_value) == "[redacted]"
    with monkeypatch.context() as m:
        m.setattr(os, "environ", {"CUSTOM_KEY": first})
        assert scrub(first + " " + next_value) == "[redacted] " + next_value


def test_plain_compaction_does_not_rescan_both_sensitive_field_formats(monkeypatch):
    from freefall.stardive import context

    def unexpected(*_args):
        pytest.fail("unlabelled ASCII summary scanned by a field-specific expression")

    monkeypatch.setattr(context, "_SENSITIVE_KV_RE", SimpleNamespace(sub=unexpected))
    monkeypatch.setattr(context, "_SENSITIVE_SPACED_RE", SimpleNamespace(sub=unexpected))
    summary = "\n".join(f"- step {i}: act=click {400 + i} 500 | receipt=click->ok" for i in range(8))
    scrub = redaction.batch_redactor(["fixture-rotated-value"], proxy_snapshot=())
    assert context.sanitize_memory_text(summary, scrub=scrub) == summary
    assert context.sanitize_memory_text("fixture-rotated-value", scrub=scrub) == "[redacted]"
    assert context.sanitize_memory_text("type 1234", scrub=scrub, redact_type_lines=True) == "type [redacted]"


def test_field_detection_matches_full_rules_including_control_separators_and_unicode():
    from freefall.stardive import context

    labels = (
        "password",
        "passwd",
        "passcode",
        "pwd",
        "pin",
        "otp",
        "verification code",
        "auth code",
        "passphrase",
        "privatekey",
        "private_key",
        "private key",
        "private-key",
        "secretkey",
        "secret_key",
        "secret key",
        "secret-key",
        "cvv",
        "cvc",
        "验证码",
        "密码",
        "取件码",
        "私钥",
        "银行卡号",
        "PIN码",
        "pAſsword",
        "pİn",
        "verification\x1ccode",
        "auth\t\vcode",
        "verification\ncode",
        "auth\u00a0code",
    )
    scrub = redaction.batch_redactor(proxy_snapshot=())
    for raw in labels:
        for label in (raw, raw.upper(), raw.title()):
            for separator in ("=", ": ", " ", "：", "为"):
                value = f"step 19: {label}{separator}987654 | type 1"
                expected = context._SENSITIVE_KV_RE.sub(redaction.mask_after_prefix, scrub(value))
                expected = context._SENSITIVE_SPACED_RE.sub(redaction.mask_after_prefix, expected)
                assert context.sanitize_memory_text(value, scrub=scrub) == expected


def test_custom_scrubber_result_cannot_hide_field_labels():
    from freefall.stardive.context import sanitize_memory_text

    class CustomString(str):
        def lower(self):
            return ""

    assert sanitize_memory_text("pwd:123456", scrub=CustomString) == "pwd:[redacted]"


def test_symbol_only_log_still_masks_configured_values_and_url_credentials(monkeypatch):
    from freefall.stardive.context import sanitize_memory_text

    def unexpected(*_args):
        pytest.fail("ran labelled credential rules over an unlabelled symbol stream")

    raw = "0123456789" * 160
    scrub = redaction.batch_redactor(["9876543210"], proxy_snapshot=())
    with monkeypatch.context() as m:
        m.setattr(redaction, "_PATTERNS", [(SimpleNamespace(sub=unexpected), "")])
        assert scrub(raw) == raw
        assert scrub("示例数值，" * 100) == "示例数值，" * 100
    assert scrub(raw + " 9876543210") == raw + " [redacted]"
    assert scrub(raw + " 1://1:111111@2") == raw + " 1://[redacted]@2"
    assert sanitize_memory_text(raw + " otp=1234", scrub=scrub) == raw + " otp=[redacted]"
    assert scrub(raw + " ?key=abc") == raw + " ?key=[redacted]"
    assert scrub(raw + " Authorization: Bearer abcdef") == raw + " Authorization: Bearer [redacted]"
    assert scrub(raw + " ?ſİg=abc") == raw + " ?ſİg=[redacted]"


def test_masking_preserves_prefixes_spacing_and_repeated_matches():
    from freefall.stardive.context import sanitize_memory_text

    scrub = redaction.batch_redactor(proxy_snapshot=())
    assert scrub("Bearer    demo-value Basic second-value") == "Bearer [redacted] Basic [redacted]"
    assert scrub("Authorization: Token sample-value") == "Authorization: Token [redacted]"
    assert scrub("?key=demo-value&sig=second-value") == "?key=[redacted]&sig=[redacted]"
    assert sanitize_memory_text("密码：1234  otp 5678", scrub=scrub) == "密码：[redacted]  otp [redacted]"
    assert sanitize_memory_text("type hello\n输入 文本", redact_type_lines=True, scrub=scrub) == (
        "type [redacted]\n输入 [redacted]"
    )


def test_backlogged_writer_runs_ready_callbacks_before_next_handoff(tmp_path, monkeypatch):
    """A queued store operation must not jump ahead of an already-ready callback."""
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        loop = asyncio.get_running_loop()
        events = []
        persist = ctx.persist

        async def track(*args):
            events.append("start")
            await persist(*args)
            loop.call_soon(events.append, "ready")

        try:
            monkeypatch.setattr(ctx, "persist", track)
            ctx.queue_note("first")
            ctx.queue_note("second")
            await ctx.writes.join()
            assert agent.stats["write_failures"] == 0
            assert events == ["start", "ready", "start", "ready"]
            notes = ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            assert notes.index("first") < notes.index("second")
        finally:
            await agent.close()

    asyncio.run(run())


def test_purge_counts_cannot_be_used_as_frame_row_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        try:

            def counts():
                return {"history_items": 1}

            await ctx.persist(ctx.generation, None, counts)
            with pytest.raises(TypeError, match="row id"):
                await ctx.persist(ctx.generation, 7, counts)
            assert 7 not in ctx._archive_ids
        finally:
            await agent.close()

    asyncio.run(run())


def test_blocked_disk_write_cannot_starve_confirmation_preparation(tmp_path, monkeypatch):
    """Model the last available default worker on a busy host."""
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    calls = []

    def settings():
        calls.append(threading.get_ident())
        return {}

    monkeypatch.setattr(urllib.request, "getproxies", settings)

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        entered = asyncio.Event()
        release = threading.Event()
        original = ctx.store.append_note

        def slow_note(*args, **kwargs):
            if not release.is_set():
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(8)
            return original(*args, **kwargs)

        monkeypatch.setattr(ctx.store, "append_note", slow_note)
        try:
            for i in range(25):
                ctx.queue_note(f"queued note {i}")
            async with asyncio.timeout(4):
                await entered.wait()
                calls.clear()
                # A new answer prepares its current redactor before it can
                # acknowledge even a cancellation. Do not skip that lookup.
                await agent._prepare_memory_redaction()
                assert len(calls) == 1 and calls[0] != threading.get_ident()
                assert not release.is_set()
            release.set()
            await ctx.writes.join()
            assert not agent.stats["write_failures"]
            notes = ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            assert notes.count("queued note") == 25
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_disk_queue_and_close_do_not_depend_on_the_default_executor(tmp_path, monkeypatch):
    """One serial worker with a fresh context per job, retired after SQLite closes."""
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")
    context = ContextVar("writer_probe", default="missing")

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        agent = _agent(tmp_path)
        context.set("session")
        await agent.start()
        ctx = agent.context
        entered, release = asyncio.Event(), threading.Event()
        seen = []
        close = ctx.store.close

        def occupy():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(8)

        def record(name):
            seen.append((name, context.get(), threading.current_thread()))
            context.set("worker-local")

        def finish():
            record("close")
            close()

        monkeypatch.setattr(ctx.store, "close", finish)
        busy = loop.run_in_executor(None, occupy)
        try:
            async with asyncio.timeout(4):
                await entered.wait()
                ctx._enqueue_write(None, lambda: record("one"))
                ctx._enqueue_write(None, lambda: record("two"))
                await ctx.writes.join()
                await agent.close()
                assert not busy.done()
            assert [(n, value) for n, value, _ in seen] == [(n, "session") for n in ("one", "two", "close")]
            worker = seen[0][2]
            assert worker is not threading.current_thread() and all(t is worker for _, _, t in seen)
            assert not agent.stats["write_failures"]
        finally:
            release.set()
            await busy
            if not agent._closed:
                await agent.close()
        await asyncio.to_thread(worker.join, 2)
        assert not worker.is_alive()

    asyncio.run(run())


def test_disk_close_waits_for_an_inflight_job_even_if_its_await_is_cancelled(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        writer = agent._write_worker
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        events = []
        close = ctx.store.close

        def write():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(8)
            events.append("committing")

        def finish():
            events.append("close")
            close()

        monkeypatch.setattr(ctx.store, "close", finish)
        try:
            ctx._enqueue_write(None, write)
            async with asyncio.timeout(4):
                await entered.wait()
                writer.cancel()
                await asyncio.sleep(0)
                assert agent._writer_closing_store and not writer.done()
                # A second cancellation must not detach the closing job.
                writer.cancel()
                await asyncio.sleep(0)
                assert not events and not writer.done()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await writer
            assert events == ["committing", "close"]
            assert ctx._disk_executor is None
        finally:
            release.set()
            await agent.stop_stream()

    asyncio.run(run())


def test_close_consumes_completed_writes_before_discard_callback(monkeypatch):
    """Bound the reproducer even when awaiting an already-done task never yields."""

    async def run():
        session = Session(Config(stt="none"), _RecordingWS())
        writer = asyncio.create_task(asyncio.sleep(0))
        await writer
        real_gather = asyncio.gather
        seen = 0

        def track(*tasks, **kwargs):
            nonlocal seen
            if writer in tasks:
                seen += 1
                assert seen == 1, "close is spinning on a completed write"
            return real_gather(*tasks, **kwargs)

        async def on_retire():
            session._live_writes.add(writer)
            writer.add_done_callback(session._live_writes.discard)

        monkeypatch.setattr(session, "_close_qwen_text_agent", on_retire)
        monkeypatch.setattr(asyncio, "gather", track)
        await session.close()
        assert not session._live_writes

    asyncio.run(run())


def test_close_drains_new_write_registered_during_previous_write():
    async def run():
        session = Session(Config(stt="none"), _RecordingWS())
        started = asyncio.Event()
        release = asyncio.Event()
        results = []

        async def second():
            started.set()
            await release.wait()
            results.append("second")

        async def first():
            await asyncio.sleep(0)
            results.append("first")
            task = asyncio.create_task(second())
            session._live_writes.add(task)
            task.add_done_callback(session._live_writes.discard)

        task = asyncio.create_task(first())
        session._live_writes.add(task)
        task.add_done_callback(session._live_writes.discard)
        closing = asyncio.create_task(session.close())
        try:
            async with asyncio.timeout(5):
                await started.wait()
            assert not closing.done()
        finally:
            release.set()
            await closing
        assert results == ["first", "second"]
        assert not session._live_writes

    asyncio.run(run())


def test_plain_live_inputs_never_run_delimited_field_substitutions(monkeypatch):
    def unnecessary(*args):
        pytest.fail("a field substitution ran without a field separator")

    scrub = redaction.batch_redactor(["0123456789"], proxy_snapshot=())
    # A complete rule scan is observable separately from raw-token detection.
    monkeypatch.setattr(redaction, "_PATTERNS", [(SimpleNamespace(sub=unnecessary), "")])
    assert scrub("第 11 步状态摘要") == "第 11 步状态摘要"
    assert scrub("click 301 500") == "click 301 500"
    assert scrub("0123456789") == "[redacted]"
    assert scrub("Bearer synthetic-test-value") == "Bearer [redacted]"
    assert scrub("sk-" + "x" * 10) == "[redacted]"


def test_live_text_without_field_separators_keeps_every_raw_token_rule():
    scrub = redaction.batch_redactor(proxy_snapshot=())
    tokens = (
        "sk-" + "X" * 10,
        "xoxb-" + "M" * 10,
        "vck_" + "P" * 16,
        "AIza" + "R" * 30,
        "eyJ" + "A" * 9 + ".bbbb.cccc",
        "ghp_" + "Z" * 36,
        "SK" + "4" * 32,
    )
    for token in tokens:
        assert scrub("一 " + token + " 二") == "一 [redacted] 二"
    assert scrub("Ｂ流程 Basic 123456") == "Ｂ流程 Basic [redacted]"
    assert scrub("Baſic 123456") == "Baſic [redacted]"
    assert scrub("BASİC 123456") == "BASİC [redacted]"


def test_live_redaction_shortcuts_match_full_scan_at_text_and_delimiter_boundaries():
    scrub = redaction.batch_redactor(proxy_snapshot=())
    parts = (
        "click 22 50",
        "状态回执",
        "用户输入密码",
        "Bearer offline-value",
        "Basic offline-value",
        "Authorization: Token offline-value",
        "Authorization=offline-value",
        "hello?ſİg=1234",
        "Cookie: x=y",
        "X-Api-Key: offline-value",
        "AccountKey=offline-value",
        "🔒 ＠ 🚦",
    )
    for prefix in ("", "x" * 254, "题" * 255, " " * 256):
        for part in parts:
            for sep in ("", " ", "：", ":", "=", "\n", "\u2028"):
                value = prefix + sep + part
                expected = value
                for rule, replacement in redaction._PATTERNS:
                    expected = rule.sub(replacement, expected)
                assert scrub(value) == expected
    # Context-specific Chinese labels are still handled after general redaction.
    from freefall.stardive.context import sanitize_memory_text

    assert sanitize_memory_text("验证码 175634", scrub=scrub) == "验证码 [redacted]"


@pytest.mark.parametrize("prefix", ["新", chr(191515), "请用", "設定"])
def test_live_scrub_does_not_depend_on_unicode_word_table(prefix):
    """An ASCII credential can touch CJK text even without a separating space."""
    scrub = redaction.batch_redactor(proxy_snapshot=())
    for label in ("Basic", "Bearer", "Baſic"):
        value = f"{prefix}{label}\u00a0opaque-value"
        assert scrub(value) == f"{prefix}{label} [redacted]"
    for label in ("API_KEY", "cookie", "AccountKey"):
        assert scrub(f"{prefix}{label}=opaque-value") == f"{prefix}{label}=[redacted]"
    for token in ("sk-" + "x" * 12, "ghp_" + "Q" * 36, "SK" + "4" * 32):
        assert scrub(f"{prefix}{token}即可") == f"{prefix}[redacted]即可"
    assert scrub("notBasic 123456 notBearer opaque-value") == "notBasic 123456 notBearer opaque-value"
    assert scrub("custom_cookie=ordinary") == "custom_cookie=ordinary"


def test_live_mixed_language_secret_never_reaches_history_or_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        try:
            rec = ctx.start_turn(user_text="请填PIN为581243", frame=None)
            ctx.queue_turn(rec, "type sample-input", "收到Basic example-credential")
            ctx.queue_note("确认OTP 642813")
            await ctx.writes.join()
            history = ctx.store.list_history(prefix=ctx._prefix)
            notes = ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            assert history and notes
            assert "确认" in notes
            for text in (
                rec.user_text,
                rec.assistant_text,
                rec.receipt,
                ctx._live_notes,
                ctx.checkpoint_payload(),
                notes,
                str(history),
            ):
                for value in ("581243", "sample-input", "example-credential", "642813"):
                    assert value not in text
            assert not agent.stats["write_failures"]
        finally:
            await agent.close()

    asyncio.run(run())
