"""A stand-in for the agent CLI, speaking the same JSONL protocol.

FAKE_AGENT selects the behaviour:
  work         write solution.txt ("ok"), commit, result.json success
  fix          first turn writes a wrong solution; the repair turn fixes it
  nothing      change nothing; result.json failure
  partial      write solution.txt, commit, result.json partial
  verified     change nothing; result.json success (the branch already holds the work)
  uncommitted  write solution.txt but do not commit (the worker commits it)
  approve      review.json approve
  changes      review.json changes
  forget       the first turn writes no review.json; a later one approves
  no_verdict   never writes review.json
  hang         print init, then never answer
  spec_broken  change nothing; result.json spec_broken with a well-formed spec_issue
  spec_broken_bare     change nothing; result.json spec_broken without a spec_issue
  spec_broken_partial  write wrong.txt, commit, result.json spec_broken (verify fails)
  spec_broken_scope    as spec_broken_partial; a repair turn removes wrong.txt
  limit        the subscription refuses: a rejected rate_limit_event (resetsAt from
               FAKE_AGENT_RESETS_AT; none if it is empty) and the synthetic 429 result, as
               Claude Code sends them
  limit_after_work  write solution.txt and commit it, then the subscription refuses
  limit_spec_broken  result.json spec_broken with a well-formed spec_issue, then the subscription refuses
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

mode = os.environ.get("FAKE_AGENT", "work")
work = Path(os.environ.get("AFE_WORK", "."))
out = Path(os.environ.get("AFE_OUT", "."))


def emit(obj):
    print(json.dumps(obj), flush=True)


def commit(msg):
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=work, check=True)


if os.environ.get("FAKE_AGENT_TASK_LOG"):  # lets tests see the task files the agent got
    task = Path(os.environ["AFE_TASK"])
    with open(os.environ["FAKE_AGENT_TASK_LOG"], "a") as f:
        f.write(json.dumps({p.name: p.read_bytes().hex() if p.is_file() else "<dir>"
                            for p in sorted(task.iterdir())}) + "\n")
if os.environ.get("FAKE_AGENT_ARGV_LOG"):  # lets tests see the flags the worker passed
    with open(os.environ["FAKE_AGENT_ARGV_LOG"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
emit({"type": "system", "subtype": "init", "session_id": f"fake-{os.getpid()}"})
turn = 0
for line in sys.stdin:
    msg = json.loads(line)
    if os.environ.get("FAKE_AGENT_PROMPT_LOG"):  # lets tests see what the worker sent each turn
        with open(os.environ["FAKE_AGENT_PROMPT_LOG"], "a") as f:
            f.write(json.dumps(msg["message"]["content"]) + "\n")
    assert msg["type"] == "user"
    turn += 1
    if mode == "hang":
        time.sleep(3600)
    if mode in ("limit", "limit_after_work", "limit_spec_broken"):
        if mode == "limit_spec_broken":
            (out / "result.json").write_text(json.dumps({
                "outcome": "spec_broken", "summary": "the task cannot be done as written",
                "spec_issue": {"kind": "paths_too_narrow", "evidence": "TASK.md:1 needs spec/X.lean",
                               "suggested_fix": "add spec/X.lean to paths"}}))
        if mode == "limit_after_work":
            (work / "solution.txt").write_text("ok\n")
            commit("solve, then hit the limit")
        raw = os.environ.get("FAKE_AGENT_RESETS_AT", "0")
        resets = int(raw) if raw else None
        info = {"status": "rejected", "rateLimitType": "five_hour",
                "unifiedWindows": {"five_hour": {"utilization": 1, "status": "rejected"},
                                   "seven_day": {"utilization": 0.5, "status": "allowed"}}}
        if resets is not None:
            info["resetsAt"] = resets
            info["unifiedWindows"]["five_hour"]["resetsAt"] = resets
            info["unifiedWindows"]["seven_day"]["resetsAt"] = resets + 86400
        emit({"type": "rate_limit_event", "rate_limit_info": info})
        emit({"type": "assistant", "message": {"model": "<synthetic>", "content": [
            {"type": "text", "text": "You've hit your 5-hour limit"}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
              "result": "You've hit your 5-hour limit", "num_turns": turn})
        continue
    if mode in ("work", "uncommitted"):
        (work / "solution.txt").write_text("ok\n")
        with (work / "attempts.txt").open("a") as f:  # every attempt changes something
            f.write(f"attempt by pid {os.getpid()}\n")
        if mode == "work":
            commit("solve")
        (out / "result.json").write_text(json.dumps({"outcome": "success", "summary": "wrote solution.txt"}))
    elif mode == "fix":
        (work / "solution.txt").write_text("wrong\n" if turn == 1 else "ok\n")
        commit(f"attempt {turn}")
        (out / "result.json").write_text(json.dumps({"outcome": "success", "summary": f"turn {turn}"}))
    elif mode == "partial":
        (work / "solution.txt").write_text("ok\n")
        commit("solve, but call it partial")
        (out / "result.json").write_text(json.dumps({"outcome": "partial", "summary": "most of it"}))
    elif mode == "verified":
        (out / "result.json").write_text(json.dumps({"outcome": "success", "summary": "already done; re-verified"}))
    elif mode == "nothing":
        (out / "result.json").write_text(json.dumps({"outcome": "failure", "debug": "could not do it"}))
    elif mode.startswith("spec_broken"):
        if mode in ("spec_broken_partial", "spec_broken_scope") and turn == 1:
            (work / "wrong.txt").write_text("half\n")
            commit("half of it, then found the task broken")
        elif mode == "spec_broken_scope":
            subprocess.run(["git", "rm", "-q", "wrong.txt"], cwd=work, check=True)
            commit("undo the change outside the task's paths")
        res = {"outcome": "spec_broken", "summary": "the task cannot be done as written"}
        if mode != "spec_broken_bare":
            res["spec_issue"] = {"kind": "paths_too_narrow", "evidence": "TASK.md:1 needs spec/X.lean",
                                 "suggested_fix": "add spec/X.lean to paths"}
        (out / "result.json").write_text(json.dumps(res))
    elif mode in ("approve", "changes") or (mode == "forget" and turn > 1):
        verdict = "approve" if mode == "forget" else mode
        (out / "review.json").write_text(json.dumps({"verdict": verdict, "summary": f"fake review: {verdict}",
                                                     "comments": [{"path": "solution.txt", "line": 1,
                                                                   "body": "looked at it"}]}))
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"turn {turn}"}]}})
    emit({"type": "result", "subtype": "success", "num_turns": turn})
