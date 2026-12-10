"""The fuzz runner: rounds against a stand-in libFuzzer target, findings filed in the config repo."""

import json
import os
import stat
import sys
from dataclasses import replace

from conftest import edit_repo, git

from afe_fleet.cli import print_fuzz_stats
from afe_fleet.configrepo import ConfigRepo
from afe_fleet.events import EventLog
from afe_fleet.fuzz import Runner, Sandbox, fuzz_stats, load_campaigns, read_stats, signature, task_md, task_toml
from afe_fleet.timeline import read_events
from afe_fleet.repocache import SharedRepo

# A libFuzzer stand-in. Fuzzing (-fork=...) writes the inputs listed in $FAKE_FUZZ/crashes as
# artifacts; one input fails unless its first word is listed in $FAKE_FUZZ/fixed; minimizing
# drops trailing "x"s.
FAKE_TARGET = r'''#!PYTHON
import os, sys
ctl = os.environ["FAKE_FUZZ"]
args = sys.argv[1:]
opts = dict(a[1:].split("=", 1) for a in args if a.startswith("-") and "=" in a)
files = [a for a in args if not a.startswith("-")]
if "fork" in opts:
    crashes = open(os.path.join(ctl, "crashes")).read().split() if os.path.exists(os.path.join(ctl, "crashes")) else []
    for i, c in enumerate(crashes):
        open(opts["artifact_prefix"] + f"crash-{i:03d}", "w").write(c)
    open(os.path.join(ctl, "fuzzed"), "a").write(" ".join(args) + "\n")
    for runs, secs, job in ((1000, 2, 1), (3000, 4, 2)) * (not os.path.exists(os.path.join(ctl, "nostats"))):
        print(f"#{runs}: cov: 3 ft: 10 corp: 8 exec/s: {runs // secs} oom/timeout/crash: 0/0/0 time: {secs}s "
              f"job: {job} dft_time: 0", file=sys.stderr)
    print("INFO: fuzzed for 4 seconds, wrapping up soon", file=sys.stderr)
    sys.exit(0)
data = open(files[0]).read()
if "minimize_crash" in opts:
    open(opts["exact_artifact_path"], "w").write(data.rstrip("x"))
    sys.exit(0)
fixed = open(os.path.join(ctl, "fixed")).read().split() if os.path.exists(os.path.join(ctl, "fixed")) else []
word = data.rstrip("x")
if word.startswith("BUG") and word not in fixed:
    print("==4242==ERROR: AddressSanitizer: deadly signal")
    print(f"AFE-FUZZ: disagree {word}")
    sys.exit(1)
sys.exit(0)
'''


def setup(world, tmp_path, monkeypatch, max_open=1, extra=""):
    ctl = tmp_path / "ctl"
    ctl.mkdir()
    monkeypatch.setenv("FAKE_FUZZ", str(ctl))
    target = tmp_path / "fake_fuzzer"
    target.write_text(FAKE_TARGET.replace("PYTHON", sys.executable))
    target.chmod(target.stat().st_mode | stat.S_IEXEC)
    edit_repo(world.config_repo, {"tasks/demo/fuzz.toml": f'''
[[campaign]]
name = "dec"
build = ["sh", "-c", "true"]
target = "{target}"
every = "1h"
minutes = 1
jobs = 2
max_open = {max_open}
paths = ["src/*"]
fix = "Fix the decoder."
{extra}
'''})
    cfg = ConfigRepo(str(world.config_repo), tmp_path / "cfg.git")
    cancelled = []
    runner = Runner(cfg, tmp_path / "fuzzhome", cancel=lambda task, reason: cancelled.append((task, reason)),
                    repo=lambda url: SharedRepo(url, tmp_path / "repos"))
    (campaign,) = load_campaigns(cfg, cfg.fetch())
    return ctl, cfg, runner, campaign, cancelled


def files(world, prefix="tasks/demo/fuzz-findings/dec/"):
    return sorted(git("ls-tree", "-r", "--name-only", "main", prefix, cwd=world.config_repo).split())


def test_signatures():
    assert signature("noise\nAFE-FUZZ: disagree ok/data at 7\n") == "disagree ok/data at 7"
    a = signature("==123==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x6020000000f1\n"
                  "SUMMARY: AddressSanitizer: heap-buffer-overflow /src/x.c:42:7 in decode\n")
    b = signature("==999==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x7fff00000001\n"
                  "SUMMARY: AddressSanitizer: heap-buffer-overflow /src/x.c:42:7 in decode\n")
    assert a == b == "AddressSanitizer: heap-buffer-overflow /src/x.c:N:N in decode"
    c = signature("==7== ERROR: libFuzzer: deadly signal\n    #0 0x55 in __sanitizer_print_stack_trace\n"
                  "    #1 0x56 in fuzzer::PrintStackTrace()\n    #2 0x57 in bz_decode_block /src/d.c:9\n")
    assert c == "libFuzzer: deadly signal in bz_decode_block"


def test_fuzz_stats_reads_the_last_fork_status_line():
    out = ("INFO: -fork=2: fuzzing in separate process(s)\n"
           "#1766269: cov: 0 ft: 0 corp: 0 exec/s: 883134 oom/timeout/crash: 0/0/0 time: 2s job: 1 dft_time: 0\n"
           "  NEW_FUNC: 0x5903cecf8260 in LLVMFuzzerTestOneInput (t+0x6d260)\n"
           "#12054190: cov: 3 ft: 10 corp: 8 exec/s: 852226 oom/timeout/crash: 0/0/0 time: 8s job: 4 dft_time: 0\n"
           "INFO: fuzzed for 8 seconds, wrapping up soon\nINFO: exiting: 0 time: 8s\n")
    assert fuzz_stats(out) == (12054190, 8)
    assert fuzz_stats("==1==ERROR: libFuzzer: out-of-memory\n#0 0x55 in malloc\n") is None


def test_a_round_counts_the_inputs_fuzzed(world, tmp_path, monkeypatch, capsys):
    _, _, runner, c, _ = setup(world, tmp_path, monkeypatch)
    runner.ev = EventLog(tmp_path / "events", "fuzz").bind("fuzz")
    runner.round(c)
    runner.round(c)
    st = json.loads((runner.state_dir(c) / "state.json").read_text())
    assert (st["last_runs"], st["last_seconds"]) == (3000, 4)
    assert (st["runs"], st["fuzz_seconds"], st["rounds_counted"]) == (6000, 8, 2)
    assert "last_round" in st and "corpus" in st  # the rest of the state is kept
    assert not (runner.state_dir(c) / "state.json.tmp").exists()  # replaced at once
    ends = [e for e in read_events(tmp_path / "events") if e["span"] == "fuzz-campaign" and e["ph"] == "E"]
    assert [(e["runs"], e["seconds"]) for e in ends] == [(3000, 4), (3000, 4)]
    assert print_fuzz_stats(read_stats(runner.home)) == 0
    lines = capsys.readouterr().out.splitlines()
    (row,) = [line for line in lines if line.startswith("demo/dec")]
    assert row.split()[1:6] == ["2", "6,000", "0.0", "750", "750"]
    (total,) = [line for line in lines if line.startswith("total")]
    assert total.split()[1:5] == ["2", "6,000", "0.0", "750"]


def test_a_round_without_a_status_line_warns_and_keeps_the_totals(world, tmp_path, monkeypatch, caplog):
    import logging
    ctl, _, runner, c, _ = setup(world, tmp_path, monkeypatch)
    runner.round(c)
    (ctl / "nostats").write_text("")
    with caplog.at_level(logging.WARNING, logger="afe_fleet.fuzz"):
        runner.round(c)
    (msg,) = [r.getMessage() for r in caplog.records if "no libFuzzer status line" in r.getMessage()]
    assert "(exit 0)" in msg  # with how it ended, to tell why
    st = json.loads((runner.state_dir(c) / "state.json").read_text())
    assert (st["runs"], st["rounds_counted"]) == (3000, 1)


def test_fuzz_stats_command(tmp_path, monkeypatch, capsys, caplog):
    import logging

    import pytest

    from afe_fleet import cli
    from afe_fleet.config import fleet_home, hold_lock
    home = fleet_home("f1") / "fuzz"
    for key, runs in (("demo/dec", 6000), ("other/dec", 10)):
        (home / key).mkdir(parents=True)
        (home / key / "state.json").write_text(json.dumps({"runs": runs, "fuzz_seconds": 8, "rounds_counted": 2}))
    held = hold_lock(home / "lock", "a running fuzz runner")  # noqa: F841 - stats reads beside it
    assert cli.main(["fuzz", "stats"]) == 0  # the only fleet with a fuzz runner, no source
    out = capsys.readouterr().out
    assert "demo/dec" in out and "other/dec" in out and "6,010" in out
    assert cli.main(["fuzz", "stats", "--fleet", "f1", "--campaign", "demo/dec"]) == 0
    out = capsys.readouterr().out
    assert "demo/dec" in out and "other/dec" not in out
    with caplog.at_level(logging.ERROR):
        assert cli.main(["fuzz", "stats", "--campaign", "nope"]) == 2
        (fleet_home("f2") / "fuzz").mkdir(parents=True)
        assert cli.main(["fuzz", "stats"]) == 2
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == ["no state for campaign nope in fleet f1",
                      "name the fleet with --fleet (fleets with a fuzz runner on this host: f1, f2)"]
    for argv in (["fuzz", "stats", "--once"], ["fuzz", "stats", "src"], ["fuzz", "run", "--once"]):
        with pytest.raises(SystemExit):  # run's flags are not stats's, and run needs a source
            cli.parser().parse_args(argv)
    assert cli.parser().parse_args(["fuzz", "run", "src", "--once"]).once


def test_a_timed_out_command_keeps_its_stderr(tmp_path):
    box = Sandbox(None, tmp_path, [], 1, tmp_path)
    p = box.run(["sh", "-c", "echo out; echo err >&2; sleep 30"], 1)
    assert p.returncode == 124 and "out" in p.stdout
    assert "err" in p.stderr and "timed out after 1s" in p.stderr


def test_a_round_files_findings_and_paces_tasks(world, tmp_path, monkeypatch):
    ctl, cfg, runner, c, cancelled = setup(world, tmp_path, monkeypatch, max_open=1)
    (ctl / "crashes").write_text("BUG1xxx BUG1x BUG2xx")
    acts = runner.round(c)
    assert sum("new finding" in a for a in acts) == 2  # two signatures from three crashes
    assert sum("filed as task" in a for a in acts) == 1  # max_open = 1
    names = files(world)
    dirs = sorted({n.rsplit("/", 1)[0] for n in names})
    assert len(dirs) == 2
    recs = {d: json.loads(git("show", f"main:{d}/finding.json", cwd=world.config_repo)) for d in dirs}
    filed = [d for d in dirs if f"{d}/TASK.md" in names]
    assert len(filed) == 1 and recs[filed[0]]["state"] == "filed"
    (queued,) = [d for d in dirs if d not in filed]
    assert recs[queued]["state"] == "queued"
    # minimized, and the input kept in the repo
    inputs = {recs[d]["signature"]: git("show", f"main:{d}/input.bin", cwd=world.config_repo) for d in dirs}
    assert inputs == {"disagree BUG1": "BUG1", "disagree BUG2": "BUG2"}
    # the filed one is a task the fleet sees; the queued one is only a record
    tree = cfg.load(cfg.fetch())
    task_ids = {t for t in tree.tasks if "fuzz-findings" in t}
    assert task_ids == {filed[0].removeprefix("tasks/")}
    td = tree.tasks[filed[0].removeprefix("tasks/")]
    assert td.meta["paths"] == ["src/*"] and td.meta["priority"] == 70
    md = git("show", f"main:{filed[0]}/TASK.md", cwd=world.config_repo)
    assert "AFE-FUZZ: disagree" in md and "Fix the decoder." in md
    fuzzed = (ctl / "fuzzed").read_text()
    assert "-fork=2" in fuzzed and "-max_total_time=60" in fuzzed

    # the same bugs again: nothing new, nothing filed (one task is still open)
    assert not [a for a in runner.round(c) if "new finding" in a or "filed" in a]

    # the filed bug gets fixed on the branch: its finding is gone, its task cancelled, and the
    # queued one takes its place
    filed_sig = recs[filed[0]]["signature"].split()[-1]
    (ctl / "fixed").write_text(filed_sig)
    (ctl / "crashes").write_text("")
    acts = runner.round(c)
    assert any("no longer fails" in a for a in acts)
    assert cancelled and cancelled[0][0] == filed[0].removeprefix("tasks/")
    assert any(f"{queued.rsplit('/', 1)[1]}: filed as task" in a for a in acts)
    assert json.loads(git("show", f"main:{filed[0]}/finding.json", cwd=world.config_repo))["state"] == "gone"

    # it comes back: a regression, filed anew under a new id
    (ctl / "fixed").write_text("")
    (ctl / "crashes").write_text(filed_sig)
    acts = runner.round(c)
    assert any("-r1: new finding" in a for a in acts)


def test_nothing_is_lost_across_runners(world, tmp_path, monkeypatch):
    """A second runner (another host, or after a restart with an empty disk) knows every finding."""
    ctl, cfg, runner, c, _ = setup(world, tmp_path, monkeypatch, max_open=1)
    (ctl / "crashes").write_text("BUG1 BUG2 BUG3")
    runner.round(c)
    fresh = Runner(ConfigRepo(str(world.config_repo), tmp_path / "other-cfg.git"), tmp_path / "other-home",
                   cancel=lambda *a: None, repo=lambda url: SharedRepo(url, tmp_path / "other-repos"))
    acts = fresh.round(c)
    assert not [a for a in acts if "new finding" in a]
    assert len({n.rsplit("/", 1)[0] for n in files(world)}) == 3


def test_due_and_corpus_import(world, tmp_path, monkeypatch):
    ctl, cfg, runner, c, _ = setup(world, tmp_path, monkeypatch)
    assert runner.due(c)
    runner.round(c)
    assert not runner.due(c)  # every = 1h
    src = tmp_path / "old-corpus"
    (src / "a").mkdir(parents=True)
    (src / "a" / "x").write_bytes(b"one")
    (src / "y").write_bytes(b"two")
    (src / "z").write_bytes(b"one")  # same content as a/x
    assert runner.import_corpus(c, src) == 2
    assert runner.import_corpus(c, src) == 0
    assert len(os.listdir(runner.state_dir(c) / "corpus")) == 2


def test_campaigns_do_not_change_task_specs(world, tmp_path, monkeypatch):
    cfg = ConfigRepo(str(world.config_repo), tmp_path / "c0.git")
    before = {k: v.spec for k, v in cfg.load(cfg.fetch()).tasks.items()}
    setup(world, tmp_path, monkeypatch)
    after = {k: v.spec for k, v in cfg.load(cfg.fetch()).tasks.items()}
    assert before == after


def finding(world, d):
    return json.loads(git("show", f"main:{d}/finding.json", cwd=world.config_repo))


def test_a_filed_task_asks_for_triage_first(world, tmp_path, monkeypatch):
    _, _, _, c, _ = setup(world, tmp_path, monkeypatch, extra='upstream_bugs = "docs/upstream-bugs"')
    rec = {"signature": "disagree BUG1", "size": 4, "found_on": "f" * 40, "output": "AFE-FUZZ: disagree BUG1"}
    md = task_md(c, "abc123", rec)
    for words in ("oracle_bug", "spec_and_oracle_bug", "upstream_c_bug", "harness_bug", '"spec_broken"',
                  "spec_mismatch", "paths_too_narrow", "`docs/upstream-bugs/abc123.md`", "Fix the decoder."):
        assert words in md, words
    assert 'paths = ["src/*", "docs/upstream-bugs/abc123.md"]' in task_toml(c, "abc123")
    assert 'paths = ["src/*", "docs/upstream-bugs/abc123-r1.md"]' in task_toml(c, "abc123-r1")  # its own
    # without a reports directory, an upstream bug is reported as a broken task instead
    plain = replace(c, upstream_bugs=None)
    assert 'spec_issue.kind = "upstream_bug"' in task_md(plain, "abc123", rec)
    assert 'paths = ["src/*"]' in task_toml(plain, "abc123")


def test_an_upstream_bug_is_not_filed_again_and_is_rechecked_until_gone(world, tmp_path, monkeypatch):
    ctl, _, runner, c, cancelled = setup(world, tmp_path, monkeypatch, extra='upstream_bugs = "docs/upstream-bugs"')
    assert c.upstream_bugs == "docs/upstream-bugs"
    (ctl / "crashes").write_text("BUG1")
    runner.round(c)
    (d,) = sorted({n.rsplit("/", 1)[0] for n in files(world)})
    h = d.rsplit("/", 1)[1]
    assert finding(world, d)["state"] == "filed"
    assert f'"docs/upstream-bugs/{h}.md"' in git("show", f"main:{d}/task.toml", cwd=world.config_repo)

    # the task's PR adds the report, but the task is still open: the finding is left alone, since
    # rewriting finding.json would change the open task's spec
    edit_repo(world.code_repo, {f"docs/upstream-bugs/{h}.md": "# upstream: decoder accepts BUG1\n"})
    acts = runner.round(c)
    assert not any("upstream" in a for a in acts) and finding(world, d)["state"] == "filed"

    # merged and done: now it is an upstream bug
    edit_repo(world.config_repo, {f"{d}/done.json": '{"at": 0}\n'})
    acts = runner.round(c)
    assert any(f"{h}: an upstream bug, reported in docs/upstream-bugs/{h}.md" in a for a in acts)
    rec = finding(world, d)
    assert rec["state"] == "upstream_bug" and rec["upstream_report"] == f"docs/upstream-bugs/{h}.md"
    assert not any("new finding" in a for a in acts)  # the same crash again: not a regression

    acts = runner.round(c)  # and again
    assert not any("new finding" in a or "upstream" in a for a in acts)
    assert len({n.rsplit("/", 1)[0] for n in files(world)}) == 1

    # upstream fixes it: rechecked, gone; its closed task is left as it is
    (ctl / "fixed").write_text("BUG1")
    (ctl / "crashes").write_text("")
    acts = runner.round(c)
    assert any(f"{h}: no longer fails" in a for a in acts)
    assert finding(world, d)["state"] == "gone" and cancelled == []
    # another bug takes the one open slot (max_open = 1)
    (ctl / "crashes").write_text("BUG2")
    assert any("filed as task" in a for a in runner.round(c))
    # and if BUG1 comes back after that, it is a regression again, queued behind BUG2
    (ctl / "fixed").write_text("")
    (ctl / "crashes").write_text("BUG1")
    assert any("-r1: new finding" in a for a in runner.round(c))
    assert finding(world, f"{d}-r1")["state"] == "queued"
    # h.md, still on the branch, is about h: it does not make the regression an upstream bug
    (ctl / "crashes").write_text("")
    acts = runner.round(c)
    assert not any("upstream" in a for a in acts)
    assert finding(world, f"{d}-r1")["state"] == "queued"
    assert f'"docs/upstream-bugs/{h}-r1.md"' in task_toml(c, f"{h}-r1")


def test_a_report_for_a_queued_finding_marks_it_without_filing(world, tmp_path, monkeypatch):
    """Reported upstream before it ever became a task (say, while another task held the slot)."""
    ctl, _, runner, c, _ = setup(world, tmp_path, monkeypatch, max_open=0, extra='upstream_bugs = "docs/upstream-bugs"')
    (ctl / "crashes").write_text("BUG1")
    runner.round(c)
    (d,) = sorted({n.rsplit("/", 1)[0] for n in files(world)})
    assert finding(world, d)["state"] == "queued"
    edit_repo(world.code_repo, {f"docs/upstream-bugs/{d.rsplit('/', 1)[1]}.md": "# upstream\n"})
    runner.round(c)
    assert finding(world, d)["state"] == "upstream_bug"
    assert f"{d}/TASK.md" not in files(world)


def test_campaigns_of_one_group_share_findings(world, tmp_path, monkeypatch):
    """Two tiers of one harness: a bug both find is filed once, and max_open counts the group."""
    ctl, cfg, runner, small, _ = setup(world, tmp_path, monkeypatch, max_open=1, extra='group = "dec"')
    target = small.target
    edit_repo(world.config_repo, {"tasks/demo/fuzz.toml": f'''
[[campaign]]
name = "dec"
build = ["sh", "-c", "true"]
target = "{target}"
every = "1h"
minutes = 1
jobs = 2
max_open = 1
paths = ["src/*"]

[[campaign]]
name = "dec-large"
group = "dec"
build = ["sh", "-c", "true"]
target = "{target}"
flags = ["-max_len=150000"]
every = "2h"
minutes = 1
jobs = 2
max_open = 1
paths = ["src/*"]
'''})
    small, large = sorted(load_campaigns(cfg, cfg.fetch()), key=lambda c: c.name)
    assert small.findings_dir == large.findings_dir == "tasks/demo/fuzz-findings/dec"
    assert runner.state_dir(small) != runner.state_dir(large)  # each tier keeps its own corpus
    (ctl / "crashes").write_text("BUG1")
    assert sum("filed as task" in a for a in runner.round(small)) == 1
    (ctl / "crashes").write_text("BUG1x BUG2")
    acts = runner.round(large)
    assert [a for a in acts if "new finding" in a] and all("BUG1" not in a for a in acts if "new finding" in a)
    assert not [a for a in acts if "filed as task" in a]  # the group already has max_open = 1 open
    assert len({n.rsplit("/", 1)[0] for n in files(world)}) == 2
    assert "-max_len=150000" in (ctl / "fuzzed").read_text()


def test_a_group_must_agree_and_must_not_orphan_findings(world, tmp_path, monkeypatch):
    ctl, cfg, runner, c, _ = setup(world, tmp_path, monkeypatch)
    (ctl / "crashes").write_text("BUG1")
    runner.round(c)  # findings under fuzz-findings/dec/
    target = c.target
    base = f'''build = ["sh", "-c", "true"]
target = "{target}"
paths = ["src/*"]
'''
    edit_repo(world.config_repo, {"tasks/demo/fuzz.toml": f'''
[[campaign]]
name = "dec"
group = "decoders"
{base}
[[campaign]]
name = "big"
group = "small"
{base}
[[campaign]]
name = "big2"
group = "small"
{base.replace('"src/*"', '"src/*", "tests/*"')}
'''})
    names = sorted(x.name for x in load_campaigns(cfg, cfg.fetch()))
    # dec: findings under its own name would be orphaned; big2: its paths differ from big's
    assert names == ["big"]
    # the reference is the campaign named after the group, wherever it is in the file: a
    # misconfigured tier added above it is the one skipped
    edit_repo(world.config_repo, {"tasks/demo/fuzz.toml": f'''
[[campaign]]
name = "small2"
group = "small"
{base.replace('"src/*"', '"src/*", "tests/*"')}
[[campaign]]
name = "small"
group = "small"
{base}
'''})
    assert [x.name for x in load_campaigns(cfg, cfg.fetch())] == ["small"]


def test_a_filing_that_lost_a_race_is_retriaged(world, tmp_path, monkeypatch):
    from afe_fleet.configrepo import WriteConflict
    ctl, cfg, runner, c, _ = setup(world, tmp_path, monkeypatch, max_open=1)
    (ctl / "crashes").write_text("BUG1")
    real = runner.config.write
    calls = []

    def racing(changes, msg, **kw):
        calls.append(kw.get("base"))
        if len(calls) == 1:
            raise WriteConflict("changed since base: x")
        return real(changes, msg, **kw)
    monkeypatch.setattr(runner.config, "write", racing)
    acts = runner.round(c)
    assert any("lost a race" in a for a in acts) and not files(world)
    assert calls[0]  # the round passed the tree it read as the base
    assert json.loads((runner.state_dir(c) / "state.json").read_text())["runs"] == 3000  # its fuzzing counted
    (ctl / "crashes").write_text("")  # nothing new fuzzed: the kept crash is filed
    acts = runner.round(c)
    assert any("new finding: disagree BUG1" in a for a in acts)
    assert not list((runner.state_dir(c) / "pending").iterdir())


def test_a_task_is_cancelled_only_once_its_gone_record_is_written(world, tmp_path, monkeypatch):
    from afe_fleet.configrepo import WriteConflict
    ctl, cfg, runner, c, cancelled = setup(world, tmp_path, monkeypatch, max_open=1)
    (ctl / "crashes").write_text("BUG1")
    runner.round(c)  # filed as a task
    (ctl / "crashes").write_text("")
    (ctl / "fixed").write_text("BUG1")
    real = runner.config.write
    lose = [True]

    def racing(changes, msg, **kw):
        if lose.pop() if lose else False:
            raise WriteConflict("changed since base: x")
        return real(changes, msg, **kw)
    monkeypatch.setattr(runner.config, "write", racing)
    acts = runner.round(c)
    assert any("lost a race" in a for a in acts) and cancelled == []  # no record, so no cancellation
    acts = runner.round(c)
    assert any("task cancelled" in a for a in acts) and len(cancelled) == 1
    (d,) = sorted({n.rsplit("/", 1)[0] for n in files(world)})
    assert finding(world, d)["state"] == "gone"


def test_write_with_a_base_refuses_to_overwrite(world, tmp_path):
    import pytest
    from afe_fleet.configrepo import WriteConflict
    cfg = ConfigRepo(str(world.config_repo), tmp_path / "w.git")
    base = cfg.fetch()
    edit_repo(world.config_repo, {"tasks/demo/x.txt": "theirs\n"})
    with pytest.raises(WriteConflict):
        cfg.write({"tasks/demo/x.txt": b"mine\n"}, "mine", base=base)
    cfg.write({"tasks/demo/y.txt": b"mine\n"}, "other path", base=base)  # untouched paths: fine


def test_a_task_closed_during_the_build_is_not_filed_again(world, tmp_path, monkeypatch):
    """The report PR merges and the task is closed while a round builds. The round read the
    config tree before the code, so it sees the task open and the crash as known: no regression
    is filed for a bug whose report has just landed."""
    ctl, _, runner, c, _ = setup(world, tmp_path, monkeypatch, extra='upstream_bugs = "docs/upstream-bugs"')
    (ctl / "crashes").write_text("BUG1")
    runner.round(c)
    (d,) = sorted({n.rsplit("/", 1)[0] for n in files(world)})
    h = d.rsplit("/", 1)[1]

    def commit(bare, path, text):
        seed = bare.with_name(bare.name + "-seed")
        return (f"git -C {seed} pull -q --rebase origin main && mkdir -p {(seed / path).parent} && "
                f"printf '{text}' > {seed / path} && git -C {seed} add -A && "
                f"git -C {seed} commit -q -m merged && git -C {seed} push -q origin HEAD:main")
    build = " && ".join([commit(world.code_repo, f"docs/upstream-bugs/{h}.md", "report"),
                         commit(world.config_repo, f"{d}/done.json", '{"at": 0}')])
    acts = runner.round(replace(c, build=["sh", "-c", build]))
    assert not any("new finding" in a for a in acts), acts
    # the next round sees both, and marks it an upstream bug
    acts = runner.round(c)
    assert any(f"{h}: an upstream bug" in a for a in acts) and not any("new finding" in a for a in acts)



def cmd_fuzz(world, monkeypatch, loaded=None, **opts):
    """`afe-fleet fuzz run` with a stub Runner: what it would run forever with, or its rounds."""
    import argparse

    from afe_fleet import cli, fuzz
    seen = {"rounds": []}

    class StubRunner:
        def __init__(self, *a, **kw):
            pass

        def run_forever(self, stop, only=None):
            seen["only"] = only

        def round(self, c):
            seen["rounds"].append(c.key)
            return []

    monkeypatch.setattr(fuzz, "Runner", StubRunner)
    monkeypatch.setattr(cli, "load", lambda source: loaded or world.loaded())
    args = argparse.Namespace(**{"action": "run", "source": "x", "campaign": None, "once": False, "import_dir": None,
                                 **opts})
    assert cli.cmd_fuzz(args) == 0
    return seen


def test_fuzz_run_without_campaign_runs_whatever_each_pass_finds(world, tmp_path, monkeypatch):
    import pytest
    setup(world, tmp_path, monkeypatch)
    assert cmd_fuzz(world, monkeypatch)["only"] is None  # so a campaign pushed later runs too
    # named: what the names matched at startup, so a bare name skips a later project's campaign
    assert cmd_fuzz(world, monkeypatch, campaign=["dec"])["only"] == {"demo/dec"}
    with pytest.raises(ValueError, match="no campaign named nope"):
        cmd_fuzz(world, monkeypatch, campaign=["nope"])


def test_fuzz_run_starts_before_there_is_any_campaign(world, tmp_path, monkeypatch):
    import pytest

    from afe_fleet.configrepo import ConfigRepo
    assert cmd_fuzz(world, monkeypatch)["only"] is None  # no fuzz.toml yet: waits for one
    with pytest.raises(ValueError, match="no campaigns"):
        cmd_fuzz(world, monkeypatch, once=True)  # but one round of nothing is a mistake
    # nor is there a config branch yet
    nobranch = replace(world.loaded(), config=ConfigRepo(str(world.config_repo), tmp_path / "nb.git", branch="nope"))
    assert cmd_fuzz(world, monkeypatch, loaded=nobranch)["only"] is None


def test_a_malformed_fuzz_toml_skips_only_its_project(world, tmp_path, monkeypatch):
    ctl, cfg, runner, c, _ = setup(world, tmp_path, monkeypatch)
    proj = git("show", "main:tasks/demo/project.toml", cwd=world.config_repo) + "\n"
    edit_repo(world.config_repo, {"tasks/other/project.toml": proj, "tasks/other/fuzz.toml": "[[campaign]\n"})
    assert [x.key for x in load_campaigns(cfg, cfg.fetch())] == ["demo/dec"]
    edit_repo(world.config_repo, {"tasks/other/project.toml": "repo = [\n",
                                  "tasks/other/fuzz.toml": "[[campaign]]\nname = \"x\"\n"})
    assert [x.key for x in load_campaigns(cfg, cfg.fetch())] == ["demo/dec"]
