"""Running the agent: one container (or local process) per attempt, driven over JSONL.

Protocol (a subset of Claude Code's `--input-format/--output-format stream-json`):
  * we write one JSON line per user message to stdin:
        {"type": "user", "message": {"role": "user", "content": "<text>"}}
  * the agent writes JSON lines to stdout; `{"type": "system", "subtype": "init", "session_id": ...}`
    gives the session id, and `{"type": "result", ...}` ends a turn.
After each `result` the supervisor runs the project's verify command. If it fails and repairs
remain, the failure log goes back as the next user message; otherwise stdin is closed and the
agent exits. The agent's own claim of success is never trusted.

Liveness: any stdout line counts. No output for `stall` seconds, or the wall-clock limit, or a
cancel (lease lost, shutdown) kills the whole process tree (and the container).

Runtimes:
  * local: the agent CLI runs on this machine, as you, in the worktree.
  * container: the agent CLI runs on this machine (your login, transcripts here), but with the
    container-tools plugin, so its tools act only inside a container made for the attempt from
    the project's image and removed after it. The worktree, its git directory and the task,
    out and home directories are mounted at their own paths, so every path means the same on
    both sides; `mounts` adds caches and the like.
  * docker: the agent CLI itself in a container (kept, unused).

Agent CLIs: claude (above), or codex (`cli = "codex"`): one `codex exec --json` process per turn,
the prompt on stdin, later turns as `codex exec resume <thread> -`; after each completed turn the
same verify/repair loop. In the container runtime Codex keeps its login and sessions on this
machine but executes everything (commands, file reads and patches) through `codex-exec-server`
running inside the attempt's container: a per-attempt CODEX_HOME holds an environments.toml whose
only environment spawns `docker exec -i <container> codex-exec-server --listen stdio` (program and
args), so there is no listener and no host fallback. Codex's own sandbox (bubblewrap) cannot run in a container and
is off there (`-s danger-full-access`): the container is the sandbox.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .agentchoice import AgentChoice, cli_args
from .capacity import CodexSessionTail, UsageUnknown, parse_claude_stream, parse_codex_session
from .config import AgentConfig
from .events import NOWHERE, Events

log = logging.getLogger(__name__)

# The container-tools plugin, shipped inside this package.
PLUGIN_DIR = Path(__file__).resolve().parent / "container-tools"

# Where the codex exec-server binary is mounted in the attempt's container.
EXEC_SERVER_IN_CONTAINER = "/opt/afe-fleet/codex-exec-server"

# The attempt's container only has to stay up: the tools exec into it.
KEEPALIVE = "trap 'exit 0' TERM INT; while :; do sleep 3600 & wait $!; done"

WRAP_UP = ("Time is almost up. Commit what you have now, write {out_dir}/result.json (or "
           "{out_dir}/review.json) describing what is done and what is not, and stop.")


@dataclass
class Workspace:
    root: Path

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def task(self) -> Path:
        return self.root / "task"

    @property
    def out(self) -> Path:
        return self.root / "out"

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def transcript(self) -> Path:
        return self.root / "transcript.jsonl"

    def create(self) -> Workspace:
        for d in (self.task, self.out, self.home):
            d.mkdir(parents=True, exist_ok=True)
        return self


@dataclass
class Verify:
    ok: bool
    log: str
    final: bool = False  # no repair turn, even if not ok (the agent reported the task broken)
    repair: str = ""  # the repair turn's whole message, if not the default "verify failed" one
    ran: bool = True  # False: not run (the attempt was cut off), so `ok` says nothing about the tree

    def repair_message(self) -> str:
        return self.repair or ("The verify command failed. Fix it, commit, and finish again.\n\n"
                               f"```\n{self.log[-6000:]}\n```")


@dataclass
class AgentRun:
    reason: str  # "exit" | "stall" | "timeout" | "cancelled" | "error"
    exit_code: int | None
    session_id: str | None = None
    turns: int = 0
    verify: Verify | None = None
    errors: list[str] = field(default_factory=list)
    # the subscription refused the agent (a `rate_limit_event` with status "rejected"): when the
    # spent window resets, epoch seconds; the worker claims nothing before then
    limited_until: float | None = None


UNKNOWN_RESET = 600.0  # seconds to pause after a refusal that gives no reset time


def rejected_until(info: dict, now: float | None = None) -> float | None:
    """When the rate limit in a Claude `rate_limit_event`'s `rate_limit_info` lifts, if it was
    refused (`status: "rejected"`, overall or in a window): the latest `resetsAt` among the
    refused windows, epoch seconds, read from the event, never from the message text; a refusal
    that gives no reset time lifts `UNKNOWN_RESET` seconds after `now`. None while requests are
    allowed."""
    times = []
    refused = info.get("status") == "rejected"
    if refused:
        times.append(info.get("resetsAt"))
    for w in (info.get("unifiedWindows") or {}).values():
        if isinstance(w, dict) and w.get("status") == "rejected":
            refused = True
            times.append(w.get("resetsAt"))
    nums = [float(t) for t in times if isinstance(t, (int, float)) and not isinstance(t, bool)]
    if nums:
        return max(nums)
    return (time.time() if now is None else now) + UNKNOWN_RESET if refused else None


class Runtime:
    def __init__(self, cfg: AgentConfig, image: str | None, name: str, label: str,
                 identity: tuple[str, str] | None = None, prepare: list[str] | None = None):
        self.cfg = cfg
        self.image = image
        self.name = name  # container name; unique per worker slot
        self.label = label
        self.identity = identity  # (name, email) for the agent's commits in a container
        self.prepare = prepare  # project.toml `prepare`: run in the worktree before the agent
        self.events: Events = NOWHERE  # the attempt's event log (events.py)
        self.usage = None  # capacity.Usage: what the agent's output says about the subscription

    def paths(self, ws: Workspace) -> dict[str, str]:
        """Where the agent sees the task files and writes its result, for the prompt."""
        if self.cfg.runtime in ("local", "container"):
            return {"task_dir": str(ws.task), "out_dir": str(ws.out)}
        return {"task_dir": "/task", "out_dir": "/out"}

    def plugin_dir(self) -> Path:
        return Path(os.path.expanduser(self.cfg.plugin_dir)) if self.cfg.plugin_dir else PLUGIN_DIR

    def agent_argv(self, ws: Workspace, extra: list[str] | None = None) -> tuple[list[str], dict[str, str], Path]:
        """The agent command line; `extra` (model, effort flags) goes after the configured command."""
        extra = extra or []
        if self.cfg.runtime == "local":
            # Runs as you, with your HOME: the agent CLI uses your normal login and settings.
            env = {**os.environ, **self.cfg.env, "AFE_WORK": str(ws.work), "AFE_TASK": str(ws.task),
                   "AFE_OUT": str(ws.out)}
            if self.cfg.isolate_home:
                env["HOME"] = str(ws.home)
            return [os.path.expanduser(a) for a in self.cfg.command] + extra, env, ws.work
        if not self.image:
            raise ValueError(f"project.toml has no image; the {self.cfg.runtime} runtime needs one")
        if self.cfg.runtime == "container":
            # Your login and settings, as for local; the plugin sends the tools to the container
            # start() made (it never creates one) and removes every other tool and MCP server.
            env = {**os.environ, "AFE_WORK": str(ws.work), "AFE_TASK": str(ws.task), "AFE_OUT": str(ws.out),
                   "CONTAINER_TOOLS_CONTAINER": self.name, "CONTAINER_TOOLS_IMAGE": "",
                   "CONTAINER_TOOLS_WORKDIR": str(ws.work), "CONTAINER_TOOLS_PERMISSIONS": "allow"}
            argv = [os.path.expanduser(a) for a in self.cfg.command]
            argv += ["--plugin-dir", str(self.plugin_dir()), "--strict-mcp-config", *extra]
            return argv, env, ws.work
        argv = ["docker", "run", "--rm", "-i", "--name", self.name, "--label", f"afe-fleet={self.label}",
                "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "-w", "/work",
                "-v", f"{ws.work}:/work", "-v", f"{ws.task}:/task:ro", "-v", f"{ws.out}:/out",
                "-v", f"{ws.home}:/home/agent", "-e", "HOME=/home/agent"]
        for m in self.cfg.mounts:
            argv += ["-v", os.path.expanduser(m)]
        for k, v in self.cfg.env.items():
            argv += ["-e", f"{k}={v}"]
        argv += [*self.cfg.docker_args, self.image, *self.cfg.command, *extra]
        return argv, dict(os.environ), ws.root

    def _container_args(self, ws: Workspace, name: str) -> list[str]:
        """`docker run` options for the container runtime: the attempt's directories at their own
        paths (the worktree's git directory too, so commits work), as you, nothing extra allowed."""
        args = ["--name", name, "--label", f"afe-fleet={self.label}", "--init",
                "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "-w", str(ws.work), "-e", f"HOME={ws.home}"]
        if self.cfg.network:
            args += ["--network", self.cfg.network]
        if self.cfg.cpus:
            args += ["--cpus", f"{self.cfg.cpus:g}"]
        mounts = [f"{ws.work}:{ws.work}", f"{ws.task}:{ws.task}:ro", f"{ws.out}:{ws.out}", f"{ws.home}:{ws.home}"]
        common = _git_common_dir(ws.work)
        if common is not None and not common.is_relative_to(ws.work):
            mounts.append(f"{common}:{common}")
        if self.cfg.cli == "codex":
            mounts.append(f"{self.codex_exec_server()}:{EXEC_SERVER_IN_CONTAINER}:ro")
        mounts += [os.path.expanduser(m) for m in self.cfg.mounts]
        for m in mounts:
            args += ["-v", m]
        env = dict(self.cfg.env)
        if self.identity:
            name_, email = self.identity
            env.update(GIT_AUTHOR_NAME=name_, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name_,
                       GIT_COMMITTER_EMAIL=email)
        for k, v in env.items():
            args += ["-e", f"{k}={v}"]
        return args + list(self.cfg.docker_args)

    # -- codex --------------------------------------------------------------------------------

    def codex_exec_server(self) -> Path:
        """The static codex-exec-server binary to mount: configured, or the one shipped next to codex."""
        if self.cfg.codex_exec_server:
            p = Path(os.path.expanduser(self.cfg.codex_exec_server))
        else:
            exe = shutil.which(os.path.expanduser(self.cfg.command[0]))
            if not exe:
                raise ValueError(f"{self.cfg.command[0]} is not on PATH")
            p = Path(exe).resolve().parent / "codex-exec-server"
        if not p.is_file():
            raise ValueError(f"no codex-exec-server at {p}; set [agent] codex_exec_server")
        return p

    def codex_env(self, ws: Workspace) -> dict[str, str]:
        """The environment for each codex process. In the container runtime this writes the
        attempt's CODEX_HOME: the login shared with yours (symlinks, so refreshes stay serialized
        on the same lock files), a copy of your config, and the container as the only environment.

        A workaround (Codex 0.167): a stdio exec-server (`program`/`args`) can only be named in
        $CODEX_HOME/environments.toml (codex-rs/exec-server/src/environment_toml.rs), with no path
        override or -c key. CODEX_EXEC_SERVER_URL and the app-server's environment/add take only a
        WebSocket URL, the former with no auth at all, the latter's bearer token only over wss:// or
        loopback; either would need container networking and an open port."""
        env = {**os.environ, "AFE_WORK": str(ws.work), "AFE_TASK": str(ws.task), "AFE_OUT": str(ws.out)}
        if self.cfg.runtime == "local":
            env.update(self.cfg.env)
            if self.cfg.isolate_home:
                env["HOME"] = str(ws.home)
            return env
        if not self.image:
            raise ValueError("project.toml has no image; the container runtime needs one")
        mine = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        home = ws.root / "codex-home"
        home.mkdir(parents=True, exist_ok=True)
        for name in ("auth.json", "auth.lock", "auth.json.lock"):
            if not (home / name).is_symlink():
                (home / name).symlink_to(mine / name)
        for name in ("config.toml", "AGENTS.md"):
            if (mine / name).is_file() and not (home / name).exists():
                shutil.copyfile(mine / name, home / name)
        docker = shutil.which("docker") or "docker"
        args = ["exec", "-i", "-w", str(ws.work), self.name, EXEC_SERVER_IN_CONTAINER, "--listen", "stdio"]
        (home / "environments.toml").write_text(
            'default = "container"\ninclude_local = false\n\n[[environments]]\nid = "container"\n'
            f"program = {json.dumps(docker)}\nargs = {json.dumps(args)}\n")
        env["CODEX_HOME"] = str(home)
        return env

    def codex_argv(self, extra: list[str], session: str | None) -> list[str]:
        """One turn: a new session reading the prompt from stdin, or `resume <session>`."""
        argv = [os.path.expanduser(a) for a in self.cfg.command]
        if self.cfg.runtime == "container":
            argv += ["-s", "danger-full-access"]  # runs only inside the container, which is the sandbox
        argv += extra
        return argv + (["resume", session, "-"] if session else ["-"])

    def start(self, ws: Workspace) -> None:
        """Before the agent: in the container runtime, create and start the attempt's container
        (pulling the image if needed); then run the project's `prepare` command in the worktree,
        where the tools run (in that container, else on this machine). Raises RuntimeError with
        the failing command's output."""
        if self.cfg.runtime == "container":
            argv = ["docker", "run", "-d", *self._container_args(ws, self.name), "--entrypoint", "/bin/sh",
                    self.image, "-c", KEEPALIVE]
            with self.events.span("container-start", image=self.image, container=self.name):
                _run_or_raise("docker run", argv, None, 900)
        if self.prepare:
            if not (isinstance(self.prepare, list) and all(isinstance(a, str) for a in self.prepare)):
                raise RuntimeError("project.toml prepare must be a list of strings")
            if self.cfg.runtime == "container":
                argv, cwd = ["docker", "exec", "-w", str(ws.work), self.name, *self.prepare], None
            else:
                argv, cwd = list(self.prepare), ws.work
            with self.events.span("prepare"):
                _run_or_raise("prepare", argv, cwd, 900)

    def stop(self) -> None:
        """Container runtime: remove the attempt's container. Never raises."""
        if self.cfg.runtime == "container":
            with self.events.span("container-stop"):
                try:
                    subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=120)
                except (OSError, subprocess.TimeoutExpired) as e:
                    log.warning("could not remove container %s: %s", self.name, e)

    def verify_argv(self, ws: Workspace, cmd: list[str]) -> tuple[list[str], Path]:
        if self.cfg.runtime == "local":
            return cmd, ws.work
        if self.cfg.runtime == "container":
            # a fresh container from the same image and mounts: nothing the agent left running
            return ["docker", "run", "--rm", *self._container_args(ws, self.name + "-verify"), self.image,
                    *cmd], ws.work
        return (["docker", "run", "--rm", "--name", self.name + "-verify", "--label", f"afe-fleet={self.label}",
                 "--user", f"{os.getuid()}:{os.getgid()}", "-w", "/work", "-v", f"{ws.work}:/work",
                 "-e", "HOME=/tmp", self.image, *cmd], ws.root)

    def kill(self, verify: bool = False) -> None:
        """Kill the agent's container, or with `verify` the verify container."""
        if self.cfg.runtime in ("docker", "container"):
            subprocess.run(["docker", "kill", self.name + ("-verify" if verify else "")], capture_output=True,
                           timeout=60)

    def remove_strays(self) -> None:
        """Containers are children of the docker daemon, not of us: a crashed worker leaves
        them running. Remove any with this slot's name before starting."""
        if self.cfg.runtime in ("docker", "container"):
            for n in (self.name, self.name + "-verify"):
                subprocess.run(["docker", "rm", "-f", n], capture_output=True, timeout=60)


def _run_or_raise(what: str, argv: list[str], cwd: Path | None, timeout: float) -> None:
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{what} timed out") from None
    except OSError as e:
        raise RuntimeError(f"{what} could not run: {e}") from None
    if p.returncode != 0:
        raise RuntimeError(f"{what} failed (exit {p.returncode}): {(p.stderr + p.stdout).strip()[-2000:]}")


def _git_common_dir(work: Path) -> Path | None:
    """The repository directory a worktree's `.git` file points into, or None."""
    try:
        p = subprocess.run(["git", "-C", str(work), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


NOT_RUN_LIMITED = Verify(False, "not run: the usage limit stopped the agent before it finished", final=True, ran=False)


def run_verify(rt: Runtime, ws: Workspace, cmd: list[str] | None, timeout: float) -> Verify:
    if not cmd:
        return Verify(True, "no verify command")
    argv, cwd = rt.verify_argv(ws, cmd)
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           start_new_session=True)
    except subprocess.TimeoutExpired as e:
        rt.kill(verify=True)
        return Verify(False, f"verify timed out after {timeout:.0f}s\n{(e.stdout or '')[-4000:]}")
    out = (p.stdout + p.stderr)[-8000:]
    return Verify(p.returncode == 0, out)


def _kill_tree(proc: subprocess.Popen, rt: Runtime, grace: float = 10) -> None:
    rt.kill()
    _kill_group(proc, grace)


def _kill_group(proc: subprocess.Popen, grace: float = 10) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(30)


def _detail(inp: object) -> str:
    """What a tool call is about, in a line: the command, the file, or its description."""
    if isinstance(inp, dict):
        for k in ("command", "file_path", "notebook_path", "path", "pattern", "description", "prompt", "url"):
            if isinstance(inp.get(k), str):
                return inp[k].replace("\n", " ")[:160]
    return ""


def claude_tool_events(ev: Events, msg: dict) -> None:
    """Tool spans from Claude's stream-json: a `tool_use` begins one, its `tool_result` ends it."""
    content = (msg.get("message") or {}).get("content")
    if not isinstance(content, list):
        return
    for c in content:
        if not isinstance(c, dict):
            continue
        if msg.get("type") == "assistant" and c.get("type") == "tool_use":
            ev.begin("tool", id=c.get("id"), name=c.get("name"), detail=_detail(c.get("input")))
        elif msg.get("type") == "user" and c.get("type") == "tool_result":
            ev.end("tool", id=c.get("tool_use_id"), error=bool(c.get("is_error")))


def codex_tool_events(ev: Events, msg: dict) -> None:
    """Tool spans from Codex's --json: an item that starts and completes (commands, patches, MCP
    calls, searches) is one; messages and reasoning only complete."""
    item = msg.get("item") if isinstance(msg.get("item"), dict) else None
    if item is None or item.get("type") in ("agent_message", "reasoning"):
        return
    if msg.get("type") == "item.started":
        detail = item.get("command") or ", ".join(str(c.get("path")) for c in item.get("changes") or []
                                                  if isinstance(c, dict))
        ev.begin("tool", id=item.get("id"), name=item.get("type"), detail=str(detail).replace("\n", " ")[:160])
    elif msg.get("type") == "item.completed":
        ev.end("tool", id=item.get("id"), status=item.get("status"), exit=item.get("exit_code"))


def _claude_tokens(u: object) -> dict | None:
    if not isinstance(u, dict):
        return None
    return {"input": u.get("input_tokens"), "output": u.get("output_tokens"),
            "cache_read": u.get("cache_read_input_tokens"), "cache_write": u.get("cache_creation_input_tokens")}


def _codex_tokens(u: object) -> dict | None:
    if not isinstance(u, dict):
        return None
    return {"input": u.get("input_tokens"), "output": u.get("output_tokens"),
            "cache_read": u.get("cached_input_tokens"), "reasoning": u.get("reasoning_output_tokens")}


# Claude Code's tools that start more model sessions from one agent: subagents (Agent, formerly
# Task) and workflows. Denied unless [agent] subagents = true (config.AgentConfig.subagents).
SUBAGENT_TOOLS = ["Agent", "Task", "Workflow"]


def claude_args(cfg, choice: AgentChoice | None) -> list[str]:
    """Flags after the configured claude command: the subagent tools denied, then model and effort.
    The deny list comes first: --disallowedTools takes any number of values, up to the next flag."""
    deny = [] if cfg.subagents else ["--disallowedTools", *SUBAGENT_TOOLS]
    return deny + cli_args(choice or AgentChoice(), cfg.model_args, cfg.effort_args)


def user_message(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"


def run_agent(rt: Runtime, ws: Workspace, prompt: str, *, verify: Callable[[], Verify],
              cancel: threading.Event, repairs: int | None = None,
              choice: AgentChoice | None = None) -> AgentRun:
    if rt.cfg.cli == "codex":
        return run_codex(rt, ws, prompt, verify=verify, cancel=cancel, repairs=repairs, choice=choice)
    cfg = rt.cfg
    repairs = cfg.repairs if repairs is None else repairs
    argv, env, cwd = rt.agent_argv(ws, claude_args(cfg, choice))
    rt.remove_strays()
    try:
        rt.start(ws)
    except RuntimeError as e:
        rt.stop()
        return AgentRun("error", None, errors=[f"cannot start the attempt: {e}"])
    ev = rt.events
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True, text=True, bufsize=1)
    except OSError as e:
        rt.stop()
        return AgentRun("error", None, errors=[f"cannot start agent: {e}"])
    ev.begin("agent", cli="claude", **_model_fields(choice, argv))

    run = AgentRun("exit", None)
    last_output = [time.monotonic()]
    results: list[dict] = []
    turn_done = threading.Condition()

    def reader() -> None:
        with ws.transcript.open("a") as tr:
            for line in proc.stdout:
                last_output[0] = time.monotonic()
                tr.write(line if line.endswith("\n") else line + "\n")
                tr.flush()
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "system" and msg.get("subtype") == "init":
                    run.session_id = msg.get("session_id") or run.session_id
                claude_tool_events(ev, msg)
                if msg.get("type") == "rate_limit_event":
                    info = msg.get("rate_limit_info") or {}
                    if rt.usage is not None:
                        rt.usage.observe(parse_claude_stream(info, time.time()), "stream")
                    until = rejected_until(info)
                    if until is not None:
                        run.limited_until = max(run.limited_until or 0.0, until)
                if msg.get("type") == "result":
                    ev.end("turn", cost=msg.get("total_cost_usd"), error=bool(msg.get("is_error")),
                           tokens=_claude_tokens(msg.get("usage")))
                    with turn_done:
                        results.append(msg)
                        turn_done.notify_all()
        with turn_done:
            turn_done.notify_all()

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    def send(text: str) -> bool:
        try:
            ev.begin("turn")
            proc.stdin.write(user_message(text))
            proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    send(prompt)
    start = time.monotonic()
    wrapped = False
    seen = 0
    try:
        while True:
            with turn_done:
                turn_done.wait(1.0)
                new_results = len(results) > seen
            now = time.monotonic()
            if new_results:
                seen = len(results)
                run.turns = seen
                if run.limited_until is not None:
                    # the usage limit cut the agent off mid-task: checking its half-done tree only
                    # costs time (a check on unfinished proofs can run for hours) and cannot pass
                    run.verify = NOT_RUN_LIMITED
                else:
                    with ev.span("verify") as end:
                        run.verify = verify()
                        end["ok"] = run.verify.ok
                # a refused agent answers every repair turn with the same refusal
                if run.verify.ok or run.verify.final or repairs <= 0 or wrapped or run.limited_until is not None:
                    proc.stdin.close()
                else:
                    repairs -= 1
                    if not send(run.verify.repair_message()):
                        proc.stdin.close()
                last_output[0] = time.monotonic()  # verify time is not agent silence
            if proc.poll() is not None and not t.is_alive():
                break
            if cancel.is_set():
                run.reason = "cancelled"
                break
            if now - last_output[0] > cfg.stall:
                run.reason = "stall"
                break
            if now - start > cfg.max_wall + 300:
                run.reason = "timeout"
                break
            if not wrapped and now - start > cfg.max_wall:
                wrapped = True
                if not proc.stdin.closed:
                    send(WRAP_UP.format(**rt.paths(ws)))
    finally:
        if proc.poll() is None:
            if run.reason == "exit":  # stdin closed; give it a moment to exit by itself
                try:
                    proc.wait(60)
                except subprocess.TimeoutExpired:
                    pass
            _kill_tree(proc, rt)
        else:
            # always sweep the group: tools leave pollers and daemons behind
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        t.join(10)
        ev.end("agent", reason=run.reason, exit=proc.returncode, turns=run.turns)
        rt.stop()
    run.exit_code = proc.returncode
    return run


# -- codex ----------------------------------------------------------------------------------------


@dataclass
class _Turn:
    exit_code: int | None = None
    session_id: str | None = None
    completed: bool = False  # a turn.completed event arrived
    stop: str | None = None  # "cancelled" | "stall" | "timeout" | "error": end the run
    wrap: bool = False  # the wall-clock limit passed mid-turn; the turn was interrupted
    error: str | None = None
    usage: dict | None = None  # tokens, from turn.completed


def _codex_turn(rt: Runtime, ws: Workspace, argv: list[str], env: dict[str, str], message: str,
                cancel: threading.Event, start: float, wrapped: bool) -> _Turn:
    """Run one `codex exec --json` turn: the message on stdin, events to the transcript."""
    cfg = rt.cfg
    turn = _Turn()
    try:
        proc = subprocess.Popen(argv, cwd=ws.work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True, text=True, bufsize=1)
    except OSError as e:
        turn.stop, turn.error = "error", f"cannot start agent: {e}"
        return turn
    last_output = [time.monotonic()]

    def reader() -> None:
        with ws.transcript.open("a") as tr:
            for line in proc.stdout:
                last_output[0] = time.monotonic()
                tr.write(line if line.endswith("\n") else line + "\n")
                tr.flush()
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue  # codex's own notices on stderr
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("type")
                codex_tool_events(rt.events, msg)
                if kind == "thread.started":
                    turn.session_id = msg.get("thread_id") or turn.session_id
                elif kind == "turn.completed":
                    turn.completed = True
                    turn.usage = msg.get("usage")
                elif kind == "turn.failed":
                    turn.error = json.dumps(msg.get("error"))[:2000]
                elif kind == "error":
                    turn.error = str(msg.get("message"))[:2000]

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        proc.stdin.write(message)
        proc.stdin.close()
    except (BrokenPipeError, OSError, ValueError):
        pass
    tail = CodexSessionTail(env.get("CODEX_HOME")) if rt.usage is not None and rt.cfg.runtime == "container" else None
    next_tail = 0.0

    def follow_usage() -> None:
        # Best effort: a usage report we cannot read must never fail the attempt.
        if tail is not None and (rl := tail.poll()):
            try:
                rt.usage.observe(parse_codex_session(rl, time.time()), "stream")
            except UsageUnknown as e:
                log.warning("codex session usage unreadable: %s", e)

    while proc.poll() is None or t.is_alive():
        t.join(1.0)
        now = time.monotonic()
        if now >= next_tail:
            follow_usage()
            next_tail = now + 15
        if cancel.is_set():
            turn.stop = "cancelled"
        elif now - last_output[0] > cfg.stall:
            turn.stop = "stall"
        elif now - start > cfg.max_wall + 300:
            turn.stop = "timeout"
        elif not wrapped and now - start > cfg.max_wall:
            turn.wrap = True
        else:
            continue
        break
    if proc.poll() is None:
        _kill_group(proc)
    t.join(10)
    follow_usage()
    turn.exit_code = proc.returncode
    return turn


def _model_fields(choice: AgentChoice | None, argv: list[str]) -> dict:
    """The model and effort an agent runs with, for its `agent` event: the choice's, else the
    command line's (`-m`/`--model`; Codex keeps the model of its configured command)."""
    model = choice.model if choice else None
    for flag, value in zip(argv, argv[1:]):
        if model is None and flag in ("-m", "--model"):
            model = value
    return {"model": model, "effort": choice.effort if choice else None}


def run_codex(rt: Runtime, ws: Workspace, prompt: str, *, verify: Callable[[], Verify],
              cancel: threading.Event, repairs: int | None = None,
              choice: AgentChoice | None = None) -> AgentRun:
    """The supervisor for Codex: one process per turn, verify after each completed turn, repairs
    and the wrap-up as resumed turns of the same session."""
    cfg = rt.cfg
    repairs = cfg.repairs if repairs is None else repairs
    extra = cli_args(choice or AgentChoice(cli="codex"), cfg.model_args, cfg.effort_args)
    env = rt.codex_env(ws)
    rt.remove_strays()
    try:
        rt.start(ws)
    except RuntimeError as e:
        rt.stop()
        return AgentRun("error", None, errors=[f"cannot start the attempt: {e}"])
    run = AgentRun("exit", None)
    start = time.monotonic()
    message, wrapped = prompt, False
    ev = rt.events
    ev.begin("agent", cli="codex", **_model_fields(choice, [*cfg.command, *extra]))
    try:
        while True:
            ev.begin("turn")
            turn = _codex_turn(rt, ws, rt.codex_argv(extra, run.session_id), env, message, cancel, start, wrapped)
            ev.end("turn", completed=turn.completed, exit=turn.exit_code, stop=turn.stop,
                   tokens=_codex_tokens(turn.usage))
            run.exit_code = turn.exit_code
            run.session_id = turn.session_id or run.session_id
            if turn.error:
                run.errors.append(turn.error)
            if turn.stop:
                run.reason = turn.stop
                break
            if turn.wrap:
                wrapped = True
                if run.session_id is None:
                    run.reason = "timeout"
                    break
                message = WRAP_UP.format(**rt.paths(ws))
                continue
            if not turn.completed:  # exited without finishing the turn
                break
            run.turns += 1
            with ev.span("verify") as end:
                run.verify = verify()
                end["ok"] = run.verify.ok
            if run.verify.ok or run.verify.final or repairs <= 0 or wrapped or run.session_id is None:
                break
            if time.monotonic() - start > cfg.max_wall:
                break
            repairs -= 1
            message = run.verify.repair_message()
    finally:
        ev.end("agent", reason=run.reason, exit=run.exit_code, turns=run.turns)
        rt.stop()
    return run
