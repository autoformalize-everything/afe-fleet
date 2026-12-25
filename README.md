# afe-fleet

Distributed, cooperatively coordinated agents that make progress on a tree of tasks.

Workers claim a task, run an agent in a container, and report a PR. Other workers review it.
An admin process merges approved, CI-green PRs, releases stuck leases and retires finished
tasks. Coordination runs over either a GitHub repo (one `task-lock/<task-id>` branch per task in
flight, compare-and-swap by push) or a small HTTP server; one fleet uses exactly one of the two.

- [`docs/DESIGN.md`](docs/DESIGN.md): the design, both backends, the failure matrix, and what
  is implemented.
- [`docs/design-lean/`](docs/design-lean/): the formal model (`TaskMachine.lean`), the
  GitHub backend as plain git operations with a test of every transition and denied update
  (`GitBackendTest.lean`), and the exporter that checks the Python state machine against the
  model (`ExportStep.lean`).
- [`src/afe_fleet/`](src/afe_fleet/): the implementation (Python, standard library only).

## Install

Requires Python 3.12+, `git`, and for real work `gh` and the agent CLI (`claude`), both logged
in. Agents run directly on the machine as your user, with full permissions: use a dedicated
machine or account.

Everything afe-fleet stores lives in `~/.local/share/afe-fleet/` (override with `AFE_FLEET_HOME`):

```
repos/<repo>-<hash>.git            code repositories, cloned once per machine and shared by every
                                   worker slot and process
mirrors/                           config-repo mirrors
fleets/<fleet>/attempts/<task>-e<epoch>/work   a git worktree per attempt
fleets/<fleet>/logs/<task>/<time>-e<epoch>-<kind>-<worker>/   each attempt's transcript (gzipped
                                   JSON Lines), task files, result, Codex sessions; kept, never pruned
fleets/<fleet>/workers/<worker-id>/     one worker process's journal and mirrors, per slot
fleets/<fleet>/admin/, server.sqlite
```

Configuration stays in `~/.config/afe-fleet/<fleet>.toml` (per host) and
`~/.config/systemd/user/` (services).

Several worker processes can run on one host in one home, for example one per agent CLI: give
each its own `--id` (and usually its own `--host-config`). Each process keeps its journal,
mirrors and container names under its worker id and holds a lock on it, so a second process
with the same id refuses to start.

```sh
uv tool install git+https://github.com/autoformalize-everything/afe-fleet   # as a tool
afe-fleet version

# or from a checkout
git clone git@github.com:autoformalize-everything/afe-fleet.git && cd afe-fleet
uv run afe-fleet version
```

## Run

`SOURCE` is `org/repo` (or a git URL or path) whose default branch holds `fleet.toml`, or a path
to a `fleet.toml` file.

```sh
afe-fleet worker run SOURCE [--slots N] [--kinds work,review] [--filter 'zlib/*'] [--once]
afe-fleet admin run SOURCE [--once]
afe-fleet admin cancel SOURCE TASK [--remove]     # the holder's next heartbeat fails
afe-fleet server run SOURCE [--db PATH] [--listen HOST:PORT]   # server mode only
afe-fleet status SOURCE
```

As systemd user services (one per fleet and role; installing again updates the unit):

```sh
afe-fleet service install worker SOURCE     # writes ~/.config/systemd/user/afe-fleet-worker-<fleet>.service,
                                            # enables, starts, and enables lingering
afe-fleet service status worker <fleet>
afe-fleet service uninstall worker <fleet>
afe-fleet service list
journalctl --user -fu afe-fleet-worker-<fleet>
```

The unit runs the same `afe-fleet` you installed it with: the `uv tool` entry point, or the
checkout's `.venv/bin/afe-fleet`. A tool-installed worker updates itself when `fleet.toml`
pins a different `version` (from `source`, tag `v<version>`), then exits for systemd to restart
it; a checkout only warns.

## Configure

The config repo:

```
fleet.toml
tasks/<project>/project.toml      repo, base, image, verify, prepare, paths (nearest one above a task applies)
tasks/<task-id>/TASK.md           the task; a task is a directory with TASK.md and none below it
tasks/<task-id>/task.toml         optional: deps = [...], kinds = ["work", "review"], priority,
                                  verify = [...], paths = [...], merge = "human", max_failures,
                                  [agent] model/effort
tasks/<task-id>/done.json         written by the admin when the task is accepted
tasks/<task-id>/cancelled.json    written by the admin when the task is cancelled
```

`fleet.toml`:

```toml
[fleet]
name = "afe"                                  # service names, state and cache directories
version = "0.1.0"                             # optional: workers converge on this
source = "git+https://github.com/autoformalize-everything/afe-fleet"

[coord]
mode = "github"                               # or "server"
lock_repo = "autoformalize-everything/fleet-coord"
# url = "http://coord.example:8737"           # server mode

[lease]
heartbeat = "5m"
ttl = "20m"

[access]
write_request = "off"                         # "auto" | "approve" | "off"

[admin]
done_grace = "1h"
poll = "20s"
```

Per host, `~/.config/afe-fleet/<fleet>.toml`:

```toml
[worker]
id = "alice/box1"          # default <gh-user>/<hostname>
slots = 2
kinds = ["review", "work"]
filters = ["zlib/*"]       # globs on task ids; "!x/*" excludes: ["*", "!zlib/slow/*"]
push = "fork"              # push work branches to your fork ("origin" if you can push upstream)
# max_open_prs = 2          # start no new work while 2 of this worker's PRs await review or merging
# usage_plan = true        # claim only what fits in the subscription's windows (below)
# plan_pace = 1.0          # ... spreading weekly limits over the week (0: no pace line)
# plan_account = "max1"    # the ledger shared by the workers on one subscription (default: the CLI)
# level = 3                # this worker's model level: tasks with a higher min_level are skipped
# spare_capacity = 1.0     # claim only with spare subscription capacity (below)
# usage_warning = 0.1      # warn when a usage window has less than 10% left
# spare_ease_in = 0.1      # ... with a head start after each window resets

[agent]
# Runs directly on this machine, as you, in a git worktree; it uses your normal Claude login.
command = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
           "--verbose", "--dangerously-skip-permissions"]
max_wall = "4h"
stall = "20m"
verify_timeout = "1h"   # one run of the task's verify command; the default
repairs = 2
# model = "opus-5.6"       # host default when the task and project say nothing
# effort = "high"
```

### Where the time goes: the event log and timelines

Every worker and admin process appends what it does to
`~/.local/share/afe-fleet/fleets/<fleet>/events/<worker-id>-<date>.jsonl`: spans with a begin and
an end (`idle` with its reason, `claim`, `attempt` with `fetch`, `worktree`, `merge-base`,
`container-start`, `prepare`, `agent` › `turn` › `tool`, `verify`, `push`, `pr`, `report`,
`review-post`, `cleanup`; the admin's `sweep` and its actions). Tool calls are timed as the
agent's output stream reports them, the same way for Claude and Codex.

```sh
afe-fleet timeline [--fleet afe] [--since 2026-11-17T09:00Z] [-o trace.json]
```

prints where the time went (each worker's busy and idle time by reason, time per phase, the
slowest tools, tokens and cost, the latest usage, every attempt) and writes a Chrome trace:
open it in https://ui.perfetto.dev or `chrome://tracing` for one row per worker slot, and a
counter track per agent CLI with the subscription's usage per window over time.

**Processes.** `sudo $(command -v afe-fleet) trace` records every program run in the fleet's
containers (`afe-fleet-*`) into the same event log, through bpftrace: when it started and ended,
its command line, exit status or signal, and CPU time. It needs root (bpf) but writes the files
as the user who ran sudo, under that user's data directory. `afe-fleet timeline` then shows each
worker's processes, one track per process, under the worker's own row, and sums the time per
program ("lake 41m wall, 2h10m CPU"). Run it beside the workers for as long as you want traced.

**Usage.** The worker records the agent's subscription usage as `usage` events: from the agent's
own output while it works (Claude's `rate_limit_event` lines; the `token_count` events in the
session files Codex writes, followed during the attempt), and by asking the CLI, without a model
request, when a worker idles and its last reading is ten minutes old. The spare-capacity check
reads the same record and asks only when it is older than five minutes. A window with less than
`usage_warning` of its limit left (`[worker]`, default 0.1; `--usage-warning`) is logged as a
warning, once per window and reset. `--events DIR` reads logs copied from other
hosts. Each attempt's transcripts are kept beside it, in `fleets/<fleet>/logs/`.

### The panel: what the agents are doing, and the tasks

```sh
afe-fleet panel autoformalize-everything/afe-tasks            # http://<this host>:8765/
afe-fleet panel autoformalize-everything/afe-tasks --host 127.0.0.1 --port 9000
```

A web page with two views. **Agents** is a flame chart per worker over the last 24 or 48 hours,
from this host's event logs: attempts (work, review; their outcome on the lower edge) and the time
a worker was held back (usage limit, usage plan, PR limit) on the first row, then each attempt's
steps (fetch, agent, verify, push, PR), the agent's turns and its tool calls. Zoom with the wheel,
pan by dragging, hover for the task, model, cost and command. **Tasks** lists every task grouped by
status, in progress first (worker, how long, last heartbeat), then reviews, merges, work, waiting
and held ones. The page updates every minute. It listens on every address by default, with no
authentication: use `--host 127.0.0.1` where the network is not yours.

### Fewer review rounds

Each "changes requested" costs an attempt and another review, so the worker removes the
avoidable causes:

- **Scope.** `paths = ["src/part/*", "tests/part.txt"]` in `task.toml` (or `project.toml`) lists
  what a task may change, as globs on repository paths (`*` crosses directories). After the
  verify command the worker checks every file the branch changed, committed or not, against it;
  anything else fails the attempt's verify with the list, like a failed test, so the agent gets
  to undo it before a reviewer has to ask.
- **Self-review.** The work prompt names the verify command and has the agent do the reviewer's
  checks itself before finishing: run verify, read its own diff against the scope, re-read what
  it cites. The result file's path is given as an absolute path outside the repository.
- **The base, merged first.** When work resumes on an existing pull request whose base has moved,
  the worker merges `origin/<base>` before the agent starts. A clean merge costs the agent
  nothing; a conflict is left in progress, with a prompt that asks for a minimal resolution and
  nothing else.
- **Reviews of what changed.** When a pull request is sent back after an approval (merge conflict,
  CI), the approved commit travels with it, and the next reviewer is told to review only
  `git diff <approved> <head>`. Reviewers are also told to ask for everything in one review and
  only for what the task and the project's rules require.

### Reviews before new work

A claim always prefers a review, then work on an existing PR, then new work. But a worker cannot
review its own PRs, so with nothing else to review it would keep opening new ones. `max_open_prs
= N` in `[worker]` (or `worker run --max-open-prs N`) stops that: while N of the worker's own PRs
(across its slots) await review or merging, it starts no new work. It still reviews and still
continues tasks that already have a PR (changes requested, merge conflicts); otherwise it idles
until its PRs move.

### The usage plan

Every worker plans its claims against the agent subscription's rate-limit windows, by default
(`usageplan.py`). Before a claim it projects each window to the end of the work already committed:

    used + running attempts' expected rest + the new attempt + outside use  ≤  cap

and claims only the kinds for which every window stays under its cap: work and reviews, or only
reviews when work does not fit. The caps are `1 − plan_margin` (0.95) for every window, and for
windows of a day or more also a pace line, `plan_pace × elapsed + plan_allowance`
(1.0 × elapsed + 0.05) at the attempt's expected end. The pace line spreads a weekly limit over
the week: without it, workers spend the week in its first days and then wait for the reset,
with every other use of the account.

- **The ledger.** The workers that share a subscription share a ledger,
  `<fleet home>/usage/<account>.ledger.json` (`plan_account`, default the CLI's name: name it
  per subscription when one host has several). Each attempt holds a reservation in it from before
  its claim to its end, with its expected cost and length. A claim checks and reserves under the
  ledger's lock, so two workers cannot both take the last room. Reservations of processes that
  have exited are dropped.
- **The calibration**, refitted hourly from the fleet's event log into
  `<account>.calibration.json`:
  - per window, the fraction of the limit one dollar of agent cost uses, and the account's use
    per hour outside the fleet (interactive sessions), by a least-squares fit of the usage
    readings' rises on the cost the fleet's agents reported between them;
  - per worker and kind, the dollars per hour and the lengths of its last 50 attempts (the
    fleet's when a worker has fewer than 5).

  An attempt's length is taken at `plan_quantile` (0.9) of those lengths. The attempts a limit
  cuts off are the long ones: on three days of the bzip2 trial, the mean admitted 12 of the 18
  attempts the 5-hour limit cut off, and the 0.9 quantile 1, at the cost of 30 of 95 other claims
  deferred.

`afe-fleet usage plan <source> [--host-config ...] [--recalibrate]` prints the calibration, the
reservations and each window's projection. `usage_plan = false` (`worker run --no-usage-plan`)
turns the plan off. It gates claims only: a running attempt is never interrupted, and when an
estimate is wrong the provider's limit still stops the agent and the worker pauses until the reset.

### Spare capacity

`spare_capacity = L` in `[worker]` (or `worker run --spare-capacity L`) makes the worker claim
only while the agent's subscription is used no faster than its rate-limit windows refill. In
every window the subscription reports (Claude: the 5-hour session, the week, and per-model weeks;
Codex: its 5-hour and weekly windows):

    used < L × elapsed + ease_in × (1 − elapsed) + allowance

`used` is the fraction of the window's limit spent and `elapsed` the fraction of the window
passed. The pace line `L × elapsed` alone is `used / elapsed < L`: at `L = 1` the worker never
spends faster than the clock, and below 1 it leaves room for whoever else uses the account. Right
after a reset it allows almost nothing, so `spare_ease_in` (`--spare-ease-in`) grants a head
start that fades linearly to zero by the window's end, and `spare_allowance`
(`--spare-allowance`) a constant margin; both are fractions of the limit and default to 0. For
example `L = 1, ease_in = 0.1` allows 10% at a reset, 55% halfway, 100% at the end.

A window with nothing used never blocks, and a hard limit the provider reports always does.
Usage that cannot be read counts as no spare capacity. Running attempts are not interrupted;
the check gates claims only, and readings are cached for five minutes across slots.

Usage is read through the agent CLI, without a model request: a `/usage` message to `claude` in
stream-json mode, or `account/rateLimits/read` to `codex app-server`. `[agent] usage_command`
replaces that with a command printing the same JSON.

### Running the agent's tools in a container

With `runtime = "container"`, `claude` still runs on the host with your login, but its tools
(Bash, Read, Write, Edit, NotebookEdit) act only inside a container made for each attempt from
the project's `image`. It loads the [`container-tools`](src/afe_fleet/container-tools/) plugin
shipped in the package, and every other host tool and all MCP servers are removed. The worktree
(with its git directory) and the attempt's task, out and home directories are mounted at their
own paths. The container is removed after the attempt; verify runs in a fresh one.

```toml
[agent]
runtime = "container"
# network = "none"                        # docker's default network unless set
mounts = ["~/.cache/afe-fleet/container:/cache"]   # caches, shared between attempts
env = { XDG_CACHE_HOME = "/cache" }      # set in the container
# docker_args = ["--memory", "16g", "--cpus", "4"]
```

```toml
# tasks/<project>/project.toml
image = "afe-c-agent:pilot"               # needs /bin/sh, base64 and git; bash if tasks use it
```

The image is pulled if missing. The container runs as your uid, so files in the worktree stay
yours; `HOME` inside it is the attempt's empty `home/`.

`project.toml` may name a `prepare` command (`prepare = ["sh", "scripts/setup.sh"]`): it runs
once per attempt before the agent starts, in the worktree, where the tools run (inside the
attempt's container in this mode, on the host otherwise). If it fails, the attempt ends as an
error, like a container that cannot start. One use: point a project's package directory at a
prebuilt, read-only copy baked into the image instead of downloading it per attempt. `--dangerously-skip-permissions` is not
needed in this mode: the plugin allows the contained tools itself.

**CPU.** `cpus = 8` in `[agent]` caps each attempt's container at 8 CPUs (`docker run
--cpus`), whatever the agent starts in it: a fuzzer with `-fork=32` or a parallel build shares
the machine with the other workers instead of taking it.

### Fuzzing without a model

`afe-fleet fuzz run SOURCE` runs the fuzz campaigns declared in `tasks/<project>/fuzz.toml`
(see `src/afe_fleet/fuzz.py` for the format) round after round, with no agent: it builds the
target on the project's base branch, in the project's image, fuzzes for a fixed time on a
corpus that grows across rounds, minimizes each crash, and groups them by signature (a harness
should print `AFE-FUZZ: <what disagreed>` before it aborts). Every new finding is committed to
the config repo at once, under `tasks/<project>/fuzz-findings/<campaign>/<hash>/` with its
input, so none is lost; at most `max_open` of them are tasks at a time, the rest wait their
turn. Each round reruns the open findings on the base branch and cancels the task of one that
stopped failing. Agents fix one finding per task; the runner keeps finding.

A finding's task first asks its agent whose fault the failure is: what the task may change (fix
it), the spec or the harness as well (report the task `spec_broken`, which holds it for a person
to widen), or the upstream code. With `upstream_bugs = "<dir>"` in the campaign, an upstream bug
is written up as `<dir>/<hash>.md` in the code repo; once that is on the base branch, the
signature is never filed again, and the input is rechecked each round until it stops failing.

    afe-fleet fuzz run autoformalize-everything/afe-tasks --once                 # one round now
    afe-fleet fuzz run autoformalize-everything/afe-tasks --import ~/old-corpus  # seed the corpus first
    afe-fleet fuzz stats                                                         # inputs fuzzed, exec/s

Each round logs how many inputs it fuzzed (from libFuzzer's last `-fork` status line) and at
what rate, and adds them to the campaign's totals in its `state.json`. `afe-fleet fuzz stats`
prints those totals per campaign, from this host's files only, beside a running runner.

### Codex as the agent

```toml
[agent]
cli = "codex"              # default command: ["codex", "exec", "--json"]
runtime = "container"      # or "local"
```

Each turn is one `codex exec --json` process (the prompt on stdin); repairs and the wrap-up are
`codex exec resume <thread>` turns of the same session. Codex keeps its own configured model
(`model` settings in the task tree name Claude models; put `-m <model>` in `command` to pick
one); `effort` is passed as `-c model_reasoning_effort=…`, `max` as `xhigh`.

In the container runtime Codex runs on the host with your login, but every command, file read
and patch goes through `codex-exec-server` inside the attempt's container: the static binary
next to `codex` is mounted read-only (`codex_exec_server` to use another), and a per-attempt
`CODEX_HOME` (your `auth.json` symlinked, `config.toml` copied) has an `environments.toml` whose
only environment spawns `docker exec -i <container> codex-exec-server --listen stdio`. No port is
opened, and there is no fallback to the host. Codex's own sandbox (bubblewrap) cannot run in a
container, so it is off there (`-s danger-full-access`); the container is the sandbox. Codex's
session files live in that per-attempt home and are removed with the attempt.

Why a per-attempt `CODEX_HOME` (a workaround, as of Codex 0.167): a stdio exec-server
(`program`/`args`) can only be named in `$CODEX_HOME/environments.toml`, which has no path
override and no `-c` equivalent (`codex-rs/exec-server/src/environment_toml.rs`). The settings
outside it take only a WebSocket URL: `CODEX_EXEC_SERVER_URL` with no auth at all (a token in the
URL is ignored), and the app-server's `environment/add` with a bearer token sent only over
`wss://` or loopback. Either would need container networking and an open port. If Codex gains a
CLI flag for a stdio executor, `Runtime.codex_env` is the one place to change.

### Models and effort

`model` and `effort` can be set in `task.toml`, `project.toml` and the host config, each in an
`[agent]` table with optional `[agent.work]` / `[agent.review]` sub-tables, for example:

```toml
# tasks/bzip2/project.toml
[agent]
effort = "high"

[agent.work]
model = "fable-5.2"        # this project's work needs the strongest model
```

**Defaults** when nothing sets a model: Opus 5.6 (`claude-opus-5-6`) for work, Sonnet 5.6
(`claude-sonnet-5-6`) for review. Effort defaults to the agent CLI's own.

- **Models:** `fable-5.2`, `fable-5.1`, `opus-5.6`, `opus-5.5`, `opus-5`, `sonnet-5.6`,
  `sonnet-5.5`, `sonnet-5`, `haiku-5.5`; the family names `fable`, `opus`, `sonnet`, `haiku` (the agent CLI picks the latest); or a full `claude-…` model ID.
- **Effort:** `low`, `medium`, `high`, `xhigh`, `max`.
- **Precedence**, field by field: `worker run --model/--effort`, then `task.toml`, then
  `project.toml`, then the host config, then the defaults above; within each,
  `[agent.<kind>]` before `[agent]`.
- A task whose `task.toml` or `project.toml` names an unknown model or effort is not claimable;
  the worker logs why.
- The choice is passed as `--model` / `--effort` (host config `model_args` / `effort_args` change
  that for other agent CLIs) and recorded in the task's status, the PR body and the review.
  The model and effort each agent ran with are also on its `agent` event in the event log
  (for Codex, the `-m` of its command).

**Model levels.** A model named in `[agent]` says what a Claude worker runs; it does not limit who
claims the task. To keep a task from weaker models, give it a level instead, `min_level = 3` in
`task.toml` or `project.toml`, and give each worker its model's level, `[worker] level = 3` (or
`worker run --level 3`). A worker claims only tasks whose `min_level` is at most its level; a
worker that declares no level claims at any.

## Test

```sh
uv run pytest                       # Python: model vs Lean traces, both backends, worker, admin, services
cd docs/design-lean
lean TaskMachine.lean               # the proofs
lake test                           # every transition and denied update over real git pushes
lake test -- --remote URL           # the same against a real remote (optional)
lake exe export_step > ../../tests/fixtures/lean_step.json   # regenerate the Python fixture
```

The Python tests use local bare repositories, a fake agent (`tests/fake_agent.py`) and a fake
forge; they never touch GitHub. `forge.py` (the `gh` calls) and a real agent CLI are not exercised by any
test yet.
