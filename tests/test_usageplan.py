"""The usage plan (usageplan.py): calibration from events, projection, reservations shared by workers."""

import json

import pytest

from afe_fleet.capacity import Window
from afe_fleet.config import HostConfig
from afe_fleet.usageplan import (
    HOUR,
    Calibration,
    Expect,
    Ledger,
    Planner,
    Reservation,
    _nnls2,
    calibrate,
    project,
    read_events,
    spend,
)


def synthetic_events(k=0.01, external=0.02, hours=60, rate=20.0):
    """One worker running 1-hour work attempts at `rate` dollars per hour, idle every third hour,
    with the session window's usage rising by k per dollar plus `external` per hour, read every
    20 min."""
    ev = [{"t": 0, "w": "w1", "ph": "B", "span": "agent", "cli": "claude"}]
    t0 = 1_000_000.0
    busy = []
    for i in range(hours):
        if i % 3 == 0:
            continue
        a, b = t0 + i * HOUR, t0 + (i + 1) * HOUR
        key = {"w": "w1", "task": f"t{i}", "epoch": 1, "kind": "work"}
        ev += [{"t": a, "ph": "B", "span": "attempt", **key}, {"t": a, "ph": "B", "span": "turn", **key},
               {"t": b, "ph": "E", "span": "turn", "cost": rate, **key},
               {"t": b, "ph": "E", "span": "attempt", "outcome": "success", **key}]
        busy.append((a, b))
    used, start = 0.0, t0
    for j in range(hours * 3 + 1):
        t = t0 + j * 1200
        if t - start >= 5 * HOUR:  # the window resets
            start, used = t, 0.0
        ev.append({"t": t, "w": "w1", "ph": "i", "span": "usage", "cli": "claude",
                   "windows": [{"name": "session", "used": round(used, 4), "resets": start + 5 * HOUR}]})
        spent = sum(rate * (min(b, t + 1200) - max(a, t)) / HOUR for a, b in busy if a < t + 1200 and b > t)
        used += k * spent + external * 1200 / HOUR
    return ev


def test_calibrate_recovers_k_external_and_attempts():
    cal = calibrate(synthetic_events(), "claude")
    assert cal.k["session"] == pytest.approx(0.01, rel=0.1)
    assert cal.external["session"] == pytest.approx(0.02, abs=0.01)
    samples = cal.samples("w1", "work")
    assert len(samples) == 40
    e = Expect.of(samples)
    assert e.rate == pytest.approx(20.0)
    assert sum(e.hours) / len(e.hours) == pytest.approx(1.0)


def test_calibrate_after_a_plan_change():
    # 60 h at k = 0.01, then the plan doubles: usage drops to 0 mid-window and rises half as fast
    before = [e for e in synthetic_events(k=0.01) if e["t"] < 1_000_000.0 + 57.5 * HOUR]  # mid-window
    t_change = max(e["t"] for e in before)
    after = [dict(e, t=e["t"] + t_change - 1_000_000.0 + 600) for e in synthetic_events(k=0.005)]
    for e in after:
        for w in e.get("windows", []):
            w["resets"] += t_change - 1_000_000.0 + 600
    cal = calibrate(before + after[1:], "claude")
    assert cal.changed > 0
    assert cal.k["session"] == pytest.approx(0.005, rel=0.1)
    # with too little data since the change, the old plan's fit stands
    few = [e for e in after[1:] if e["t"] < t_change + 3 * HOUR]
    cal = calibrate(before + few, "claude")
    assert cal.k["session"] == pytest.approx(0.01, rel=0.1)
    assert cal.fits["session"]["before_change"]


def test_calibrate_ignores_other_clis_and_released_attempts():
    ev = synthetic_events()
    ev.insert(0, {"t": 0, "w": "cx", "ph": "B", "span": "agent", "cli": "codex"})
    key = {"w": "cx", "task": "x", "epoch": 1, "kind": "work"}
    ev += [{"t": 1, "ph": "B", "span": "attempt", **key}, {"t": 2, "ph": "E", "span": "attempt", "outcome": "success", **key}]
    k2 = {"w": "w1", "task": "r", "epoch": 1, "kind": "review"}
    ev += [{"t": 1, "ph": "B", "span": "attempt", **k2}, {"t": 2, "ph": "E", "span": "attempt", "outcome": "released", **k2}]
    cal = calibrate(ev, "claude")
    assert not any(key.startswith("cx\t") for key in cal.attempts)
    assert "w1\treview" not in cal.attempts


def test_nnls2_keeps_coefficients_non_negative():
    rows = [(x, 1.0, 0.5 - 0.01 * x) for x in range(10)]  # the unconstrained fit has a < 0
    a, b, _ = _nnls2(rows)
    assert a == 0 and b > 0


def test_expect_length_and_remaining_at_a_quantile():
    e = Expect(10.0, tuple(float(h) for h in range(1, 11)))  # 1..10 h
    assert e.length(0.5) == 6.0 and e.length(0.9) == 10.0
    assert e.remaining(0, 0.5) == 6.0
    assert e.remaining(7.5, 0.0) == pytest.approx(0.5)  # only 8, 9 and 10 h ran longer
    assert e.remaining(12.0, 0.9) == pytest.approx(3.0)  # past all: a quarter of the time so far


def session(used, to_reset_h, now=0.0):
    return Window("session", used, 1 - to_reset_h / 5, now + to_reset_h * HOUR)


def test_project_counts_running_new_and_outside_until_the_reset():
    cal = Calibration(k={"session": 0.01}, external={"session": 0.05})
    running = [Reservation("a", "w", "work", 20.0, [2.0], start=0.0)]
    [p] = project([session(0.5, 1.0)], cal, running, Expect(20.0, (2.0,)), 0.0, margin=0.05, pace=1, allowance=0)
    # the running one and the new one: 2 h expected, but only 1 h before the reset
    assert p.committed == pytest.approx(0.2) and p.new == pytest.approx(0.2)
    assert p.external == pytest.approx(0.05)
    assert p.total == pytest.approx(0.95) and p.fits


def test_project_paces_weekly_windows():
    cal = Calibration(k={"weekly_all": 0.001})
    week = Window("weekly_all", 0.65, 0.24, 0.76 * 7 * 86400)
    [p] = project([week], cal, [], Expect(20.0, (1.0,)), 0.0, margin=0.05, pace=1.0, allowance=0.05)
    assert not p.fits and p.cap == pytest.approx(0.24 + 1 / 168 + 0.05)
    [p] = project([week], cal, [], Expect(20.0, (1.0,)), 0.0, margin=0.05, pace=0, allowance=0.05)
    assert p.fits  # no pace line: only the cap


def test_project_spent_window_never_fits():
    import math
    [p] = project([Window("session", math.inf, 0.5, 100.0)], Calibration(), [], None, 0.0,
                  margin=0.05, pace=1, allowance=0)
    assert not p.fits


class FixedUsage:
    def __init__(self, windows):
        self.windows = windows

    def reading(self, max_age):
        return self.windows, None


def planner(tmp_path, windows, cal, now=0.0):
    return Planner("claude", FixedUsage(windows), tmp_path / "usage", tmp_path / "events",
                   clock=lambda: now, calibrator=lambda: cal)


def cal_with(work=(20.0, 1.0), review=(1.0, 0.1)):
    return Calibration(k={"session": 0.01}, external={"session": 0.0},
                       attempts={"w\twork": [list(work)] * 5, "w\treview": [list(review)] * 5})


def test_planner_reservations_are_shared(tmp_path):
    cal = cal_with()
    # 50% used, 5 h left: one work attempt is 20%; three fit under 95%, the fourth does not
    p1 = planner(tmp_path, [session(0.5, 5.0)], cal)
    p2 = planner(tmp_path, [session(0.5, 5.0)], cal)  # another process, same account
    ids = []
    for p in (p1, p2):
        kinds, rid, _ = p.admit("w", ("review", "work"))
        assert kinds == ("review", "work") and rid
        ids.append(rid)
    kinds, rid, why = p1.admit("w", ("review", "work"))
    assert kinds == ("review",), why  # 50 + 40 committed + 20 new > 95: only a review fits
    p1.release(rid)
    p2.release(ids[0])
    kinds, _, _ = p2.admit("w", ("work",))
    assert kinds == ("work",)


def test_planner_bind_fits_the_reservation_to_the_claim(tmp_path):
    p = planner(tmp_path, [session(0.0, 5.0)], cal_with())
    _, rid, _ = p.admit("w", ("review", "work"))
    [r] = p.ledger.load()
    assert r.kind == "work"  # the most expensive kind that fits is reserved
    p.bind(rid, "w", "some/task", "review")
    [r] = p.ledger.load()
    assert (r.task, r.kind, r.rate) == ("some/task", "review", pytest.approx(10.0))


def test_planner_plans_only_the_reported_windows(tmp_path):
    # a plan with only a weekly window: the calibrated 5-hour fit does not limit claims
    week = Window("weekly_all", 0.0, 0.5, 3.5 * 86400)
    cal = cal_with(work=(200.0, 1.0))  # 200% of a 5-hour window, if there were one
    cal.k["weekly_all"] = 0.0001
    kinds, _, why = planner(tmp_path, [week], cal).admit("w", ("work",))
    assert kinds == ("work",) and "session" not in why


def test_ledger_drops_reservations_of_dead_processes(tmp_path):
    led = Ledger(tmp_path / "x.ledger.json", clock=lambda: 100.0, alive=lambda pid: pid != 4242)
    import socket
    led.save([Reservation("a", "w", "work", 1.0, [1.0], 0.0, pid=4242, host=socket.gethostname()),
              Reservation("b", "w", "work", 1.0, [1.0], 0.0, pid=1, host=socket.gethostname()),
              Reservation("c", "w", "work", 1.0, [1.0], -25 * HOUR, pid=1, host=socket.gethostname())])
    assert [r.id for r in led.load()] == ["b"]


def test_calibration_is_shared_and_refreshed(tmp_path):
    calls = []

    def calib():
        calls.append(1)
        return cal_with()
    now = [1000.0]
    mk = lambda: Planner("claude", FixedUsage([session(0, 5)]), tmp_path / "usage", tmp_path / "events",
                         clock=lambda: now[0], calibrator=calib, refresh=3600)
    mk().calibration()
    mk().calibration()  # another process: reads the file
    assert len(calls) == 1
    assert json.loads((tmp_path / "usage" / "claude.calibration.json").read_text())["k"] == {"session": 0.01}
    now[0] += 3600
    mk().calibration()
    assert len(calls) == 2


def test_read_events(tmp_path):
    (tmp_path / "a.jsonl").write_text(json.dumps({"span": "usage", "t": 1}) + "\n" +
                                      json.dumps({"span": "tool", "t": 2}) + "\nnot json\n")
    assert [e["t"] for e in read_events(tmp_path)] == [1]


def test_host_config_plan_options(tmp_path):
    p = tmp_path / "h.toml"
    p.write_text("[worker]\n")
    h = HostConfig.load("f", p)
    assert (h.usage_plan, h.plan_margin, h.plan_pace, h.plan_allowance, h.plan_quantile, h.plan_account) == \
        (True, 0.05, 1.0, 0.05, 0.9, None)
    p.write_text('[worker]\nusage_plan = false\nplan_pace = 0\nplan_account = "max1"\n')
    h = HostConfig.load("f", p)
    assert (h.usage_plan, h.plan_pace, h.plan_account) == (False, 0.0, "max1")
    assert HostConfig.load("f", p, usage_plan=True).usage_plan is True
    p.write_text('[worker]\nusage_plan = "false"\n')
    with pytest.raises(ValueError, match="usage_plan"):
        HostConfig.load("f", p)


def test_spend_from_cost_or_codex_tokens():
    assert spend({"cost": 1.5, "tokens": {"input": 10**6}}) == 1.5
    # Codex: input includes the cached part; 1M input of which 0.9M cached, 10k output, 2k reasoning
    t = {"tokens": {"input": 1_000_000, "cache_read": 900_000, "output": 10_000, "reasoning": 2_000}}
    assert spend(t) == pytest.approx(0.1 * 2.5 + 0.9 * 0.25 + 0.012 * 15)
    assert spend({"tokens": None}) == 0.0
