"""The coordination interface the worker and admin use, with its two backends.

* `GitCoord`: GitHub mode. Lock branches in the lock repo (`lockrepo.py`), tasks and done
  records in the config repo (`configrepo.py`). Task selection happens on the worker.
* `ServerCoord`: server mode. A client for `server.py`; selection happens on the server, and
  a claim returns a task token that is the only way to update the task.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import random
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from .configrepo import ConfigRepo, TaskDef, Tree
from .lockrepo import LockRepo, Result, Snap, Unreachable
from .model import (Accept, Cancel, Claim, Expire, Heartbeat, Need, Outcome, Report, Review, Rework,
                    Verdict, claimable)
from .status import Status

log = logging.getLogger(__name__)


@dataclass
class Lease:
    task: str
    epoch: int
    worker: str
    kind: str  # "work" | "review"
    status: Status
    spec_rev: str | None = None
    handle: Any = None  # GitCoord: the Snap of our latest commit; ServerCoord: the task token
    extra: dict = field(default_factory=dict)
    # The heartbeat thread and the attempt both write: serialize them, or a heartbeat landing
    # between the report's read and its push would make the report look like a lost lease.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    closed: bool = False  # a final update (report / review) landed; heartbeats become no-ops


@dataclass(frozen=True)
class Want:
    """What a worker is willing to claim."""

    worker: str
    gh_user: str | None = None
    kinds: tuple[str, ...] = ("review", "work")
    filters: tuple[str, ...] = ()  # glob patterns on task ids; empty = everything
    allow_self_review: bool = False
    # Open PRs are a burden on reviewers: with a limit, no new work is started while this many of
    # the worker's own PRs (authored under any of `authors`: its slots) await review or merging.
    # Reviews and work on an existing PR are still claimed.
    max_open_prs: int | None = None
    authors: tuple[str, ...] = ()
    # How capable the worker's model is ([worker] level): a task with `min_level` above it is not
    # claimed. Tasks never name the model that may claim them, only the level it needs. None: the
    # worker declares no level and claims at any.
    level: int | None = None

    def at_pr_limit(self, statuses) -> bool:
        if self.max_open_prs is None:
            return False
        mine = set(self.authors) or {self.worker}
        n = sum(1 for st in statuses if st.core.need in (Need.REVIEW, Need.MERGE) and st.core.author in mine)
        return n >= self.max_open_prs


def _cooling(st: Status, now: float) -> bool:
    """Advisory backoff after failures: min(5 min * 2^strikes, 6 h) since the last strike. Other
    outcomes do not restart it: a review asking for changes is not a failure. (A status written
    before `failed_at` existed counts from its last outcome, if that was the failure.)"""
    if not st.core.strikes:
        return False
    when = st.failed_at
    if when is None and st.last and st.last.get("outcome") in ("failure", "expired"):
        when = st.last.get("at")
    if not when:
        return False
    try:
        at = datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return False
    return now - at < min(300 * 2 ** st.core.strikes, 6 * 3600)


SPEC_ISSUE_KINDS = ("contradictory_check", "paths_too_narrow", "spec_mismatch", "upstream_bug")


def spec_issue(result: dict | None) -> dict | None:
    """The agent's `spec_issue` from a `spec_broken` result, normalized, or None when the result
    is not one or the issue is not well formed (a kind from SPEC_ISSUE_KINDS, non-empty
    `evidence` and `suggested_fix`). Only a well-formed issue quarantines a task: a bare claim
    that the task is broken is an ordinary failure."""
    if not isinstance(result, dict) or result.get("outcome") != "spec_broken":
        return None
    issue = result.get("spec_issue")
    if not isinstance(issue, dict) or issue.get("kind") not in SPEC_ISSUE_KINDS:
        return None
    out = {"kind": issue["kind"]}
    for k in ("evidence", "suggested_fix"):
        v = issue.get(k)
        if not isinstance(v, str) or not v.strip():
            return None
        out[k] = v.strip()[:2000]  # status.json stays small (docs/DESIGN.md section 3)
    return out


def blocked_on_spec(td: TaskDef, st: Status) -> dict | None:
    """The `spec_issue` that quarantines this task, or None. A worker reported the task's own
    definition (TASK.md, task.toml, checks, paths) broken, and the definition has not changed
    since: another attempt would fail the same way. Editing the task changes its `spec` hash,
    which lifts the quarantine; nothing has to be written for that."""
    last = st.last or {}
    debug = last.get("debug")
    if st.core.need is Need.WORK and isinstance(debug, dict) and debug.get("kind") == "spec_broken" \
            and last.get("spec") == td.spec:
        return debug.get("spec_issue") or {}
    return None


def out_of_failures(td: TaskDef, st: Status) -> int | None:
    """The task's `max_failures` when its work has failed that many times and its definition has
    not changed since the last attempt, else None. A failed attempt is a strike: a failure report
    or an expired lease, not a review asking for changes. `max_failures` comes from task.toml,
    else project.toml; without it a task is retried for ever, with backoff. Editing the task
    lifts the stop, as for a broken task (blocked_on_spec); its strikes are not reset, so the next
    failure stops it again."""
    cap = td.meta.get("max_failures", td.project.get("max_failures"))
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        return None
    if st.core.need is not Need.WORK or st.core.strikes < cap:
        return None
    if (st.last or {}).get("spec") not in (None, td.spec):
        return None
    return cap


def matches_filters(task_id: str, filters: tuple[str, ...] | list[str]) -> bool:
    """Whether a worker with these filters takes `task_id`. A filter is a glob on task ids; one
    starting with `!` excludes the ids it matches. With no including filter every id is included."""
    inc = [f for f in filters if not f.startswith("!")]
    exc = [f[1:] for f in filters if f.startswith("!")]
    if inc and not any(fnmatch.fnmatchcase(task_id, f) for f in inc):
        return False
    return not any(fnmatch.fnmatchcase(task_id, f) for f in exc)


def min_level(td: TaskDef) -> int:
    """The model level a task needs: `min_level` in task.toml, else in project.toml, else 0."""
    v = td.meta.get("min_level", td.project.get("min_level", 0))
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def eligible(td: TaskDef, st: Status, want: Want, done: set[str], now: float | None = None,
             closed: set[str] | None = None, new_work: bool = True) -> str | None:
    """The kind of claim `want` could make on this task, or None. `done` satisfies dependencies;
    `closed` (done or cancelled) can never be claimed; without `new_work` (the worker is at its
    open-PR limit) only reviews and work on an existing PR are."""
    if td.id in (closed if closed is not None else done) or st.core.lease is not None:
        return None
    if not matches_filters(td.id, want.filters):
        return None
    if want.level is not None and want.level < min_level(td):
        return None
    kind = {Need.WORK: "work", Need.REVIEW: "review"}.get(st.core.need)
    if kind is None or kind not in want.kinds or kind not in td.kinds:
        return None
    if not claimable(st.core, want.worker):
        return None
    if kind == "work" and st.core.pr is None and not new_work:
        return None
    if kind == "review" and not want.allow_self_review and want.gh_user:
        if isinstance(st.core.pr, dict) and st.core.pr.get("gh_user") == want.gh_user:
            return None
    if any(d not in done for d in td.deps):
        return None
    if kind == "work" and (blocked_on_spec(td, st) is not None or out_of_failures(td, st) is not None):
        return None
    # The task's definition changed since its last attempt (someone fixed it): no backoff.
    redefined = (st.last or {}).get("spec") not in (None, td.spec)
    if not redefined and _cooling(st, now if now is not None else time.time()):
        return None
    return kind


def rank(kind: str, st: Status, td: TaskDef) -> tuple:
    """Lower sorts first: review, then continuing work (has a PR), then new work."""
    order = 0 if kind == "review" else (1 if st.core.pr is not None else 2)
    return (order, -td.priority, random.random())


class Fenced(Exception):
    """Our lease is gone (expired, cancelled, task removed, or someone else's write landed).
    Definitive: stop working on this task."""


class Coord:
    """Worker-side operations. Each raises `Fenced` when the lease is definitively lost and
    `Unreachable` when the backend cannot be reached (outcome unknown). `heartbeat` makes one
    attempt; `report` and `review` are final updates and retry with backoff for up to
    `patience` seconds, reusing the same commit / request id so a retry is idempotent."""

    patience: float = 3600
    sleep = staticmethod(time.sleep)
    blocked: str | None = None  # after a claim found nothing: why, if known ("pr-limit")

    def claim(self, want: Want, meta: dict) -> Lease | None: ...
    def heartbeat(self, lease: Lease, meta: dict) -> None: ...
    def report(self, lease: Lease, outcome: Outcome, last: dict) -> None: ...
    def review(self, lease: Lease, verdict: Verdict, last: dict) -> None: ...

    def _with_backoff(self, what: str, attempt, final: bool):
        """Run `attempt()`; on Unreachable, retry with exponential backoff if `final`."""
        delay, waited = 5.0, 0.0
        while True:
            try:
                return attempt()
            except Unreachable as e:
                if not final or waited >= self.patience:
                    raise
                log.warning("%s: coordination unreachable (%s); retrying in %.0fs", what, e, delay)
                self.sleep(delay)
                waited += delay
                delay = min(delay * 2, 300)
    def read(self, task: str) -> Status: ...
    def tasks(self) -> Tree: ...


# --------------------------------------------------------------------------------------------
# GitHub mode
# --------------------------------------------------------------------------------------------


class GitCoord(Coord):
    def __init__(self, lock: LockRepo, config: ConfigRepo):
        self.lock = lock
        self.config = config

    def tasks(self) -> Tree:
        return self.config.load(self.config.fetch())

    def read(self, task: str) -> Status:
        return self.lock.read(task).status

    def claim(self, want: Want, meta: dict) -> Lease | None:
        tree = self.tasks()
        snaps = self.lock.snapshot()
        now = time.time()
        new_work = not want.at_pr_limit(s.status for s in snaps.values())
        if not new_work:
            log.debug("%s: at its open-PR limit (%s); no new work", want.worker, want.max_open_prs)
        cands = []
        for tid, td in tree.tasks.items():
            snap = snaps.get(tid) or Snap(tid, None, Status.initial(tid))
            kind = eligible(td, snap.status, want, tree.done, now, tree.closed, new_work)
            if kind:
                cands.append((rank(kind, snap.status, td), kind, td, snap))
        cands.sort(key=lambda c: c[0])
        # why nothing could be claimed, for the worker's idle reason: the open-PR limit, when
        # it is what kept new work back
        self.blocked = None
        if not cands and not new_work and any(
                eligible(td, (snaps.get(tid) or Snap(tid, None, Status.initial(tid))).status, want,
                         tree.done, now, tree.closed, True) for tid, td in tree.tasks.items()):
            self.blocked = "pr-limit"
        for _, kind, td, snap in cands:
            m = {**meta, "spec_rev": tree.rev, "spec": td.spec, "kind": kind}
            res = self.lock.submit(snap, Claim(want.worker, snap.status.core.epoch), meta=m)
            if res.result == Result.LOST:
                continue  # someone moved first; try the next one
            if not res.won:
                continue
            if snap.rev is None:
                # Our claim created the branch. The task may have been accepted or cancelled and
                # its branch deleted after we read the config: re-fetch and look for a record.
                if self.config.has_done(self.config.fetch(), td.id):
                    log.info("claimed %s from a stale config: it is closed; stopping", td.id)
                    return None
            new = res.snap
            return Lease(td.id, new.status.core.epoch, want.worker, kind, new.status, tree.rev, new)
        return None

    def _write(self, lease: Lease, ev, *, meta=None, last=None, final: bool = False) -> None:
        with lease.lock:
            if lease.closed:
                if final:
                    raise Fenced(f"{lease.task}: already reported")
                return
            self._write_locked(lease, ev, meta=meta, last=last, final=final)
            lease.closed = final

    def _write_locked(self, lease: Lease, ev, *, meta=None, last=None, final: bool = False) -> None:
        new = self.lock.prepare(lease.handle, ev, meta=meta, last=last)
        if new is None:
            raise Fenced(f"{lease.task}: the rules deny {type(ev).__name__} from our last known state")
        expect = lease.handle.rev
        if not self._with_backoff(lease.task, lambda: self.lock.cas(lease.task, expect, new.rev), final):
            raise Fenced(f"{lease.task}: the lock branch moved (lease expired, cancelled or taken)")
        lease.handle = new
        lease.status = new.status

    def heartbeat(self, lease: Lease, meta: dict) -> None:
        self._write(lease, Heartbeat(lease.worker, lease.epoch), meta=meta)

    def report(self, lease: Lease, outcome: Outcome, last: dict) -> None:
        self._write(lease, Report(lease.worker, lease.epoch, outcome), last=last, final=True)

    def review(self, lease: Lease, verdict: Verdict, last: dict) -> None:
        self._write(lease, Review(lease.worker, lease.epoch, verdict), last=last, final=True)


# --------------------------------------------------------------------------------------------
# Server mode
# --------------------------------------------------------------------------------------------


class ServerError(Unreachable):
    """The server could not be reached, or failed (5xx), after retries."""


class ServerCoord(Coord):
    def __init__(self, url: str, config: ConfigRepo | None = None, timeout: float = 30, tries: int = 6):
        self.url = url.rstrip("/")
        self.config = config
        self.timeout = timeout
        self.tries = tries

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        """JSON over HTTP. Retries transport errors; every mutating request carries an id that
        makes the retry idempotent on the server."""
        data = json.dumps(body).encode() if body is not None else None
        last_err: Exception | None = None
        for attempt in range(self.tries):
            req = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                    return r.status, (json.loads(raw) if raw else None)
            except urllib.error.HTTPError as e:
                raw = e.read()
                if e.code >= 500:
                    last_err = e
                else:
                    return e.code, (json.loads(raw) if raw else None)
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last_err = e
            time.sleep(min(2 ** attempt * 0.5, 30))
        raise ServerError(f"{method} {path}: {last_err}")

    def tasks(self) -> Tree:
        if self.config is None:
            raise ServerError("no config repo")
        return self.config.load(self.config.fetch())

    def read(self, task: str) -> Status:
        code, body = self.call("GET", f"/tasks?task={urllib.request.quote(task)}")
        if code != 200:
            raise ServerError(f"read {task}: {code} {body}")
        return Status.from_json(body["status"])

    def claim(self, want: Want, meta: dict) -> Lease | None:
        nonce = meta.get("nonce") or secrets.token_hex(8)
        code, body = self.call("POST", "/worker/task-claim", {
            "worker": want.worker, "gh_user": want.gh_user, "kinds": list(want.kinds),
            "filters": list(want.filters), "allow_self_review": want.allow_self_review,
            "max_open_prs": want.max_open_prs, "authors": list(want.authors), "level": want.level,
            "meta": {**meta, "nonce": nonce}})
        if code == 204:
            return None
        if code != 200:
            raise ServerError(f"claim: {code} {body}")
        st = Status.from_json(body["status"])
        return Lease(body["task"], body["epoch"], want.worker, body["kind"], st,
                     body.get("spec_rev"), body["token"])

    def _update(self, lease: Lease, kind: str, final: bool = False, **fields) -> None:
        with lease.lock:
            if lease.closed:
                if final:
                    raise Fenced(f"{lease.task}: already reported")
                return
            self._update_locked(lease, kind, final, **fields)
            lease.closed = final

    def _update_locked(self, lease: Lease, kind: str, final: bool, **fields) -> None:
        # one request id for every retry: the server replays its first answer
        req = {"task": lease.task, "token": lease.handle, "kind": kind, "rid": secrets.token_hex(8), **fields}
        code, body = self._with_backoff(lease.task, lambda: self.call("POST", "/worker/task-update", req), final)
        if code in (404, 409):
            raise Fenced(f"{lease.task}: {(body or {}).get('error')}")
        if code != 200:
            raise ServerError(f"update {lease.task}: {code} {body}")
        lease.status = Status.from_json(body["status"])

    def heartbeat(self, lease: Lease, meta: dict) -> None:
        self._update(lease, "heartbeat", meta=meta)

    def report(self, lease: Lease, outcome: Outcome, last: dict) -> None:
        self._update(lease, "report", final=True, outcome=outcome.to_json(), last=last)

    def review(self, lease: Lease, verdict: Verdict, last: dict) -> None:
        self._update(lease, "review", final=True, verdict=verdict.value, last=last)


# --------------------------------------------------------------------------------------------
# Admin side
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AdminView:
    """One task as the admin sees it. `rev` is what an admin write must expect."""

    task: str
    rev: Any
    status: Status


class AdminCoord:
    def snapshot(self) -> dict[str, AdminView]: ...
    def write(self, view: AdminView, ev, last: dict) -> bool: ...
    def retire(self, view: AdminView, record: dict, grace_elapsed: bool) -> None: ...


class GitAdmin(AdminCoord):
    def __init__(self, lock: LockRepo, config: ConfigRepo):
        self.lock = lock
        self.config = config

    def snapshot(self) -> dict[str, AdminView]:
        return {t: AdminView(t, s.rev, s.status) for t, s in self.lock.snapshot().items()}

    def write(self, view: AdminView, ev, last: dict) -> bool:
        try:
            return self.lock.submit(Snap(view.task, view.rev, view.status), ev, last=last).won
        except Unreachable as e:
            log.warning("%s: %s", view.task, e)
            return False

    def delete(self, view: AdminView) -> bool:
        return self.lock.delete(view.task, view.rev)


class ServerAdmin(AdminCoord):
    def __init__(self, client: ServerCoord):
        self.client = client

    def snapshot(self) -> dict[str, AdminView]:
        code, body = self.client.call("GET", "/tasks")
        if code != 200:
            raise ServerError(f"tasks: {code} {body}")
        return {t["task"]: AdminView(t["task"], t["rev"], Status.from_json(t["status"]))
                for t in body["tasks"]}

    def write(self, view: AdminView, ev, last: dict) -> bool:
        match ev:
            case Accept():
                path, body = "/admin/task-accepted", {}
            case Rework():
                path, body = "/admin/task-rework", {}
            case Expire(e):
                path, body = "/admin/task-expire", {"epoch": e}
            case Cancel():
                path, body = "/admin/task-cancelled", {}
            case _:
                raise TypeError(ev)
        code, _ = self.client.call("POST", path, {"task": view.task, "rev": view.rev, "last": last,
                                                   "rid": secrets.token_hex(8), **body})
        return code == 200

    def sync_tasks(self, tree: Tree) -> None:
        code, body = self.client.call("PUT", "/admin/tasks", {
            "rev": tree.rev,
            "tasks": [{"id": td.id, "spec": td.spec, "deps": list(td.deps), "kinds": list(td.kinds),
                       "priority": td.priority} for td in tree.tasks.values()],
        })
        if code != 200:
            raise ServerError(f"sync tasks: {code} {body}")


def with_meta(meta: dict, **kw) -> dict:
    return {**meta, **kw}


__all__ = ["AdminCoord", "AdminView", "Coord", "Fenced", "GitAdmin", "GitCoord", "Lease",
           "ServerAdmin", "ServerCoord", "ServerError", "Unreachable", "Want", "eligible", "rank", "replace"]
