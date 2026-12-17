"""afe-fleet panel: the flame chart's data from event logs, the task groups, the pages."""

import json
from types import SimpleNamespace

from afe_fleet.configrepo import TaskDef
from afe_fleet.model import Core, Need
from afe_fleet.panel import Panel, agent_lanes, lanes_json, render_tasks, task_rows
from afe_fleet.status import Status

NOW = 1_800_000_000.0


def write(dirpath, worker, events):
    day = "2027-01-15"  # NOW's date
    f = dirpath / f"{worker.replace('/', '_', 1)}-{day}.jsonl"
    f.write_text("".join(json.dumps({"w": worker, **e}) + "\n" for e in events))
    return f


def test_lanes_nest_attempt_steps_turns_and_tools(tmp_path):
    k = {"task": "p/a", "epoch": 2, "kind": "work"}
    write(tmp_path, "me/w1", [
        {"t": NOW - 3000, "ph": "B", "span": "attempt", **k},
        {"t": NOW - 2900, "ph": "B", "span": "agent", "cli": "claude", "model": "claude-opus-5-5", **k},
        {"t": NOW - 2900, "ph": "B", "span": "turn", **k},
        {"t": NOW - 2800, "ph": "B", "span": "tool", "id": "a", "name": "Bash", "detail": "make", **k},
        {"t": NOW - 2700, "ph": "E", "span": "tool", "id": "a", **k},
        {"t": NOW - 2600, "ph": "B", "span": "tool", "id": "b", "name": "Read", **k},  # its end was lost
        {"t": NOW - 2000, "ph": "E", "span": "turn", "cost": 1.5, **k},
        {"t": NOW - 2000, "ph": "E", "span": "agent", **k},
        {"t": NOW - 1900, "ph": "B", "span": "verify", **k},
        {"t": NOW - 1800, "ph": "E", "span": "verify", **k},
        {"t": NOW - 1700, "ph": "E", "span": "attempt", "outcome": "success", **k},
        {"t": NOW - 1600, "ph": "B", "span": "idle", "reason": "usage-plan"},
        {"t": NOW - 1500, "ph": "E", "span": "idle"},
        {"t": NOW - 1400, "ph": "B", "span": "idle", "reason": "no-task"},
        {"t": NOW - 1300, "ph": "E", "span": "idle"},
        {"t": NOW - 600, "ph": "B", "span": "attempt", "task": "p/b", "epoch": 1, "kind": "review"},
    ])
    import os
    os.utime(tmp_path / "me_w1-2027-01-15.jsonl", (NOW - 60, NOW - 60))
    [lane] = agent_lanes(tmp_path, NOW, 24)
    got = {(b.name, b.depth) for b in lane.boxes}
    assert got == {("attempt", 0), ("agent", 1), ("turn", 2), ("tool", 3), ("verify", 1), ("idle", 0)}
    lost = next(b for b in lane.boxes if b.name == "tool" and b.label == "Read")
    assert lost.end == NOW - 1700 and not lost.running  # stops where its attempt did
    assert sum(1 for b in lane.boxes if b.name == "idle") == 1  # only time held back, not "no task"
    running = [b for b in lane.boxes if b.running]
    assert [(b.name, b.end) for b in running] == [("attempt", NOW)]
    assert lane.now_text.startswith("p/b: review, attempt 1: running")
    j = lanes_json([lane], NOW, 24)
    assert j["lanes"][0]["w"] == "me/w1" and len(j["lanes"][0]["b"]) == len(lane.boxes)


def test_a_stopped_worker_is_not_running(tmp_path):
    f = write(tmp_path, "me/w2", [{"t": NOW - 7200, "ph": "B", "span": "attempt", "task": "p/a", "epoch": 1,
                                   "kind": "work"}])
    import os
    os.utime(f, (NOW - 7000, NOW - 7000))
    [lane] = agent_lanes(tmp_path, NOW, 24)
    assert not any(b.running for b in lane.boxes) and lane.now_text.startswith("not running")


def st(task, need, lease=None, pr=None, strikes=0):
    return SimpleNamespace(status=Status(task, Core(need, 1, lease, pr, None, strikes),
                                         {"worker": lease, "kind": "work", "claimed_at": "2027-01-15T07:00:00Z"}
                                         if lease else None))


def test_task_groups():
    td = lambda tid, **m: TaskDef(tid, "s", {}, m, tuple(m.get("deps", ())))  # noqa: E731
    tree = SimpleNamespace(
        tasks={t.id: t for t in [td("a"), td("b"), td("c"), td("d", deps=["e"]), td("e"), td("f")]},
        closed={"f"}, done={"f"})
    views = {"a": st("a", Need.WORK, lease="me/w1"), "b": st("b", Need.REVIEW, pr={"url": "https://x/pull/7"}),
             "c": st("c", Need.MERGE)}
    rows = {r.task: r for r in task_rows(tree, views, NOW)}
    assert {t: r.group for t, r in rows.items()} == {
        "a": "In progress", "b": "Needs review", "c": "Awaiting merge", "d": "Waiting for dependencies",
        "e": "Needs work", "f": "Done"}
    html = render_tasks(list(rows.values()), NOW)
    assert html.index("In progress") < html.index("Needs review") < html.index("Needs work")
    assert 'href="https://x/pull/7">#7<' in html


def test_routes(tmp_path):
    p = Panel(tmp_path, lambda: (SimpleNamespace(tasks={}, closed=set(), done=set()), {}), clock=lambda: NOW)
    assert p.get("/")[0] == 200 and "<canvas" in p.get("/")[2]
    code, ctype, body = p.get("/api/agents?h=48")
    assert code == 200 and ctype == "application/json" and json.loads(body)["now"] == NOW
    assert p.get("/tasks")[0] == 200 and p.get("/x")[0] == 404
