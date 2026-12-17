"""Model levels: a task asks for a minimum level (`min_level`), a worker declares its model's
(`[worker] level`); tasks never name the models that may claim them."""

import pytest

from afe_fleet.agent import _model_fields
from afe_fleet.agentchoice import AgentChoice
from afe_fleet.config import HostConfig
from afe_fleet.configrepo import TaskDef
from afe_fleet.coord import Want, eligible, min_level
from afe_fleet.model import Core, Need
from afe_fleet.status import Status


def task(project=None, meta=None):
    return TaskDef("p/t", "spec", project or {}, meta or {})


def kind(td, want):
    return eligible(td, Status("p/t", Core(Need.WORK, 1, None, None, None)), want, set(), now=4e9)


def test_min_level_from_task_then_project():
    assert min_level(task()) == 0
    assert min_level(task({"min_level": 3})) == 3
    assert min_level(task({"min_level": 3}, {"min_level": 2})) == 2
    assert min_level(task({"min_level": "high"})) == 0  # not an integer: no requirement


def test_workers_claim_up_to_their_level():
    td = task({"min_level": 3})
    assert kind(td, Want("frontier", level=3)) == "work"
    assert kind(td, Want("better", level=4)) == "work"
    assert kind(td, Want("smaller", level=2)) is None
    assert kind(td, Want("undeclared")) == "work"  # no level declared: no limit
    assert kind(task(), Want("smaller", level=1)) == "work"


def test_host_config_level(tmp_path):
    p = tmp_path / "h.toml"
    p.write_text("[worker]\nlevel = 3\n")
    assert HostConfig.load("f", p).level == 3
    assert HostConfig.load("f", p, level=2).level == 2
    p.write_text("[worker]\nlevel = 0\n")
    with pytest.raises(ValueError, match="level"):
        HostConfig.load("f", p)


def test_agent_event_names_the_model():
    assert _model_fields(AgentChoice("claude-opus-5-5", "max"), ["claude", "-p"]) == \
        {"model": "claude-opus-5-5", "effort": "max"}
    assert _model_fields(AgentChoice(None, "xhigh", "codex"), ["codex", "exec", "--json", "-m", "gpt-6.2-sol"]) == \
        {"model": "gpt-6.2-sol", "effort": "xhigh"}
    assert _model_fields(None, ["claude"]) == {"model": None, "effort": None}
