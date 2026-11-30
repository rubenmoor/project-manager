// The Decisions page: one list, filtered, sorted and optionally grouped; the choice is kept in the URL and per project.
import { html, useState, useRef } from "/vendor/preact-htm.js";
import { InlineMd, Pill, Id, TaskLink, NamedLink, Time } from "/ui.js";
import { PROJECT } from "/projects.js";
import { Chips } from "/views.js";

const KEY = `pm-decisions:${PROJECT ?? location.pathname}`;
export const DEFAULTS = { status: "open", type: "all", milestone: "all", holds: "any", q: "", sort: "recent", group: "none" };

const saved = () => { try { return JSON.parse(localStorage.getItem(KEY)) || {}; } catch { return {}; } };
const save = (v) => { try { localStorage.setItem(KEY, JSON.stringify(v)); } catch {} };

// A query from a link (?milestone=3) presets the filters; none: the last ones.
function fromQuery(query) {
  const q = new URLSearchParams(query || "");
  const keys = Object.keys(DEFAULTS).filter((k) => q.has(k));
  if (!keys.length) return { ...DEFAULTS, ...saved() };
  return { ...DEFAULTS, ...Object.fromEntries(keys.map((k) => [k, q.get(k)])) };
}
function toQuery(v) {
  const q = new URLSearchParams(Object.entries(v).filter(([k, x]) => x !== DEFAULTS[k]));
  return q.toString();
}

// What a decision holds up: its open waiting tasks; whether they outrank the head of the queue.
function impact(d, x) {
  const waiting = (d.tasksWaiting.get(x.id) || []).filter((t) => t.status === "open");
  const top = waiting.length ? Math.max(...waiting.map((t) => d.prio(t).value)) : null;
  const head = d.queue.length ? d.prio(d.task.get(d.queue[0])).value : null;
  return { waiting, top, stalls: waiting.length > 0 && (head === null || top > head) };
}

// The tasks a decision is about: the open waiting ones while pending, all that waited once closed.
const about = (d, x) => (d.tasksWaiting.get(x.id) || []).filter((t) => x.status !== "pending" || t.status === "open");
const uniq = (xs) => [...new Map(xs.filter(Boolean).map((r) => [r.id, r])).values()];
function plansOf(d, x) {
  return uniq([x.signoff_plan != null ? d.plan.get(x.signoff_plan) : null, ...about(d, x).map((t) => t.plan_id != null ? d.plan.get(t.plan_id) : null)]);
}
const milestonesOf = (d, x) => uniq(plansOf(d, x).map((p) => d.milestone.get(p.milestone_id)));
const treesOf = (d, x) => [...new Set(about(d, x).map((t) => t.worktree || "trunk"))];
const when = (x) => x.closed_at || x.created_at;

const DAY = 864e5;
function age(x) {
  const t = new Date(when(x)), now = new Date();
  if (t >= new Date(now.getFullYear(), now.getMonth(), now.getDate())) return "today";
  return now - t < 7 * DAY ? "this week" : now - t < 30 * DAY ? "this month" : "older";
}

const STATUS = { open: (x) => x.status === "pending", log: null, closed: (x) => x.status !== "pending", all: () => true };

// The decisions v shows, sorted.
// extra: a decision put in although the filter drops it.
export function select(d, v, extra = null) {
  const q = v.q.trim().toLowerCase();
  const xs = d.decisions.filter((x) => {
    if (extra && x.id === extra.id) return false;
    if (!(v.status === "log" ? d.inLog(x) : (STATUS[v.status] || STATUS.open)(x))) return false;
    if (v.type === "questions" && x.signoff || v.type === "signoffs" && !x.signoff) return false;
    if (v.milestone !== "all") {
      const ms = milestonesOf(d, x);
      if (v.milestone === "none" ? ms.length : !ms.some((m) => String(m.id) === v.milestone)) return false;
    }
    if (v.holds !== "any") {
      const { waiting, stalls } = impact(d, x);
      if (v.holds === "next" && !stalls || v.holds === "some" && !waiting.length || v.holds === "none" && waiting.length) return false;
    }
    return !q || [`d${x.id}`, x.subject, x.intro, x.body, x.answer, x.reason].some((s) => s && s.toLowerCase().includes(q));
  });
  if (extra) xs.push(extra);
  const newest = (a, b) => when(b).localeCompare(when(a)) || b.id - a.id;
  const cmp = {
    recent: newest,
    oldest: (a, b) => -newest(a, b),
    urgent: (a, b) => {
      const i = impact(d, a), j = impact(d, b);
      return (j.stalls - i.stalls) || ((j.top ?? -1e9) - (i.top ?? -1e9)) || (j.waiting.length - i.waiting.length) || newest(a, b);
    },
    most: (a, b) => impact(d, b).waiting.length - impact(d, a).waiting.length || newest(a, b),
  }[v.sort] || newest;
  return xs.sort(cmp);
}

const STATUS_ORDER = ["pending", "answered", "irrelevant", "returned", "rejected"];
// [key, header, decisions]: groups in the order of their first decision (status and type in a fixed order), "none" last.
function grouped(d, v, xs) {
  const keys = {
    milestone: (x) => milestonesOf(d, x).map((m) => [`m${m.id}`, html`<${NamedLink} kind="milestone" r=${m} />`]),
    plan: (x) => plansOf(d, x).map((p) => [`p${p.id}`, html`<${NamedLink} kind="plan" r=${p} />`]),
    tree: (x) => treesOf(d, x).map((w) => [w, w === "trunk" ? "trunk" : `work tree ${w}`]),
    status: (x) => [[x.status, x.status === "pending" ? "open" : x.status]],
    type: (x) => [x.signoff ? ["signoff", "sign-offs"] : ["question", "questions"]],
    age: (x) => [[age(x), age(x)]],
  }[v.group];
  if (!keys) return [[null, null, xs]];
  const gs = new Map();
  for (const x of xs) {
    const ks = keys(x);
    for (const [k, label] of ks.length ? ks : [[null, "no task waits"]]) (gs.get(k) || gs.set(k, [k, label, []]).get(k))[2].push(x);
  }
  const all = [...gs.values()];
  if (v.group === "status") all.sort((a, b) => STATUS_ORDER.indexOf(a[0]) - STATUS_ORDER.indexOf(b[0]));
  if (v.group === "type") all.sort((a, b) => (a[0] === "signoff") - (b[0] === "signoff"));
  return all.filter((g) => g[0] !== null).concat(all.filter((g) => g[0] === null));
}

// The list as last filtered, sorted and grouped, each decision once.
const order = (d, v, extra) => [...new Set(grouped(d, v, select(d, v, extra)).flatMap((g) => g[2]))];

// The pending decision to open after answering x: the next one in the list as last filtered, else the first; null if none.
export function nextDecision(d, x) {
  const ids = order(d, { ...DEFAULTS, ...saved(), status: "open" }).map((y) => y.id);
  const i = ids.indexOf(x.id);
  return ids.slice(i + 1).concat(ids.slice(0, Math.max(i, 0))).find((id) => id !== x.id) ?? null;
}

// Links to the decisions before and after x in that list; none where it has none. One the filter drops (just
// answered, say) sits where it would as a pending one.
export function Neighbours({ d, x }) {
  const v = { ...DEFAULTS, ...saved() };
  let xs = order(d, v), i = xs.findIndex((y) => y.id === x.id);
  if (i < 0) { xs = order(d, v, { ...x, status: "pending", closed_at: null }); i = xs.findIndex((y) => y.id === x.id); }
  const link = (label, y) => y ? html`<div>${label}: <a href=${`#/decision/${y.id}`}>${y.subject}</a></div>` : null;
  const prev = xs[i - 1], next = xs[i + 1];
  return prev || next ? html`<div class="neighbours">${link("previous decision", prev)}${link("next decision", next)}</div>` : null;
}

// once, decided by a worker, superseded: what keeps a closed decision out of the log or marks it.
function DecisionTags({ d, x }) {
  const by = d.supersededBy.get(x.id) || [];
  return html`${x.kind === "once" && !x.signoff ? html` <span class="tag">once</span>` : null}
    ${x.decided_by_task != null ? html` <span class="tag">worker's choice</span>` : null}
    ${by.length ? html` <span class="tag">${by.some((s) => !s.note) ? "superseded" : "partly superseded"} by ${by.map((s) => `d${s.id}`).join(", ")}</span>` : null}`;
}

function Row({ d, x }) {
  const { waiting, top, stalls } = impact(d, x);
  const ms = milestonesOf(d, x);
  const by = x.created_by_task != null ? d.task.get(x.created_by_task) : null;
  const pending = x.status === "pending";
  return html`<tr>
    <td style="width:56px"><${Id} kind="decision" id=${x.id} /></td>
    <td class="subject"><a href=${`#/decision/${x.id}`}>${x.subject}</a> ${x.signoff ? html`<span class="tag signoff">${x.signoff}</span>` : null}
      ${stalls ? html` <span class="tag signoff" title="its tasks have a higher priority than the head of the queue">would run next</span>` : null}
      <${DecisionTags} d=${d} x=${x} />
      ${pending ? html`${x.intro ? html`<div class="intro-line">${x.intro}</div>` : null}
        ${x.options.length ? html`<div class="muted" style="font-size:12px">${x.options.join(" / ")}</div>` : null}`
        : html`<div class="muted" style="font-size:12px"><${InlineMd} text=${x.answer || x.reason || ""} /></div>`}
      <div class="ctx">${ms.length ? html`<span>${ms.map((m, i) => html`${i ? ", " : ""}<${NamedLink} kind="milestone" r=${m} />`)}</span>` : null}
        ${waiting.length ? html`<span>holds up ${waiting.map((t, i) => html`${i ? ", " : ""}<${TaskLink} t=${t} />`)} (prio ${top})</span>`
          : pending ? html`<span class="muted">holds up nothing</span>` : null}
        ${by ? html`<span class="muted">asked by <${TaskLink} t=${by} /></span>` : null}</div></td>
    <td style="width:100px"><${Pill} status=${x.status} /></td>
    <td class="muted" style="width:110px"><${Time} ts=${when(x)} /></td></tr>`;
}

function Pick({ label, value, set, options }) {
  return html`<label class="pick">${label} <select class="small" value=${value} onChange=${(e) => set(e.target.value)}>
    ${options.map(([k, l]) => html`<option value=${k}>${l}</option>`)}</select></label>`;
}

export function Decisions({ d, query }) {
  const [v, setV] = useState(() => { const n = fromQuery(query); if (query) save(n); return n; });
  const seen = useRef(query);
  if (seen.current !== query) {
    seen.current = query;
    if ((query || "") !== toQuery(v)) { const n = fromQuery(query); setV(n); save(n); }
  }
  const set = (k) => (x) => {
    const n = { ...v, [k]: x };
    setV(n); save(n);
    const qs = toQuery(n);
    seen.current = qs || null;
    history.replaceState(null, "", `#/decisions${qs ? "?" + qs : ""}`);
  };
  const reset = () => { setV(DEFAULTS); save(DEFAULTS); seen.current = null; history.replaceState(null, "", "#/decisions"); };
  const xs = select(d, v);
  const trees = Object.keys(d.state.worktrees || {}).length > 0;
  const ms = uniq(d.decisions.flatMap((x) => milestonesOf(d, x))).sort((a, b) => a.id - b.id);
  const groups = grouped(d, v, xs);
  const changed = toQuery(v) !== "";
  const table = (ys) => html`<div class="tablewrap"><table><tbody>${ys.map((x) => html`<${Row} key=${x.id} d=${d} x=${x} />`)}</tbody></table></div>`;
  return html`<h1>Decisions</h1>
    <div class="sub">Answer one on its page, in a Claude session, with <code>pm decide</code> or <code>pm decision answer</code>; <a href="#/reports">an executive summary</a> tells what changed.</div>
    <${Chips} value=${v.status} set=${set("status")} options=${[["open", "open"], ["log", "decision log"], ["closed", "closed"], ["all", "all"]]} />
    <div class="row filters">
      <${Pick} label="type" value=${v.type} set=${set("type")} options=${[["all", "all"], ["questions", "questions"], ["signoffs", "sign-offs"]]} />
      <${Pick} label="milestone" value=${v.milestone} set=${set("milestone")}
        options=${[["all", "all"], ...ms.map((m) => [String(m.id), `m${m.id} ${m.subject}`]), ["none", "none (no task waits)"]]} />
      <${Pick} label="holds up" value=${v.holds} set=${set("holds")}
        options=${[["any", "any"], ["next", "would run next"], ["some", "tasks"], ["none", "nothing"]]} />
      <${Pick} label="sort" value=${v.sort} set=${set("sort")}
        options=${[["recent", "most recent first"], ["oldest", "oldest first"], ["urgent", "most urgent"], ["most", "most tasks held up"]]} />
      <${Pick} label="group by" value=${v.group} set=${set("group")}
        options=${[["none", "none"], ["milestone", "milestone"], ["plan", "plan"], ["status", "status"], ["type", "type"], ["age", "age"],
          ...(trees ? [["tree", "work tree"]] : [])]} />
      <input class="small search" type="search" placeholder="search" value=${v.q} onInput=${(e) => set("q")(e.target.value)} />
      ${changed ? html`<button class="iconbtn" onClick=${reset}>reset</button>` : null}</div>
    ${v.status === "log" ? html`<div class="sub">Answered lasting decisions nothing fully supersedes: <code>pm decision list --answered</code>.</div>` : null}
    <div class="sub">${xs.length} decision${xs.length === 1 ? "" : "s"}</div>
    ${!xs.length ? html`<div class="empty">None${changed ? " match" : " open"}.</div>`
      : groups.map(([k, label, ys]) => label === null ? table(ys) : html`<h3>${label} <span class="muted">(${ys.length})</span></h3>${table(ys)}`)}`;
}
