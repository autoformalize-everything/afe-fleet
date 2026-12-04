"""End to end: workers and the admin on local repositories, a fake agent and a fake forge."""

from dataclasses import replace

import json
import pytest
from conftest import FakeForge, World, edit_repo, git

from afe_fleet.admin import Admin
from afe_fleet.configrepo import ConfigRepo
from afe_fleet.coord import GitAdmin, GitCoord, ServerAdmin, ServerCoord
from afe_fleet.lockrepo import LockRepo
from afe_fleet.model import Need
from afe_fleet.server import Server
from afe_fleet.worker import Worker


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make_worker(world, user, mode="work", forge=None, **host_kw):
    loaded = world.loaded()
    cfg = ConfigRepo(loaded.config.url, world.root / "stores" / f"cfg-{user}")
    if loaded.fleet.mode == "github":
        coord = GitCoord(LockRepo(str(world.lock_repo), world.root / "stores" / f"lock-{user}", who=user), cfg)
    else:
        coord = ServerCoord(loaded.fleet.url, cfg, tries=2)
    w = Worker(replace(loaded, config=cfg), world.host(user, mode, **host_kw), coord, forge or FakeForge(),
               state_dir=world.root / "state" / user)
    return w


def make_admin(world, forge, clock=None):
    loaded = world.loaded()
    if loaded.fleet.mode == "github":
        coord = GitAdmin(LockRepo(str(world.lock_repo), world.root / "stores" / "lock-admin", who="admin"),
                         loaded.config)
    else:
        coord = ServerAdmin(ServerCoord(loaded.fleet.url, loaded.config, tries=2))
    return Admin(loaded, coord, forge, clock=clock or Clock())


def lock_branches(world):
    out = git("for-each-ref", "--format=%(refname)", "refs/heads/task-lock/", cwd=world.lock_repo)
    return out.splitlines()


def status(world, task):
    return LockRepo(str(world.lock_repo), world.root / "stores" / "reader", who="reader").read(task).status


def test_github_mode_full_lifecycle(world):
    forge = FakeForge()
    alice = make_worker(world, "alice", "work", forge)
    bob = make_worker(world, "bob", "approve", forge)
    admin = make_admin(world, forge)

    assert alice.run_once()  # demo/a (demo/b waits for it)
    st = status(world, "demo/a")
    assert st.core.need is Need.REVIEW and st.core.lease is None
    pr = st.core.pr
    assert pr["branch"] == "task/demo/a/e1" and pr["spec"] and pr["gh_user"] == "alice"
    assert git("show", f"{pr['branch']}:solution.txt", cwd=world.code_repo) == "ok"

    assert not alice.run_once()  # her own PR: no self-review; demo/b blocked by its dependency
    assert bob.run_once()  # reviews demo/a
    st = status(world, "demo/a")
    assert st.core.need is Need.MERGE and st.last["reviewed_sha"] == pr["head_sha"]
    assert forge.reviews[0][2] == "approve"

    assert any("merged and accepted" in a for a in admin.sweep())
    assert status(world, "demo/a").core.need is Need.DONE
    acts = admin.sweep()
    assert "demo/a: deleted branch task/demo/a/e1 of merged PR #1" in acts
    assert any("wrote tasks/demo/a/done.json" in a for a in acts)
    assert git("for-each-ref", "--format=%(refname)", "refs/heads/task/", cwd=world.code_repo) == ""
    assert any("deleted lock branch" in a for a in admin.sweep())  # grace is 0 in the test fleet
    assert lock_branches(world) == []
    assert git("cat-file", "-e", "main:tasks/demo/a/done.json", cwd=world.config_repo) == ""
    assert '"archive": "demo/a"' in git("log", "--format=%B", "archive", cwd=world.lock_repo)
    # the archived history is the whole task: claim, report, claim, review, accept
    tip = git("log", "-1", "--format=%P", "archive", cwd=world.lock_repo).split()[-1]
    assert len(git("rev-list", tip, cwd=world.lock_repo).splitlines()) == 5

    assert alice.run_once()  # now demo/b
    assert status(world, "demo/b").core.need is Need.REVIEW
    assert not alice.run_once()  # demo/a is done for good, even with its branch gone


def test_failure_counts_a_strike_and_cools_down(world):
    w = make_worker(world, "carol", "nothing")
    assert w.run_once()
    st = status(world, "demo/a")
    assert st.core.need is Need.WORK and st.core.strikes == 1 and st.core.pr is None
    assert st.last["outcome"] == "failure" and st.last["debug"]["detail"] == "could not do it"
    assert not w.run_once()  # backoff after a failure


def test_verify_failure_gets_a_repair_turn(world):
    w = make_worker(world, "dan", "fix")
    assert w.run_once()
    st = status(world, "demo/a")
    assert st.core.need is Need.REVIEW, st.last
    assert st.last["agent"]["turns"] == 2


def test_uncommitted_work_is_committed_by_the_worker(world):
    w = make_worker(world, "erin", "uncommitted")
    assert w.run_once()
    pr = status(world, "demo/a").core.pr
    assert git("show", f"{pr['branch']}:solution.txt", cwd=world.code_repo) == "ok"


def test_changes_requested_then_fixed_continuing_from_the_pr(world):
    forge = FakeForge()
    a = make_worker(world, "alice", "work", forge)
    b = make_worker(world, "bob", "changes", forge)
    assert a.run_once()
    assert b.run_once()
    st = status(world, "demo/a")
    assert st.core.need is Need.WORK and st.rounds == 1 and st.last["outcome"] == "changes"
    first_pr = st.core.pr
    assert a.run_once()  # the fix: continues on the same PR
    st = status(world, "demo/a")
    pr = st.core.pr
    assert st.core.need is Need.REVIEW
    assert pr["number"] == first_pr["number"] and pr["branch"] == first_pr["branch"] == "task/demo/a/e1"
    assert pr["head_sha"] != first_pr["head_sha"]
    assert git("rev-parse", "task/demo/a/e1", cwd=world.code_repo) == pr["head_sha"]
    assert first_pr["head_sha"] in git("log", "--format=%H", "task/demo/a/e1", cwd=world.code_repo)
    assert len(forge.prs) == 1 and forge.prs[1]["state"] == "open"
    assert "Attempt 3" in forge.prs[1]["comments"][-1]
    # a second round of review and fix still uses the same PR
    assert b.run_once() and a.run_once()
    assert len(forge.prs) == 1 and status(world, "demo/a").core.pr["number"] == 1


def test_fix_after_the_pr_was_closed_opens_a_new_one(world):
    forge = FakeForge()
    a = make_worker(world, "alice", "work", forge)
    assert a.run_once() and make_worker(world, "bob", "changes", forge).run_once()
    forge.prs[1]["state"] = "closed"  # someone closed it by hand
    assert a.run_once()
    st = status(world, "demo/a")
    assert st.core.pr["number"] == 2 and st.core.pr["branch"] == f"task/demo/a/e{st.core.epoch}"


def test_admin_closes_older_prs_of_a_task(world):
    forge = FakeForge()
    a = make_worker(world, "alice", "work", forge)
    assert a.run_once() and make_worker(world, "bob", "changes", forge).run_once()
    forge.prs[1]["state"] = "closed"
    assert a.run_once()  # PR #2
    forge.prs[1]["state"] = "open"  # pretend #1 was reopened: the admin should close it again
    acts = make_admin(world, forge).sweep()
    assert "demo/a: closed superseded PR #1" in acts and forge.prs[1]["state"] == "closed"
    assert forge.prs[2]["state"] == "open"


def test_admin_expires_a_silent_lease_on_its_own_clock(world):
    loaded = world.loaded()
    coord = GitCoord(LockRepo(str(world.lock_repo), world.root / "stores" / "z", who="z"),
                     ConfigRepo(loaded.config.url, world.root / "stores" / "cfg-z"))
    from afe_fleet.coord import Want
    lease = coord.claim(Want("z", kinds=("work",)), {"nonce": "n"})
    clock = Clock()
    admin = make_admin(world, FakeForge(), clock)
    admin.fleet.heartbeat = 1e9  # no polling-gap resets in this test
    assert admin.sweep() == []  # first sighting starts the timer
    clock.t += admin.fleet.ttl - 1
    assert admin.sweep() == []
    clock.t += 2
    assert any("expired z" in a for a in admin.sweep())
    st = status(world, lease.task)
    assert st.core.lease is None and st.core.strikes == 1


def test_admin_reworks_on_red_ci_and_closed_pr(world):
    forge = FakeForge()
    assert make_worker(world, "alice", "work", forge).run_once()
    assert make_worker(world, "bob", "approve", forge).run_once()
    forge.checks = "failure"
    acts = make_admin(world, forge).sweep()
    assert any("CI failed; rework" in a for a in acts)
    assert status(world, "demo/a").core.need is Need.WORK


def test_admin_cancel_and_task_removal(world):
    forge = FakeForge()
    w = make_worker(world, "alice", "work", forge)
    admin = make_admin(world, forge)
    acts = admin.cancel("demo/b", reason="not needed")
    assert acts[0] == "demo/b: cancelled"
    assert status(world, "demo/b").core.need is Need.CANCELLED
    assert git("cat-file", "-e", "main:tasks/demo/b/cancelled.json", cwd=world.config_repo) == ""
    assert any("deleted lock branch" in a for a in admin.sweep())
    assert w.run_once() and status(world, "demo/a").core.need is Need.REVIEW
    assert not w.run_once()  # demo/b is cancelled

    edit_repo(world.config_repo, {"tasks/demo/a/TASK.md": None})  # a human removes demo/a
    acts = admin.sweep()
    assert any("removed from the tree; cancelled" in a for a in acts)
    assert lock_branches(world) == []


def test_worker_restart_releases_its_lease(world):
    w = make_worker(world, "fran", "work")
    from afe_fleet.coord import Want
    lease = w.coord.claim(Want(w.worker_id, kinds=("work",)), {"nonce": "nn", "worker": w.worker_id})
    w.journal.write(step="prepared", task=lease.task, epoch=lease.epoch, kind="work", nonce="nn", token=None)
    w2 = make_worker(world, "fran", "work")  # a fresh process, same worker id
    w2.recover()
    st = status(world, lease.task)
    assert st.core.lease is None and st.last["debug"]["kind"] == "infra"
    assert w2.journal.read() is None


def test_server_mode_full_lifecycle(tmp_path):
    srv = Server(tmp_path / "s.sqlite", "127.0.0.1", 0, ttl=30, sweep=1).start()
    try:
        world = World(tmp_path / "w", mode="server", url=srv.url).build()
        forge = FakeForge()
        admin = make_admin(world, forge)
        admin.sweep()  # publishes the task tree to the server
        alice = make_worker(world, "alice", "work", forge)
        bob = make_worker(world, "bob", "approve", forge)
        assert alice.run_once()
        assert not alice.run_once()
        assert bob.run_once()
        assert any("merged and accepted" in a for a in admin.sweep())
        c = ServerCoord(srv.url)
        assert c.read("demo/a").core.need is Need.DONE
        assert alice.run_once()  # dependency satisfied
        assert c.read("demo/b").core.need is Need.REVIEW
        edit_repo(world.config_repo, {"tasks/demo/b/TASK.md": None})
        admin.sweep()
        assert c.read("demo/b").core.need is Need.CANCELLED
    finally:
        srv.stop()


@pytest.mark.parametrize("mode", ["hang"])
def test_stalled_agent_is_killed_and_reported(world, mode):
    w = make_worker(world, "gus", mode)
    w.host.agent.stall = 1.5
    assert w.run_once()
    st = status(world, "demo/a")
    assert st.core.lease is None and st.core.strikes == 1
    assert st.last["agent"]["reason"] == "stall"


def test_admin_deletes_branches_of_merged_and_superseded_prs_but_not_open_ones(world):
    forge = FakeForge()
    a = make_worker(world, "alice", "work", forge)
    b = make_worker(world, "bob", "changes", forge)
    assert a.run_once() and b.run_once()
    forge.prs[1]["state"] = "closed"  # closed by hand: the fix opens PR #2 on a new branch
    assert a.run_once()
    admin = make_admin(world, forge)
    branches = lambda: git("for-each-ref", "--format=%(refname:short)", "refs/heads/task/", cwd=world.code_repo)
    assert sorted(branches().split()) == ["task/demo/a/e1", "task/demo/a/e3"]
    admin.sweep()
    assert sorted(branches().split()) == ["task/demo/a/e1", "task/demo/a/e3"]  # nothing retired yet
    approve = make_worker(world, "bob", "approve", forge)
    assert approve.run_once()
    admin.sweep()  # merges #2
    acts = admin.sweep()  # retires: both PR branches go
    assert "demo/a: deleted branch task/demo/a/e1 of closed PR #1" in acts
    assert "demo/a: deleted branch task/demo/a/e3 of merged PR #2" in acts
    assert branches() == ""
    assert not any("deleted branch" in x for x in admin.sweep())  # idempotent



def test_task_files_are_the_regular_files_of_the_task_directory(world, tmp_path):
    """Names git would quote, the executable bit; no symlink, record or subdirectory."""
    import os

    from afe_fleet.configrepo import ConfigRepo
    seed = world.config_repo.with_name(world.config_repo.name + "-seed")
    d = seed / "tasks/demo/a"
    (d / "caf\u00e9 \"q\".txt").write_bytes(b"\xff\x00")
    (d / "two\nlines").write_text("n")
    (d / "run.sh").write_text("#!/bin/sh\n")
    (d / "run.sh").chmod(0o755)
    os.symlink("TASK.md", d / "link")
    (d / "data").mkdir()
    (d / "data/x").write_text("x")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "files", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    cfg = ConfigRepo(str(world.config_repo), tmp_path / "c.git")
    rev = cfg.fetch()
    files = cfg.task_files(rev, "demo/a")
    assert set(files) == {"TASK.md", "caf\u00e9 \"q\".txt", "two\nlines", "run.sh"}
    assert files["caf\u00e9 \"q\".txt"].data == b"\xff\x00" and files["run.sh"].executable
    assert not files["TASK.md"].executable
    edit_repo(world.config_repo, {"tasks/demo/a/done.json": "{}\n"})
    assert "done.json" not in cfg.task_files(cfg.fetch(), "demo/a")  # not part of the task
    assert cfg.task_files(rev, "demo/nope") == {}


def test_the_agent_gets_every_file_of_the_task_directory(world, tmp_path):
    """A fuzz finding's TASK.md points at input.bin beside it. TASK.md is given as it is, the
    worker's task.json wins over a task's own, and the attempt's logs keep only those two."""
    seed = world.config_repo.with_name(world.config_repo.name + "-seed")
    edit_repo(world.config_repo, {"tasks/demo/a/notes.txt": "n\n", "tasks/demo/a/data/extra.txt": "x\n",
                                  "tasks/demo/a/task.json": "{}\n"})
    task_md = (seed / "tasks/demo/a/TASK.md").read_bytes() + b"latin-1: \xe9\n"
    (seed / "tasks/demo/a/TASK.md").write_bytes(task_md)
    (seed / "tasks/demo/a/input.bin").write_bytes(b"\x00crash\xff")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "binary", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    log = tmp_path / "task.log"
    alice = make_worker(world, "alice", "work", FakeForge())
    alice.host.agent.env["FAKE_AGENT_TASK_LOG"] = str(log)
    assert alice.run_once()
    seen = {k: v if v == "<dir>" else bytes.fromhex(v) for k, v in json.loads(log.read_text().splitlines()[0]).items()}
    assert seen["input.bin"] == b"\x00crash\xff" and seen["notes.txt"] == b"n\n"
    assert seen["TASK.md"] == task_md  # byte for byte
    meta = json.loads(seen["task.json"])
    assert meta["task"] == "demo/a" and set(meta["files"]) == {"TASK.md", "notes.txt", "input.bin"}
    assert "data" not in seen
    (attempt,) = (alice.state / "logs" / "demo_a").iterdir()
    assert sorted(p.name for p in (attempt / "task").iterdir()) == ["TASK.md", "task.json"]


def test_human_merge_task_is_approved_but_left_for_a_person(world):
    forge = FakeForge()
    alice = make_worker(world, "alice", "work", forge)
    bob = make_worker(world, "bob", "approve", forge)
    admin = make_admin(world, forge)
    edit_repo(world.config_repo, {"tasks/demo/a/task.toml": 'merge = "human"\n'})

    assert alice.run_once() and bob.run_once()
    pr = status(world, "demo/a").core.pr
    assert status(world, "demo/a").core.need is Need.MERGE
    assert "demo/a: approved; left for a person to merge" in admin.sweep()
    assert forge.prs[pr["number"]]["state"] == "open"
    assert any("a person reviews and merges it" in c for c in forge.prs[pr["number"]].get("comments", []))
    assert not any("demo/a" in a for a in admin.sweep())  # announced once, still not merged
    assert forge.prs[pr["number"]]["state"] == "open"

    forge.prs[pr["number"]]["state"], forge.prs[pr["number"]]["merge_sha"] = "merged", pr["head_sha"]
    assert "demo/a: PR merged; accepted" in admin.sweep()
    assert status(world, "demo/a").core.need is Need.DONE


@pytest.mark.parametrize("kind", ["review", "work"])
def test_usage_limit_pauses_claims_until_the_reported_reset(world, monkeypatch, kind):
    """A refused attempt (Claude Code's rejected rate_limit_event, then its synthetic 429) is
    released once, and the worker claims nothing until the event's resetsAt, read from the
    event, not the message."""
    import time as _time
    from afe_fleet.agent import rejected_until
    from afe_fleet.worker import LimitPause
    resets = int(_time.time()) + 3600
    monkeypatch.setenv("FAKE_AGENT_RESETS_AT", str(resets))
    forge = FakeForge()
    if kind == "review":
        assert make_worker(world, "alice", "work", forge).run_once()
    bob = make_worker(world, "bob", "limit", forge)
    assert bob.run_once()
    st = status(world, "demo/a")
    if kind == "review":
        assert st.core.need is Need.REVIEW and st.core.lease is None
        assert st.last["outcome"] == "abstain" and "usage limit" in st.last["summary"]
    else:  # released, not failed: the limit is not the task's fault
        assert st.core.need is Need.WORK and st.core.lease is None and st.core.strikes == 0
        assert st.last["outcome"] == "released" and st.last["debug"]["kind"] == "usage_limit"
        assert bob.infra_failures == 0
    assert bob.pause.until == resets + LimitPause.MARGIN
    epoch = st.core.epoch
    assert not bob.run_once()  # paused: no claim, and back to run_forever's capped idle at once
    assert bob.idle_reason == "usage-limit" and 0 < bob.idle <= 120
    assert status(world, "demo/a").core.epoch == epoch
    # the time comes from the event's fields; an allowed event sets nothing
    assert rejected_until({"status": "allowed", "resetsAt": 5}) is None
    assert rejected_until({"status": "allowed_warning", "unifiedWindows": {
        "seven_day": {"status": "rejected", "resetsAt": 7}, "five_hour": {"status": "rejected", "resetsAt": 9}}}) == 9


def test_usage_limit_after_committing_is_a_draft_not_a_success(world, monkeypatch):
    """Work the agent committed before the limit refused it is reported as partial (a draft PR),
    even when verify passes on it: the agent never finished."""
    import time as _time
    monkeypatch.setenv("FAKE_AGENT_RESETS_AT", str(int(_time.time()) + 3600))
    forge = FakeForge()
    bob = make_worker(world, "bob", "limit_after_work", forge)
    assert bob.run_once()
    st = status(world, "demo/a")
    assert st.core.need is Need.WORK and st.core.pr is not None and st.core.strikes == 0
    assert st.last["outcome"] == "partial"
    assert forge.prs[st.core.pr["number"]].get("draft") is True


def test_usage_limit_without_a_reset_time_pauses_a_fixed_while(world, monkeypatch):
    from afe_fleet.agent import UNKNOWN_RESET, rejected_until
    monkeypatch.setenv("FAKE_AGENT_RESETS_AT", "")
    bob = make_worker(world, "bob", "limit", FakeForge())
    before = __import__("time").time()
    assert bob.run_once()
    assert bob.pause.until >= before + UNKNOWN_RESET
    assert rejected_until({"status": "rejected"}, now=100.0) == 100.0 + UNKNOWN_RESET

