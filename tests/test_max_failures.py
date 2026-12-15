"""`max_failures`: after that many failed attempts the task's work is no longer claimed, until the
task is edited (docs/DESIGN.md section 2)."""

from conftest import FakeForge, edit_repo
from test_e2e import make_admin, make_worker, status
from test_spec_broken import FAR_FUTURE, only_a, tree

from afe_fleet.coord import Want, eligible, out_of_failures
from afe_fleet.model import Need

TOML = 'paths = ["solution.txt", "attempts.txt"]\n'


def test_the_task_stops_after_max_failures(world):
    only_a(world)
    edit_repo(world.config_repo, {"tasks/demo/a/task.toml": TOML + "max_failures = 1\n"})
    forge = FakeForge()
    carol = make_worker(world, "carol", "nothing", forge)
    assert carol.run_once()
    st = status(world, "demo/a")
    assert st.core.need is Need.WORK and st.core.strikes == 1

    t = tree(world)
    assert out_of_failures(t.tasks["demo/a"], st) == 1
    assert eligible(t.tasks["demo/a"], st, Want("dave", kinds=("work",)), set(), now=FAR_FUTURE) is None
    md = make_admin(world, forge).status_md()
    assert "| `demo/a` | stopped |" in md and "1 (max 1)" in md

    # editing the task lifts the stop; its strikes stay
    edit_repo(world.config_repo, {"tasks/demo/a/task.toml": TOML + "max_failures = 2\n"})
    t = tree(world)
    assert out_of_failures(t.tasks["demo/a"], st) is None
    assert eligible(t.tasks["demo/a"], st, Want("dave", kinds=("work",)), set(), now=FAR_FUTURE) == "work"
    bob = make_worker(world, "bob", "work", forge)
    assert bob.run_once()
    assert status(world, "demo/a").core.need is Need.REVIEW


def test_below_the_cap_or_without_one_the_task_is_retried(world):
    only_a(world)
    carol = make_worker(world, "carol", "nothing")
    assert carol.run_once()
    st = status(world, "demo/a")
    t = tree(world)
    assert out_of_failures(t.tasks["demo/a"], st) is None  # no max_failures: retried for ever
    assert eligible(t.tasks["demo/a"], st, Want("dave", kinds=("work",)), set(), now=FAR_FUTURE) == "work"

    edit_repo(world.config_repo, {"tasks/demo/a/task.toml": TOML + "max_failures = 2\n"})
    t = tree(world)
    assert out_of_failures(t.tasks["demo/a"], st) is None  # 1 strike of 2


def test_max_failures_from_project_toml_and_bad_values(world):
    only_a(world)
    carol = make_worker(world, "carol", "nothing")
    assert carol.run_once()
    st = status(world, "demo/a")
    td = tree(world).tasks["demo/a"]
    for bad in (0, -1, True, "1", 1.0):
        td.meta["max_failures"] = bad
        assert out_of_failures(td, st) is None, bad
    del td.meta["max_failures"]
    td.project["max_failures"] = 1
    assert out_of_failures(td, st) == 1
    td.meta["max_failures"] = 3  # task.toml wins
    assert out_of_failures(td, st) is None
