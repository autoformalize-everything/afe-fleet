"""`afe-fleet panel`: a web page with two views of a fleet.

- **Agents** (`/`, `?h=24` or `?h=48`): a flame chart per worker over the last hours, from this
  host's event logs (`/api/agents` is the data). Row 0 is the attempts, coloured by kind with the
  outcome on their lower edge, and the time a worker was held back (usage limit, usage plan,
  open-PR limit); row 1 an attempt's steps (fetch, agent, verify, push, PR, ...); row 2 the
  agent's turns; row 3 its tool calls. Running spans reach to now. Zoom with the wheel, pan by
  dragging; it refetches every minute, following now unless panned away.
- **Tasks** (`/tasks`): every task of the config repo, grouped by status, in progress first.

The task status is cached for `TASK_TTL` seconds. Nothing is written anywhere.
"""

from __future__ import annotations

import gzip
import html
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

TASK_TTL = 30.0
HTML, JSON = "text/html; charset=utf-8", "application/json"
STALE = 30 * 60  # a worker whose log has not changed for this long is shown as gone
HELD = {"usage-limit": "usage limit", "usage-plan": "usage plan", "pr-limit": "open-PR limit", "error": "error"}
_DATED = re.compile(r"-(\d{4}-\d{2}-\d{2})\.jsonl(\.gz)?$")


# -- agents ------------------------------------------------------------------------------------

# spans that are not worth a box: instants, and the per-process trace (trace.py), which has its own view
SKIP_SPANS = ("usage", "usage-warning", "plan", "proc")
LIMIT_DETAIL = 160


@dataclass
class Box:
    """One span of a worker's flame chart: `depth` 0 is an attempt (or time held back), 1 its steps
    (agent, verify, push, ...), 2 the agent's turns, 3 their tool calls."""
    name: str
    start: float
    end: float
    depth: int
    label: str
    tip: str
    style: str  # css-ish class the page colours by: work, review, held-*, agent, turn, tool, step
    running: bool = False


@dataclass
class Lane:
    worker: str
    boxes: list[Box] = field(default_factory=list)
    last_seen: float = 0.0
    now_text: str = ""


def _files(directory: Path, since: float) -> list[Path]:
    """The workers' event logs that can hold events after `since` (one file per worker and day)."""
    day = (datetime.fromtimestamp(since, timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    out = []
    for f in sorted(directory.glob("*.jsonl*")):
        m = _DATED.search(f.name)
        if m and m.group(1) >= day and not f.name.startswith("trace-"):
            out.append(f)
    return out


def _read(directory: Path, since: float) -> tuple[list[dict], dict[str, float]]:
    events, seen = [], {}
    for f in _files(directory, since):
        opener = gzip.open if f.suffix == ".gz" else open
        with opener(f, "rt") as fh:
            for line in fh:
                if '"ph":"i"' in line or '"span":"usage' in line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(e, dict) and isinstance(e.get("t"), (int, float)) and e.get("w") \
                        and e.get("span") not in SKIP_SPANS:
                    events.append(e)
        w = _DATED.split(f.name)[0].replace("_", "/", 1)
        seen[w] = max(seen.get(w, 0.0), f.stat().st_mtime)
    events.sort(key=lambda e: e["t"])
    return events, seen


def _box(s, depth: int, running: bool, end: float) -> Box | None:
    a = s.args
    dur = _dur(end - s.start)
    when = datetime.fromtimestamp(s.start, timezone.utc).strftime("%m-%d %H:%M:%S UTC")
    if s.name == "attempt":
        kind = a.get("kind", "work")
        state = "running" if running else a.get("outcome", "?")
        tip = f"{a.get('task', '')}\n{kind}, attempt {a.get('epoch', '?')}: {state}\n{dur} from {when}"
        return Box("attempt", s.start, end, depth, _short(a.get("task", "")), tip,
                   f"{kind} {_outcome_class(None if running else a.get('outcome'))}", running)
    if s.name == "idle":
        reason = a.get("reason", "")
        if reason not in HELD:
            return None
        return Box("idle", s.start, end, depth, HELD[reason], f"held: {HELD[reason]}\n{dur} from {when}",
                   f"held-{reason}", running)
    if s.name == "agent":
        model = a.get("model") or a.get("cli", "")
        return Box("agent", s.start, end, depth, f"agent {model}".strip(),
                   f"agent ({a.get('cli', '?')}{', ' + str(a['model']) if a.get('model') else ''}"
                   f"{', ' + str(a['effort']) + ' effort' if a.get('effort') else ''})\n{dur}", "agent", running)
    if s.name == "turn":
        tok = a.get("tokens") or {}
        cost = f", ${a['cost']:.2f}" if isinstance(a.get("cost"), (int, float)) else ""
        toks = f", {tok.get('output', 0):,} output tokens" if isinstance(tok, dict) and tok else ""
        return Box("turn", s.start, end, depth, "turn", f"turn{cost}{toks}\n{dur}", "turn", running)
    if s.name == "tool":
        detail = str(a.get("detail", ""))[:LIMIT_DETAIL]
        err = " (error)" if a.get("error") else ""
        return Box("tool", s.start, end, depth, str(a.get("name", "tool")),
                   f"{a.get('name', 'tool')}{err}: {detail}\n{dur}", "tool-err" if a.get("error") else "tool", running)
    return Box(s.name, s.start, end, depth, s.name, f"{s.name}\n{dur}", "step", running)


HIDDEN = {"admin"}  # its reconcile rounds, every few seconds: noise here
DEPTH = {"attempt": 0, "idle": 0, "claim": 0, "turn": 2, "tool": 3}  # anything else: 1, a step


def agent_lanes(directory: Path, now: float, hours: float) -> list[Lane]:
    import bisect

    from .timeline import spans as pair
    since = now - hours * 3600
    events, seen = _read(directory, since)
    done, _ = pair(events)
    by: dict[str, list] = {}
    for s in done:
        by.setdefault(s.w, []).append(s)
    lanes = []
    for w in sorted((set(by) | set(seen)) - HIDDEN):
        lane = Lane(w, last_seen=seen.get(w, 0.0))
        alive = now - lane.last_seen < STALE
        mine = sorted(by.get(w, []), key=lambda s: (s.start, -s.dur))
        # the attempts, with their real ends: a step, turn or tool never outlasts its attempt, so
        # one that logged no end (a lost event) stops where its attempt did
        tops = [(s.start, now if (s.open and alive) else s.end) for s in mine if s.name == "attempt"]
        starts = [a for a, _ in tops]
        for s in mine:
            depth = DEPTH.get(s.name, 1)
            if depth == 0:
                running = s.open and alive
                end = now if running else s.end
            else:
                i = bisect.bisect_right(starts, s.start) - 1
                parent_end = tops[i][1] if i >= 0 and tops[i][1] >= s.start else None
                if s.open:
                    end = parent_end if parent_end is not None else s.start
                    running = alive and parent_end == now
                else:
                    end, running = s.end, False
            if end < since or s.name == "claim":
                continue
            b = _box(s, depth, running, end)
            if b is not None:
                lane.boxes.append(b)
        cur = next((b for b in reversed(lane.boxes) if b.running and b.depth == 0), None) \
            or next((b for b in reversed(lane.boxes) if b.running), None)  # the admin's, the fuzz runner's
        if cur is not None and cur.name == "attempt":
            lane.now_text = f"{cur.label}: {cur.tip.splitlines()[1]} · {_dur(now - cur.start)}"
        elif cur is not None:
            lane.now_text = f"{cur.label} · {_dur(now - cur.start)}"
        elif not alive:
            lane.now_text = f"not running (last seen {_dur(now - lane.last_seen)} ago)"
        else:
            lane.now_text = "idle"
        if lane.boxes or alive:
            lanes.append(lane)
    return lanes


def lanes_json(lanes: list[Lane], now: float, hours: float) -> dict:
    """Compact form for the page: times in seconds from `since`, strings interned."""
    since = now - hours * 3600
    strings: dict[str, int] = {}
    def sid(x: str) -> int:
        return strings.setdefault(x, len(strings))
    out = []
    for lane in lanes:
        out.append({"w": lane.worker, "now": lane.now_text,
                    "b": [[round(max(b.start, since) - since, 1), round(b.end - since, 1), b.depth, sid(b.style),
                           sid(b.label), sid(b.tip), 1 if b.running else 0] for b in lane.boxes]})
    return {"since": since, "now": now, "strings": list(strings), "lanes": out}


# -- tasks -------------------------------------------------------------------------------------

GROUPS = ("In progress", "Needs review", "Awaiting merge", "Needs work", "Waiting for dependencies",
          "Held: definition broken",
          "Stopped: too many failures", "Done", "Cancelled")


@dataclass
class TaskRow:
    task: str
    group: str
    worker: str = ""
    kind: str = ""
    since: str = ""  # ISO time the lease began
    heartbeat: str = ""
    pr: str = ""
    strikes: int = 0
    rounds: int = 0
    note: str = ""
    priority: int = 0


def task_rows(tree, views: dict, now: float) -> list[TaskRow]:
    """Every task of `tree` with its group, from the coordination snapshot `views`."""
    from .coord import _cooling, blocked_on_spec, out_of_failures
    from .model import Need
    rows = []
    for tid, td in tree.tasks.items():
        if tid in tree.closed:
            rows.append(TaskRow(tid, "Done" if tid in tree.done else "Cancelled", priority=td.priority))
            continue
        view = views.get(tid)
        if view is None:
            waiting = [d for d in td.deps if d not in tree.done]
            rows.append(TaskRow(tid, "Waiting for dependencies" if waiting else "Needs work",
                                note=f"waits for {', '.join(waiting)}" if waiting else "not started",
                                priority=td.priority))
            continue
        st = view.status
        lease = st.lease or {}
        pr = (st.core.pr or {}).get("url", "") if isinstance(st.core.pr, dict) else ""
        last = st.last or {}
        note = last.get("outcome") or last.get("verdict") or last.get("kind") or ""
        row = TaskRow(tid, "", st.core.lease or "", lease.get("kind", ""), lease.get("claimed_at", ""),
                      lease.get("heartbeat_at", ""), pr, st.core.strikes, st.rounds,
                      f"last: {note}" if note else "", td.priority)
        if st.core.lease is not None:
            row.group = "In progress"
        elif blocked_on_spec(td, st) is not None:
            row.group = "Held: definition broken"
        elif st.core.need is Need.REVIEW:
            row.group = "Needs review"
        elif st.core.need is Need.MERGE:
            row.group = "Awaiting merge"
        elif st.core.need is Need.DONE:
            row.group = "Done"
        elif st.core.need is Need.CANCELLED:
            row.group = "Cancelled"
        elif (cap := out_of_failures(td, st)) is not None:
            row.group, row.note = "Stopped: too many failures", f"{st.core.strikes} failures (max {cap})"
        else:
            row.group = "Needs work"
            waiting = [d for d in td.deps if d not in tree.done]
            if waiting:
                row.group, row.note = "Waiting for dependencies", f"waits for {', '.join(waiting)}"
            elif _cooling(st, now):
                row.note = "backing off after a failure" + (f"; {row.note}" if row.note else "")
        rows.append(row)
    return rows


# -- rendering ---------------------------------------------------------------------------------

CSS = """
:root { --bg:#fff; --fg:#1f2328; --muted:#656d76; --line:#d0d7de; --lane:#f6f8fa;
  --work:#3b82f6; --review:#8b5cf6; --ok:#16a34a; --part:#d97706; --bad:#dc2626; --held:#f59e0b; }
@media (prefers-color-scheme: dark) { :root { --bg:#0d1117; --fg:#e6edf3; --muted:#8d96a0; --line:#30363d;
  --lane:#161b22; } }
* { box-sizing: border-box; }
body { margin:0; font:14px/1.4 system-ui, sans-serif; background:var(--bg); color:var(--fg); }
header { display:flex; gap:20px; align-items:baseline; padding:12px 20px; border-bottom:1px solid var(--line); }
header h1 { font-size:16px; margin:0; } header a { color:var(--fg); text-decoration:none; padding:2px 6px; border-radius:6px; }
header a.on { background:var(--lane); font-weight:600; } header .gen { margin-left:auto; color:var(--muted); font-size:12px; }
main { padding:12px 20px 40px; }
.legend { display:flex; gap:16px; flex-wrap:wrap; color:var(--muted); font-size:12px; margin:4px 0 14px; }
.sw { display:inline-block; width:14px; height:10px; border-radius:2px; vertical-align:middle; margin-right:4px; }
h2 { font-size:15px; margin:22px 0 6px; } h2 .n { color:var(--muted); font-weight:400; }
table { border-collapse:collapse; width:100%; } th, td { text-align:left; padding:4px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
th { color:var(--muted); font-weight:500; font-size:12px; } td.t { font-family:ui-monospace, monospace; font-size:12.5px; }
td.m { color:var(--muted); } a { color:var(--work); }
details summary { cursor:pointer; }
"""


def _e(s: object) -> str:
    return html.escape(str(s), quote=True)


def _dur(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{sec // 60}m"
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m"


def _ago(iso: str, now: float) -> str:
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return ""
    return _dur(now - t)


def _short(task: str) -> str:
    parts = task.split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 else task


def _outcome_class(o: str | None) -> str:
    if o in ("success", "approve"):
        return "o-ok"
    if o in ("partial", "changes", "abstain"):
        return "o-part"
    if o in ("failure", "error", "fenced"):
        return "o-bad"
    return ""


def page(title: str, active: str, body: str, now: float, refresh: bool = True) -> str:
    nav = "".join(f'<a href="{href}" class="{"on" if key == active else ""}">{name}</a>'
                  for key, href, name in (("agents", "/", "Agents"), ("tasks", "/tasks", "Tasks")))
    gen = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    meta = '<meta http-equiv="refresh" content="60">' if refresh else ""
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">{meta}'
            f"<title>{_e(title)}</title><style>{CSS}</style></head><body><header><h1>afe-fleet</h1>{nav}"
            f'<span class="gen">{gen} · updates every minute</span></header><main>{body}</main></body></html>')


FLAME_JS = r"""
const COL = {work:'#3b82f6', review:'#8b5cf6', agent:'#0d9488', turn:'#2dd4bf', tool:'#94a3b8',
  'tool-err':'#f87171', step:'#cbd5e1', 'held-usage-limit':'#dc2626', 'held-usage-plan':'#f59e0b',
  'held-pr-limit':'#f59e0b', 'held-error':'#dc2626'};
const OUT = {'o-ok':'#16a34a', 'o-part':'#d97706', 'o-bad':'#dc2626'};
const ROW = 16, GAP = 10, NAMEW = 300, AXIS = 22;
let D = null, view = null, follow = true, drag = null;
const cv = document.getElementById('fc'), ctx = cv.getContext('2d'), tip = document.getElementById('tip');
function dark() { return matchMedia('(prefers-color-scheme: dark)').matches; }
async function load() {
  const r = await fetch('/api/agents' + location.search); D = await r.json();
  const span = D.now - D.since;
  if (!view || follow) { const w = view ? view[1] - view[0] : span; view = [Math.max(0, span - w), span]; }
  layout(); draw();
}
function layout() {
  let y = AXIS;
  for (const L of D.lanes) { L.depth = 1 + Math.max(0, ...L.b.map(b => b[2])); L.y = y; y += L.depth * ROW + GAP + 16; }
  const dpr = devicePixelRatio || 1, W = cv.parentElement.clientWidth;
  cv.style.width = W + 'px'; cv.style.height = y + 'px'; cv.width = W * dpr; cv.height = y * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}
function X(t) { const W = cv.clientWidth - NAMEW; return NAMEW + (t - view[0]) / (view[1] - view[0]) * W; }
function T(x) { const W = cv.clientWidth - NAMEW; return view[0] + (x - NAMEW) / W * (view[1] - view[0]); }
function hatch(c) { const p = document.createElement('canvas'); p.width = p.height = 8; const g = p.getContext('2d');
  g.strokeStyle = c; g.lineWidth = 3; g.beginPath(); g.moveTo(0, 8); g.lineTo(8, 0); g.stroke(); return ctx.createPattern(p, 'repeat'); }
function draw() {
  const fg = dark() ? '#e6edf3' : '#1f2328', mu = dark() ? '#8d96a0' : '#656d76', lane = dark() ? '#161b22' : '#f6f8fa';
  const W = cv.clientWidth, H = cv.clientHeight, S = D.strings;
  ctx.clearRect(0, 0, W, H); ctx.font = '11px system-ui, sans-serif'; ctx.textBaseline = 'middle';
  // axis: a step that gives ~8 labels
  const span = view[1] - view[0], steps = [60, 300, 600, 1800, 3600, 7200, 14400, 21600, 43200];
  const step = steps.find(s => span / s <= 10) || 86400;
  ctx.fillStyle = mu; ctx.strokeStyle = dark() ? '#30363d' : '#d0d7de';
  for (let t = Math.ceil((D.since + view[0]) / step) * step - D.since; t < view[1]; t += step) {
    const x = X(t), d = new Date((D.since + t) * 1000);
    const lab = d.toISOString().slice(step < 3600 ? 11 : 11, 16) + (d.getUTCHours() === 0 && d.getUTCMinutes() === 0 ? ' ' + d.toISOString().slice(5, 10) : '');
    ctx.fillText(lab, x - 14, 10); ctx.globalAlpha = .5; ctx.beginPath(); ctx.moveTo(x, AXIS - 4); ctx.lineTo(x, H); ctx.stroke(); ctx.globalAlpha = 1;
  }
  for (const L of D.lanes) {
    ctx.fillStyle = lane; ctx.fillRect(NAMEW, L.y + 16, W - NAMEW, L.depth * ROW);
    ctx.fillStyle = fg; ctx.font = '600 12px system-ui, sans-serif'; ctx.fillText(L.w, 4, L.y + 7);
    ctx.fillStyle = mu; ctx.font = '11px system-ui, sans-serif';
    ctx.save(); ctx.beginPath(); ctx.rect(0, L.y + 14, NAMEW - 8, 20); ctx.clip(); ctx.fillText(L.now, 4, L.y + 24); ctx.restore();
    ctx.save(); ctx.beginPath(); ctx.rect(NAMEW, L.y, W - NAMEW, L.depth * ROW + 16); ctx.clip();
    for (const b of L.b) {
      if (b[1] < view[0] || b[0] > view[1]) continue;
      const x0 = X(b[0]), x1 = X(b[1]), w = Math.max(1, x1 - x0), y = L.y + 16 + b[2] * ROW;
      const st = S[b[3]].split(' '), base = st[0];
      ctx.fillStyle = base.startsWith('held') ? hatch(COL[base] || '#f59e0b') : (COL[base] || '#cbd5e1');
      ctx.fillRect(x0, y + 1, w, ROW - 2);
      if (st[1] && OUT[st[1]]) { ctx.fillStyle = OUT[st[1]]; ctx.fillRect(x0, y + ROW - 4, w, 3); }
      if (b[6]) { ctx.fillStyle = 'rgba(255,255,255,.35)'; for (let k = x0; k < x0 + w; k += 10) ctx.fillRect(k, y + 1, 4, ROW - 2); }
      if (w > 40 && !base.startsWith('held')) {
        ctx.save(); ctx.beginPath(); ctx.rect(x0, y, w, ROW); ctx.clip();
        ctx.fillStyle = (base === 'turn' || base === 'tool' || base === 'step') ? '#1f2328' : '#fff';
        ctx.fillText(S[b[4]], Math.max(x0, NAMEW) + 3, y + ROW / 2); ctx.restore();
      }
    }
    ctx.restore();
  }
  const nx = X(D.now - D.since); ctx.strokeStyle = '#dc2626'; ctx.beginPath(); ctx.moveTo(nx, AXIS - 4); ctx.lineTo(nx, H); ctx.stroke();
}
function hit(mx, my) {
  for (const L of D.lanes) {
    const d = Math.floor((my - L.y - 16) / ROW);
    if (d < 0 || d >= L.depth) continue;
    const t = T(mx), eps = (view[1] - view[0]) / (cv.clientWidth - NAMEW) * 2;
    let best = null;
    for (const b of L.b) if (b[2] === d && b[0] - eps <= t && t <= b[1] + eps) best = b;
    return best && D.strings[best[5]];
  }
  return null;
}
cv.addEventListener('wheel', e => {
  if (e.offsetX < NAMEW) return; e.preventDefault();
  const t = T(e.offsetX), k = Math.exp(e.deltaY * 0.0015), span = D.now - D.since;
  let a = t - (t - view[0]) * k, b = t + (view[1] - t) * k;
  if (b - a < 10) return; a = Math.max(0, a); b = Math.min(span, b); view = [a, b];
  follow = b >= span - 1; draw();
}, {passive: false});
cv.addEventListener('mousedown', e => { drag = [e.offsetX, view.slice()]; });
addEventListener('mouseup', () => { drag = null; });
cv.addEventListener('mousemove', e => {
  if (drag) {
    const span = D.now - D.since, dt = (drag[0] - e.offsetX) / (cv.clientWidth - NAMEW) * (drag[1][1] - drag[1][0]);
    let a = drag[1][0] + dt, b = drag[1][1] + dt;
    if (a < 0) { b -= a; a = 0; } if (b > span) { a -= b - span; b = span; }
    view = [a, b]; follow = b >= span - 1; draw(); tip.style.display = 'none'; return;
  }
  const s = hit(e.offsetX, e.offsetY);
  if (s) { tip.textContent = s; tip.style.display = 'block'; place(e.clientX, e.clientY); }
  else tip.style.display = 'none';
});
// beside the pointer, flipped to its other side where it would leave the window, and kept inside
function place(x, y) {
  const w = tip.offsetWidth, h = tip.offsetHeight, W = innerWidth, H = innerHeight, m = 8;
  let left = x + 14, top = y + 14;
  if (left + w > W - m) left = x - 14 - w;
  if (top + h > H - m) top = y - 14 - h;
  tip.style.left = Math.max(m, Math.min(left, W - m - w)) + 'px';
  tip.style.top = Math.max(m, Math.min(top, H - m - h)) + 'px';
}
cv.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
cv.addEventListener('dblclick', () => { view = [0, D.now - D.since]; follow = true; draw(); });
addEventListener('resize', () => { if (D) { layout(); draw(); } });
load(); setInterval(load, 60000);
"""


def render_agents(now: float, hours: int) -> str:
    switch = " ".join(f'<a href="/?h={h}" class="{"on" if h == hours else ""}">{h} h</a>' for h in (24, 48))
    sw = lambda c, t: f'<span><span class="sw" style="background:{c}"></span>{t}</span>'  # noqa: E731
    legend = ('<div class="legend">' + sw("#3b82f6", "work") + sw("#8b5cf6", "review") + sw("#0d9488", "agent")
              + sw("#2dd4bf", "turn") + sw("#94a3b8", "tool call") + sw("#cbd5e1", "fetch, verify, push, PR")
              + sw("#16a34a", "success") + sw("#d97706", "partial / changes") + sw("#dc2626", "failure, usage limit")
              + sw("#f59e0b", "usage plan, PR limit") + "<span>stripes: running</span></div>")
    help_ = ('<div class="legend">Last ' + switch + '<span>wheel: zoom · drag: pan · double-click: all · '
             'hover: details · times UTC · red line: now</span></div>')
    body = (help_ + legend + '<div style="position:relative"><canvas id="fc"></canvas></div>'
            '<div id="tip" style="display:none;position:fixed;z-index:9;white-space:pre-wrap;max-width:min(560px,90vw);'
            'max-height:80vh;overflow:hidden;overflow-wrap:anywhere;'
            'background:#1f2328;color:#fff;font-size:12px;padding:6px 8px;border-radius:6px;pointer-events:none">'
            f"</div><script>{FLAME_JS}</script>")
    return page(f"afe-fleet: agents, {hours} h", "agents", body, now, refresh=False)


def render_tasks(rows: list[TaskRow], now: float) -> str:
    by: dict[str, list[TaskRow]] = {g: [] for g in GROUPS}
    for r in rows:
        by.setdefault(r.group, []).append(r)
    out = []
    for g, items in by.items():
        if not items:
            continue
        if g == "In progress":
            items.sort(key=lambda r: r.since)
            head = "<tr><th>task</th><th>worker</th><th>kind</th><th>for</th><th>heartbeat</th><th>PR</th><th>strikes</th></tr>"
            body = "".join(
                f'<tr><td class="t">{_e(r.task)}</td><td>{_e(r.worker)}</td><td>{_e(r.kind)}</td>'
                f'<td>{_ago(r.since, now)}</td><td class="m">{_ago(r.heartbeat, now)} ago</td>'
                f'<td>{_pr(r.pr)}</td><td>{r.strikes or ""}</td></tr>' for r in items)
        else:
            items.sort(key=lambda r: (-r.priority, r.task))
            head = "<tr><th>task</th><th>PR</th><th>strikes</th><th>review rounds</th><th>note</th></tr>"
            body = "".join(
                f'<tr><td class="t">{_e(r.task)}</td><td>{_pr(r.pr)}</td><td>{r.strikes or ""}</td>'
                f'<td>{r.rounds or ""}</td><td class="m">{_e(r.note)}</td></tr>' for r in items)
        table = f"<table>{head}{body}</table>"
        title = f'{_e(g)} <span class="n">{len(items)}</span>'
        if g in ("Done", "Cancelled"):
            out.append(f"<details><summary><h2 style=\"display:inline\">{title}</h2></summary>{table}</details>")
        else:
            out.append(f"<h2>{title}</h2>{table}")
    return page("afe-fleet: tasks", "tasks", "".join(out) or "<p>No tasks.</p>", now)


def _pr(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"/pull/(\d+)$", url)
    return f'<a href="{_e(url)}">#{m.group(1) if m else "PR"}</a>'


# -- server ------------------------------------------------------------------------------------

class Panel:
    """The data behind the pages. `tasks` returns (tree, views); it is slow (git), so it is cached."""

    def __init__(self, events_dir: Path, tasks: Callable[[], tuple], clock: Callable[[], float] = time.time):
        self.events_dir, self._tasks, self.clock = events_dir, tasks, clock
        self._lock = threading.Lock()
        self._cached: tuple[float, list[TaskRow]] | None = None

    def task_rows(self) -> list[TaskRow]:
        with self._lock:
            now = self.clock()
            if self._cached is None or now - self._cached[0] > TASK_TTL:
                tree, views = self._tasks()
                self._cached = (now, task_rows(tree, views, now))
            return self._cached[1]

    def get(self, path: str) -> tuple[int, str, str]:
        u = urlparse(path)
        now = self.clock()
        hours = 48 if parse_qs(u.query).get("h", ["24"])[0] == "48" else 24
        if u.path == "/":
            return 200, HTML, render_agents(now, hours)
        if u.path == "/api/agents":
            return 200, JSON, json.dumps(lanes_json(agent_lanes(self.events_dir, now, hours), now, hours),
                                         separators=(",", ":"))
        if u.path == "/tasks":
            return 200, HTML, render_tasks(self.task_rows(), now)
        return 404, HTML, page("not found", "", "<p>Not found.</p>", now)


def serve(panel: Panel, host: str, port: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            try:
                code, ctype, text = panel.get(self.path)
            except Exception as e:  # a page with the error, not a dropped connection
                code, ctype, text = 500, HTML, page("error", "", f"<pre>{_e(type(e).__name__)}: {_e(e)}</pre>", time.time())
            data = text.encode()
            gz = "gzip" in self.headers.get("Accept-Encoding", "") and len(data) > 4096
            if gz:
                data = gzip.compress(data, 5)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    ThreadingHTTPServer((host, port), Handler).serve_forever()
