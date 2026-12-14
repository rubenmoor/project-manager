# pm-dashboard

An optional, local web view and editor for a pm project: milestones, plans, tasks, the queue, decisions and worker runs, live while `pm run` works. It lives in the pm repository but is a separate package, never installed with `pm`. It imports `pm` to read and change `tasks.sql`, so both always agree on the schema and the rules.

## Run

In the project's git repository (the one with `project-manager.toml`):

- `nix run github:<you>/pm#dashboard`, or `nix run .#dashboard` in this repository
- `nix run github:rubenmoor/project-manager#dashboard-live`: GitHub main's dashboard, restarted on every push
  - polls `git ls-remote` (`--interval 60` s); builds the new commit first, keeps the old server if the build fails; same port
  - a server that exited (e.g. a config error): started again once `project-manager.toml` changes
  - `--repo owner/name`, `--branch main`; other options go to pm-dashboard
  - open tabs reload on a new pm version, once no editor has focus
- `pipx install .` (pm) then `pipx inject pm ./dashboard --include-apps`
- from a checkout: `PYTHONPATH=<repo>:<repo>/dashboard python3 -m pm_dashboard`
- options: `pm-dashboard [repo …] [--port 8642] [--allowed-host HOST …]`; serves `http://127.0.0.1:8642/` only; port taken: tries the next, up to 20, prints the URL used
  - `--allowed-host project-manager-dashboard.localhost`: also accept that Host header, with or without the port (reverse proxy, `*.localhost` names); repeatable

## Projects
One dashboard shows several independent pm projects, each in its own git repository.

- the repositories given on the command line (none: the one around the current directory), then the saved ones
- a project's pages at `/p/<name>/` (name: folder name; on a clash `<parent>-<name>`); `/` opens the first; old `/#/…` links land there
- switcher: click the project name in the top bar; per project a running dot, pending decisions, errors; on the button the other projects' running dot and pending decisions
  - "Add project": a path in or below a git repository with `project-manager.toml`; watched at once, saved in `~/.config/pm-dashboard/projects` (`$XDG_CONFIG_HOME`)
  - ×: off the dashboard (and the saved list); the folder stays as it is
  - no project: the start page asks for one
- a project that can't load (e.g. a config error) shows its error and is tried again every 5 s; the others keep working
- each tab polls `/api/poll` once a second (no held connection: browsers allow ~6 per host, so many tabs would stall); full state only for the project shown, refetched when its version changes
- usage line and burn clock: account-wide, from every project's worker logs; tokens and cost in it: the shown project's workers
- notifications from every project, the project's name in the title; a click opens it

## Views
- Every page: a yellow banner while the trunk has uncommitted changes and no trunk task runs: the trunk's next task can't start, nor the tasks it may rewrite; tasks held by a planning task show "waits for tN" (queue tag, task page)
- Task page: Prerequisites: what it requires (× removes one, "Require" adds a task id) and what requires it; a banner while it waits for one (red: dropped)

- **Live** (home while pm runs): left, one timeline: queue above (next nearest), the running tasks between two rules, one per work tree, stacked (a warm hand-off: "same Claude session as task M (run N), task k, context 34k of 80k" (the session's context when it resumed, `HANDOFF_CONTEXT`)), done and dropped tasks below (newest first); a click selects a task (outline); right, the selected task's task page (below), with a link to it
  - running tasks (or what pm run is doing) pinned in the middle; queue and done/dropped scroll on their own; queue opens at "next"
  - animated moves (not on load, not with reduced motion)
    - a finished task's card morphs into its done row (green flash, older rows slide down); the next task's queue row into the running slot
    - rows moved within the queue (priority, a decision answered) slide to their new place; new rows fade in, highlighted
  - while a finished task's worker wraps up, that task stays selected
  - Tasks waiting only for prerequisite tasks: queued like the others, after their prerequisites, tagged "waits for t12" (red: dropped)
  - "blocked" (queue header, off by default, remembered in the browser): open tasks waiting for pending decisions, in purple, where they would queue once unblocked, with what they wait for (`d5`, `t12`)
  - failed last run: a red "failed" pill in the queue; with no worker running, "pm run stopped: task N failed" and the likely cause
  - crashed `pm run` (e.g. disk full): "pm not running", the task it was on and its error (also on the overview, and a notification); its stale `running` run shows as "crashed"
  - `pm run` stopped for a reason (`Stopped: …`): "pm not running" and the reason (also on the overview, and a notification)
- Error banner: names what failed ("git failed in work tree creative-writing", "Can't read tasks.sql"), then the error
- **Overview**: run controls on top, then running tasks, decisions waiting on you, cost, open and on-hold milestones with progress, queue head; without milestones a welcome screen with one button
  - Run: starts `pm run --quiet` with the dashboard's own pm, in its own session (outlives a restarted dashboard), PATH from your login shell (`$SHELL -lic`; a systemd-started dashboard lacks claude); its start errors in `.git/pm-run.out`
  - Stop: like `pm stop` (SIGUSR1), "stopping…" until it ends; Force kill: SIGTERM after a confirm, like a second Ctrl-C (runs interrupted, leftovers stashed, tasks run again)
  - below: last 200 lines of `.git/pm-run.log`, 20-row read-only textarea, follows the end unless scrolled up
- **Queue**: as `pm run` sees it; open tasks it leaves out and why
- **Tasks**: every task. On top: pending decisions by how many open tasks answering each frees (it is their only blocker), the top one highlighted, each listing its waiting tasks; then executive interventions (exec tasks, no plan; add one there); then by milestone (queue index) and plan, done plans folded; open, closed or all
- **Milestones**: open and on-hold cards grouped by queue index (lowest first), completed ones in their own column on the right (newest first); with progress and the number of pending decisions its open tasks wait for, linked to exactly those (`#/decisions?milestone=N`); progress bars fill smoothly as tasks close
- **Plan**, **decision** pages: the intro (plain English) on top; the body right below it, hidden behind "Show details" (shown when there is no intro); a plan's intro is editable; decision lists show the intro under the subject
- **Milestone**, **plans**: plans by priority with their tasks; filters by status and kind; change a milestone's queue index; put a milestone on hold or resume it (its plans and open tasks show "on hold")
- **Task**: queue position or what blocks it, note, priority, work tree (open task: a dropdown of `[worktrees]`; exec, planning and cleanup tasks: the trunk), model (open task: pm's pick by kind or after a failure, or a chosen one), decisions; after a failed run: pm's summary; the body last, at the bottom
  - done or dropped: rows its commit touched (Affected: tasks created first; tasks, plans, decisions, milestones: new, edited, done, dropped, answered, waits for …; each styled by kind; says why when empty), files changed, the full diff (syntax highlighted)
  - runs, worker log (live while it runs, following its end)
  - worker log: new lines fade in
  - worker log always shown, each event with the time pm got it (local, HH:MM:SS; none in logs before pm 57): a box 20 lines high, opened at its end, following it while scrolled there; scroll up for earlier lines (`?log` scrolls to it)
  - diff starts hidden; "show" shows it in full
- **Decisions**: one list, filtered, sorted and optionally grouped; defaults: open, most recent first, no groups
  - status chips: open · decision log (as `pm decision list --answered`) · closed · all
  - type (questions, sign-offs), milestone (or none: no task waits), holds up (would run next, tasks, nothing), text search
  - sort: most recent (closed_at, else created_at), oldest, most urgent (would run next, top prio of waiting tasks, count), most tasks held up
  - group by: milestone, plan, status, type, age (today, this week, this month, older), work tree (with [worktrees]); a decision under each of its groups
  - kept in the URL and per project in localStorage, restored on return; "reset" back to the defaults; a milestone's "N pending decisions" links `?milestone=<id>`
  - row: milestones, waiting tasks (prio), asking task, "would run next", tags for one-offs, workers' own choices, superseded ones; a closed one shows its answer
  - a decision's page shows consequences and supersede links; a pending one is resolved there (below)
  - at its bottom, below a rule: previous and next decision in the list as last filtered, sorted and grouped; none shown where there is none; one the filter drops (just answered) sits where it would as a pending one
- **Reports**: on top a button per kind, `pm summary request` and `pm report request` (exec tasks, priority 10000); while one is open its button is disabled and links to it; then the custom report form, `pm report ask` (open questions listed with their task); below every report of every kind, newest first
  - custom report: the question quoted, then the one-paragraph answer
  - executive summary: reads the previous one and reports the delta
  - resource use report: per category (criteria below its name) tasks, time, tokens, cost and shares, bars by time
- **Runs**: per task kind and model: runs, failures, cost per run; average cost of done work runs that resumed a session (warm hand-off) against fresh ones; cost per day, per task kind, per milestone; done and dropped tasks per cost bracket (total over their runs); every run, with its place in a shared Claude session ("↳ 2/3")
- Status line (bottom): Claude account usage of the 5-hour window (only when the last event has one) and the week (%, reset time), tokens and cost of pm's workers in each; a marker in each bar shows how much of the window has passed: bar green while usage is behind it (budget left at the reset), orange once ahead (runs out before the reset)
- Versions (bottom right, every page): `pm N` = the `pm` on PATH, `db N` = schema tasks.sql is saved in, `dashboard N` = the pm the dashboard imports (runs `pm run` with); orange where one differs from the dashboard's; hover: paths and schemas
  - Burn-rate clock next to the week's %: weekly utilization gained over the last hour (rate_limit_events in the worker logs), per hour; green and still up to 1/168 per hour (what lasts the week), ticking yellow up to twice that, orange above
- Milestone implemented: a message with fireworks (no sound), shown once the tab is visible again; stays until "Yay!"; remembered per project in the browser
- Notifications (`notify` in the top bar), from every project: a new pending decision, a failed run, `pm run` stopped or done
- Ids: every task, plan and milestone shown with its id first (`t12`, `p3`, `m1`), as workers and Claude refer to them
- Search: a number finds that id
- "archived: hidden | shown" in the header: plans and tasks of rejected sign-offs left out of every list (default), or shown with an "archived" pill; by link they always open (remembered per browser)

## Editing

Text is edited in place, through pm's own methods; each change is a commit (`pm: … (dashboard)`).

- Subjects and bodies of milestones, plans and tasks: rendered; Enter or a click shows the Markdown source (CodeMirror, marked "Markdown"); Esc or leaving it saves
- Priorities: click the number; empty clears it
- Tasks: done or drop with a note; add milestones (with a queue index, default 0) and tasks (plans come from workers)
- Pending decisions, on their page, as `pm decision answer|approve|irrelevant`: pick an option or write the answer (Markdown, edited like a body; Esc renders it), one-off, supersedes; Answer or Ctrl-Enter. Sign-offs: Approve; a plan or masterplan sign-off shows the plan editable in place (saved to the plan; Approve then approves the edited version) and "return with feedback…": a Markdown draft, Return closes it as returned and queues the plan's revision. Reject (any sign-off): a one-line optional reason, Enter or Submit, Esc cancels; archives what it approves (`pm decision reject`); a task-queue sign-off also lists its tasks, each with its own reject… "& next" (Ctrl-Shift-Enter): then the next pending decision in the Decisions list as last filtered and sorted, or the list when none is left. Irrelevant: a reason; drops the open tasks waiting for it.
- Unsubmitted input kept: every form and in-place edit is saved to localStorage on each keystroke, per project (`pm-draft:<project>:…`); a reload, a closed tab or a browser crash brings it back prefilled (an add form with a draft opens by itself, an unsaved body edit reopens in its editor); cleared once submitted or saved, or emptied; dropped after 30 days
- Images in every Markdown editor: paste (Ctrl-V) or drop a screenshot; stored by pm in `pm-images/<sha256[:12]>.<ext>` next to `tasks.sql` (PNG, JPEG, GIF, WebP; ≤ 5 MB), committed, inserted as `![](pm-images/…)`; shown inline, a click opens full size
- After adding a milestone: add another, or start `pm run` in the terminal (the page says whether it runs)
- Edits cascade as in pm: a changed milestone queues "revise the masterplan of milestone N: …"; a changed plan queues "create tasks for plan N: …" and "revise plan M: …" for each plan below it
- Implemented milestones, done plans (no open task, nor in the plans below them) and closed tasks are read-only; pm refuses changes to them
- While a worker runs: the running task can't be changed; other changes are allowed and committed with the running task, not on their own (pm's rules)
- A text edit is refused if the row changed since editing started (a worker or another window): copy your text, then edit the new version
- pm's checks apply: e.g. an open task needs a body

## How it works

- Reads the working copy of `tasks.sql` (a running worker's changes included) through `pm.Project.connect()`
- Polls `tasks.sql`, `.git/HEAD`, `.git/index`, `.git/logs/HEAD` every 0.5 s; pushes changes over server-sent events; the browser refetches the snapshot
- The running tasks: the `run` rows with result `running` (one per work tree) that `pm run` keeps while workers work, and only while `pm run` holds its lock; else it is stale and the error comes from `pm.Project.run_crash`
- Between tasks: a running task already done (its worker finishing), then `pm run` committing and picking the next task or waiting for a usage limit: told apart by the run row and `pm run`'s lock (`pm.Project.run_pid`); shown with a spinner; `pm run` alive with an empty queue: "pm run waits for tasks"
- Worker log: `.git/pm-logs/task-<id>-run-<run>.log` (`task-<id>.log`: the latest), shown as `pm run` shows it (`pm.Project.read_event`); `pm run` flushes it per line
- Usage limits: the newest `rate_limit_event` in the worker logs (claude's stream-json); as of the last worker's API call, so stale between runs; usage outside pm counts in the % but not in the token totals
- A task's commit: the one `pm run` made, `task <id>: <subject>`
- Unreadable `tasks.sql` (mid-merge, hand edit): the error, plus the last state that could be read
- Project files in all rendered Markdown: path-like words (`notes/plan.md`, inline code too) and relative links/images become links, only if the file exists in the project folder (`api/files`, batched); extensions .md, .html, .jpg/.jpeg/.png/.gif/.webp, .mp4; a missing link target: dotted plain text
  - `.md` opens in the dashboard (`#/file/<path>`, rendered; its links relative to its own folder); others in a new tab (`file/<path>`); `![](clip.mp4)`: a video player
  - `file/<path>` refuses paths outside the project folder, in `.git`, or of other types; served sandboxed (an HTML page's scripts can't reach the API); byte ranges for video
- Security: binds 127.0.0.1; checks Host (and Origin for writes); writes need a JSON body (images: an image body); CSP without inline scripts; HTML in Markdown is shown as text

## Code

- `pm_dashboard/__init__.py`: server, watcher, JSON API (`/api/state`, `/api/log/<task>?from=N`, `/api/poll`, `/api/task/<id>/commit`, `/api/usage`, `POST /api/edit`)
- `pm_dashboard/edit.py`: writes and the run rules; history from git
- `pm_dashboard/static/`: `app.js` (shell, routing, live state), `views.js` (pages), `live.js` (run view), `editor.js` (in-place editing), `add.js` (forms, welcome), `affected.js` (rows a task's commit touched), `tasks.js`, `reports.js`, `diff.js`, `notify.js`, `usage.js`, `ui.js` (components, charts), `data.js` (indexes, what pm derives)
- `pm_dashboard/static/vendor/`: Preact + htm 3.1.1, marked 12.0.2, diff2html 3.4.48 (slim, with highlight.js), CodeMirror 6 bundled from `vendor-src/codemirror.js`:
  `npm i esbuild codemirror@6.0.1 @codemirror/lang-markdown@6.2.5 && npx esbuild vendor-src/codemirror.js --bundle --format=esm --minify --outfile=…/vendor/codemirror.js`
