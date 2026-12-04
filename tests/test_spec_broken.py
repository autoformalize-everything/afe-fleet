"""A worker can say the task itself is broken: the task is held until someone edits it, instead
of being retried with backoff (docs/DESIGN.md section 5, "A broken task")."""

import json
from dataclasses import replace

from conftest import FakeForge, edit_repo
from test_e2e import make_admin, make_worker, status

from afe_fleet.coord import Want, blocked_on_spec, eligible, spec_issue
from afe_fleet.model import Need

FAR_FUTURE = 4e9  # past any backoff


def tree(world, who="reader"):
    from afe_fleet.configrepo import ConfigRepo
    cfg = ConfigRepo(str(world.config_repo), world.root / "stores" / f"cfg-{who}")
    return cfg.load(cfg.fetch())


def only_a(world):
    """demo/b depends on demo/a: keep it out of the way."""
    edit_repo(world.config_repo, {"tasks/demo/b/TASK.md": None, "tasks/demo/b/task.toml": None})


def test_spec_issue_must_be_well_formed():
    good = {"kind": "spec_mismatch", "evidence": "spec/F.lean:12", "suggested_fix": "allow proofs/*"}
    assert spec_issue({"outcome": "spec_broken", "spec_issue": good}) == good
    assert spec_issue({"outcome": "failure", "spec_issue": good}) is None
    assert spec_issue({"outcome": "spec_broken"}) is None
    assert spec_issue({"outcome": "spec_broken", "spec_issue": {**good, "kind": "vibes"}}) is None
    assert spec_issue({"outcome": "spec_broken", "spec_issue": {**good, "evidence": "  "}}) is None
    assert spec_issue({"outcome": "spec_broken", "spec_issue": {**good, "suggested_fix": None}}) is None
    assert spec_issue(None) is None


def test_spec_broken_holds_the_task_until_it_is_edited(world):
    only_a(world)
    forge = FakeForge()
    alice = make_worker(world, "alice", "spec_broken", forge)
    admin = make_admin(world, forge)

    assert alice.run_once()
    st = status(world, "demo/a")
    assert st.core.need is Need.WORK and st.core.strikes == 1 and st.core.pr is None
    assert st.last["outcome"] == "failure" and st.last["debug"]["kind"] == "spec_broken"
    assert st.last["debug"]["spec_issue"]["kind"] == "paths_too_narrow"
    assert alice.infra_failures == 0  # not an infrastructure failure: no worker backoff

    # held: not claimable even once the backoff is long over
    t = tree(world)
    assert blocked_on_spec(t.tasks["demo/a"], st)["suggested_fix"] == "add spec/X.lean to paths"
    assert eligible(t.tasks["demo/a"], st, Want("carol", kinds=("work",)), set(), now=FAR_FUTURE) is None

    # the admin announces it once, and STATUS.md lists it
    acts = admin.sweep()
    assert any("demo/a: held, its definition is broken (paths_too_narrow)" in a for a in acts)
    assert not any("held" in a for a in admin.sweep())
    md = admin.status_md()
    assert "## Held: the task's definition is broken" in md and "add spec/X.lean to paths" in md

    # someone fixes the task: its spec changes, the hold lifts, and no backoff applies
    edit_repo(world.config_repo, {"tasks/demo/a/task.toml": 'paths = ["solution.txt", "attempts.txt"]\n'})
    t = tree(world)
    assert blocked_on_spec(t.tasks["demo/a"], st) is None
    bob = make_worker(world, "bob", "work", forge)
    assert bob.run_once()  # claimed at once, despite the strike a minute ago
    assert status(world, "demo/a").core.need is Need.REVIEW
    assert "Held" not in admin.status_md()


def test_a_bare_spec_broken_claim_is_an_ordinary_failure(world):
    only_a(world)
    alice = make_worker(world, "alice", "spec_broken_bare", FakeForge())
    assert alice.run_once()
    st = status(world, "demo/a")
    assert st.last["outcome"] == "failure" and st.last["debug"]["kind"] == "task"
    assert blocked_on_spec(tree(world).tasks["demo/a"], st) is None
    t = tree(world)
    assert eligible(t.tasks["demo/a"], st, Want("carol", kinds=("work",)), set(), now=FAR_FUTURE) == "work"


def test_spec_broken_after_committing_keeps_the_work_on_a_draft_pr(world):
    only_a(world)
    forge = FakeForge()
    alice = make_worker(world, "alice", "spec_broken_partial", forge)
    assert alice.run_once()
    st = status(world, "demo/a")
    assert st.core.need is Need.WORK and st.core.pr is not None
    assert st.last["outcome"] == "partial" and st.last["debug"]["kind"] == "spec_broken"
    assert forge.prs[1]["draft"]
    # verify failed (no solution.txt), but the worker did not press for a repair turn
    assert st.last["agent"]["turns"] == 1 and st.last["agent"]["exit"] == 0
    t = tree(world)
    assert eligible(t.tasks["demo/a"], st, Want("carol", kinds=("work",)), set(), now=FAR_FUTURE) is None


def test_a_redefined_task_skips_the_backoff_but_an_unchanged_one_does_not(world):
    only_a(world)
    alice = make_worker(world, "alice", "nothing", FakeForge())
    assert alice.run_once()
    st = status(world, "demo/a")
    assert st.core.strikes == 1 and st.last["spec"]
    want = Want("carol", kinds=("work",))
    t = tree(world)
    assert eligible(t.tasks["demo/a"], st, want, set()) is None  # cooling
    edit_repo(world.config_repo, {"tasks/demo/a/TASK.md": "Write solution.txt containing ok. (clarified)\n"})
    t = tree(world)
    assert eligible(t.tasks["demo/a"], st, want, set()) == "work"
    # a status from before `last.spec` existed keeps the old behaviour
    old = replace(st, last={k: v for k, v in st.last.items() if k != "spec"})
    assert eligible(t.tasks["demo/a"], old, want, set()) is None
    assert json.dumps(st.to_json())  # still plain JSON


def test_spec_broken_with_changes_outside_paths_still_gets_a_turn_to_undo_them(world):
    """No repair turn for the checks after spec_broken, but one for the task's scope: otherwise
    the out-of-scope edit goes into the partial PR that the next attempt continues from."""
    only_a(world)
    edit_repo(world.config_repo, {"tasks/demo/a/task.toml": 'paths = ["solution.txt", "attempts.txt"]\n'})
    forge = FakeForge()
    alice = make_worker(world, "alice", "spec_broken_scope", forge)
    prompts = world.root / "prompts.log"
    alice.host.agent.env["FAKE_AGENT_PROMPT_LOG"] = str(prompts)
    assert alice.run_once()
    st = status(world, "demo/a")
    assert st.last["agent"]["turns"] == 2  # the repair turn, which removed wrong.txt
    repair = json.loads(prompts.read_text().splitlines()[1])
    assert "wrong.txt" in repair and "solution.txt" in repair  # the files, and the allowed paths
    assert "verify command failed" not in repair and "report stands" in repair  # not the checks
    assert st.last["debug"]["kind"] == "spec_broken"
    assert "outside" not in json.dumps(st.last)  # in scope at the end
    assert blocked_on_spec(tree(world).tasks["demo/a"], st) is not None  # and held


def test_status_md_fences_a_workers_evidence(world):
    only_a(world)
    forge = FakeForge()
    alice = make_worker(world, "alice", "spec_broken", forge)
    admin = make_admin(world, forge)
    assert alice.run_once()
    md = admin.status_md()
    assert "```\nTASK.md:1 needs spec/X.lean\n```" in md and "```\nadd spec/X.lean to paths\n```" in md
    # announced once; released and held again (same epoch, same spec): announced again
    assert any("held" in a for a in admin.sweep())
    assert not any("held" in a for a in admin.sweep())
    admin.t.blocked.clear()  # what a sweep with the task released leaves
    assert any("held" in a for a in admin.sweep())


def test_spec_broken_then_the_usage_limit_keeps_the_spec_issue(world, monkeypatch):
    """The agent found the task broken, then hit the limit: the spec report stands (holding the
    task for a person), not a release that would drop it. The worker still pauses."""
    import time
    resets = int(time.time()) + 3600
    monkeypatch.setenv("FAKE_AGENT_RESETS_AT", str(resets))
    bob = make_worker(world, "bob", "limit_spec_broken", FakeForge())
    assert bob.run_once()
    st = status(world, "demo/a")
    assert st.last["outcome"] == "failure" and st.last["debug"]["kind"] == "spec_broken"
    assert blocked_on_spec(tree(world).tasks["demo/a"], st) is not None
    assert bob.pause.until > resets
