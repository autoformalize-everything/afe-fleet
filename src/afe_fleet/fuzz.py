"""`afe-fleet fuzz run`: fuzz campaigns without a model, filing what they find as tasks.

Fuzzing is mechanical: build the target, run it for a while, shrink what crashed. Agents are for
what comes after, one finding at a time. A campaign is declared beside a project's project.toml,
in `tasks/<project>/fuzz.toml` (outside every task's directory, so it changes no task's spec):

    [[campaign]]
    name = "decompress"
    build = ["sh", "projects/bzip2/fuzz/build.sh"]          # in the code repo, in the project's image
    target = "projects/bzip2/fuzz/build/decompress_diff"     # a libFuzzer binary
    seeds = ["projects/bzip2/fuzz/corpus/seed"]               # read-only corpus dirs in the repo
    every = "30m"       # a round at most this often
    minutes = 10        # fuzzing time per round
    jobs = 8            # -fork, and the container's --cpus
    max_open = 3        # findings filed as tasks and not yet closed, at most
    priority = 70       # of the tasks it files (higher is claimed first)
    paths = ["projects/bzip2/oracle/Bzip2/Oracle/*", "projects/bzip2/tests/vectors/*"]
    fix = "Fix the oracle. Add input.bin to tests/vectors with libbz2's verdict."
    upstream_bugs = "projects/bzip2/docs/upstream-bugs"   # optional, see "Triage" below
    group = "decompress"  # optional, default the name: campaigns of one group share findings

Groups. Tiers of one harness (small inputs often, large ones rarely, with different flags) are
campaigns with the same target and the same `group`: each keeps its own corpus and schedule, but
they share one findings directory, `fuzz-findings/<group>/`, so a disagreement both find is filed
once, and `max_open` counts the group's open tasks (a soft limit across runners: tiers running
at the same time can each promote one, so it can be passed by one per concurrent tier). They
must agree on what decides a finding's
fate (target, build, paths, fix, upstream_bugs, max_open, priority): a campaign that differs from
its group's reference (the campaign named after the group, else the first) is skipped, with a
warning. So is one that joins a group under another name
while findings exist under its own: give an existing campaign `group = <its name>`.

A round, on a fresh worktree of the project's base branch in the project's image:

  1. Build the target (the project's `prepare` first).
  2. Recheck every open finding: run the target on its input. One that no longer fails is marked
     gone, and its task, if it has one, is cancelled ("fixed elsewhere").
  3. Fuzz for `minutes` with `jobs` processes on the campaign's corpus. The inputs run (from
     libFuzzer's last status line) and the seconds are logged, added to the campaign's totals in
     its state.json, and put on the `fuzz-campaign` event; `afe-fleet fuzz stats` prints them.
  4. Reproduce each crash, read its signature (below), and keep one input per new signature,
     minimized by libFuzzer.
  5. File: every new finding is committed to the config repo at once, as
     `tasks/<project>/fuzz-findings/<campaign>/<hash>/` with `input.bin` and `finding.json`. With
     no TASK.md it is a record, not a task. While fewer than `max_open` findings are open tasks,
     the oldest queued one gets a TASK.md and a task.toml and becomes one.

Triage. A filed task asks its agent to classify the input before fixing anything: a bug in what
the task may change (fix it); a bug that also needs the spec or proofs changed, or in the
harness itself (report the task broken, `spec_broken`, so that a person widens it instead of the
agent working around its `paths`); or a bug in the upstream code (do not bend the spec to it).
With `upstream_bugs` set, the task may add a report `<upstream_bugs>/<hash>.md` in the code repo.
Once such a report is on the base branch and the finding's task is closed, the finding's state
becomes `upstream_bug`: the same signature is never filed again, but the input is still rechecked
every round and the finding becomes `gone` when it stops failing (fixed upstream, or a quirk
toggle in the harness now steps around it).

Finding states: `queued` → `filed` → (`upstream_bug` →) `gone`.

What lasts: findings are in the config repo the moment they are found, so a restart, another
host or a full disk loses none; `max_open` only paces when they become tasks. The corpus lives
under `fleets/<fleet>/fuzz/<project>/<campaign>/corpus/` and grows across rounds and restarts;
`--import DIR` adds an existing corpus to it.

The signature of a failing run is, in order of preference: the harness's own line
`AFE-FUZZ: <text>` (a harness should print one before it aborts, naming the disagreement in
stable words), a sanitizer's `SUMMARY:` line, libFuzzer's error kind with the first stack frame
outside libFuzzer, or the last line of output; addresses and numbers are blanked so that one bug
has one signature.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import parse_duration
from .configrepo import TASKS_DIR, ConfigRepo, Tree, WriteConflict
from .events import NOWHERE, Events
from .gitutil import repo_url
from .repocache import SharedRepo

log = logging.getLogger(__name__)

FINDINGS = "fuzz-findings"
ARTIFACTS = ("crash-", "leak-", "timeout-")

DEFAULT_FIX = ("Find the cause and fix it, in the files this task allows. Add the input as a regression "
               "test where the project keeps them.")


@dataclass(frozen=True)
class Campaign:
    project: str  # the project's directory under tasks/, e.g. "bzip2"
    name: str
    target: str
    build: list[str]
    repo: str
    base: str = "master"
    image: str | None = None
    prepare: list[str] | None = None
    seeds: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    every: float = 1800
    minutes: float = 10
    jobs: int = 8
    max_open: int = 3
    paths: list[str] = field(default_factory=list)
    fix: str = DEFAULT_FIX
    priority: int = 70  # of the tasks it files: bugs before new work
    upstream_bugs: str | None = None  # directory in the code repo for upstream-bug reports
    group: str = ""  # campaigns of one group share findings (see "Groups"); "" is the name

    def upstream_report(self, h: str) -> str | None:
        return f"{self.upstream_bugs.rstrip('/')}/{h}.md" if self.upstream_bugs else None

    @property
    def key(self) -> str:
        return f"{self.project}/{self.name}"

    @property
    def findings_key(self) -> str:
        """The group's key: findings, their hashes and `max_open` are per group."""
        return f"{self.project}/{self.group or self.name}"

    @property
    def findings_dir(self) -> str:
        return f"{TASKS_DIR}/{self.project}/{FINDINGS}/{self.group or self.name}"


def load_campaigns(config: ConfigRepo, rev: str) -> list[Campaign]:
    """Every `[[campaign]]` of every `tasks/<project>/fuzz.toml` at `rev`."""
    out = []
    names = config.git("ls-tree", "-r", "--name-only", rev, f"{TASKS_DIR}/").splitlines()
    for path in names:
        if not path.endswith("/fuzz.toml"):
            continue
        project_dir = path[: -len("/fuzz.toml")]
        proj_raw = config.read_file(rev, f"{project_dir}/project.toml")
        if proj_raw is None:
            log.warning("%s: no project.toml beside it; skipped", path)
            continue
        try:  # one bad push must not stop the other projects' campaigns
            proj = tomllib.loads(proj_raw.decode())
            doc = tomllib.loads(config.read_file(rev, path).decode())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
            log.warning("%s: unreadable (%s); its campaigns skipped", path, e)
            continue
        for c in doc.get("campaign", []):
            try:
                out.append(Campaign(
                    project=project_dir[len(TASKS_DIR) + 1:], name=str(c["name"]), target=str(c["target"]),
                    build=list(c["build"]), repo=proj["repo"], base=proj.get("base", "master"),
                    image=proj.get("image"), prepare=proj.get("prepare"), seeds=list(c.get("seeds", [])),
                    flags=list(c.get("flags", [])), every=parse_duration(c.get("every", "30m")),
                    minutes=parse_duration(c.get("minutes", 10)) if isinstance(c.get("minutes"), str)
                    else float(c.get("minutes", 10)),
                    jobs=int(c.get("jobs", 8)), max_open=int(c.get("max_open", 3)),
                    paths=list(c.get("paths", [])), fix=str(c.get("fix", DEFAULT_FIX)),
                    priority=int(c.get("priority", 70)),
                    upstream_bugs=str(c["upstream_bugs"]) if c.get("upstream_bugs") else None,
                    group=str(c.get("group", ""))))
            except (KeyError, TypeError, ValueError) as e:
                log.warning("%s: bad campaign %s: %s", path, c.get("name", "?"), e)
    return _check_groups(config, rev, out)


# What the campaigns of one group must agree on: each reruns every finding of the group with its
# own target, and whichever files a queued finding decides its task's paths and instructions.
GROUP_SHARED = ("target", "build", "image", "prepare", "paths", "fix", "upstream_bugs", "max_open", "priority")


def _check_groups(config: ConfigRepo, rev: str, campaigns: list[Campaign]) -> list[Campaign]:
    """Drop, with a warning, a campaign that disagrees with its group's reference on GROUP_SHARED, or
    that names a group other than itself while findings exist under its own name: they would be
    orphaned (no longer rechecked, cancelled or counted) and their crashes filed again."""
    # the reference of a group: the campaign named after it (an existing one keeps running when
    # a misconfigured tier is added, wherever in the file), else the first
    first: dict[str, Campaign] = {c.findings_key: c for c in campaigns if c.name == (c.group or c.name)}
    out = []
    for c in campaigns:
        if c.group and c.group != c.name:
            own = f"{TASKS_DIR}/{c.project}/{FINDINGS}/{c.name}/"
            if config.git("ls-tree", "-r", "--name-only", rev, own).strip():
                # not "move them": a finding's hash is of its group, and its directory is its task id
                log.warning("campaign %s: group %r, but findings exist under %s; set group = %r to keep "
                            "them. Skipped", c.key, c.group, own, c.name)
                continue
        ref = first.setdefault(c.findings_key, c)
        diff = [k for k in GROUP_SHARED if getattr(c, k) != getattr(ref, k)]
        if diff:
            log.warning("campaign %s: group %s with %s, but its %s differ; skipped", c.key, c.findings_key,
                        ref.name, ", ".join(diff))
            continue
        out.append(c)
    return out


# -- signatures ---------------------------------------------------------------------------------

_NOISE = [(re.compile(r"0x[0-9a-fA-F]+"), "0x?"), (re.compile(r"==\d+=="), "==?=="),
          (re.compile(r"(?<![A-Za-z_])\d+(?![A-Za-z_])"), "N")]


def _clean(s: str) -> str:
    for rx, rep in _NOISE:
        s = rx.sub(rep, s)
    return " ".join(s.split())[:300]


def signature(output: str) -> str:
    """One stable line naming what went wrong (see the module's doc)."""
    lines = [ln.rstrip() for ln in output.splitlines()]
    for ln in lines:
        m = re.match(r"^\s*AFE-FUZZ:\s*(.+)$", ln)
        if m:
            return " ".join(m.group(1).split())[:300]  # the harness's own words, kept as written
    for ln in lines:
        if ln.startswith("SUMMARY: ") and "Sanitizer" in ln:
            return _clean(ln[len("SUMMARY: "):])
    for i, ln in enumerate(lines):
        m = re.search(r"ERROR: libFuzzer: ([\w -]+)", ln)
        if m:
            frame = next((f for f in lines[i + 1:] if re.match(r"\s*#\d+ ", f) and "fuzzer::" not in f
                          and "libFuzzer" not in f and "__sanitizer" not in f), "")
            where = re.search(r" in (\S+)", frame)
            return _clean(f"libFuzzer: {m.group(1).strip()}" + (f" in {where.group(1)}" if where else ""))
    rest = [ln for ln in lines if ln.strip()]
    return _clean(rest[-1]) if rest else "no output"


def finding_hash(campaign: Campaign, sig: str) -> str:
    return hashlib.sha256(f"{campaign.findings_key}\n{sig}".encode()).hexdigest()[:12]


# -- where commands run -------------------------------------------------------------------------

class Sandbox:
    """Runs commands in the campaign's image (docker, no network, `cpus` CPUs, as you), with
    the given directories mounted at their own paths; or here, without an image."""

    def __init__(self, image: str | None, workdir: Path, mounts: list[Path], cpus: int, home: Path):
        self.image, self.workdir, self.mounts, self.cpus, self.home = image, workdir, mounts, cpus, home

    def argv(self, cmd: list[str]) -> list[str]:
        if not self.image:
            return cmd
        args = ["docker", "run", "--rm", "--init", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--cpus", str(self.cpus),
                "-w", str(self.workdir), "-e", f"HOME={self.home}"]
        for m in self.mounts:
            args += ["-v", f"{m}:{m}"]
        return args + [self.image, *cmd]

    def run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
        env = None if self.image else {**os.environ, "HOME": str(self.home)}
        try:
            return subprocess.run(self.argv(cmd), cwd=self.workdir, capture_output=True, text=True,
                                  errors="replace", timeout=timeout, env=env)
        except subprocess.TimeoutExpired as e:
            out, err = (x.decode(errors="replace") if isinstance(x, bytes) else (x or "") for x in (e.stdout, e.stderr))
            return subprocess.CompletedProcess(cmd, 124, out, f"{err}\ntimed out after {timeout:.0f}s")


# -- the runner ---------------------------------------------------------------------------------

@dataclass
class Finding:
    hash: str
    path: str  # its directory in the config repo
    record: dict
    is_task: bool
    closed: bool


class Runner:
    """Rounds of every campaign in the config repo, each when it is due."""

    def __init__(self, config: ConfigRepo, home: Path, *, cancel: Callable[[str, str], object],
                 git_protocol: str = "ssh", clock: Callable[[], float] = time.time, events: Events = NOWHERE,
                 sandbox: Callable[..., Sandbox] = Sandbox, repo: Callable[[str], SharedRepo] | None = None):
        self.config, self.home, self.cancel = config, home, cancel
        self.git_protocol, self.clock, self.ev, self.make_sandbox = git_protocol, clock, events, sandbox
        self.repo = repo or (lambda url: SharedRepo(repo_url(url, git_protocol)))

    def state_dir(self, c: Campaign) -> Path:
        return self.home / c.project / c.name

    def _state(self, c: Campaign) -> dict:
        try:
            return json.loads((self.state_dir(c) / "state.json").read_text())
        except (OSError, ValueError):
            return {}

    def due(self, c: Campaign) -> bool:
        return self.clock() - float(self._state(c).get("last_round", 0)) >= c.every

    def run_forever(self, stop, only: set[str] | None = None) -> None:
        while not stop.is_set():
            try:
                tree_rev = self.config.fetch()
                campaigns = load_campaigns(self.config, tree_rev) if tree_rev else []
                for c in campaigns:
                    if (only is None or c.key in only or c.name in only) and self.due(c) and not stop.is_set():
                        self.round(c)
            except Exception:  # noqa: BLE001 - the loop must survive anything
                log.exception("fuzz round failed")
            stop.wait(60)

    def import_corpus(self, c: Campaign, src: Path) -> int:
        dst = self.state_dir(c) / "corpus"
        dst.mkdir(parents=True, exist_ok=True)
        n = 0
        for f in src.rglob("*"):
            if f.is_file():
                name = hashlib.sha1(f.read_bytes()).hexdigest()  # libFuzzer's own naming
                if not (dst / name).exists():
                    shutil.copyfile(f, dst / name)
                    n += 1
        return n

    # -- one round --------------------------------------------------------------------------

    def findings(self, tree: Tree, c: Campaign) -> list[Finding]:
        out = []
        prefix = c.findings_dir + "/"
        names = self.config.git("ls-tree", "-r", "--name-only", tree.rev, prefix).splitlines()
        for path in sorted({p[: p.rindex("/")] for p in names if p.endswith("/finding.json")}):
            raw = self.config.read_file(tree.rev, f"{path}/finding.json")
            try:
                record = json.loads(raw) if raw else {}
            except ValueError:
                record = {}
            task = path[len(TASKS_DIR) + 1:]
            out.append(Finding(path.rsplit("/", 1)[1], path, record, f"{path}/TASK.md" in names,
                               task in tree.closed))
        return out

    def round(self, c: Campaign) -> list[str]:
        acts: list[str] = []
        sd = self.state_dir(c)
        for d in ("corpus", "art", "inputs", "home", "pending"):
            (sd / d).mkdir(parents=True, exist_ok=True)
        with self.ev.span("fuzz-round", campaign=c.key) as end:
            # The config tree first, then the code: a task closed in the tree is then closed on
            # code at least this new, so a report merged with it is in the worktree. Read after
            # the code, a task closed during the build would look closed without its report, and
            # its crash would be filed again as a regression.
            tree = self.config.load(self.config.fetch())
            repo = self.repo(c.repo)
            repo.fetch()
            wt = repo.add(sd / "work", f"origin/{c.base}")
            try:
                acts = self._round(c, sd, wt.path, wt.git("rev-parse", "HEAD"), repo.path, tree)
            finally:
                repo.remove(wt)
                write_state(sd, {**self._state(c), "last_round": self.clock()})
            end["actions"] = len(acts)
        for a in acts:
            log.info("%s: %s", c.key, a)
        return acts

    def _count(self, c: Campaign, stats: tuple[int, int] | None, p: subprocess.CompletedProcess) -> None:
        """Add a round's fuzzing to the campaign's totals in state.json, and log both. Done right
        after fuzzing, so that a round that stops early (a lost filing race) is counted too."""
        if stats is None:
            log.warning("%s: no libFuzzer status line in the fuzzing output (exit %s); inputs not counted. "
                        "It ended:\n%s", c.key, p.returncode, _tail(p.stdout + p.stderr, 30))
            return
        runs, secs = stats
        state = self._state(c)
        state.update(last_runs=runs, last_seconds=secs, runs=int(state.get("runs", 0)) + runs,
                     fuzz_seconds=int(state.get("fuzz_seconds", 0)) + secs,
                     rounds_counted=int(state.get("rounds_counted", 0)) + 1)
        write_state(self.state_dir(c), state)
        log.info("%s: fuzzed %s inputs in %ss (%s/s); %s in all since counting began (%s/s)", c.key,
                 f"{runs:,}", secs, f"{rate(runs, secs):,}", f"{state['runs']:,}",
                 f"{rate(state['runs'], state['fuzz_seconds']):,}")

    def _round(self, c: Campaign, sd: Path, work: Path, sha: str, git_dir: Path, tree: Tree) -> list[str]:
        acts: list[str] = []
        box = self.make_sandbox(c.image, work, [work, git_dir, sd], c.jobs, sd / "home")
        target = str(work / c.target)
        with self.ev.span("fuzz-build") as end:
            for cmd in ([c.prepare] if c.prepare else []) + [c.build]:
                p = box.run(cmd, 3600)
                if p.returncode != 0:
                    end["error"] = "build failed"
                    log.error("%s: %s failed (%s):\n%s", c.key, cmd, p.returncode, (p.stdout + p.stderr)[-3000:])
                    return [f"build failed at {sha[:10]}; no round"]
        known = self.findings(tree, c)
        changes: dict[str, bytes | None] = {}

        # findings documented as upstream bugs on the base branch. Only once their task (if any)
        # is closed: rewriting finding.json changes an open task's spec, which would expire its
        # lease or send its PR back.
        for f in known:
            report = c.upstream_report(f.hash)  # a regression h-rN has its own: h.md is about h
            if (report and f.record.get("state") not in ("upstream_bug", "gone") and (f.closed or not f.is_task)
                    and (work / report).is_file()):
                f.record.update(state="upstream_bug", upstream_bug_at=_iso(self.clock()), upstream_bug_on=sha,
                                upstream_report=report)
                changes[f"{f.path}/finding.json"] = _json(f.record)
                acts.append(f"{f.hash}: an upstream bug, reported in {report}; not filed again")

        # recheck what is open, and what is an upstream bug (to notice when it stops failing)
        def live(f: Finding) -> bool:
            state = f.record.get("state")
            return state != "gone" and (not f.closed or state == "upstream_bug")

        to_cancel: list[Finding] = []  # after the write: a cancelled task always has its "gone" record
        with self.ev.span("fuzz-recheck", open=sum(1 for f in known if live(f))):
            for f in known:
                if not live(f):
                    continue
                raw = self.config.read_file(tree.rev, f"{f.path}/input.bin")
                if raw is None:
                    continue
                inp = sd / "inputs" / f"{f.hash}.bin"
                inp.write_bytes(raw)
                p = box.run([target, str(inp)], 300)
                if p.returncode != 0:
                    continue
                f.record.update(state="gone", gone_at=_iso(self.clock()), gone_on=sha)
                changes[f"{f.path}/finding.json"] = _json(f.record)
                acts.append(f"{f.hash}: no longer fails on {c.base} {sha[:10]}")
                if f.is_task and not f.closed:  # a closed one (an upstream bug's) has its record
                    to_cancel.append(f)

        # fuzz
        art = sd / "art"
        shutil.rmtree(art, ignore_errors=True)
        art.mkdir()
        seeds = [str(work / s) for s in c.seeds if (work / s).is_dir()]
        cmd = [target, f"-fork={c.jobs}", f"-max_total_time={int(c.minutes * 60)}", "-ignore_crashes=1",
               "-ignore_timeouts=1", "-ignore_ooms=1", f"-artifact_prefix={art}/", *c.flags,
               str(sd / "corpus"), *seeds]
        with self.ev.span("fuzz-campaign", jobs=c.jobs, minutes=c.minutes) as end:
            p = box.run(cmd, c.minutes * 60 + 600)
            end["exit"] = p.returncode
            stats = fuzz_stats(p.stdout + "\n" + p.stderr)
            if stats:
                end["runs"], end["seconds"] = stats
        self._count(c, stats, p)
        # and the crashes of a round whose filing lost a race (below), triaged again on this tree
        crashes = sorted(a for d in (art, sd / "pending") for a in d.iterdir() if a.name.startswith(ARTIFACTS))

        # triage
        seen = {f.hash: f for f in known}
        new: dict[str, dict] = {}
        with self.ev.span("fuzz-triage", artifacts=len(crashes)):
            for a in crashes:
                rep = box.run([target, str(a)], 300)
                if rep.returncode == 0:
                    continue  # does not reproduce on its own (flaky, or needed state)
                sig = signature(rep.stdout + "\n" + rep.stderr)
                h = finding_hash(c, sig)
                if h in new:
                    new[h]["count"] += 1
                    continue
                if h in seen:
                    f = seen[h]
                    if f.record.get("state") == "upstream_bug":
                        continue  # known and reported upstream: not ours to fix again
                    if f.record.get("state") == "gone" or f.closed:
                        # it was fixed, and fails again: a regression, filed anew
                        h = f"{h}-r{sum(1 for k in seen if k.startswith(h))}"
                        if h in seen:
                            continue
                    else:
                        continue
                inp, out = a.read_bytes(), rep.stdout + rep.stderr
                small = sd / "art" / f"min-{h}"
                m = box.run([target, "-minimize_crash=1", "-max_total_time=60", f"-exact_artifact_path={small}",
                             str(a)], 600)
                if m.returncode == 0 and small.exists() and len(small.read_bytes()) < len(inp):
                    again = box.run([target, str(small)], 300)
                    if again.returncode != 0 and signature(again.stdout + "\n" + again.stderr) == sig:
                        inp, out = small.read_bytes(), again.stdout + again.stderr
                new[h] = {"campaign": c.key, "signature": sig, "size": len(inp), "raw_size": a.stat().st_size,
                          "kind": a.name.split("-", 1)[0], "first_seen": _iso(self.clock()), "found_on": sha,
                          "count": 1, "output": _tail(out, 80), "state": "queued", "_input": inp}
        for h, rec in new.items():
            path = f"{c.findings_dir}/{h}"
            changes[f"{path}/input.bin"] = rec.pop("_input")
            changes[f"{path}/finding.json"] = _json(rec)
            known.append(Finding(h, path, rec, False, False))
            acts.append(f"{h}: new finding: {rec['signature']}")

        # promote queued findings to tasks while there is room
        open_tasks = sum(1 for f in known if f.is_task and not f.closed and f.record.get("state") != "gone")
        queued = sorted((f for f in known if not f.is_task and not f.closed and f.record.get("state") == "queued"),
                        key=lambda f: f.record.get("first_seen", ""))
        for f in queued[: max(0, c.max_open - open_tasks)]:
            f.record["state"] = "filed"
            f.record["filed_at"] = _iso(self.clock())
            changes[f"{f.path}/finding.json"] = _json(f.record)
            changes[f"{f.path}/TASK.md"] = task_md(c, f.hash, f.record).encode()
            changes[f"{f.path}/task.toml"] = task_toml(c, f.hash).encode()
            acts.append(f"{f.hash}: filed as task {f.path[len(TASKS_DIR) + 1:]}")
        if changes:
            msg = f"fuzz {c.key}: {len(new)} new finding(s), " \
                  f"{sum(1 for a in acts if 'filed as task' in a)} filed, {sum(1 for a in acts if 'no longer' in a)} gone"
            if n := sum(1 for a in acts if "an upstream bug" in a):
                msg += f", {n} upstream"
            with self.ev.span("fuzz-file") as end:
                try:
                    # base: never overwrite what another writer (a tier of the same group, another
                    # runner) changed since this round read the tree
                    self.config.write(changes, msg, base=tree.rev)
                except WriteConflict as e:
                    end["conflict"] = str(e)
                    for a in crashes:
                        if a.parent == art:
                            shutil.copyfile(a, sd / "pending" / a.name)
                    return acts + [f"filing lost a race ({e}); nothing written, the crashes are triaged "
                                   "again next round"]
        for a in (sd / "pending").iterdir():
            a.unlink()
        for f in to_cancel:
            try:
                self.cancel(f.path[len(TASKS_DIR) + 1:], f"fuzz: no longer fails on {c.base} {sha[:10]}")
                acts.append(f"{f.hash}: task cancelled")
            except ValueError as e:  # e.g. approved and merging: leave it be
                acts.append(f"{f.hash}: task left open ({e})")
        state = self._state(c)
        state.update(last_sha=sha, last_artifacts=len(crashes), corpus=sum(1 for _ in (sd / "corpus").iterdir()))
        write_state(sd, state)
        return acts


# libFuzzer's status line in -fork mode, printed as each job is merged: the inputs run by every
# job merged so far, and the seconds since it started. "#12054190: cov: 3 ft: 10 corp: 8
# exec/s: 852226 oom/timeout/crash: 0/0/0 time: 8s job: 4 dft_time: 0"
_FORK_STATUS = re.compile(r"^#(\d+): cov: .*\btime: (\d+)s\b", re.MULTILINE)


def fuzz_stats(output: str) -> tuple[int, int] | None:
    """(inputs run, seconds) from a -fork run's output: its last status line. Jobs still running
    when it stopped are not in it, so this is a slight undercount; None without a status line."""
    last = None
    for last in _FORK_STATUS.finditer(output):
        pass
    return (int(last[1]), int(last[2])) if last else None


def rate(runs: int, secs: int) -> int:
    return runs // secs if secs else 0


def write_state(sd: Path, state: dict) -> None:
    """Replace a campaign's state.json at once, so that a reader without the runner's lock
    (`afe-fleet fuzz stats`), or a restart after a kill, never sees it half written."""
    tmp = sd / "state.json.tmp"
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, sd / "state.json")


def read_stats(home: Path) -> list[dict]:
    """The state of every campaign under a runner's home, with its counts (see `Runner._count`),
    each with its key as "campaign". Projects are one directory deep under tasks/, so a state
    is at <home>/<project>/<campaign>/state.json."""
    out = []
    for f in sorted(home.glob("*/*/state.json")):
        try:
            st = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        out.append({**st, "campaign": f"{f.parent.parent.name}/{f.parent.name}"})
    return out


def task_md(c: Campaign, h: str, rec: dict) -> str:
    report = c.upstream_report(h)
    upstream = (f"""Write a report to `{report}`: the minimal reproducer (this input, or a smaller one),
   what the upstream code does with it and where (`file.c:LINE`), what the format's normative
   rule says instead, and why this is upstream's fault. If the differential harness must get
   past it to keep fuzzing, add a quirk toggle for it where the project keeps them (with its
   entry in the project's deviation ledger, if it has one) instead of changing the normative
   spec. Once the report is on `{c.base}`, the fuzz runner files this signature no more, and
   keeps rechecking the input to notice when it stops failing.""" if report else
                """Do not bend the spec or the oracle to match upstream. Report `spec_broken` with
   `spec_issue.kind = "upstream_bug"`, the reproducer and the upstream `file.c:LINE` as the
   evidence, so that a person decides how the project records it.""")
    return f"""# Fuzz finding `{h}`: {rec['signature']}

The `{c.name}` fuzz campaign found an input that makes `{c.target}` fail: `input.bin` in this
task's directory ({rec['size']} bytes, minimized), first on `{c.base}` at {rec['found_on'][:10]}.

Reproduce: build with `{' '.join(c.build)}`, then run `{c.target} <this task's directory>/input.bin`.
It printed:

```text
{rec['output']}
```

## First, classify it

Before changing anything, find out whose fault the failure is, and say which in the summary,
with the evidence (the upstream `file.c:LINE`, the spec clause, the oracle line):

1. **A bug in what this task may change** (`oracle_bug`). {c.fix}
2. **The spec (or the proofs) are wrong too** (`spec_and_oracle_bug`): fixing it properly needs
   files outside this task's `paths`. Do not work around the `paths`. Report
   `"outcome": "spec_broken"` with `spec_issue.kind = "spec_mismatch"`, listing in
   `suggested_fix` every spec and proof file that must change and how. A person widens the task.
3. **Upstream is wrong** (`upstream_c_bug`): the upstream C code violates the format's normative
   rule. Never change the normative spec to match it; whether the oracle follows upstream is up
   to the project (above). {upstream}
4. **The harness is wrong** (`harness_bug`): the fuzz harness compares the wrong things, or
   mishandles the input. If its files are outside this task's `paths`, report `spec_broken` with
   `spec_issue.kind = "paths_too_narrow"`, naming the harness file and the fix.

## Done when

- `{c.target} input.bin` exits 0 on your branch, and the project's checks pass; or, for an
  upstream bug, the report above is written (and the input passes if you added a quirk toggle);
  or you reported `spec_broken`.

The fuzz runner reruns this input on `{c.base}` after every round and cancels this task if the
input stops failing there (fixed by another change).
"""


def task_toml(c: Campaign, h: str = "") -> str:
    report = c.upstream_report(h) if h else None
    paths = ", ".join(json.dumps(p) for p in [*c.paths, *([report] if report and report not in c.paths else [])])
    return f"# Filed by the fuzz runner (campaign {c.key}).\npriority = {c.priority}\npaths = [{paths}]\n"


def _json(d: dict) -> bytes:
    return json.dumps(d, indent=2, sort_keys=True).encode() + b"\n"


def _tail(text: str, n: int) -> str:
    lines = text.rstrip().splitlines()
    return "\n".join(lines[-n:])


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
