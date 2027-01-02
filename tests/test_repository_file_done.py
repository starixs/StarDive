"""Planner outcomes over a fake in-memory client. No OS input, network or element table."""

import asyncio

import pytest

from brain_host import as_brain_host
from freefall import instant
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.types import Frame
from test_brain import DISPLAY

TASK = "Open README.md in this repository"
ROOT = "https://github.com/team/tools/blob/main/"
RIGHT = ROOT + "README.md"
WRONG = ROOT + "other.py"


@pytest.fixture(autouse=True)
def pin_host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def plan(url, *, route="explicit", task=TASK, kind="url", extra="", before="", capture=None, verify=True):
    command = f'open "{url}"'
    plans = {
        "explicit": [before + command + "\n" + extra + 'done "Opened."\n'],
        "early": [command + "\n", 'done "Opened."\n'],
        "budget": [command + "\n"],
    }[route]

    async def run():
        s = Session(Config(provider="fake", decider="fake", stt="off", data_dir=""), ws=object())
        s.state["frontmost_app"] = "Google Chrome"
        events, sent = [], []

        async def emit(name, **fields):
            events.append((name, fields))
            if name == "task.updated" and s.current and capture is not None:
                capture.setdefault("during", []).append(s.describe_mcp(s.tasks.get(s.current))["outcome"])

        def picture(data, stamp):
            frame = Frame(data, 1280, 831, s.clock.now(), display=DISPLAY)
            frame.meta.update(captured=stamp, meta_received=True)
            s.ring.push(frame)

        async def request(key, name, timeout, **fields):
            if name == "computer.commands":
                line = fields["cmds"][0]["line"]
                sent.append(line)
                if line.startswith("open "):
                    stamp = s.ring.seq * 10
                    picture(b"fresh file view", stamp + 1)
                    return {"ok": True, "at": float(stamp), "observed": {"open": kind}}
                return {"ok": True, "at": 11.0}
            if name == "computer.confirm":
                return {"ok": True, "allow": True}
            raise AssertionError(name)

        s.emit, s.request = emit, request
        await s.create(dict(platform="macos", mode="drive", capabilities=[], app_notes=False, instructions=False))
        picture(b"repository", 1)
        t = s.tasks.add(task, activate=True)
        s.current = t.id
        s.voice_context.restore("synthetic", False)
        s._conversation_tasks[t.id] = s.voice_context.owner
        s.mark_user_task(t)
        planner = FakeProvider(script=[line.replace("TASK_ID", str(t.id)) for line in plans])
        b = s.brain(planning=True, model=planner, provider="offline-fixture")
        run_brain = b.run

        async def observed_run(title):
            result = await run_brain(title)
            if capture is not None:
                capture["result"] = (result.status, result.verified_p, result.summary)
            return result

        b.run = observed_run
        b.cfg.max_turns = b.cfg.max_turns_hard = len(plans)
        b.cfg.app_response_timeout_s = 0.01
        b.cfg.verify_done = verify
        b.decider.answers.update(step_done=0.99, risk=0)
        try:
            await s.plan(b, t)
            assert sent.count(command) == 1, (sent, events)
            if capture is not None:
                capture["wire"] = list(sent)
                capture["judge"] = list(b.decider.calls)
                capture["messages"] = [[msg.content for msg in c["messages"]] for c in planner.calls]
                capture["spoken"] = list(b.said)
            outcome = s.describe_mcp(s.tasks.get(t.id))
            costs = ([c["images"] for c in planner.calls], [(d["questions"], d["images"]) for d in b.decider.calls])
            return outcome, events, s.voice_context.turns, costs, [line.split(" ", 1)[0] for line in sent]
        finally:
            s.tasks.close()

    return asyncio.run(run())


@pytest.mark.parametrize("route", ["explicit", "early", "budget"])
def test_confirmed_open_of_a_different_file_is_not_completion(route):
    assert instant.match(TASK, platform="macos") is None
    right, _, _, costs, verbs = plan(RIGHT, route=route)
    assert right["outcome"] == "completed"
    output = {}
    wrong, events, history, observed_costs, observed_verbs = plan(WRONG, route=route, capture=output)
    assert output["result"] == ("unverified", None, "")
    assert not any("Opened." in line for line in output["wire"][1:])
    assert (observed_costs, observed_verbs) == (costs, verbs)
    assert wrong["outcome"] == "stopped"
    assert not any(k == "say" or (k == "task.updated" and d["state"] == "done") for k, d in events)
    assert any(k == "task.updated" and d["state"] == "stopped" for k, d in events)
    assert any(k == "error" and d["code"] == "unverified" for k, d in events)
    assert "Opened." not in str((wrong["notes"], history))
    assert "github.com" not in str((wrong["notes"], history))
    assert "other.py" not in str((wrong["notes"], history))


@pytest.mark.parametrize(
    "url",
    [
        RIGHT,
        ROOT + "readme.MD",
        ROOT + "%52EADME.md",
        ROOT + "README.md#usage",
        ROOT + "README.md?ref=latest",
        "https://github.com/team/tools#readme",
        "https://github.com/redirect?target=README.md",
        "https://github.com/docs/other.py",
        "https://github.com/team/tools/blob/main/?file=README.md",
        ROOT + "guide",
        "https://repo.example/team/tools/blob/main/other.py",
        "https://github.com/team/tools/-/blob/main/other.py",
        "https://gitlab.com/team/tools/blob/main/other.py",
        "https://gitlab.com/team/tools/-/blob/main/README.md",
        "https://github.com/team/tools/blob/../other.py",
        ROOT + "a%2Fb.py",
        ROOT + "other.py#README.md",
        ROOT + "other.py?file=README.md",
        ROOT + "subdir/other.py",
        ROOT + "%FF.py",
        ROOT + "other%252Fname.md",
        "https://github.com/team/tools/tree/main/other.py",
    ],
)
def test_canonical_variants_and_unknown_routes_retain_existing_verification(url):
    assert plan(url)[0]["outcome"] == "completed"


@pytest.mark.parametrize(
    "task",
    [
        "Open README.md in this repository and inspect the first result",
        "Visit the repository",
        "Open the documentation",
        "Read the inline README preview",
        "打开这个仓库的README.md然后打开other.py",
        "打开本仓库的README.md并保存",
        "Open the guide in this repository",
    ],
)
def test_compound_or_unspecified_file_uses_normal_verification(task):
    assert plan(WRONG, task=task)[0]["outcome"] == "completed"


@pytest.mark.parametrize("task", [TASK, "打开这个仓库的 README.md 文件", "Open the README file of this repository"])
@pytest.mark.parametrize("leaf", ["other.py", "notREADME.md"])
def test_another_filename_cannot_pass_by_mentioning_readme(task, leaf):
    assert plan(ROOT + leaf, task=task)[0]["outcome"] == "stopped"


def test_acknowledged_kind_must_be_url():
    assert plan(WRONG, kind="app")[0]["outcome"] == "completed"


def test_verified_file_still_announces_its_summary():
    final, events, history, _, _ = plan(RIGHT)
    assert final["state"] == "done"
    assert [d["text"] for kind, d in events if kind == "say"] == ["Opened."]
    assert "Opened." in str(history)


@pytest.mark.parametrize(
    "status",
    ["Opened.", "已完成", "已打开 README.md。", "Opened README.md.", "I opened README.md.", "我已打开 README.md。"],
)
def test_claim_not_spoken_or_stored_in_wire_history(status):
    output = {}
    final, events, history, costs, posted = plan(WRONG, extra=f'say "{status}"\n', capture=output)
    assert final["outcome"] == "stopped"
    assert posted == ["open", "say", "done"]
    spoken = [event["text"] for k, event in events if k == "say"]
    assert len(spoken) == 1
    assert output["wire"][0] == f'open "{WRONG}"'
    for claim in (status, "Opened."):
        assert claim not in str((spoken, history, final["notes"], output["wire"][1:], output["spoken"]))
    # The verifier still sees the planner's actual summary, not the delivery text.
    assert "Opened." in next(c["text"] for c in output["judge"] if "step_done" in c["questions"])


def test_ordinary_question_is_not_rewritten():
    output = {}
    question = "Which branch did you mean?"
    final, events, *_ = plan(WRONG, extra=f'say "{question}"\n', capture=output)
    assert final["outcome"] == "stopped"
    assert [data["text"] for name, data in events if name == "say"] == [question]
    assert output["wire"][1] == f'say "{question}"'


def test_explicit_disable_remains_an_opt_out():
    assert plan(WRONG, verify=False)[0]["outcome"] == "completed"


def test_later_successful_action_can_correct_the_first():
    final, *_ = plan(WRONG, extra=f'open "{RIGHT}"\n')
    assert final["outcome"] == "completed"


@pytest.mark.parametrize("leaf", ["README.md.bak", "%6Fther.py", "README.rst"])
def test_complete_filename_includes_extension(leaf):
    assert plan(ROOT + leaf)[0]["outcome"] == "stopped"


def test_legacy_bare_url_request_uses_its_existing_route():
    assert plan(WRONG, task="Open " + RIGHT)[0]["outcome"] == "completed"


def test_common_repository_name_does_not_exclude_a_localized_readme():
    assert plan(ROOT + "README.fr.md", task="Open the README file of this repository")[0]["outcome"] == "completed"


def test_confirmed_gitlab_root_file_uses_its_own_path():
    url = "https://gitlab.com/team/tools/-/blob/main/other.py"
    assert plan(url, task="請打開這個倉庫的 README.md 檔案")[0]["outcome"] == "stopped"


@pytest.mark.parametrize("position", ["before", "after"])
def test_early_task_done_does_not_publish_success_before_link_verification(position):
    seen = {}
    line = "task done TASK_ID\n"
    final, events, *_ = plan(
        WRONG, before=line if position == "before" else "", extra=line if position == "after" else "", capture=seen
    )
    assert final["outcome"] == "stopped"
    assert "completed" not in seen["during"]
    assert all(fields["state"] != "done" for kind, fields in events if kind == "task.updated")


@pytest.mark.parametrize(
    "text", ["Opened other.py.", "已打开错误文件。", "Could not open README.md.", "Opened README.md?"]
)
def test_link_check_preserves_explanations_and_questions(text):
    final, events, *_ = plan(WRONG, extra=f'say "{text}"\n')
    assert final["outcome"] == "stopped"
    assert [item["text"] for name, item in events if name == "say"] == [text]


def test_progress_does_not_take_the_place_of_success_after_correction():
    final, events, *_ = plan(WRONG, extra=f'say "I opened README.md."\nopen "{RIGHT}"\n')
    assert final["outcome"] == "completed"
    replies = [data["text"] for name, data in events if name == "say"]
    assert replies[-1] == "Opened."
    assert "I opened README.md." not in replies


def test_premature_success_is_not_delivered_before_the_link():
    final, events, *_ = plan(WRONG, before='say "Opened README.md."\n')
    assert final["outcome"] == "stopped"
    assert not any(d["text"] == "Opened README.md." for n, d in events if n == "say")
