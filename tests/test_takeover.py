"""Takeover: move a live session to a successor pane in the SAME herdr tab, then close the source.

Two layers, no mocks:
  * unit  - the pure safety decision (may the source pane be closed?) and prompt/plan building;
  * integration - a real headless herdr server with real panes and real harness executables,
    proving the close happens only on observed liveness, and that repeat triggers do nothing twice.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import pushed_repo, wait_for_json
from herdr_handoff import (TAKEOVER_PHASES, MAX_TYPED_COMMAND, HandoffStore, build_handoff, build_launch_plan, compact_prompt,
                           decide_takeover_close, short_prompt, takeover_prompt, validate_envelope,
                           validate_successor_note, validate_takeover,
                           _handoff_root)

ID = "handoff_" + "a" * 32

SRC = str(Path(__file__).parents[1] / "src")


def run_cli(args, *, env=None, cwd=None):
    base = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
    base["PYTHONPATH"] = SRC
    base.update(env or {})
    return subprocess.run([sys.executable, "-m", "herdr_handoff_cli", *args], env=base, cwd=cwd,
                          capture_output=True, text=True, timeout=180)


def create(root, *, env=None, target="pi"):
    done = run_cli(["--root", str(root), "create", "--goal", "Continue the session", "--source-harness", "pi",
                    "--target-harness", target], env=env)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# --- unit: the safety decision -----------------------------------------------------------------------

def test_close_is_refused_until_the_successor_is_confirmed():
    decision = decide_takeover_close(placement="split", same_tab=True, source_pane="w1:p1",
                                     child_pane="w1:p2", confirmed=False)
    assert decision["close"] is False and decision["reason"] == "unconfirmed"


def test_close_is_refused_when_the_successor_is_not_in_the_source_tab():
    # A tab/workspace placement means the split failed: the source tab is not being taken over.
    for placement in ("tab", "workspace"):
        decision = decide_takeover_close(placement=placement, same_tab=True, source_pane="w1:p1",
                                         child_pane="w1:p2", confirmed=True)
        assert decision["close"] is False and decision["reason"] == "not_same_tab"


def test_close_is_refused_without_a_source_pane_or_when_it_would_close_the_successor():
    assert decide_takeover_close(placement="split", same_tab=True, source_pane=None,
                                 child_pane="w1:p2", confirmed=True) == {"close": False,
                                                                         "reason": "no_source_pane"}
    assert decide_takeover_close(placement="split", same_tab=True, source_pane="w1:p2",
                                 child_pane="w1:p2", confirmed=True) == {"close": False,
                                                                         "reason": "same_pane"}


def test_close_is_allowed_only_for_a_confirmed_successor_in_the_source_tab():
    assert decide_takeover_close(placement="split", same_tab=True, source_pane="w1:p1",
                                 child_pane="w1:p2", confirmed=True) == {"close": True, "reason": ""}


def test_takeover_prompt_points_at_the_document_and_stays_a_single_line():
    prompt = takeover_prompt("handoff_" + "a" * 32, "/abs/handoffs/documents/handoff_" + "a" * 32,
                             root="/abs/handoffs")
    assert "\n" not in prompt and ("/abs/handoffs/documents/handoff_" + "a" * 32) in prompt
    assert "confirm" in prompt and "--root /abs/handoffs" in prompt
    assert len(prompt) < 1000


def test_the_takeover_prompt_drops_the_root_when_the_pane_already_has_it(tmp_path):
    # Every byte of a typed command counts against what herdr can deliver
    # (herdr_handoff.MAX_TYPED_COMMAND), and the successor can rebuild the root from the file it is
    # exported, so the short form is the one it is handed.
    prompt = takeover_prompt(ID, tmp_path / "documents" / f"{ID}.md")
    assert "--root" not in prompt
    assert f"`herdr-handoff confirm {ID}`" in prompt
    assert prompt == prompt.strip() and prompt.count("\n") == 0


def test_the_successor_rebuilds_the_root_from_the_variables_the_pane_is_exported(tmp_path):
    # `herdr-handoff confirm <id>` carries no path, so a takeover depends entirely on the variables the
    # launch command exports and on deriving the root back out of the file path.  A third variable would
    # cost typed bytes; a renamed one would leave the successor unable to release the pane it replaced.
    handoff_file = str(tmp_path / "handoffs" / "outbox" / f"{ID}.json")
    plan = build_launch_plan("w1:p1", "pi", ID, handoff_file,
                             prompt=takeover_prompt(ID, tmp_path / "documents" / f"{ID}.md"))
    typed = plan["run_command"].split()
    assert typed[0] == "env"
    exported = dict(word.split("=", 1) for word in typed[1:3])
    assert sorted(exported) == ["HERDR_HANDOFF_FILE", "HERDR_HANDOFF_ID"]
    assert exported["HERDR_HANDOFF_ID"] == ID
    assert _handoff_root(exported["HERDR_HANDOFF_FILE"]) == str(tmp_path / "handoffs")
    # an unusual layout derives no root rather than a wrong one, and the CLI falls back to HERDR_HANDOFF_DIR
    assert _handoff_root("/somewhere/else/package.json") is None


def test_the_document_spells_out_the_confirm_command_with_the_real_root(tmp_path):
    store = HandoffStore(tmp_path / "handoffs")
    package = build_handoff(goal="Goal", remaining=["r"])
    package["handoff_id"] = ID
    document = store.write_document(package).read_text()
    assert f"herdr-handoff --root {tmp_path / 'handoffs'} confirm {ID}" in document
    # once takeover stops waiting, confirm is what closes the source pane: never call it optional
    assert "optional" not in document.lower()
    assert "Nothing waits on" not in document
    assert "takeover gave up" in document


def test_no_successor_prompt_calls_confirm_optional(tmp_path):
    document = tmp_path / "documents" / f"{ID}.md"
    for prompt in (takeover_prompt(ID, document), takeover_prompt(ID, document, root=tmp_path / "handoffs"),
                   compact_prompt(ID, confirm=True)):
        assert "optional" not in prompt
        assert "takeover gave up" in prompt


@pytest.mark.integration
def test_a_handoff_with_no_target_harness_refuses_without_crashing_or_a_pane(live_herdr_server, tmp_path):
    # `create` without --target-harness leaves the target unset; takeover must say so plainly, leave the
    # source pane alone, and never print a traceback at the operator.
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    created = run_cli(["--root", str(root), "create", "--goal", "No target named"], env=env)
    assert created.returncode == 0, created.stderr
    done = run_cli(["--root", str(root), "takeover", json.loads(created.stdout)["handoff_id"],
                    "--parent-pane", source, "--confirm-timeout", "5"], env={**env, "HERDR_PANE_ID": source})
    assert done.returncode != 0
    assert "unsupported target harness" in done.stderr and "Traceback" not in done.stderr
    panes = json.loads(subprocess.run([herdr, "pane", "list"], env=full, capture_output=True,
                                      text=True).stdout)["result"]["panes"]
    assert [p["pane_id"] for p in panes] == [source]


def test_a_recorded_takeover_satisfies_the_published_json_schema(tmp_path):
    # the block is the only record of a destructive move, so the schema shipped for dashboards and the
    # validator that guards the close must not be allowed to drift apart.
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parents[1] / "schemas" / "handoff-v2.schema.json").read_text())
    store = HandoffStore(tmp_path / "handoffs")
    package = build_handoff(goal="Goal", remaining=["r"])
    package["handoff_id"] = ID
    store.enqueue(package)
    store.record_takeover(ID, {"phase": "source_closed", "source_pane": "w1:p1", "child_pane": "w1:p2",
                              "tab_id": "w1:t1", "placement": "split",
                              "evidence": {"agent_state": "idle"}})
    stored = store.get(ID)
    jsonschema.validate(stored, schema)
    assert validate_takeover(stored["takeover"]) == stored["takeover"]

    broken = dict(stored)
    broken["takeover"] = dict(stored["takeover"], phase="closed_by_hand")
    with pytest.raises(ValueError, match="takeover phase"):
        validate_takeover(broken["takeover"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(broken, schema)
    smuggled = dict(stored)
    smuggled["takeover"] = dict(stored["takeover"], closed_pane="w1:p9")
    with pytest.raises(ValueError, match="unsupported keys"):
        validate_takeover(smuggled["takeover"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(smuggled, schema)


def test_takeover_block_is_validated():
    good = {"version": 1, "phase": "source_closed", "source_pane": "w1:p1", "child_pane": "w1:p2",
            "tab_id": "w1:t1", "confirmed_at": "2026-11-13T03:00:00Z", "source_closed_at": "2026-11-13T03:00:05Z",
            "reason": None, "evidence": {"agent": "pi", "matched_line": "handoff_aaa"}}
    assert validate_takeover(good)["phase"] == "source_closed"
    for bad in ({"phase": "nope"}, {"phase": "confirmed", "child_pane": "not a pane id"},
                {"phase": "confirmed", "extra": 1}, "string", {"phase": "confirmed", "version": 2}):
        with pytest.raises(ValueError):
            validate_takeover(bad)
    assert validate_takeover(None) is None
    assert {"launching", "launched", "confirmed", "source_closed", "unconfirmed",
            "launch_failed", "already_closed", "source_exit_failed"} == TAKEOVER_PHASES


def test_launch_plan_can_be_built_for_a_takeover_without_changing_a_plain_launch():
    plain = build_launch_plan("w1:p1", "pi", "handoff_" + "b" * 32, "/abs/outbox/x.json")
    assert plain["split"][:2] == ["herdr", "pane"] and "close" not in plain
    assert short_prompt("handoff_" + "b" * 32, "/abs/d.md").startswith("Resume HerdR handoff handoff_b")


# --- integration: a real herdr server ----------------------------------------------------------------

def panes(herdr, env):
    done = subprocess.run([herdr, "pane", "list"], env=env, capture_output=True, text=True, check=True)
    return [p["pane_id"] for p in json.loads(done.stdout)["result"]["panes"]]


def source_state(root, handoff_id):
    return json.loads((root / "outbox" / f"{handoff_id}.json").read_text())


@pytest.mark.integration
def test_takeover_closes_the_source_pane_only_after_herdr_reports_the_successor_live(live_herdr_server, tmp_path):
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                    "--cwd", str(tmp_path), "--confirm-timeout", "30"],
                   env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "source_closed" and out["placement"] == "split"
    assert out["pane_id"] != source and out["source_pane"] == source
    # The successor lives in the source's own tab, and the source pane is gone.
    assert out["tab_id"] == ws["result"]["root_pane"]["tab_id"]
    assert source not in panes(herdr, full) and out["pane_id"] in panes(herdr, full)
    stored = source_state(root, package["handoff_id"])
    assert stored["takeover"]["phase"] == "source_closed"
    assert stored["takeover"]["confirmed_at"] and stored["takeover"]["source_closed_at"]
    assert stored["state"] == "in_progress"
    # The document the successor still has to read survives the close of the pane that made it.
    assert Path(out["document"]).is_file() and package["handoff_id"] in Path(out["document"]).read_text()
    assert wait_for_json(live_herdr_server["probe"] / "pi.argv.json")["handoff_id"] == package["handoff_id"]


@pytest.mark.integration
def test_takeover_refuses_to_close_an_unconfirmed_successor(herdr_server, tmp_path):
    # The recorder harnesses exit at once, so herdr never reports a live successor agent: the
    # destructive step must not happen.
    env, herdr = herdr_server["env"], herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                    "--cwd", str(tmp_path), "--confirm-timeout", "3"],
                   env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 1, done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "launch_unconfirmed" and out["source_closed"] is False
    assert out["reason"].startswith("unconfirmed") and source in panes(herdr, full)
    assert out["evidence"]["agent"] is None          # herdr never saw a live agent in the successor pane
    assert source_state(root, package["handoff_id"])["takeover"]["phase"] == "unconfirmed"


@pytest.mark.integration
def test_takeover_repeat_trigger_never_opens_a_second_pane_or_closes_twice(live_herdr_server, tmp_path):
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    args = ["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
            "--cwd", str(tmp_path), "--confirm-timeout", "30"]
    first = json.loads(run_cli(args, env={**env, "HERDR_PANE_ID": source}).stdout)
    after_first = sorted(panes(herdr, full))
    second = run_cli(args, env={**env, "HERDR_PANE_ID": source})
    assert second.returncode == 0, second.stderr
    out = json.loads(second.stdout)
    assert out["status"] == "source_closed" and out["idempotent"] is True
    assert out["pane_id"] == first["pane_id"] and out["source_closed_at"] == first["source_closed_at"]
    assert sorted(panes(herdr, full)) == after_first  # no second successor pane, nothing re-closed


@pytest.mark.integration
def test_takeover_finishes_a_record_the_launcher_left_confirmed_but_unclosed(live_herdr_server, tmp_path):
    # Crash-shaped case: the successor confirmed, the close never happened. Driving the record
    # again must close the source and must not start another pane.
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                    "--cwd", str(tmp_path), "--keep-source", "--confirm-timeout", "30"],
                   env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "confirmed" and out["source_closed"] is False and source in panes(herdr, full)
    child = out["pane_id"]
    finish = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                      "--cwd", str(tmp_path), "--confirm-timeout", "30"],
                     env={**env, "HERDR_PANE_ID": source})
    assert finish.returncode == 0, finish.stdout + finish.stderr
    out2 = json.loads(finish.stdout)
    assert out2["status"] == "source_closed" and out2["pane_id"] == child
    assert source not in panes(herdr, full) and child in panes(herdr, full)


@pytest.mark.integration
def test_takeover_without_a_source_pane_identity_creates_nothing_and_says_why(herdr_server, tmp_path):
    env, herdr = herdr_server["env"], herdr_server["herdr"]
    full = {**os.environ, **env}
    subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full, capture_output=True)
    before = panes(herdr, full)
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--cwd", str(tmp_path)], env=env)
    assert done.returncode != 0 and "source pane" in (done.stderr + done.stdout)
    assert panes(herdr, full) == before
    assert source_state(root, package["handoff_id"])["state"] == "queued"


@pytest.mark.integration
def test_takeover_without_herdr_keeps_the_manual_launch_path(herdr_server, tmp_path):
    env = {k: herdr_server["env"][k] for k in ("HOME", "HERDR_SOCKET_PATH")}
    env["PATH"] = str(tmp_path / "empty-bin")  # real herdr exists on this host; remove it from PATH
    (tmp_path / "empty-bin").mkdir()
    root = tmp_path / "root"
    package = create(root)
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", "w1:p1"], env=env)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "manual_launch_required" and "herdr" in out["reason"]
    assert out["command"].startswith("env HERDR_HANDOFF_ID=")
    assert source_state(root, package["handoff_id"])["state"] == "queued"


@pytest.mark.integration
def test_confirm_stamps_the_successor_pane_from_its_own_environment(live_herdr_server, tmp_path):
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    started = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                       "--cwd", str(tmp_path), "--keep-source", "--confirm-timeout", "30"],
                      env={**env, "HERDR_PANE_ID": source})
    child = json.loads(started.stdout)["pane_id"]
    done = run_cli(["--root", str(root), "confirm", package["handoff_id"]], env={**env, "HERDR_PANE_ID": child})
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["phase"] == "confirmed" and out["pane_id"] == child
    assert source_state(root, package["handoff_id"])["takeover"]["confirmed_at"]


# --- integration: the source worktree must hold nothing that dies with the pane ----------------------

def takeover_args(root, handoff_id, source, cwd, *extra):
    return ["--root", str(root), "takeover", handoff_id, "--parent-pane", source, "--cwd", str(cwd),
            "--confirm-timeout", "30", *extra]


@pytest.mark.integration
def test_takeover_refuses_to_close_a_source_pane_holding_uncommitted_work(live_herdr_server, tmp_path):
    # The successor is genuinely live; the reason not to close is that the source worktree still holds
    # work that exists nowhere but this machine - so both panes stay up and the reason is printed.
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    repo = pushed_repo(tmp_path)
    (repo / "README.md").write_text("half-finished edit\n", encoding="utf-8")
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(repo)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(takeover_args(root, package["handoff_id"], source, repo), env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 1, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "source_dirty" and out["source_closed"] is False
    assert out["reason"].startswith("worktree_dirty") and "--allow-dirty-source" in out["reason"]
    assert out["worktree"]["tracked_changes"] == 1 and out["worktree"]["path"]
    assert source in panes(herdr, full) and out["pane_id"] in panes(herdr, full)  # nothing was lost
    stored = source_state(root, package["handoff_id"])
    assert stored["takeover"]["phase"] == "confirmed"          # the successor did confirm
    assert "worktree_dirty" in stored["takeover"]["reason"]
    assert stored["takeover"]["evidence"]["worktree"]["tracked_changes"] == 1

    # the override is the operator's explicit judgement that the work is safe to leave behind
    override = run_cli(takeover_args(root, package["handoff_id"], source, repo, "--allow-dirty-source"),
                       env={**env, "HERDR_PANE_ID": source})
    assert override.returncode == 0, override.stdout + override.stderr
    out2 = json.loads(override.stdout)
    assert out2["status"] == "source_closed" and out2["source_closed"] is True
    assert source not in panes(herdr, full) and out2["pane_id"] in panes(herdr, full)


@pytest.mark.integration
def test_takeover_closes_a_source_pane_whose_only_dirt_is_untracked(live_herdr_server, tmp_path):
    # Decided treatment: untracked harness state (.claude/, build output) is everywhere, so counting it
    # would refuse nearly every takeover and train the operator to override the guard by reflex.
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    repo = pushed_repo(tmp_path)
    (repo / "takeover-scratch.md").write_text("notes that were never committed\n", encoding="utf-8")
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(repo)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(takeover_args(root, package["handoff_id"], source, repo), env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "source_closed" and out["worktree"]["untracked"] == 1 and out["worktree"]["tracked_changes"] == 0
    assert source not in panes(herdr, full) and out["pane_id"] in panes(herdr, full)


@pytest.mark.integration
def test_takeover_refuses_a_source_with_commits_no_remote_has_and_clears_once_pushed(live_herdr_server, tmp_path):
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    repo = pushed_repo(tmp_path)
    (repo / "feature.py").write_text("def feature():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "feature.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=guard", "-c", "user.email=guard@example.invalid",
                    "commit", "-q", "-m", "only on this machine"], check=True, capture_output=True)
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(repo)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    refused = run_cli(takeover_args(root, package["handoff_id"], source, repo), env={**env, "HERDR_PANE_ID": source})
    assert refused.returncode == 1, refused.stdout + refused.stderr
    out = json.loads(refused.stdout)
    assert out["status"] == "source_dirty" and out["reason"].startswith("worktree_unpushed")
    assert out["worktree"]["unpushed"] == 1 and source in panes(herdr, full)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True, capture_output=True)
    again = run_cli(takeover_args(root, package["handoff_id"], source, repo), env={**env, "HERDR_PANE_ID": source})
    assert again.returncode == 0, again.stdout + again.stderr
    out2 = json.loads(again.stdout)
    assert out2["status"] == "source_closed" and source not in panes(herdr, full)


@pytest.mark.integration
def test_source_cwd_names_the_worktree_the_guard_inspects(live_herdr_server, tmp_path):
    # The pane may sit anywhere; the operator can name the worktree whose work the successor must not
    # be the only copy of.
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    repo = pushed_repo(tmp_path)
    (repo / "README.md").write_text("uncommitted\n", encoding="utf-8")
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(takeover_args(root, package["handoff_id"], source, tmp_path, "--source-cwd", str(repo)),
                   env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 1, done.stdout + done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "source_dirty" and out["worktree"]["tracked_changes"] == 1
    assert source in panes(herdr, full)


# --- pane/session ids and the predecessor/successor link ---------------------------------------------

# What `herdr agent get` answers for an agent that reports a session; both value shapes exist in herdr.
AGENT_GET_WITH_ID_SESSION = ('{"id":"1","result":{"type":"agent_info","agent":{"agent":"pi","agent_status":"idle",'
                             '"agent_session":{"kind":"id","value":"sess-123"}}}}')
AGENT_GET_WITH_PATH_SESSION = ('{"id":"1","result":{"type":"agent_info","agent":{"agent":"pi","agent_status":"idle",'
                               '"agent_session":{"kind":"path","value":"/home/u/.pi/sessions/s.jsonl"}}}}')
AGENT_GET_WITHOUT_SESSION = '{"id":"1","result":{"type":"agent_info","agent":{"agent":"pi","agent_status":"idle"}}}'


def test_agent_session_is_read_from_an_agent_get_reply_as_given():
    from herdr_handoff_cli import agent_session_of
    assert agent_session_of(json.loads(AGENT_GET_WITH_ID_SESSION)) == "sess-123"
    assert agent_session_of(json.loads(AGENT_GET_WITH_PATH_SESSION)) == "/home/u/.pi/sessions/s.jsonl"
    assert agent_session_of(json.loads(AGENT_GET_WITHOUT_SESSION)) is None
    assert agent_session_of({}) is None


def test_link_successor_sets_the_id_idempotently_and_ignores_a_foreign_predecessor(tmp_path):
    store = HandoffStore(tmp_path / "root")
    first = store.enqueue(build_handoff(goal="Goal", remaining=["r"]))
    successor = "handoff_" + "b" * 32
    store.link_successor(first["handoff_id"], successor)
    store.link_successor(first["handoff_id"], successor)
    assert store.get(first["handoff_id"])["successor_id"] == successor
    validate_envelope(store.get(first["handoff_id"]))
    before = sorted(p.name for p in store.outbox.iterdir())
    store.link_successor("handoff_" + "c" * 32, successor)      # recorded in another repo's store: no-op
    assert sorted(p.name for p in store.outbox.iterdir()) == before


def test_create_with_a_predecessor_links_the_predecessor_record(tmp_path):
    root = tmp_path / "root"
    first = create(root)
    done = run_cli(["--root", str(root), "create", "--goal", "Next", "--source-harness", "pi",
                    "--predecessor-id", first["handoff_id"], "--source-pane", "w1:p2"])
    assert done.returncode == 0, done.stderr
    second = json.loads(done.stdout)
    assert second["predecessor_id"] == first["handoff_id"] and second["source"]["pane_id"] == "w1:p2"
    assert source_state(root, first["handoff_id"])["successor_id"] == second["handoff_id"]


@pytest.mark.integration
def test_takeover_fills_pane_and_session_ids(live_herdr_server, tmp_path):
    # The recorder harnesses are not real agents, so herdr reports no agent_session for them and the
    # session id stays unset; the child pane id is herdr's own and is recorded.
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                    "--cwd", str(tmp_path), "--confirm-timeout", "30"], env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 0, done.stdout + done.stderr
    out = json.loads(done.stdout)
    target = source_state(root, package["handoff_id"])["target"]
    assert target["pane_id"] == out["pane_id"] != source
    assert target.get("session_id") is None


# --- placement: the successor goes below the source by default ---------------------------------------

def test_launch_plan_splits_down_by_default():
    plan = build_launch_plan("w1:p1", "pi", ID, "/abs/outbox/x.json")
    assert plan["split"][:6] == ["herdr", "pane", "split", "w1:p1", "--direction", "down"]
    assert "--focus" in plan["split"]


def test_direction_right_still_available():
    plan = build_launch_plan("w1:p1", "pi", ID, "/abs/outbox/x.json", direction="right")
    assert plan["split"][4:6] == ["--direction", "right"]


def test_invalid_direction_rejected():
    with pytest.raises(ValueError, match="direction"):
        build_launch_plan("w1:p1", "pi", ID, "/abs/outbox/x.json", direction="left")
    with pytest.raises(ValueError, match="direction"):
        validate_takeover({"version": 1, "phase": "launching", "direction": "up"})


def test_takeover_block_records_direction():
    assert validate_takeover({"version": 1, "phase": "launching", "direction": "down"})["direction"] == "down"
    assert validate_takeover({"version": 1, "phase": "launching", "direction": "right"})["direction"] == "right"


@pytest.mark.integration
def test_takeover_splits_below_by_default_and_leaves_it_out_of_the_record(live_herdr_server, tmp_path):
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                    "--cwd", str(tmp_path), "--keep-source", "--confirm-timeout", "30"],
                   env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 0, done.stdout + done.stderr
    assert "direction" not in source_state(root, package["handoff_id"])["takeover"]   # the default is not written
    shown = {p["pane_id"]: p for p in json.loads(subprocess.run(
        [herdr, "pane", "list"], env=full, capture_output=True, text=True).stdout)["result"]["panes"]}
    child = json.loads(done.stdout)["pane_id"]
    assert shown[child].get("tab_id") == shown[source].get("tab_id")


_CLOSE_OPTIONS = {"keep_source": False, "allow_dirty": True, "source_cwd": "/work/repo",
                  "source_exit_text": "/exit", "source_exit_keys": ["Enter"], "source_exit_timeout": 5.0}


def test_the_takeover_block_accepts_close_options():
    block = {"version": 1, "phase": "launched", "close_options": dict(_CLOSE_OPTIONS)}
    assert validate_takeover(block)["close_options"] == _CLOSE_OPTIONS
    nulls = dict(_CLOSE_OPTIONS, source_cwd=None, source_exit_text=None, source_exit_keys=[])
    assert validate_takeover({"version": 1, "phase": "launched", "close_options": nulls})


def test_the_takeover_block_rejects_bad_close_options():
    for bad in ("x", {**_CLOSE_OPTIONS, "force": True}, {**_CLOSE_OPTIONS, "keep_source": "yes"},
                {**_CLOSE_OPTIONS, "source_exit_keys": "Enter"}, {**_CLOSE_OPTIONS, "source_exit_timeout": "5"},
                {**_CLOSE_OPTIONS, "source_exit_keys": None}, {**_CLOSE_OPTIONS, "source_exit_timeout": None}):
        with pytest.raises(ValueError):
            validate_takeover({"version": 1, "phase": "launched", "close_options": bad})


# --- integration: takeover records how it meant to close the source ----------------------------------

def _source_pane(herdr, full, cwd):
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(cwd)], env=full,
                                   capture_output=True, text=True).stdout)
    return ws["result"]["root_pane"]["pane_id"]


@pytest.mark.integration
def test_takeover_records_its_close_options(live_herdr_server, tmp_path):
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    source = _source_pane(herdr, full, tmp_path)
    root = tmp_path / "root"
    package = create(root, env=env)
    done = run_cli(takeover_args(root, package["handoff_id"], source, tmp_path, "--keep-source",
                                 "--source-exit-text", "/exit", "--source-exit-key", "Enter"),
                   env={**env, "HERDR_PANE_ID": source})
    assert done.returncode == 0, done.stdout + done.stderr
    recorded = source_state(root, package["handoff_id"])["takeover"]["close_options"]
    terminal = recorded.pop("source_terminal_id")      # the identity of the pane being replaced, checked by reap
    assert terminal.startswith("term_")
    assert recorded == {
        "keep_source": True, "allow_dirty": False, "source_cwd": None, "source_exit_text": "/exit",
        "source_exit_keys": ["Enter"], "source_exit_timeout": 30.0}


@pytest.mark.integration
def test_a_takeover_rerun_without_keep_source_overwrites_the_recorded_option(live_herdr_server, tmp_path):
    env, herdr = live_herdr_server["env"], live_herdr_server["herdr"]
    full = {**os.environ, **env}
    source = _source_pane(herdr, full, tmp_path)
    root = tmp_path / "root"
    package = create(root, env=env)
    run_env = {**env, "HERDR_PANE_ID": source}
    first = run_cli(takeover_args(root, package["handoff_id"], source, tmp_path, "--keep-source"), env=run_env)
    assert first.returncode == 0, first.stdout + first.stderr
    assert source_state(root, package["handoff_id"])["takeover"]["close_options"]["keep_source"] is True
    second = run_cli(takeover_args(root, package["handoff_id"], source, tmp_path), env=run_env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert source_state(root, package["handoff_id"])["takeover"]["close_options"]["keep_source"] is False


KEEP_SENTENCE = "The pane you replaced (w1:p1) stays open; do not close it yourself."
CLOSES_SENTENCE = "its takeover closes the pane you replaced"


def test_keep_source_prompts_say_the_source_stays_open_and_never_that_confirm_closes_it(tmp_path):
    document = tmp_path / "documents" / f"{ID}.md"
    for prompt in (takeover_prompt(ID, document, keep_source=True, source_pane="w1:p1"),
                   takeover_prompt(ID, document, root=tmp_path / "h", keep_source=True, source_pane="w1:p1"),
                   compact_prompt(ID, confirm=True, keep_source=True, source_pane="w1:p1")):
        assert prompt.endswith(" " + KEEP_SENTENCE)
        assert CLOSES_SENTENCE not in prompt and "herdr-handoff" not in prompt and "confirm" not in prompt
        assert "\n" not in prompt


def test_keep_source_document_says_the_source_stays_open(tmp_path):
    store = HandoffStore(tmp_path / "handoffs")
    package = build_handoff(goal="Goal", remaining=["r"])
    package["handoff_id"] = ID
    text = store.write_document(package, keep_source=True, source_pane="w1:p1").read_text()
    assert KEEP_SENTENCE in text and "closes the replaced pane" not in text


def test_prompts_without_keep_source_are_unchanged(tmp_path):
    document = tmp_path / "documents" / f"{ID}.md"
    closes = ("Once herdr observes this pane running you, its takeover closes the pane you replaced, unless the "
              "close is refused; if takeover gave up, `herdr-handoff confirm %s` closes it; safe to repeat." % ID)
    assert takeover_prompt(ID, document) == f"{short_prompt(ID, document)} {closes}"
    assert compact_prompt(ID, confirm=True).endswith(" " + closes)
    assert compact_prompt(ID) == compact_prompt(ID, confirm=False)
    assert "closes" not in compact_prompt(ID)


def test_the_successor_note_is_appended_after_one_space_in_full_and_compact_prompts(tmp_path):
    document = tmp_path / "documents" / f"{ID}.md"
    note = "Ask me with `herdr pane send-text w1:p1 ...`; é ok."
    assert takeover_prompt(ID, document, note=note).endswith("safe to repeat. " + note)
    assert compact_prompt(ID, confirm=True, note=note).endswith("safe to repeat. " + note)
    assert takeover_prompt(ID, document, keep_source=True, source_pane="w1:p1", note=note).endswith(
        KEEP_SENTENCE + " " + note)
    assert compact_prompt(ID, confirm=True, keep_source=True, source_pane="w1:p1", note=note).endswith(
        KEEP_SENTENCE + " " + note)


def test_the_launch_plan_keeps_the_note_when_it_falls_back_to_the_compact_prompt():
    deep = "/" + "/".join(["verylongdirectorysegment"] * 12) + "/handoffs"
    note = "Reach the source with herdr pane send-text w1:p1."
    document, handoff_file = f"{deep}/documents/{ID}.md", f"{deep}/outbox/{ID}.json"
    plan = build_launch_plan("w1:p1", "pi", ID, handoff_file,
                             prompt=takeover_prompt(ID, document, keep_source=True, source_pane="w1:p1", note=note),
                             fallback_prompt=compact_prompt(ID, confirm=True, keep_source=True,
                                                            source_pane="w1:p1", note=note))
    assert len(plan["full_command"]) > MAX_TYPED_COMMAND >= len(plan["run_command"])
    typed = shlex.split(plan["run_command"])[-1]
    assert "HERDR_HANDOFF_FILE" in typed and typed.endswith(KEEP_SENTENCE + " " + note)


@pytest.mark.parametrize("note, message", [
    ("", "must not be empty"), ("   ", "must not be empty"),
    ("a" * 601, "601 UTF-8 bytes"), ("é" * 301, "602 UTF-8 bytes"),
    ("two\nlines", "single line"), ("tab\there", "single line"), ("esc\x1b[0m", "single line"),
    ("sep\u2028line", "single line"), ("para\u2029line", "single line"), ("bidi\u202eflip", "single line"),
    ("zero\u200bwidth", "single line"),
])
def test_the_successor_note_is_validated(note, message):
    with pytest.raises(ValueError, match=message):
        validate_successor_note(note)
    with pytest.raises(ValueError, match=message):
        takeover_prompt(ID, "/d.md", note=note)
    with pytest.raises(ValueError, match=message):
        compact_prompt(ID, note=note)


def test_a_note_of_exactly_600_bytes_is_accepted():
    assert validate_successor_note("a" * 600) == "a" * 600
    assert validate_successor_note("é" * 300) == "é" * 300


def test_takeover_cli_rejects_a_bad_successor_note_with_a_clear_message(tmp_path):
    cli = Path(__file__).resolve().parents[1] / "src" / "herdr_handoff_cli.py"
    for note, message in (("a" * 601, "limit is 600"), ("x\ny", "single line"), ("", "must not be empty")):
        done = subprocess.run([sys.executable, str(cli), "--root", str(tmp_path / "h"), "takeover", ID,
                               "--successor-note", note], capture_output=True, text=True)
        assert done.returncode != 0 and message in done.stderr and "Traceback" not in done.stderr


@pytest.mark.integration
def test_a_rerun_with_other_flags_confirms_against_the_command_that_was_typed(herdr_server, tmp_path):
    # The first run types a command with the keep-source sentence and a note; the rerun passes neither. The
    # rerun must not rebuild a different command and then take the echo of the typed one for the successor.
    env, herdr = herdr_server["env"], herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    hid, run_env = package["handoff_id"], {**env, "HERDR_PANE_ID": source}
    note = "Reach me via herdr pane send-text w1:p1"
    base = ["--root", str(root), "takeover", hid, "--parent-pane", source, "--cwd", str(tmp_path),
            "--confirm-timeout", "3"]
    first = run_cli([*base, "--keep-source", "--successor-note", note], env=run_env)
    assert json.loads(first.stdout)["status"] == "launch_unconfirmed", first.stdout + first.stderr
    typed = source_state(root, hid)["takeover"]["typed_command"]
    assert note in typed and hid in typed and "stays open" in typed
    second = run_cli(base, env=run_env)
    out = json.loads(second.stdout)
    assert out["status"] == "launch_unconfirmed", second.stdout + second.stderr
    assert not out["evidence"].get("matched_line"), out["evidence"]    # the echo is not proof
    assert source_state(root, hid)["takeover"]["typed_command"] == typed


def test_the_typed_command_limit_is_counted_in_utf8_bytes_not_characters():
    # 'é' is 2 bytes: a note well under the limit in characters can put the command over it in bytes.
    from herdr_handoff import typed_bytes
    note = "é" * 240                                   # 480 bytes: a valid note, 240 characters
    document, handoff_file = f"/h/documents/{ID}.md", f"/h/outbox/{ID}.json"
    full = takeover_prompt(ID, document, keep_source=True, source_pane="w1:p1", note=note)
    plan = build_launch_plan("w1:p1", "pi", ID, handoff_file, prompt=full,
                             fallback_prompt=compact_prompt(ID, confirm=True, keep_source=True,
                                                            source_pane="w1:p1", note=note))
    assert len(plan["full_command"]) <= MAX_TYPED_COMMAND < typed_bytes(plan["full_command"])
    assert plan["run_command"] != plan["full_command"]          # counted in bytes, so it fell back to compact


@pytest.mark.integration
def test_takeover_refuses_a_note_whose_command_is_over_the_limit_only_in_bytes(herdr_server, tmp_path):
    env, herdr = herdr_server["env"], herdr_server["herdr"]
    full = {**os.environ, **env}
    ws = json.loads(subprocess.run([herdr, "workspace", "create", "--cwd", str(tmp_path)], env=full,
                                   capture_output=True, text=True).stdout)
    source = ws["result"]["root_pane"]["pane_id"]
    root = tmp_path / "root"
    package = create(root, env=env)
    note = "界" * 200                                  # 600 bytes, 200 characters: valid on its own
    done = run_cli(["--root", str(root), "takeover", package["handoff_id"], "--parent-pane", source,
                    "--cwd", str(tmp_path), "--confirm-timeout", "3", "--keep-source", "--successor-note", note],
                   env={**env, "HERDR_PANE_ID": source})
    assert done.returncode != 0 and "shorten the note" in done.stderr, done.stdout + done.stderr
    assert "child_pane" not in (source_state(root, package["handoff_id"]).get("takeover") or {})
