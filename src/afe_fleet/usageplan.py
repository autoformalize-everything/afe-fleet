"""Usage planning: claim only work that is expected to fit in the subscription's windows.

The spare-capacity check (capacity.py) compares what a window has used with the clock. It does not
know what an attempt will cost, so a worker that claims at 70% of a 5-hour window starts an
attempt that takes the window past its limit, and the limit cuts the attempt off. With several
workers on one account each also ignores what the others have just started.

The plan instead projects each window to the end of what is committed:

    used + Σ running attempts' expected rest + the new attempt + outside use  ≤  cap

per window, and claims only when every window stays under its cap. Its parts:

- **Calibration** (`calibrate`), from the fleet's own event log: for each window, how much of the
  limit one dollar of agent cost uses (`k`) and how much the account uses per hour outside the
  fleet (`external`: interactive sessions, other machines), by a non-negative least-squares fit
  of the usage readings' rises on the agent cost spent between them; and per worker and kind,
  the cost and wall time of its past attempts. It is refreshed every `refresh` seconds, by one
  process for all, into `<account>.calibration.json`.
- **The ledger** (`Ledger`): one file per account, `<account>.ledger.json`, shared by every worker
  process on the host that uses the account. Each attempt holds a reservation in it from before
  its claim to its end: what it is expected to cost and for how long. "This account is about to
  commit to about X of work" is the sum of these. A claim checks and reserves under the ledger's
  lock, so two workers cannot both take the last room.
- **The caps**: `1 - margin` for every window, and for windows of a day or more, a pace line
  `pace * elapsed + allowance` at the attempt's expected end, so that a week's limit is spread
  over the week instead of spent in its first days (`pace = 0`: no pace line).

Only the windows the provider reports are planned for: a plan may have no 5-hour window (the Max
plan from 2026-12-17 reports only weekly ones). A kind that does not fit is not claimed; a cheaper one still may be (a review when work does not
fit). Running attempts are never interrupted: the plan gates claims, and the usage-limit pause
(worker.LimitPause) still covers an estimate that was wrong.
"""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import re
import socket
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .capacity import Usage, Window

log = logging.getLogger(__name__)

HOUR = 3600.0
# Window lengths by the names capacity.py gives them (Claude's /usage and stream, Codex).
WINDOW_S = {"session": 5 * HOUR, "5h": 5 * HOUR, "7d": 7 * 86400.0}
# A prior until the event log has enough readings: a 5-hour window of about $100 of agent cost
# and a week of about 15 of those (measured on a Claude Max account, December 2026).
DEFAULT_K = {"short": 0.01, "long": 0.0007}
MIN_INTERVALS = 20  # usage intervals a window needs before its fit replaces the prior
MIN_INTERVALS_LONG = 8  # for windows of a day or more, read at least 3 h apart
MIN_ATTEMPTS = 5  # a worker's own attempts of a kind needed before they replace the fleet's
DEFAULT_ATTEMPT = {"work": (10.0, 1.0), "review": (1.0, 0.1)}  # (dollars, hours) with no history


def window_length(name: str) -> float | None:
    if name in WINDOW_S:
        return WINDOW_S[name]
    if name.startswith("weekly"):
        return 7 * 86400.0
    m = re.fullmatch(r"(\d+)([hd])", name)
    return int(m.group(1)) * (HOUR if m.group(2) == "h" else 86400.0) if m else None


def _long(name: str) -> bool:
    return (window_length(name) or 0) >= 86400


# -- calibration -------------------------------------------------------------------------------

@dataclass
class Calibration:
    k: dict[str, float] = field(default_factory=dict)  # window -> fraction of the limit per dollar
    external: dict[str, float] = field(default_factory=dict)  # window -> fraction per hour
    fits: dict[str, dict] = field(default_factory=dict)  # window -> {"intervals", "r2"} (shown only)
    # "worker\tkind" -> [[dollars, hours], ...] of its recent attempts, newest last
    attempts: dict[str, list[list[float]]] = field(default_factory=dict)
    at: float = 0.0
    changed: float = 0.0  # the latest plan change seen in the readings (0: none)

    def k_of(self, window: str) -> float:
        return self.k.get(window, DEFAULT_K["long" if _long(window) else "short"])

    def external_of(self, window: str) -> float:
        return self.external.get(window, 0.0)

    def samples(self, worker: str, kind: str) -> list[tuple[float, float]]:
        own = self.attempts.get(f"{worker}\t{kind}", [])
        if len(own) >= MIN_ATTEMPTS:
            return [tuple(x) for x in own]
        fleet = [tuple(x) for key, xs in self.attempts.items() if key.endswith(f"\t{kind}") for x in xs]
        return fleet if len(fleet) >= MIN_ATTEMPTS else [DEFAULT_ATTEMPT.get(kind, DEFAULT_ATTEMPT["work"])]

    def to_json(self) -> dict:
        return {"k": self.k, "external": self.external, "fits": self.fits, "attempts": self.attempts, "at": self.at,
                "changed": self.changed}

    @staticmethod
    def from_json(d: dict) -> Calibration:
        return Calibration(d.get("k", {}), d.get("external", {}), d.get("fits", {}), d.get("attempts", {}),
                           d.get("at", 0.0), d.get("changed", 0.0))


@dataclass(frozen=True)
class Expect:
    """What an attempt of a worker and kind is expected to cost: dollars per hour while it runs,
    and its length, from the samples of past attempts."""

    rate: float  # dollars per hour
    hours: tuple[float, ...]  # past attempts' lengths, sorted

    @staticmethod
    def of(samples: Iterable[tuple[float, float]]) -> Expect:
        s = [(c, h) for c, h in samples if h > 0]
        if not s:
            c, h = DEFAULT_ATTEMPT["work"]
            s = [(c, h)]
        return Expect(sum(c for c, _ in s) / sum(h for _, h in s), tuple(sorted(h for _, h in s)))

    def length(self, q: float) -> float:
        """The `q` quantile of the past attempts' lengths, in hours."""
        return _quantile(self.hours, q)

    def remaining(self, elapsed: float, q: float) -> float:
        """Hours left after `elapsed` hours, at the `q` quantile of the past attempts that ran
        longer; past all of them, a quarter of the time so far (at least 15 min)."""
        longer = [h - elapsed for h in self.hours if h > elapsed]
        return _quantile(longer, q) if longer else max(0.25, elapsed / 4)


def _quantile(xs: Iterable[float], q: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, int(len(s) * q))] if s else 0.0


# Dollars per million tokens for a turn whose agent reports no cost (Codex reports only tokens):
# rough list prices, so that the prior `k` applies until a fit; the fit itself only needs a
# measure proportional to use.
TOKEN_PRICE = {"input": 2.5, "cache_read": 0.25, "output": 15.0, "reasoning": 15.0}


def spend(turn: dict) -> float:
    """A turn's cost in dollars: as its agent reported it, else estimated from its tokens."""
    if turn.get("cost"):
        return float(turn["cost"])
    tok = turn.get("tokens")
    if not isinstance(tok, dict):
        return 0.0
    n = {k: float(tok.get(k) or 0) for k in TOKEN_PRICE}
    if "cache_write" not in tok:  # Codex counts cached input inside `input`
        n["input"] = max(0.0, n["input"] - n["cache_read"])
    return sum(TOKEN_PRICE[k] * n[k] for k in TOKEN_PRICE) / 1e6


def _nnls2(rows: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    """Least squares y ≈ a·x1 + b·x2 with a, b ≥ 0, for rows (x1, x2, y); and R²."""
    def fit(cols: tuple[int, ...]) -> tuple[float, ...]:
        if len(cols) == 1:
            i = cols[0]
            sxx = sum(r[i] * r[i] for r in rows)
            return (sum(r[i] * r[2] for r in rows) / sxx if sxx else 0.0,)
        s11 = sum(r[0] * r[0] for r in rows); s22 = sum(r[1] * r[1] for r in rows)
        s12 = sum(r[0] * r[1] for r in rows)
        s1y = sum(r[0] * r[2] for r in rows); s2y = sum(r[1] * r[2] for r in rows)
        det = s11 * s22 - s12 * s12
        if abs(det) < 1e-12:
            return (math.nan, math.nan)
        return ((s1y * s22 - s2y * s12) / det, (s2y * s11 - s1y * s12) / det)

    a, b = fit((0, 1))
    if not (a >= 0 and b >= 0):  # nan or negative: the best fit on the boundary
        (a1,), (b2,) = fit((0,)), fit((1,))
        err = lambda a_, b_: sum((r[2] - a_ * r[0] - b_ * r[1]) ** 2 for r in rows)
        a, b = min(((max(a1, 0), 0.0), (0.0, max(b2, 0))), key=lambda p: err(*p))
    ys = [r[2] for r in rows]
    mean = sum(ys) / len(ys) if ys else 0.0
    tot = sum((y - mean) ** 2 for y in ys)
    res = sum((r[2] - a * r[0] - b * r[1]) ** 2 for r in rows)
    return a, b, (1 - res / tot) if tot else 0.0


def read_events(events_dir: Path, since: float = 0.0) -> Iterable[dict]:
    """The usage, agent, turn and attempt events of every worker, oldest file first."""
    keep = ('"usage"', '"turn"', '"attempt"', '"agent"')
    for f in sorted(events_dir.glob("*.jsonl")):
        try:
            if f.stat().st_mtime < since:
                continue
            with f.open(errors="replace") as fh:
                for line in fh:
                    if any(k in line for k in keep):
                        try:
                            yield json.loads(line)
                        except json.JSONDecodeError:
                            continue
        except OSError:
            continue


def calibrate(events: Iterable[dict], cli: str, *, keep_attempts: int = 50) -> Calibration:
    """The calibration for one agent CLI's account from the fleet's events (`read_events`)."""
    agent_cli: dict[str, str] = {}  # worker -> the CLI its agents ran
    readings: dict[tuple[str, float], list[tuple[float, float]]] = defaultdict(list)
    turns: list[tuple[float, float, str, float]] = []  # (start, end, worker, dollars)
    open_turn: dict[tuple, float] = {}
    open_att: dict[tuple, float] = {}
    att_cost: dict[tuple, float] = defaultdict(float)
    attempts: dict[str, list[tuple[float, float, float]]] = defaultdict(list)  # key -> (end, $, h)
    for e in events:
        span, w = e.get("span"), e.get("w", "")
        if span == "agent" and e.get("ph") == "B" and e.get("cli"):
            agent_cli[w] = e["cli"]
        elif span == "usage" and e.get("cli") == cli and e.get("windows"):
            for win in e["windows"]:
                if win.get("used") is not None and win.get("resets"):
                    readings[(win["name"], round(win["resets"] / 1800) * 1800)].append((e["t"], win["used"]))
        elif span in ("turn", "attempt"):
            key = (w, e.get("task"), e.get("epoch"), e.get("kind"))
            if span == "turn":
                if e.get("ph") == "B":
                    open_turn[key] = e["t"]
                elif e.get("ph") == "E" and key in open_turn:
                    t0 = open_turn.pop(key)
                    cost = spend(e)
                    turns.append((t0, e["t"], w, cost))
                    att_cost[key] += cost
            elif e.get("ph") == "B":
                open_att[key] = e["t"]
                att_cost.pop(key, None)
            elif e.get("ph") == "E" and key in open_att:
                t0 = open_att.pop(key)
                if e.get("outcome") != "released":  # refused before it ran: says nothing of its cost
                    attempts[f"{w}\t{e.get('kind')}"].append((e["t"], att_cost.pop(key, 0.0), (e["t"] - t0) / HOUR))
    turns = [t for t in turns if agent_cli.get(t[2], cli) == cli and t[1] > t[0]]
    turns.sort()
    cal = Calibration(at=time.time())
    by_window: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    # A plan change (an upgrade, a downgrade) shows as a window whose usage drops before its reset,
    # or that restarts before its reset was due. Limits per dollar differ across it, so the fit
    # uses only the intervals after the latest change once there are enough of them.
    changed = 0.0
    series: dict[str, list[tuple[float, list[tuple[float, float]]]]] = defaultdict(list)
    for (name, resets), pts in readings.items():
        length = window_length(name)
        if length is not None:
            series[name].append((resets, sorted(p for p in pts if resets - length <= p[0] <= resets)))
    for name, ws in series.items():
        ws.sort()
        length = window_length(name) or 0
        for (r0, p0), (r1, p1) in zip(ws, ws[1:]):
            if p1 and r1 - length < r0 - 1800 and p0 and p1[0][0] < r0:  # restarted early
                changed = max(changed, p1[0][0])
        for _, pts in ws:
            for (_, ua), (b, ub) in zip(pts, pts[1:]):
                if ub < ua - 0.02:
                    changed = max(changed, b)
    for name, ws in series.items():
        length = window_length(name) or 0
        gap = 900.0 if length < 86400 else 3 * HOUR  # usage is reported in whole percent
        for _, pts in ws:
            sel: list[tuple[float, float]] = []
            for p in pts:
                if sel and p[1] < sel[-1][1] - 0.02:  # the drop of a plan change: start again
                    sel = [p]
                    continue
                if p[1] >= 0.97:  # at the limit the rise stops for want of room, not of use
                    sel.append(p)
                    break
                if not sel or p[0] - sel[-1][0] >= gap:
                    sel.append(p)
            for (a, ua), (b, ub) in zip(sel, sel[1:]):
                if a < changed < b or ub < ua:
                    continue
                spent = sum(c * (min(b, t1) - max(a, t0)) / (t1 - t0) for t0, t1, _, c in turns
                            if t0 < b and t1 > a)
                by_window[name].append((spent, (b - a) / HOUR, ub - ua, a))
    cal.changed = changed
    for name, rows in by_window.items():
        need = MIN_INTERVALS if (window_length(name) or 0) < 86400 else MIN_INTERVALS_LONG
        after = [r for r in rows if r[3] >= changed]
        stale = len(after) < need
        use = rows if stale else after  # before enough data after a change: the old plan's fit
        if stale and changed:
            use = [r for r in rows if r[3] < changed]
        if len(use) < need:
            continue
        k, ext, r2 = _nnls2([r[:3] for r in use])
        if k > 0:
            cal.k[name], cal.external[name] = k, ext
            cal.fits[name] = {"intervals": len(use), "r2": round(r2, 3),
                              **({"before_change": True, "after_change": len(after)} if stale and changed else {})}
    for key, xs in attempts.items():
        if agent_cli.get(key.split("\t")[0], cli) == cli:
            cal.attempts[key] = [[round(c, 4), round(h, 4)] for _, c, h in sorted(xs)[-keep_attempts:]]
    return cal


# -- the ledger --------------------------------------------------------------------------------

@dataclass
class Reservation:
    id: str
    worker: str
    kind: str
    rate: float  # dollars per hour
    hours: list[float]  # Expect.hours
    start: float
    task: str | None = None
    pid: int = 0
    host: str = ""

    def expect(self) -> Expect:
        return Expect(self.rate, tuple(self.hours))


class Ledger:
    """One account's reservations, in a JSON file shared by the worker processes that use the
    account, under an exclusive lock (`<file>.lock`)."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time,
                 alive: Callable[[int], bool] | None = None):
        self.path, self.clock = path, clock
        self.alive = alive or _pid_alive
        self._thread_lock = threading.Lock()  # flock does not exclude threads of one process

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._thread_lock, open(self.path.with_suffix(self.path.suffix + ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def load(self) -> list[Reservation]:
        try:
            raw = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return []
        out = []
        for d in raw.get("reservations", []):
            try:
                r = Reservation(**d)
            except TypeError:
                continue
            if r.host == socket.gethostname() and r.pid and not self.alive(r.pid):
                continue  # its process is gone: the attempt ended without releasing it
            if self.clock() - r.start > 24 * HOUR:
                continue
            out.append(r)
        return out

    def save(self, rs: list[Reservation]) -> None:
        tmp = self.path.with_suffix(self.path.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"reservations": [r.__dict__ for r in rs]}, indent=1))
        tmp.replace(self.path)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# -- the plan ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Projection:
    window: str
    used: float
    committed: float  # running attempts' expected rest, before the reset
    new: float  # the new attempt's, before the reset
    external: float
    cap: float

    @property
    def total(self) -> float:
        return self.used + self.committed + self.new + self.external

    @property
    def fits(self) -> bool:
        return self.total <= self.cap

    def describe(self) -> str:
        return (f"{self.window}: {self.used:.0%} used + {self.committed:.0%} committed + {self.new:.0%} new + "
                f"{self.external:.0%} outside = {self.total:.0%} {'≤' if self.fits else '>'} cap {self.cap:.0%}")


def project(windows: list[Window], cal: Calibration, running: list[Reservation], new: Expect | None,
            now: float, *, margin: float, pace: float, allowance: float, quantile: float = 0.9) -> list[Projection]:
    """Each window projected to the end of the committed work (or its reset, if sooner). An
    attempt's length is taken at `quantile` of its kind's past lengths: the attempts a limit cuts
    are the long ones, so the mean would admit exactly those (0.5 admitted 12 of the 18 attempts
    the limit cut on 2026-12-15..17, 0.9 one, against 30 of 95 others refused)."""
    out = []
    for w in windows:
        length = window_length(w.name)
        if math.isinf(w.used):
            out.append(Projection(w.name, math.inf, 0, 0, 0, 1 - margin))
            continue
        if length is None or w.resets is None:
            out.append(Projection(w.name, w.used, 0, 0, 0, 1 - margin))  # nothing to project with
            continue
        to_reset = max(0.0, (w.resets - now) / HOUR)
        k = cal.k_of(w.name)
        committed, horizon = 0.0, 0.0
        for r in running:
            rest = r.expect().remaining((now - r.start) / HOUR, quantile)
            committed += k * r.rate * min(rest, to_reset)
            horizon = max(horizon, rest)
        add = 0.0
        if new is not None:
            hours = new.length(quantile)
            add = k * new.rate * min(hours, to_reset)
            horizon = max(horizon, hours)
        horizon = min(horizon, to_reset)
        cap = 1 - margin
        if pace > 0 and length >= 86400:
            elapsed_then = min(1.0, w.elapsed + horizon * HOUR / length)
            cap = min(cap, pace * elapsed_then + allowance)
        out.append(Projection(w.name, w.used, committed, add, cal.external_of(w.name) * horizon, cap))
    return out


class Planner:
    """The plan for one account, shared by a process's slots. `admit` decides which kinds a
    worker may claim now and reserves for the most expensive of them; `bind` fits the
    reservation to the claim; `release` ends it."""

    def __init__(self, cli: str, usage: Usage, directory: Path, events_dir: Path, *, account: str | None = None,
                 margin: float = 0.05, pace: float = 1.0, allowance: float = 0.05, quantile: float = 0.9,
                 refresh: float = 3600,
                 max_age: float = 300, clock: Callable[[], float] = time.time,
                 calibrator: Callable[[], Calibration] | None = None):
        self.cli, self.usage, self.clock = cli, usage, clock
        self.margin, self.pace, self.allowance, self.refresh, self.max_age = margin, pace, allowance, refresh, max_age
        self.quantile = quantile
        name = account or cli
        self.ledger = Ledger(directory / f"{name}.ledger.json", clock=clock)
        self.cal_path = directory / f"{name}.calibration.json"
        self.calibrator = calibrator or (lambda: calibrate(read_events(events_dir), cli))
        self._cal: Calibration | None = None

    def calibration(self) -> Calibration:
        """The account's calibration: the shared file while it is fresh, else computed again
        (by one process: the others wait on the ledger's lock and then read it)."""
        if self._cal is not None and self.clock() - self._cal.at < self.refresh:
            return self._cal
        with self.ledger.locked():
            try:
                cal = Calibration.from_json(json.loads(self.cal_path.read_text()))
            except (FileNotFoundError, json.JSONDecodeError):
                cal = None
            if cal is None or self.clock() - cal.at >= self.refresh:
                started = time.monotonic()
                cal = self.calibrator()
                cal.at = self.clock()
                self.cal_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.cal_path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(cal.to_json(), indent=1))
                tmp.replace(self.cal_path)
                log.info("%s usage calibrated in %.0fs: %s", self.cli, time.monotonic() - started,
                         ", ".join(f"{w} {cal.k[w]:.4f}/$ + {cal.external_of(w):.3f}/h outside "
                                   f"({cal.fits.get(w, {}).get('intervals')} intervals)" for w in sorted(cal.k)) or "no fit yet")
        self._cal = cal
        return cal

    def admit(self, worker: str, kinds: tuple[str, ...]) -> tuple[tuple[str, ...], str | None, str]:
        """The kinds `worker` may claim now, the reservation id held for them (None when none
        fits), and why: the deciding window's projection."""
        cal = self.calibration()
        windows, error = self.usage.reading(self.max_age)
        if windows is None:
            return (), None, f"usage unknown ({error})"
        now = self.clock()
        with self.ledger.locked():
            running = self.ledger.load()
            fitting, reasons = [], {}
            for kind in kinds:
                exp = Expect.of(cal.samples(worker, kind))
                ps = project(windows, cal, running, exp, now, margin=self.margin, pace=self.pace,
                             allowance=self.allowance, quantile=self.quantile)
                bad = [p for p in ps if not p.fits]
                worst = bad[0] if bad else max(ps, key=lambda p: p.total - p.cap, default=None)
                reasons[kind] = f"{kind}: {worst.describe() if worst else 'no usage windows'}"
                if not bad and ps:
                    fitting.append((kind, exp))
            if not fitting:
                self.ledger.save(running)  # drops the stale ones
                return (), None, "; ".join(reasons.values())
            kind, exp = max(fitting, key=lambda ke: ke[1].rate * ke[1].length(self.quantile))
            why = "; ".join(reasons.values())
            rid = f"{worker}#{os.getpid()}#{now:.3f}"
            running.append(Reservation(rid, worker, kind, exp.rate, list(exp.hours), now,
                                       pid=os.getpid(), host=socket.gethostname()))
            self.ledger.save(running)
        return tuple(k for k, _ in fitting), rid, why

    def bind(self, rid: str, worker: str, task: str, kind: str) -> None:
        """The claim is `task`, of `kind`: the reservation becomes that kind's."""
        exp = Expect.of(self.calibration().samples(worker, kind))
        with self.ledger.locked():
            rs = self.ledger.load()
            for r in rs:
                if r.id == rid:
                    r.task, r.kind, r.rate, r.hours = task, kind, exp.rate, list(exp.hours)
            self.ledger.save(rs)

    def release(self, rid: str | None) -> None:
        if rid is None:
            return
        with self.ledger.locked():
            self.ledger.save([r for r in self.ledger.load() if r.id != rid])

    def status(self) -> tuple[Calibration, list[Window] | None, list[Reservation], list[Projection]]:
        """For `afe-fleet usage plan`: the calibration, the windows, the reservations and the
        projection of what is committed."""
        cal = self.calibration()
        windows, _ = self.usage.reading(self.max_age)
        with self.ledger.locked():
            running = self.ledger.load()
        ps = project(windows or [], cal, running, None, self.clock(), margin=self.margin, pace=self.pace,
                     allowance=self.allowance, quantile=self.quantile)
        return cal, windows, running, ps
