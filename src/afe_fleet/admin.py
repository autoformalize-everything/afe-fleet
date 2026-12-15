"""The admin: a stateless, level-triggered reconciler.

Each sweep derives what to do from what it observes, so a crash anywhere is repaired by the
next sweep, and every write is a compare-and-swap. The only in-memory state is observation
timers (lease TTL, CI timeout); losing them on restart only delays an action.

GitHub mode (docs/DESIGN.md section 6):
  * lease unchanged for TTL across our own polls → expire
  * lease or PR written against an older task definition → expire / rework
  * need = merge → merge when the PR head is the reviewed SHA and CI is green, then accept;
    red CI, conflict, moved head or closed PR → rework
  * need = done / cancelled → write tasks/<task>/done.json or cancelled.json, archive, delete the lock
    branch after the grace period
  * lock branch for a task removed from the tree → cancel (fences the holder), archive, delete
  * lock branch for a task with a done/cancelled record but an open status → delete (a claim
    from a stale config)
  * `cancel` (command) → cancel, record, optionally remove the task from the tree
  * write-request issues in the lock repo → grant write access (access.py)
  * a task a worker reported `spec_broken` → nothing to write: workers do not claim it until its
    definition changes (coord.blocked_on_spec); announced once per admin process, listed in
    STATUS.md
Server mode: the server owns TTL and task-definition changes; the admin syncs the task tree,
merges, and accepts / reworks through the admin endpoints.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field

from .access import AccessRequests
from .config import Loaded
from .configrepo import ConfigRepo, TaskDef, Tree, record_path
from .coord import AdminCoord, AdminView, GitAdmin, ServerAdmin, blocked_on_spec, out_of_failures
from .events import NOWHERE
from .forge import Forge, ForgeError, pr_key
from .gitutil import github_slug
from .model import TERMINAL, Accept, Cancel, Expire, Need, Rework
from .status import now_iso

log = logging.getLogger(__name__)


@dataclass
class Timers:
    lease: dict[str, tuple[object, float]] = field(default_factory=dict)  # task -> (rev, first seen)
    ci: dict[str, tuple[str, float]] = field(default_factory=dict)  # task -> (head sha, first pending)
    blocked: set[tuple] = field(default_factory=set)  # (task, epoch, spec) already announced
    held: set[tuple] = field(default_factory=set)  # (task, head sha) announced as left to a person
    last_sweep: float | None = None


class Admin:
    def __init__(self, loaded: Loaded, coord: AdminCoord, forge: Forge, *, clock=time.monotonic,
                 wall=time.time):
        self.loaded = loaded
        self.fleet = loaded.fleet
        self.config: ConfigRepo = loaded.config
        self.coord = coord
        self.forge = forge
        self.clock = clock
        self.wall = wall
        self.t = Timers()
        self.stop = threading.Event()
        self.ev = NOWHERE  # the admin's event log (events.py)
        self.access = None
        slug = github_slug(self.fleet.lock_repo or "")
        if isinstance(coord, GitAdmin) and slug and self.fleet.access_mode != "off":
            self.access = AccessRequests(forge, slug, self.fleet.access_mode, self.fleet.access_deny)

    def run_forever(self) -> None:
        while not self.stop.is_set():
            with self.ev.span("sweep") as end:
                try:
                    acts = self.sweep()
                    end["actions"] = len(acts)
                    for a in acts:
                        self.ev.instant("action", task=a.split(":", 1)[0], text=a)
                except Exception:  # noqa: BLE001 - the loop must survive anything
                    log.exception("sweep failed")
                    end["error"] = "sweep failed"
            self.stop.wait(self.fleet.poll)

    # -- the sweep -----------------------------------------------------------------------------

    def sweep(self) -> list[str]:
        """One reconciliation pass. Returns a log of the actions taken."""
        acts: list[str] = []
        rev = self.config.fetch()
        tree = self.config.load(rev)
        now = self.clock()
        if self.t.last_sweep is not None and now - self.t.last_sweep > self.fleet.heartbeat:
            log.info("polling gap of %.0fs: restarting lease timers", now - self.t.last_sweep)
            self.t.lease.clear()
        if isinstance(self.coord, ServerAdmin):
            self.coord.sync_tasks(tree)
        views = self.coord.snapshot()
        self.t.last_sweep = self.clock()
        if isinstance(self.coord, GitAdmin) and views and not tree.tasks:
            log.error("the task tree is empty but %d lock branches exist; refusing to act", len(views))
            return acts
        self._pr_info = self._pr_states(views)
        for task, v in sorted(views.items()):
            try:
                acts += self._task(tree, v)
            except ForgeError as e:
                log.warning("%s: forge error: %s", task, e)
        for task in list(self.t.lease):
            if task not in views:
                self.t.lease.pop(task, None)
        acts += self._blocked(tree, views)
        self._open_prs = {}
        for task, v in sorted(views.items()):
            try:
                acts += self._superseded(v)
            except ForgeError as e:
                log.warning("%s: forge error: %s", task, e)
        if self.access:
            try:
                acts += self.access.sweep()
            except ForgeError as e:
                log.warning("access requests: %s", e)
        for a in acts:
            log.info("%s", a)
        return acts

    def _pr_states(self, views) -> dict:
        """The state of every PR in review or awaiting merge, in one request per repository;
        empty if that fails (each PR is then asked for on its own)."""
        prs = [v.status.core.pr for v in views.values()
               if v.status.core.need in (Need.REVIEW, Need.MERGE) and isinstance(v.status.core.pr, dict)
               and v.status.core.pr.get("repo") and v.status.core.pr.get("number")]
        if not prs:
            return {}
        try:
            return self.forge.pr_states(prs)
        except (ForgeError, ValueError, KeyError) as e:
            log.warning("PR states in one request: %s; asking for each", e)
            return {}

    def _write(self, v: AdminView, ev, last: dict) -> bool:
        ok = self.coord.write(v, ev, {**last, "by": "admin"})
        if not ok:
            log.info("%s: %s lost a race; next sweep re-reads", v.task, type(ev).__name__)
        return ok

    def _task(self, tree: Tree, v: AdminView) -> list[str]:
        st, task, core = v.status, v.task, v.status.core
        git = isinstance(self.coord, GitAdmin)
        td = tree.tasks.get(task)

        if git:
            if td is None:
                return self._removed(v)
            if task in tree.closed and core.need not in TERMINAL:
                # a claim from a stale config recreated the branch of a closed task
                return [f"{task}: closed task re-claimed from a stale config; deleted"] if self.coord.delete(v) else []

        # -- leases ----------------------------------------------------------------------------
        if core.lease is not None:
            if git and td is not None and (st.lease or {}).get("spec") not in (None, td.spec):
                if self._write(v, Expire(core.epoch), {"outcome": "expired", "reason": "spec-changed"}):
                    return [f"{task}: task definition changed; expired lease of {core.lease}"]
                return []
            if git:
                seen = self.t.lease.get(task)
                if seen is None or seen[0] != v.rev:
                    self.t.lease[task] = (v.rev, self.clock())
                elif self.clock() - seen[1] >= self.fleet.ttl:
                    if self._write(v, Expire(core.epoch), {"outcome": "expired", "reason": "no heartbeat",
                                                           "worker": core.lease}):
                        self.t.lease.pop(task, None)
                        return [f"{task}: no heartbeat for {self.fleet.ttl:.0f}s; expired {core.lease}"]
            return []
        self.t.lease.pop(task, None)

        # -- PRs -------------------------------------------------------------------------------
        pr = core.pr if isinstance(core.pr, dict) else None
        if core.need in (Need.REVIEW, Need.MERGE) and pr:
            if git and td is not None and pr.get("spec") not in (None, td.spec):
                if self._write(v, Rework(), {"outcome": "rework", "reason": "spec-changed"}):
                    return [f"{task}: task definition changed after the PR; rework"]
                return []
            return self._pr(v, pr, td)

        # -- done / cancelled --------------------------------------------------------------------
        if core.need in TERMINAL and git:
            return self._retire(tree, v)
        return []

    def _blocked(self, tree: Tree, views: dict[str, AdminView]) -> list[str]:
        """Announce, once, each task held because a worker found its definition broken. The
        hold itself needs no write (coord.blocked_on_spec): it lasts until the task is edited."""
        acts = []
        held = set()
        for task, v in sorted(views.items()):
            td = tree.tasks.get(task)
            issue = blocked_on_spec(td, v.status) if td is not None and task not in tree.closed else None
            if issue is None:
                continue
            key = (task, (v.status.last or {}).get("epoch"), td.spec if td else None)
            held.add(key)
            if key in self.t.blocked:
                continue
            acts.append(f"{task}: held, its definition is broken ({issue.get('kind', '?')}): "
                        f"{issue.get('suggested_fix', '')[:200]}; edit the task to release it")
        self.t.blocked = held  # only what is held now: a task released and held again is announced again
        return acts

    def _removed(self, v: AdminView) -> list[str]:
        """The task is gone from the tree: cancel it (fencing any holder), archive, delete."""
        acts = []
        if v.status.core.need not in TERMINAL:
            if not self._write(v, Cancel(), {"outcome": "cancelled", "reason": "task removed from the tree"}):
                return []
            acts.append(f"{v.task}: removed from the tree; cancelled")
            v = self.coord.snapshot().get(v.task) or v
        self.coord.lock.archive(v.task, v.rev)
        if self.coord.delete(v):
            acts.append(f"{v.task}: archived and deleted lock branch")
        return acts

    def cancel(self, task: str, *, reason: str = "cancelled by the admin", remove: bool = False) -> list[str]:
        """Withdraw a task: cancel it (the holder's next heartbeat fails), record it as cancelled,
        and optionally remove it from the tree. Idempotent."""
        from .status import Status
        acts = []
        views = self.coord.snapshot()
        v = views.get(task)
        if v is None and isinstance(self.coord, GitAdmin):
            v = AdminView(task, None, Status.initial(task))
        if v is None:
            raise ValueError(f"no such task: {task}")
        if v.status.core.need is Need.MERGE:
            raise ValueError(f"{task} is approved and waiting to merge; close its PR (rework) first")
        if v.status.core.need not in TERMINAL:
            if not self._write(v, Cancel(), {"outcome": "cancelled", "reason": reason}):
                raise ValueError(f"{task}: lost a race; try again")
            acts.append(f"{task}: cancelled")
            v = self.coord.snapshot()[task]
        if isinstance(self.coord, GitAdmin):
            self.config.write_done(task, {"task": task, "status": v.status.to_json(), "lock_tip": v.rev,
                                          "at": self.wall(), "reason": reason},
                                   cancelled=v.status.core.need is Need.CANCELLED, remove_task=remove)
            acts.append(f"{task}: recorded{' and removed from the tree' if remove else ''}")
        elif remove:
            acts.append(f"{task}: remove tasks/{task}/ from the config repo yourself (server mode)")
        return acts

    def _superseded(self, v: AdminView) -> list[str]:
        """Close this task's open PRs older than the one its status names. Only older ones: a
        newer PR may belong to a worker whose report has not landed yet."""
        pr = v.status.core.pr
        if not isinstance(pr, dict) or not pr.get("number") or not pr.get("repo"):
            return []
        repo = pr["repo"]
        if repo not in self._open_prs:
            self._open_prs[repo] = self.forge.open_prs(repo, "task/")
        acts = []
        for other in self._open_prs[repo]:
            if other["branch"].startswith(f"task/{v.task}/") and other["number"] < pr["number"]:
                self.forge.close(other, f"Superseded by {pr.get('url') or '#' + str(pr['number'])}.")
                acts.append(f"{v.task}: closed superseded PR #{other['number']}")
        return acts

    def _pr(self, v: AdminView, pr: dict, td: TaskDef | None = None) -> list[str]:
        task, core = v.task, v.status.core
        info = getattr(self, "_pr_info", {}).pop(pr_key(pr), None) or self.forge.pr_state(pr)
        if info["state"] == "merged":
            if self._write(v, Accept(), {"outcome": "accepted", "merged_sha": info.get("merge_sha")}):
                return [f"{task}: PR merged; accepted"]
            return []
        if info["state"] == "closed":
            if self._write(v, Rework(), {"outcome": "rework", "reason": "PR closed"}):
                return [f"{task}: PR closed without merging; rework"]
            return []
        if core.need is not Need.MERGE:
            return []
        reviewed = (v.status.last or {}).get("reviewed_sha")
        if reviewed and info["head_sha"] != reviewed:
            if self._write(v, Rework(), {"outcome": "rework", "reason": "PR head moved after approval",
                                         "approved_sha": reviewed}):
                return [f"{task}: head moved after approval; rework"]
            return []
        if info["checks"] == "failure" or info.get("mergeable") is False:
            reason = "CI failed" if info["checks"] == "failure" else "merge conflict"
            if self._write(v, Rework(), {"outcome": "rework", "reason": reason, "approved_sha": reviewed}):
                return [f"{task}: {reason}; rework"]
            return []
        if info["checks"] in ("pending", "none") or info.get("mergeable") is None:
            first = self.t.ci.get(task)
            if first is None or first[0] != info["head_sha"]:
                self.t.ci[task] = (info["head_sha"], self.clock())
            elif self.clock() - first[1] > self.fleet.ci_timeout:
                if self._write(v, Rework(), {"outcome": "rework", "reason": "CI timed out",
                                             "approved_sha": reviewed}):
                    self.t.ci.pop(task, None)
                    return [f"{task}: CI timed out; rework"]
            if info["checks"] == "pending" or info.get("mergeable") is None:
                return []
        self.t.ci.pop(task, None)
        if td is not None and td.meta.get("merge") == "human":
            # approved and green, but a person merges it; the merge is picked up above
            if (task, info["head_sha"]) in self.t.held:
                return []
            self.t.held.add((task, info["head_sha"]))
            self.forge.comment(pr, "Approved, and the checks pass. This task's `merge = \"human\"`: "
                                   "the fleet will not merge it; a person reviews and merges it.")
            return [f"{task}: approved; left for a person to merge"]
        if self.forge.merge(pr, info["head_sha"]):
            if self._write(v, Accept(), {"outcome": "accepted", "merged_sha": info["head_sha"]}):
                return [f"{task}: merged and accepted"]
            return [f"{task}: merged; accept will be retried"]
        return []

    def _delete_pr_branches(self, v: AdminView) -> list[str]:
        """Delete the head branches of this task's merged or closed PRs in the code repository.
        Nothing is lost: GitHub keeps each PR's head reachable as refs/pull/<n>/head. Open PRs,
        branches without a PR, and branches in forks are left alone. Idempotent."""
        pr = v.status.core.pr
        if not isinstance(pr, dict) or not pr.get("repo"):
            return []
        acts = []
        for other in self.forge.closed_prs(pr["repo"], f"task/{v.task}/"):
            if other.get("head_repo") not in (None, pr["repo"]):
                continue
            if self.forge.delete_branch(pr["repo"], other["branch"]):
                acts.append(f"{v.task}: deleted branch {other['branch']} of "
                            f"{'merged' if other.get('merged') else 'closed'} PR #{other['number']}")
        return acts

    def _retire(self, tree: Tree, v: AdminView) -> list[str]:
        task = v.task
        lock = self.coord.lock
        cancelled = v.status.core.need is Need.CANCELLED
        d = "cancelled" if cancelled else "done"
        try:
            branch_acts = self._delete_pr_branches(v)
        except ForgeError as e:
            log.warning("%s: deleting PR branches: %s", task, e)
            branch_acts = []
        if task not in (tree.cancelled if cancelled else tree.done):
            self.config.write_done(task, {"task": task, "status": v.status.to_json(), "lock_tip": v.rev,
                                          "at": self.wall()}, cancelled=cancelled)
            lock.archive(task, v.rev)
            return branch_acts + [f"{task}: {d}; wrote {record_path(task, d)} and archived"]
        raw = self.config.read_record(tree.rev, task, d)
        try:
            at = float(json.loads(raw)["at"])
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            at = 0.0
        if self.wall() - at >= self.fleet.done_grace:
            lock.archive(task, v.rev)
            if self.coord.delete(v):
                return branch_acts + [f"{task}: grace period over; deleted lock branch"]
        return branch_acts

    # -- STATUS.md -----------------------------------------------------------------------------

    def status_md(self) -> str:
        tree = self.config.load(self.config.fetch())
        views = self.coord.snapshot()
        rows = ["| task | need | lease | PR | strikes |", "|---|---|---|---|---|"]
        for tid in sorted(tree.tasks):
            if tid in tree.closed:
                need, lease, pr, strikes = "done" if tid in tree.done else "cancelled", "", "", ""
            elif tid in views:
                st = views[tid].status
                need, lease = st.core.need.value, st.core.lease or ""
                pr = (st.core.pr or {}).get("url", "") if isinstance(st.core.pr, dict) else ""
                strikes = str(st.core.strikes)
                cap = out_of_failures(tree.tasks[tid], st)
                if cap is not None:
                    need, strikes = "stopped", f"{st.core.strikes} (max {cap})"
            else:
                need, lease, pr, strikes = "unclaimed", "", "", "0"
            rows.append(f"| `{tid}` | {need} | {lease} | {pr} | {strikes} |")
        held = []
        for tid in sorted(tree.tasks):
            if tid in tree.closed or tid not in views:
                continue
            issue = blocked_on_spec(tree.tasks[tid], views[tid].status)
            if issue is not None:
                # a worker's text, often check output: fenced, so no line of it is markdown
                held += [f"### `{tid}`: {issue.get('kind', '?')}", "",
                         "Evidence:", "", *_fenced(str(issue.get("evidence", ""))), "",
                         "Suggested fix:", "", *_fenced(str(issue.get("suggested_fix", ""))), ""]
        if held:
            rows += ["", "## Held: the task's definition is broken", "",
                     "Workers do not claim these until the task (its directory or project.toml) is edited.", "",
                     *held]
        return f"# Task status\n\nGenerated by afe-fleet admin at {now_iso()}.\n\n" + "\n".join(rows).rstrip() + "\n"


def _fenced(text: str) -> list[str]:
    """`text` as a fenced block, with a fence longer than any run of backticks in it."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return [fence, *text.splitlines(), fence]
