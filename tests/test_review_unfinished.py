"""Reviews that end without a verdict: the agent is sent back to finish in the same session, and a
worker whose reviews keep coming to nothing backs off instead of claiming the same one for ever."""

import json
import sys
from dataclasses import replace

import pytest

from afe_fleet.model import Need, Verdict
from afe_fleet.worker import review_verdict
from test_e2e import FakeForge, make_worker, status


@pytest.fixture
def forge(world):
    f = FakeForge()
    assert make_worker(world, "alice", "work", f).run_once()
    return f


def test_a_review_left_unfinished_is_finished_in_the_same_session(world, forge, monkeypatch, tmp_path):
    log = tmp_path / "prompts"
    monkeypatch.setenv("FAKE_AGENT_PROMPT_LOG", str(log))
    bob = make_worker(world, "bob", "forget", forge)
    assert bob.run_once()
    prompts = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(prompts) == 2 and "review.json has no verdict yet" in prompts[1]
    st = status(world, "demo/a")
    assert st.core.need is Need.MERGE and st.last["outcome"] == "approve"
    assert bob.infra_failures == 0


def test_a_finished_review_gets_no_second_turn(world, forge, monkeypatch, tmp_path):
    log = tmp_path / "prompts"
    monkeypatch.setenv("FAKE_AGENT_PROMPT_LOG", str(log))
    assert make_worker(world, "bob", "changes", forge).run_once()
    assert len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize("how", ["no verdict", "signed out"])
def test_two_reviews_without_a_verdict_back_the_worker_off(world, forge, monkeypatch, how):
    bob = make_worker(world, "bob", "no_verdict", forge)
    if how == "signed out":  # the CLI prints a line and exits, before any turn
        agent = replace(bob.host.agent, command=[sys.executable, "-c", "print('Error: Not logged in.')"])
        bob.host = replace(bob.host, agent=agent)
    waits = []
    monkeypatch.setattr(bob.stop, "wait", lambda t=None: waits.append(t))
    for n in (1, 2):
        assert bob.run_once()
        st = status(world, "demo/a")
        assert st.last["outcome"] == "abstain" and st.core.need is Need.REVIEW and st.core.lease is None
        assert bob.infra_failures == n and waits == []
    bob.run_once()
    assert waits == [600]


def test_a_verdict_ends_the_count(world, forge):
    bob = make_worker(world, "bob", "approve", forge)
    bob.infra_failures = 1
    assert bob.run_once() and bob.infra_failures == 0


@pytest.mark.parametrize("review", [None, {}, {"verdict": "abstain"}, {"verdict": None}, {"verdict": ["approve"]}])
def test_no_known_verdict_is_an_abstention(review):
    assert review_verdict(review) is Verdict.ABSTAIN
