"""The verify command's own timeout, and no verify of an attempt the usage limit cut off."""
import time

from conftest import FakeForge, edit_repo
from test_e2e import make_worker, status

from afe_fleet.model import Need


def _verify(world, cmd: str) -> None:
    edit_repo(world.config_repo, {"tasks/demo/project.toml":
                                  f'repo = "{world.code_repo}"\nbase = "main"\nverify = ["sh", "-c", {cmd!r}]\n'.replace("'", '"')})


def test_verify_runs_under_its_own_timeout_not_the_agents(world):
    """A check that never ends is killed after [agent] verify_timeout, however long max_wall is."""
    _verify(world, "sleep 120")
    forge = FakeForge()
    w = make_worker(world, "vic", "work", forge)
    w.host.agent.verify_timeout = 1
    t0 = time.monotonic()
    assert w.run_once()
    assert time.monotonic() - t0 < 60  # two runs (the attempt and its repair turn), each cut at 1 s
    st = status(world, "demo/a")
    assert st.core.need is Need.WORK and st.last["outcome"] == "partial"  # committed work, failed check
    assert "Verify: failed" in forge.prs[st.core.pr["number"]]["body"]


def test_an_attempt_cut_off_by_the_usage_limit_is_not_verified(world, monkeypatch, tmp_path):
    """The limit stops the agent mid-task: its tree is reported as a draft without running the
    check on it (a check of unfinished proofs can run for hours), and the PR says so."""
    marker = tmp_path / "verify-ran"
    _verify(world, f"touch {marker}; grep -q ok solution.txt")
    monkeypatch.setenv("FAKE_AGENT_RESETS_AT", str(int(time.time()) + 3600))
    forge = FakeForge()
    bob = make_worker(world, "bob", "limit_after_work", forge)
    assert bob.run_once()
    st = status(world, "demo/a")
    assert st.last["outcome"] == "partial" and st.core.strikes == 0
    assert not marker.exists()
    assert "Verify: not run: the usage limit stopped the agent" in forge.prs[st.core.pr["number"]]["body"]
