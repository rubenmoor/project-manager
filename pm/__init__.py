"""pm: a project manager for Claude Code workers (README.md). Milestones -> plans -> tasks, plus decisions for the
human, in SQLite: the project keeps them as SQL text in tasks.sql, tracked by git, which every command loads into an
in-memory database (the schema is SCHEMA below). A new milestone comes with a first plan, the masterplan (body
"tbd."), and a task that writes it; a new or edited plan queues a task that splits it into tasks; edits cascade: a
changed milestone queues the revision of its masterplan, a changed plan that of the plans below it and of its open
tasks; implemented milestones, done plans and closed tasks can't be changed; a milestone whose tasks are all closed
gets a last one, the post-milestone cleanup, before it is implemented; a milestone on hold keeps its tasks out of
the queue until it is resumed. An exec task (kind exec) is the human's direct intervention: no plan, so no milestone,
queued as if at milestone queue index 0; one is the executive summary (`pm summary request`, SUMMARY_PRIORITY): its
worker reads the previous summary and stores the new one in the summary table; another is the resource use report
(`pm report request`): its worker sorts every done task into categories of its own making, pm sums their runs' time,
tokens and cost; a custom report (`pm report ask`) answers the human's question in one paragraph. The queue (the `queue` view): open
tasks of open milestones, and open exec tasks, that no pending decision blocks and whose prerequisite tasks
(task_prerequisite_tasks) are done, by the milestone's queue index (lowest first; exec: 0), then highest priority
first, then by milestone, plan and task. Priority is a hint for what goes first; a strict order is a prerequisite.
Worked one task at a time by `claude -p` per work tree ([worktrees] in the config, task.worktree), in parallel: a task
runs in its git work tree, which is merged into the trunk (the project's own checkout) after it; the trunk runs the
human's exec tasks and pm's planning and cleanup tasks. Standard library only (Python 3.11+).

    pm init | status | queue | show <task|d32|p3|m1> | validate | decide | run [--once] [--dry-run] | instructions [topic|--all]
    pm milestone add|set|hold|resume|list|show …   pm plan add|edit|list …   pm task add|set|done|drop|redo|requires|priority …
    pm decision add|list|show|answer|approve|return|irrelevant|record|supersede|consequences|kind …
    pm summary request|add|show|list   pm report request|tasks|add|ask|answer|show|list
    pm task-pending-decision <task> <decision>

Works on the git repository around the current directory. `pm init` writes the settings, project-manager.toml (the
template is the file of that name next to this one), and commits it; the first command that changes the
database writes it. pm commits its own changes to tasks.sql; workers commit them with their work. Nothing is pushed.
"""
import argparse, collections, contextlib, datetime, fcntl, functools, hashlib, json, os, queue, re, shlex, signal, sqlite3, \
    subprocess, sys, threading, time, tomllib, traceback, zoneinfo
from pathlib import Path


VERSION = 121  # bump by one with every commit (AGENTS.md)
CONFIG_FILE = "project-manager.toml"
CONFIG_TEMPLATE = (Path(__file__).parent / CONFIG_FILE).read_text(encoding="utf-8")
INSTRUCTIONS = Path(__file__).parent / "instructions"
INSTRUCTION_TOPICS = ("model", "queue", "plans", "tasks", "decisions", "recipes", "human", "errors")
GUARD = Path(__file__).parent / "guard.py"
# Images in Markdown (pasted in the dashboard, `pm image add`): <database's folder>/pm-images/<sha256[:12]>.<ext>, tracked.
IMAGES_DIR = "pm-images"
IMAGE_TYPES = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))
MAX_IMAGE_MB = 5    # Claude's limit per image
# In {settings}: `claude -p` ends with the turn, so a background job dies unwatched; long checks run in the foreground.
# Loose objects (MB) that make pm pack them: each commit adds a full copy of the database; git's own `gc --auto` waits
# for ~6700 objects, gigabytes at a few MB per copy.
REPACK_LOOSE_MB = 50
REPACK = ("import fcntl, subprocess, sys\nf = open(sys.argv[1], 'w')\ntry:\n    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
          "except OSError:\n    sys.exit()\nsubprocess.run(['git', 'repack', '-d', '-q'])")
WORKER_ENV = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1", "BASH_MAX_TIMEOUT_MS": "3600000"}
EPILOG = "Agents (LLMs): read `pm instructions` first: rules, every command, topics for details."
PROMPT_KEYS = ("masterplan_prompt", "plan_tasks_prompt", "revise_masterplan_prompt", "revise_plan_prompt",
               "revise_feedback_prompt",
               "cleanup_prompt", "investigate_prompt", "summary_prompt",
               "report_prompt", "custom_report_prompt", "merge_prompt")
PRIORITY_KEYS = ("plan_priority_prompt", "task_priority_prompt")
# Items are referred to by id and full subject, `ref()`: plain in a subject, in backticks in a body.
CLEANUP_SUBJECT = "post-milestone cleanup of {}"
PLAN_TASKS_SUBJECT = "create tasks for {}"
WRITE_MASTERPLAN_SUBJECT = "write the masterplan of {}"
REVISE_MASTERPLAN_SUBJECT = "revise the masterplan of {}"
REVISE_PLAN_SUBJECT = "revise {}"
INVESTIGATE_SUBJECT = "investigate the failure of {}"
MERGE_SUBJECT = "merge the trunk and work tree {}"
WORKTREE_BRANCH = "pm/wt/"     # + the work tree's name: the branch of its checkout
SUMMARY_SUBJECT = "write an executive summary"
SUMMARY_PRIORITY = 10000
REPORT_SUBJECT = "write a resource use report"
CUSTOM_REPORT_SUBJECT = "answer: {}"
# Dedupes queued planning tasks: a running one may have read the old text already, so it doesn't count.
NOT_RUNNING = "AND id NOT IN (SELECT task_id FROM run WHERE result = 'running')"
# work: the default; plan: writes a plan; made by pm only: masterplan, split ("create tasks for plan N: …"), cleanup,
# revise ("revise the masterplan of milestone N: …", "revise plan N: …"), investigate (a failed task), merge (a work
# tree's branch that didn't merge); made by the human only: exec (an executive intervention, the only kind without a plan)
TASK_KINDS = ("work", "plan", "masterplan", "split", "cleanup", "revise", "investigate", "merge", "exec")
# Run in the trunk (no work tree); investigate: where the failed task ran; the others in a work tree.
REPLANNING_KINDS = ("masterplan", "split", "revise")   # hold back the tasks of their plan and the plans below it
TRUNK_KINDS = ("exec", "masterplan", "split", "revise", "cleanup")
PLANNING_KINDS = ("plan", "masterplan", "split")
# `signoff` in project-manager.toml → decision.signoff; a sign-off's only answer is SIGNOFF_ANSWER
SIGNOFF_LEVELS = {"masterplans": "masterplan", "plans": "plan", "task-queue": "task-queue", "web": "web"}
# A task marked web gets these, once signed off (or if "web" isn't in `signoff`)
WEB_TOOLS = ["WebSearch", "WebFetch"]
SIGNOFF_ANSWER = "approve"
INTRO_RULE = ("one paragraph, 2 to 4 sentences, in plain English for an interested outsider who knows neither the code "
              "nor how the work is organised: what this is about and why it matters. No ids, file names, code or "
              "project-management words (task, plan, milestone, sign-off, worker, pm). A decision's intro says what has "
              "to be chosen, between which options, and what changes with the answer")
SIGNOFF_INTROS = {
    "plan": "Approving lets the work described here go ahead.",
    "task-queue": "New work is lined up and waits for a go-ahead before it starts. Approving lets it begin; the list "
                  "below shows what will be done.",
    "web": "The next piece of work needs to look things up on the internet: search the web and read web pages. "
           "Approving allows that for this piece of work only.",
}
# The decision log: answered lasting questions that nothing fully supersedes.
IN_LOG = ("status = 'answered' AND signoff IS NULL AND kind = 'rule' AND id NOT IN (SELECT superseded_id FROM "
          "decision_supersedes s JOIN decision n ON n.id = s.decision_id WHERE s.note = '' AND n.status = 'answered')")

SCHEMA_VERSION = 33
WHICH_PM = f"pm {VERSION}, {__file__}"     # a stale PYTHONPATH can load another pm than the one installed
# A change to SCHEMA raises SCHEMA_VERSION and adds MIGRATIONS[old version]: SQL (or a function of the connection)
# run on a database of that version, after which the rows are copied into SCHEMA by column name (Project.migrate).
# Columns and tables SCHEMA dropped are left behind, new ones get their defaults; so only renames, moved data and new
# columns without a default need a step, else "".
def revise_kind(con):
    """14 -> 15: revisions of plans, told apart by their subject before, get the kind revise."""
    con.execute("PRAGMA ignore_check_constraints = ON")
    con.execute("UPDATE task SET kind = 'revise' WHERE kind IN ('plan', 'masterplan') "
                "AND (subject LIKE 'revise the masterplan of %' OR subject LIKE 'revise plan %')")


def drop_summary_kind(con):
    """18 -> 19: summary tasks are work tasks without a plan."""
    con.execute("PRAGMA ignore_check_constraints = ON")
    con.execute("UPDATE task SET kind = 'work' WHERE kind = 'summary'")


def exec_kind(con):
    """19 -> 20: tasks without a plan get the kind exec."""
    con.execute("PRAGMA ignore_check_constraints = ON")
    con.execute("UPDATE task SET kind = 'exec' WHERE plan_id IS NULL")


def trunk_kinds(con):
    """26 -> 27: exec, planning and cleanup tasks run in the trunk."""
    con.execute("UPDATE task SET worktree = NULL WHERE kind IN ('exec', 'masterplan', 'split', 'revise', 'cleanup')")


MIGRATIONS = {12: "", 13: "", 14: revise_kind, 15: "", 16: "", 17: "", 18: drop_summary_kind, 19: exec_kind,
              20: "", 21: "", 22: "", 23: "", 24: "", 25: "", 26: trunk_kinds, 27: "", 28: "", 29: "", 30: "", 31: "", 32: ""}
# Timestamps: UTC, "2026-10-11T16:30:00Z". created_by_task: the task whose worker created the row; NULL: the human or pm.
SCHEMA = """
CREATE TABLE milestone (
    id             INTEGER PRIMARY KEY,
    subject        TEXT NOT NULL CHECK (trim(subject) <> ''),
    status         TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'on-hold', 'implemented')),
    body           TEXT NOT NULL DEFAULT '',               -- Markdown
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    implemented_at TEXT,
    queue_index    INTEGER NOT NULL DEFAULT 0,             -- its tasks are queued lowest index first, then by priority
    CONSTRAINT "implemented_at is set exactly when implemented" CHECK ((status = 'implemented') = (implemented_at IS NOT NULL))
) STRICT;

CREATE TABLE plan (
    id              INTEGER PRIMARY KEY,
    milestone_id    INTEGER NOT NULL REFERENCES milestone (id),
    subject         TEXT NOT NULL CHECK (trim(subject) <> ''),
    priority        INTEGER,                               -- NULL: 0
    body            TEXT NOT NULL CONSTRAINT "a plan needs a body" CHECK (trim(body) <> ''),
    intro           TEXT NOT NULL DEFAULT '',              -- plain English for an outsider; required by pm since schema 23
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    created_by_task INTEGER REFERENCES task (id),
    archived_by_decision INTEGER REFERENCES decision (id)  -- its sign-off was rejected: kept, hidden; NULL: live
) STRICT;

CREATE TABLE task (
    id              INTEGER PRIMARY KEY,
    plan_id         INTEGER REFERENCES plan (id),          -- NULL: exec, and only exec
    subject         TEXT NOT NULL CHECK (trim(subject) <> ''),
    kind            TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'plan', 'masterplan', 'split', 'cleanup', 'revise', 'investigate', 'merge', 'exec')),
    status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'dropped', 'archived')),  -- archived: a rejected sign-off
    priority        INTEGER,                               -- NULL: the plan's
    note            TEXT,                                  -- done: date, files; dropped, archived: reason
    body            TEXT NOT NULL DEFAULT '',              -- Markdown
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    retired_at      TEXT,                                  -- done, dropped or archived
    created_by_task INTEGER REFERENCES task (id),
    web             INTEGER NOT NULL DEFAULT 0 CHECK (web IN (0, 1)),  -- 1: its worker gets WebSearch and WebFetch
    model           TEXT CHECK (model IS NULL OR trim(model) <> ''),  -- claude --model; NULL: [models] in the config
    worktree        TEXT CHECK (worktree GLOB '[a-z0-9]*' AND worktree NOT GLOB '*[^a-z0-9-]*'),  -- [worktrees]; NULL: the trunk
    phase           TEXT NOT NULL DEFAULT 'implementing' CHECK (phase IN ('implementing', 'verifying', 'reworking')),  -- while open
    tries           TEXT CHECK (tries IS NULL OR json_type(tries) = 'array'),  -- worker per try (`--tries`); NULL: [models]
    verify_model    TEXT CHECK (verify_model IS NULL OR json_type(verify_model) = 'array'),  -- verifier per try; NULL: [models]
    verify          INTEGER CHECK (verify IN (0, 1)),      -- `--verify` / `--no-verify`; NULL: [models]
    extra_tries     INTEGER NOT NULL DEFAULT 0,            -- the human's "one more try" answers, beyond max_tries
    revert          TEXT,                                  -- dropped unaccepted: 'pending', then the revert's commit or 'task <id>'
    CONSTRAINT "an open task needs a body" CHECK (status <> 'open' OR trim(body) <> ''),
    CONSTRAINT "retired_at is set exactly when done or dropped" CHECK ((status = 'open') = (retired_at IS NULL)),
    CONSTRAINT "an exec task has no plan, every other task has one" CHECK ((kind = 'exec') = (plan_id IS NULL)),
    CONSTRAINT "exec, planning and cleanup tasks run in the trunk" CHECK (kind NOT IN ('exec', 'masterplan', 'split', 'revise', 'cleanup') OR worktree IS NULL)
) STRICT;

CREATE TABLE decision (
    id              INTEGER PRIMARY KEY,
    subject         TEXT NOT NULL CHECK (trim(subject) <> ''),
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'answered', 'irrelevant', 'returned', 'rejected')),
    options         TEXT NOT NULL DEFAULT '[]' CHECK (json_type(options) = 'array'),  -- recommended first
    body            TEXT NOT NULL DEFAULT '',
    intro           TEXT NOT NULL DEFAULT '',              -- plain English: what is to be decided; required since schema 23
    answer          TEXT,
    reason          TEXT,                                  -- irrelevant: why; returned: the human's feedback; rejected: why, optional
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    closed_at       TEXT,
    created_by_task INTEGER REFERENCES task (id),
    signoff         TEXT CHECK (signoff IN ('masterplan', 'plan', 'task-queue', 'web')),  -- made by pm; NULL: a question
    kind            TEXT NOT NULL DEFAULT 'rule' CHECK (kind IN ('rule', 'once')),  -- once: a go-ahead, not in the log
    decided_by_task INTEGER REFERENCES task (id),          -- a worker's own choice (`pm decision record`); NULL: the human
    consequences    TEXT NOT NULL DEFAULT '',              -- what changed because of the answer; appended
    CONSTRAINT "a sign-off is only approved"
    CHECK (signoff IS NULL OR status <> 'irrelevant' AND coalesce(answer, 'approve') = 'approve'),
    CONSTRAINT "only a plan or masterplan sign-off is returned"
    CHECK (status <> 'returned' OR signoff IN ('masterplan', 'plan')),
    CONSTRAINT "only a sign-off is rejected" CHECK (status <> 'rejected' OR signoff IS NOT NULL),
    CONSTRAINT "only an answered question has a decider and consequences"
    CHECK (status = 'answered' AND signoff IS NULL OR decided_by_task IS NULL AND consequences = ''),
    CONSTRAINT "pending: no answer, reason or closed_at; answered: answer and closed_at; irrelevant, returned: reason and closed_at; rejected: closed_at"
    CHECK (status = 'pending' AND answer IS NULL AND reason IS NULL AND closed_at IS NULL
           OR status = 'answered' AND answer IS NOT NULL AND closed_at IS NOT NULL
           OR status = 'irrelevant' AND reason IS NOT NULL AND closed_at IS NOT NULL
           OR status = 'returned' AND answer IS NULL AND reason IS NOT NULL AND closed_at IS NOT NULL
           OR status = 'rejected' AND answer IS NULL AND closed_at IS NOT NULL)
) STRICT;

CREATE TABLE run (                                         -- one worker run of `pm run`
    id                    INTEGER PRIMARY KEY,
    task_id               INTEGER NOT NULL REFERENCES task (id),
    started_at            TEXT NOT NULL,
    ended_at              TEXT,                            -- NULL: running
    result                TEXT NOT NULL CHECK (result IN ('running', 'done', 'blocked', 'failed', 'limit', 'killed')),
    reason                TEXT,                            -- failed: why; limit: the message; killed: by `pm kill`
    exit_code             INTEGER,
    base_commit           TEXT,                            -- HEAD when the run started
    worktree              TEXT,                            -- the task's work tree then; NULL: the trunk
    model                 TEXT,                            -- from here on: the worker's JSON output, if any
    session_id            TEXT,
    continues_run         INTEGER REFERENCES run (id),     -- warm hand-off: the run whose Claude session it resumed
    turns                 INTEGER,
    input_tokens          INTEGER,
    output_tokens         INTEGER,
    cache_read_tokens     INTEGER,
    cache_creation_tokens INTEGER,
    cost_usd              REAL,
    context_tokens        INTEGER,                         -- the session's context at the run's last turn
    cache_minutes         INTEGER,                         -- its prompt cache's lifetime: 60 (1 h writes) or 5
    pid                   INTEGER,                         -- the `pm run` process
    kind                  TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'verify')),
    try                   INTEGER,                         -- the try of a verified task it belongs to
    asked_model           TEXT,                            -- the --model pm passed, e.g. sonnet
    CONSTRAINT "ended_at is set exactly when not running" CHECK ((result = 'running') = (ended_at IS NULL))
) STRICT;

CREATE TABLE task_try (                                    -- a try of a verified task: the worker's `pm task done`
    id         INTEGER PRIMARY KEY,
    task_id    INTEGER NOT NULL REFERENCES task (id),
    try        INTEGER NOT NULL CHECK (try >= 1),
    note       TEXT NOT NULL DEFAULT '',                   -- the worker's done note
    evidence   TEXT NOT NULL CHECK (trim(evidence) <> ''), -- per inferred criterion: what was run, what it showed
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    verdict    TEXT CHECK (verdict IN ('accepted', 'rejected')),  -- NULL: not verified yet
    findings   TEXT,                                       -- rejected: what fails, how to check it; accepted: the note
    verify_run INTEGER REFERENCES run (id),                -- NULL: by the human
    decided_at TEXT,
    UNIQUE (task_id, try),
    CONSTRAINT "decided_at is set exactly with a verdict" CHECK ((verdict IS NULL) = (decided_at IS NULL))
) STRICT;

CREATE TABLE task_decision (                               -- the task waits while the decision is pending
    task_id     INTEGER NOT NULL REFERENCES task (id),
    decision_id INTEGER NOT NULL REFERENCES decision (id),
    PRIMARY KEY (task_id, decision_id)
) STRICT;

CREATE TABLE task_prerequisite_tasks (                     -- the task waits until the prerequisite task is done
    task_id         INTEGER NOT NULL REFERENCES task (id),
    prerequisite_id INTEGER NOT NULL REFERENCES task (id),
    PRIMARY KEY (task_id, prerequisite_id),
    CHECK (task_id <> prerequisite_id)
) STRICT;

CREATE TABLE decision_supersedes (                         -- decision_id's answer replaces superseded_id's
    decision_id   INTEGER NOT NULL REFERENCES decision (id),
    superseded_id INTEGER NOT NULL REFERENCES decision (id),
    note          TEXT NOT NULL DEFAULT '',                -- '': all of it; else partly, e.g. "scope only"
    PRIMARY KEY (decision_id, superseded_id),
    CHECK (decision_id <> superseded_id)
) STRICT;

CREATE TABLE summary (                                     -- an executive summary, written by a summary task
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES task (id),
    body        TEXT NOT NULL CHECK (trim(body) <> ''),     -- Markdown
    head_commit TEXT,                                      -- git HEAD when written: the next summary's delta starts here
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;

CREATE TABLE resource_use_report (                         -- where the effort went, by category; by an exec task
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES task (id),
    head_commit TEXT,                                      -- git HEAD when written
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;

CREATE TABLE resource_use_category (                       -- one of a report's mutually exclusive categories
    id        INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES resource_use_report (id),
    name      TEXT NOT NULL CHECK (trim(name) <> ''),
    criteria  TEXT NOT NULL CHECK (trim(criteria) <> ''),  -- one sentence: which tasks belong here
    UNIQUE (report_id, name)
) STRICT;

CREATE TABLE resource_use_task (                           -- each task done when the report was written, in one category
    report_id   INTEGER NOT NULL REFERENCES resource_use_report (id),
    task_id     INTEGER NOT NULL REFERENCES task (id),
    category_id INTEGER NOT NULL REFERENCES resource_use_category (id),
    PRIMARY KEY (report_id, task_id)
) STRICT;

CREATE TABLE custom_report (                               -- the human's question, answered in one paragraph by an exec task
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL UNIQUE REFERENCES task (id),
    question    TEXT NOT NULL CHECK (trim(question) <> ''),
    answer      TEXT,                                      -- NULL: not answered yet
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    answered_at TEXT,
    CONSTRAINT "answered_at is set exactly when answered" CHECK ((answer IS NULL) = (answered_at IS NULL))
) STRICT;

CREATE INDEX plan_milestone ON plan (milestone_id);
CREATE INDEX task_plan ON task (plan_id);
CREATE INDEX task_decision_decision ON task_decision (decision_id);
CREATE INDEX task_prerequisite ON task_prerequisite_tasks (prerequisite_id);
CREATE INDEX decision_superseded ON decision_supersedes (superseded_id);
CREATE INDEX run_task ON run (task_id);
CREATE INDEX task_try_task ON task_try (task_id);
CREATE UNIQUE INDEX run_running ON run (coalesce(worktree, '')) WHERE result = 'running';  -- at most one per work tree

CREATE VIEW queue AS
SELECT coalesce(t.priority, p.priority, 0) AS priority, t.id AS task_id, t.subject, t.kind,
       coalesce(m.queue_index, 0) AS queue_index, t.worktree
FROM task t
LEFT JOIN plan p ON p.id = t.plan_id
LEFT JOIN milestone m ON m.id = p.milestone_id
WHERE (m.status = 'open' OR t.kind = 'exec') AND t.status = 'open'
  AND NOT EXISTS (SELECT 1 FROM task_decision td JOIN decision d ON d.id = td.decision_id
                  WHERE td.task_id = t.id AND d.status = 'pending')
  AND NOT EXISTS (SELECT 1 FROM task_prerequisite_tasks r JOIN task q ON q.id = r.prerequisite_id
                  WHERE r.task_id = t.id AND q.status <> 'done')
ORDER BY coalesce(m.queue_index, 0), priority DESC, m.id, p.id, t.id;  -- exec: queue index 0
"""

WORKER_PROMPT = (INSTRUCTIONS / "worker.md").read_text(encoding="utf-8")
WORKER_PLANNING = (INSTRUCTIONS / "worker-planning.md").read_text(encoding="utf-8")
WORKER_PLANNING_KINDS = (*PLANNING_KINDS, "revise")    # their prompt gets WORKER_PLANNING and the priority rules
HANDOFF_PROMPT = """Task {prev} is done and committed. This session goes on with task {id}, the next task of its plan: \
what you learned of the code still holds, what you were told about task {prev} no longer does. The instructions you got \
for task {prev} apply to task {id} now: do task {id} and nothing else.

{show}
Look up the decision log first for what task {id} touches (`pm decision list --answered --grep <word>`). {finish} \
or `pm task drop {id} "<reason>"`, or make it wait for a decision or a prerequisite task; stage, don't commit."""


VERIFY_PROMPT = (INSTRUCTIONS / "worker-verify.md").read_text(encoding="utf-8")
VERIFY_DIFF_CHARS = 60_000   # the diff in the verify and fresh rework prompts, cut beyond this
FINISH = 'Finish with `pm task done {id} "<YYYY-MM-DD, files>"`'
FINISH_VERIFIED = """An independent verify run checks task {id} once you report it done. Before that: infer its acceptance \
criteria from its subject and body, read in the context of its plan and milestone (what its requester would check to \
call it done, including cases the body only implies); prove each one (a command, a test, a screenshot), fix and repeat \
until all pass. Then finish with `pm task done {id} "<YYYY-MM-DD, files>" --evidence - <<'EOF'`, one line per \
criterion: the criterion, what you ran, what it showed (`EOF` ends it)"""
REWORK_PROMPT = """The verify run rejected try {prev} of task {id}; this is try {next}. Its findings:

{findings}

Fix every finding, check the criteria again (yours and the ones the findings add), then report done again with new \
evidence: `pm task done {id} "<YYYY-MM-DD, files>" --evidence -`. Stage, don't commit."""
REWORK_FRESH = """
# Try {next}

Task {id} was worked before and the verify run rejected it; this is try {next}. The findings of each rejected try \
are listed above. The work so far is committed in this checkout (`{diff}`, below, possibly cut short): build on it, \
fix every finding, then report done again with new evidence.

{diff_text}
"""


# --- Claude's usage limit: the message and when it resets ---------------------------------------

LIMIT_WORDS = ("usage limit", "session limit", "rate limit", "hit your limit")   # only for workers without stream-json
# "resets 11pm (America/Bogota)", "resets 11:30pm", "resets Oct 9, 3am (Europe/Berlin)"
RESET_RE = re.compile(r"resets\s+(?:(?P<mon>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
                      r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)?(?:\s*\((?P<tz>[^)]+)\))?", re.I)


def weekly_usage(log):
    """The weekly limit's utilization (0..1) in the last rate_limit_event of a worker log, or None: none, or its week
    has reset since."""
    try:
        with open(log, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - (1 << 20)))
            tail = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        if '"rate_limit_event"' not in line:
            continue
        try:
            info = json.loads(unstamp(line)[1])["rate_limit_info"]
            w = (info.get("unifiedWindows") or {}).get("seven_day")
            if not w and info.get("rateLimitType") == "seven_day":
                w = info
            if not w or w.get("utilization") is None:
                continue
            if w.get("resetsAt") and float(w["resetsAt"]) < time.time():
                return None
            return float(w["utilization"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def limit_reset(msg, now=None):
    """When Claude's usage limit in `msg` resets (an aware datetime), or None if it doesn't say."""
    m = RESET_RE.search(str(msg))
    if not m:
        return None
    tz = None
    if m["tz"]:
        try:
            tz = zoneinfo.ZoneInfo(m["tz"].strip())
        except Exception:  # noqa: BLE001 — unknown zone or no tz data: assume local time
            tz = None
    tz = tz or datetime.datetime.now().astimezone().tzinfo
    now = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(tz)
    hour, minute = int(m["h"]), int(m["m"] or 0)
    if m["ap"]:
        hour = hour % 12 + (12 if m["ap"][0].lower() == "p" else 0)
    if hour > 23 or minute > 59:
        return None
    try:
        if m["mon"]:
            month = datetime.datetime.strptime(m["mon"][:3].title(), "%b").month
            reset = now.replace(month=month, day=int(m["day"]), hour=hour, minute=minute, second=0, microsecond=0)
            if reset < now - datetime.timedelta(days=1):  # "resets Jan 2" said in December
                reset = reset.replace(year=now.year + 1)
        else:
            reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if reset < now - datetime.timedelta(hours=1):  # "resets 2am" said in the evening
                reset += datetime.timedelta(days=1)
    except ValueError:
        return None
    return reset


class FormatError(Exception):
    """The database breaks the schema, or a command names something that doesn't exist."""


class GitError(subprocess.CalledProcessError):
    """A failed git command; its message carries git's own (stderr) and the directory git ran in."""

    def __init__(self, r, cwd):
        super().__init__(r.returncode, r.args, r.stdout, r.stderr)
        self.cwd = cwd

    def __str__(self):
        err = (self.stderr or "").strip()
        return f"`{shlex.join(self.cmd)}` failed in {self.cwd} (exit {self.returncode})" + (f": {err}" if err else "")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def archived_note(p):
    return f"; archived: sign-off rejected in decision {p['archived_by_decision']}" if p["archived_by_decision"] else ""


def archived_text(plans, tasks):
    return ", ".join([f"plan(s) {', '.join(map(str, plans))}"] * bool(plans)
                     + [f"task(s) {', '.join(map(str, tasks))}"] * bool(tasks)) or "nothing"


def rejected_text(did, tid, plans, tasks):
    return (f"decision {did}: task {tid} rejected" if tid is not None else f"decision {did} rejected") + \
        f"; archived {archived_text(plans, tasks)}"


def need_intro(intro, what):
    """The intro, stripped; refused if empty."""
    if not (intro or "").strip():
        raise FormatError(f"{what} needs an intro (--intro): {INTRO_RULE}")
    return intro.strip()


def option_lines(options):
    """A decision's options, numbered, the recommended one first."""
    return [f"  {n}) {o}{'  (recommended)' if n == 1 else ''}" for n, o in enumerate(options, 1)]


def ref(kind, id, subject, md=False):
    """An item as `<kind> <id>: <subject>`; md: in backticks, for a body."""
    text = f"{kind} {id}: {subject}"
    return f"`{text}`" if md else text


# Claude's errors: stream-json marks them (an assistant event with `error`, its text "API Error: …"); without stream-json,
# the log's last plain lines. Needs the human: the run stops. Passing: the same task again, now, then after RETRY_MINUTES.
CLAUDE_ERROR_FATAL = ("authentication_failed", "billing_error")
CLAUDE_ERROR_PASSING = ("rate_limit", "server_error")
CLAUDE_FATAL = ("invalid api key", "please run /login", "oauth token has expired", "authentication_error",
                "credit balance is too low", "not_found_error", "permission_error")
CLAUDE_PASSING = ("overloaded", "connection error", "timed out", "api error: 5", "api error: 429", "rate_limit_error")
NETWORK_ERRORS = ("econnreset", "econnrefused", "etimedout", "eai_again", "enotfound", "socket hang up", "fetch failed")
RETRY_MINUTES = (0, 1, 2, 5, 10, 20, 30, 60)
INDEX_LOCKED = "index.lock': File exists"   # git: another git process holds the index
INDEX_LOCK_SECONDS = 120    # merging a work tree into the trunk waits this long for it
RESUME_FAILED = "resuming the session failed"   # a warm hand-off's failed resume: no failure of the task
HANDOFF_CONTEXT = 80_000   # warm hand-off: resume a session only while its context is smaller than this (tokens)
HANDOFF_MINUTES = 5         # … and its previous run ended at most this long ago (its cache_minutes, if known)
OBSOLETE_SETTINGS = {"warm_handoff": f"warm_handoff is gone: a session is resumed while its context is under "
                                     f"{HANDOFF_CONTEXT // 1000}k tokens; remove it"}
# A task that fails again after this many investigations stops `pm run`: else a fix that doesn't fix loops.
MAX_INVESTIGATIONS = 3
MODEL_RANKING = ["haiku", "sonnet", "opus", "fable"]   # weakest first; [models] ranking overrides it
VERIFIABLE_KINDS = ("work", "plan", "investigate", "merge")   # the kinds that run in a work tree
PHASES = ("implementing", "verifying", "reworking")
TRIES_SUBJECT = "task {}: rejected after {} tries"
TRIES_OPTIONS = ["one more try", "accept as is", "drop"]
RECHECK_SECONDS = 30    # `pm run` with tasks running: how often it looks at git again (uncommitted changes, merges)
IDLE_POLL_SECONDS = 3   # `pm run` with an empty queue: how often it looks at tasks.sql


def error_lines(info, log):
    """Where a failed run's Claude error can be: the API error Claude Code reported, else the error result; without
    stream-json, the log's last plain lines. Never tool output or the worker's prose."""
    if info.get("stream_json"):
        text = info.get("api_error_text") or (info.get("result") if info.get("is_error") else None)
        return [text] if text and text.strip() else []
    return list(reversed(plain_tail(log, 5)))


def claude_trouble(info, log):
    """("fatal" | "transient", line) if Claude, not the task, made the run fail; else None. A failure before any
    tool call that matches nothing counts as fatal: pm can't tell it from a broken setup."""
    lines = [l.strip() for l in error_lines(info, log)]
    kind = info.get("api_error")
    if kind in CLAUDE_ERROR_FATAL or kind in CLAUDE_ERROR_PASSING:
        return ("fatal" if kind in CLAUDE_ERROR_FATAL else "transient"), (lines[0] if lines else kind)[:300]
    for l in lines:
        low = l.lower()
        if any(w in low for w in CLAUDE_FATAL):
            return "fatal", l[:300]
        if "api error" in low and any(w in low for w in CLAUDE_PASSING) or any(w in low for w in NETWORK_ERRORS):
            return "transient", l[:300]
    if not info.get("last_tool"):
        return "fatal", "failed before any tool call: " + (lines[0][:300] if lines else "no output")
    return None


def creator():
    """The task whose worker runs this command (PM_TASK, set by `pm run`), or None."""
    return int(os.environ["PM_TASK"]) if os.environ.get("PM_TASK", "").isdigit() else None


def human_only(what):
    if creator() is not None:
        raise FormatError(f"a worker doesn't {what}; only the human does")


def matches(d, texts):
    """Decision d mentions one of texts (any case) in its subject, body, options, answer, reason or consequences."""
    hay = "\n".join(str(d[k] or "") for k in ("subject", "intro", "body", "options", "answer", "reason", "consequences")).casefold()
    return not texts or any(t.casefold() in hay for t in texts)


STOPPED = "Stopped: "


def stamp(ts):
    """"2026-10-11 16:30" (UTC) from a timestamp."""
    return ts[:16].replace("T", " ") if ts else ""


def parse_crash(lock):
    """The run lock's content: the pid; after a crash or a stop for a reason also its time and the error (stopped:
    the reason a stop named)."""
    pid, at, error = (lock.decode(errors="replace").split("\n", 2) + ["", ""])[:3]
    stopped = error.startswith(STOPPED)
    return {"pid": int(pid) if pid.isdigit() else None, "at": at, "stopped": stopped,
            "error": error.removeprefix(STOPPED).strip() if stopped else error.strip()} if at else None


def seconds(start, end):
    return int((datetime.datetime.fromisoformat(end or now()) - datetime.datetime.fromisoformat(start)).total_seconds())


def duration(secs):
    """"4m12s", "2h05m"."""
    secs = int(secs)
    return f"{secs // 3600}h{secs // 60 % 60:02d}m" if secs >= 3600 else f"{secs // 60}m{secs % 60:02d}s"



def exit_signal(code):
    """The signal that ended a process with this exit code (negative: Popen's; 129-159: a shell's 128 + n), or None."""
    n = -code if code is not None and code < 0 else code - 128 if code is not None and 128 < code < 160 else None
    try:
        return signal.Signals(n) if n else None
    except ValueError:
        return None


def exit_text(code):
    """"killed by SIGTERM (exit 143)", "exit 1"."""
    sig = exit_signal(code)
    return f"killed by {sig.name} (exit {code})" if sig else f"exit {code}"


def tail_lines(path, n, chunk=1 << 16):
    """The last n lines of a worker log, read from its end, without their timestamps."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - chunk))
        return [unstamp(l)[1] for l in f.read().decode("utf-8", errors="replace").splitlines()[-n:]]


def plain_tail(path, n):
    """The last n lines of a worker log that aren't stream-json events (stderr, a plain worker's output)."""
    return [l for l in tail_lines(path, 200) if l.strip() and not l.lstrip().startswith("{")][-n:]


LOG_STAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\t")


def unstamp(line):
    """A worker log line: (when pm got it, as now() wrote it, or None in logs from before pm 57; the line)."""
    m = LOG_STAMP.match(line)
    return (m[1], line[m.end():]) if m else (None, line)


def clock(stamp):
    """now()'s UTC timestamp as local HH:MM:SS."""
    return datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).astimezone().strftime("%H:%M:%S")


AGENTS_TEMPLATE = """# AGENTS.md

- Milestones, plans, tasks, decisions: in `{db}`, only through `pm`; never read or edit the file.
- Not a pm worker (`PM_TASK` unset): run `pm instructions` first.
- Mention an existing project file as a Markdown link relative to the project folder: `[notes/plan.md](notes/plan.md)`.
"""


def init(root, out=sys.stdout):
    """`pm init`: write project-manager.toml (the defaults) if missing, and AGENTS.md with a CLAUDE.md that points to
    it if neither exists; commit them. The database is created by the first command that changes it."""
    path = Path(root) / CONFIG_FILE
    new = []
    if path.exists():
        print(f"pm: already initialized ({CONFIG_FILE})", file=out)
    else:
        path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        new.append(CONFIG_FILE)
    pm = Project(root, out=out)
    if new:
        pm.ignore_db()
    present = [f for f in ("AGENTS.md", "CLAUDE.md") if (Path(root) / f).exists()]
    if present:
        print(f"pm: {' and '.join(present)} exist{'s' if len(present) == 1 else ''}, not touched: make sure agents "
              "outside pm run `pm instructions` and never edit the database (see pm's README)", file=out)
    else:
        (Path(root) / "AGENTS.md").write_text(AGENTS_TEMPLATE.format(db=pm.db), encoding="utf-8")
        (Path(root) / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        new += ["AGENTS.md", "CLAUDE.md"]
    if not new:
        return
    try:
        pm.git("add", "--", *new)
        pm.git("commit", "-q", "-m", "pm: init", "--", *new)
        print(f"pm: wrote and committed {', '.join(new)}", file=out)
    except subprocess.CalledProcessError as e:
        print(f"pm: wrote {', '.join(new)}; committing failed: {e.stderr.strip()}", file=out)
    if CONFIG_FILE in new:
        print(f"pm: name the work trees in {CONFIG_FILE} ([worktrees], at least one), then check and adjust its "
              "defaults (e.g. the database file name, the worker command)", file=out)


def load_config(root):
    path = Path(root) / CONFIG_FILE
    if not path.exists():
        raise FormatError(f"no {CONFIG_FILE}: run `pm init` first")
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise FormatError(f"{CONFIG_FILE}: {e}") from None
    defaults = tomllib.loads(CONFIG_TEMPLATE)
    obsolete = [OBSOLETE_SETTINGS[k] for k in OBSOLETE_SETTINGS if config.pop(k, None) is not None]
    errors = [f"unknown setting {k!r}" for k in config.keys() - defaults.keys()]
    models = config.get("models", {})
    config = defaults | config
    if not isinstance(models, dict):
        errors.append("models must be a table")
    else:
        errors += models_errors(models)
        config["models"] = defaults["models"] | models
    if not isinstance(config["max_tries"], int) or isinstance(config["max_tries"], bool) or config["max_tries"] < 1:
        errors.append("max_tries must be an integer >= 1")
    if not isinstance(config["verify_prompt"], str):
        errors.append("verify_prompt must be a string")
    if not isinstance(config["database"], str) or not config["database"].strip():
        errors.append("database must be a file name")
    w = config["worker"]
    if not isinstance(w, list) or not w or not all(isinstance(a, str) for a in w):
        errors.append("worker must be a non-empty list of strings")
    errors += [f"{k} must be an integer >= 0" for k in ("limit_margin_minutes", "push_minutes")
               if not isinstance(config[k], int) or isinstance(config[k], bool) or config[k] < 0]
    k = "stop_at_weekly_usage"
    if not isinstance(config[k], int) or isinstance(config[k], bool) or not 0 <= config[k] <= 100:
        errors.append(f"{k} must be an integer from 0 to 100")
    errors += [f"{k} must be a string" for k in ("log_dir", "editor") if not isinstance(config[k], str)]
    if not isinstance(config["max_parallel"], int) or isinstance(config["max_parallel"], bool) or config["max_parallel"] < 1:
        errors.append("max_parallel must be an integer >= 1")
    if not isinstance(config["worktree_dir"], str) or not config["worktree_dir"].strip():
        errors.append("worktree_dir must be a folder")
    w = config["worktrees"]
    if not isinstance(w, dict) or not w:
        errors.append("[worktrees] names no work tree: add at least one, name = what belongs there (see pm's template, "
                      f"pm/{CONFIG_FILE})")
    else:
        errors += [f"worktrees: {k!r} is no name (lowercase letters, digits and -)" for k in w if not WORKTREE_NAME.fullmatch(k)]
        errors += [f"worktrees.{k} must be a non-empty string: what belongs there" for k, v in w.items()
                   if not isinstance(v, str) or not v.strip()]
    errors += [f"{k} must be a non-empty string" for k in PROMPT_KEYS
               if not isinstance(config[k], str) or not config[k].strip()]
    errors += [f"{k} must be a string" for k in PRIORITY_KEYS if not isinstance(config[k], str)]
    p = config["planning_priority"]
    if not isinstance(p, int) or isinstance(p, bool):
        errors.append("planning_priority must be an integer")
    s = config["signoff"]
    if not isinstance(s, list) or not all(isinstance(x, str) and x in SIGNOFF_LEVELS for x in s):
        errors.append("signoff must be a list of " + ", ".join(f'"{x}"' for x in SIGNOFF_LEVELS))
    if errors:
        raise FormatError(f"{CONFIG_FILE}: " + "; ".join(errors))
    config["obsolete"] = obsolete
    return config


def model_list(v):
    """A model or a list of them as a list."""
    return [v] if isinstance(v, str) else list(v)


def is_models(v):
    return isinstance(v, str) or isinstance(v, list) and bool(v) and all(isinstance(x, str) and x.strip() for x in v)


def models_errors(models):
    """What is wrong with a [models] table."""
    out = [f"models: unknown key {k!r}" for k in models.keys() - {"default", "escalate", "verify", "ranking", *TASK_KINDS}]
    out += [f"models.{k} must be a string" for k in ("default", "escalate", "verify")
            if k in models and not isinstance(models[k], str)]
    if "ranking" in models and not (isinstance(models["ranking"], list) and all(isinstance(x, str) for x in models["ranking"])):
        out.append("models.ranking must be a list of model names, weakest first")
    for k in TASK_KINDS:
        v = models.get(k)
        if v is None or isinstance(v, str):
            continue
        if not isinstance(v, dict):
            out.append(f"models.{k} must be a model (string) or a table with tries and verify")
            continue
        out += [f"models.{k}: unknown key {x!r}" for x in v.keys() - {"tries", "verify"}]
        if "tries" in v and not is_models(v["tries"]):
            out.append(f"models.{k}.tries must be a model or a non-empty list of models")
        if "verify" in v and v["verify"] is not False and not is_models(v["verify"]):
            out.append(f"models.{k}.verify must be a model, a non-empty list of models, or false")
        if v.get("verify", False) is not False and k not in VERIFIABLE_KINDS:
            out.append(f"models.{k}: {k} tasks run in the trunk and aren't verified; verify works for "
                       + ", ".join(VERIFIABLE_KINDS))
    return out


def rank(models, name):
    """The model's strength by [models] ranking (or MODEL_RANKING), or None for an unknown name."""
    order = models.get("ranking") or MODEL_RANKING
    name = (name or "").lower()
    hits = [i for i, x in enumerate(order) if x.lower() in name]
    return hits[-1] if hits else None


def pick(ladder, n):
    """Rung n (from 0) of a ladder; its last rung repeats."""
    return ladder[min(n, len(ladder) - 1)] if ladder else ""


def ladder_text(xs):
    """sonnet → opus; consecutive duplicates once."""
    out = [x for i, x in enumerate(xs) if i == 0 or xs[i - 1] != x]
    return " → ".join(x or "claude default" for x in out)


def primary_key(con, table):
    info = con.execute(f"PRAGMA table_info({table})").fetchall()
    return [c[1] for c in sorted(info, key=lambda c: c[5]) if c[5]]


def dump(con):
    """The database as SQL text: schema, then one INSERT per row, sorted by primary key."""
    out = [f"-- pm database. Change it with pm; after a hand edit run `pm validate`.",
           f"PRAGMA user_version = {SCHEMA_VERSION};", ""]
    tables = []
    for kind, name, sql in con.execute("SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY rowid"):
        out += [sql + ";", ""]
        if kind == "table":
            tables.append(name)
    for t in tables:
        cols = [c[1] for c in con.execute(f"PRAGMA table_info({t})")]
        key = primary_key(con, t)
        rows = con.execute(f"SELECT {', '.join(f'quote({c})' for c in cols)} FROM {t} ORDER BY {', '.join(key)}")
        out += [f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join(r)});" for r in rows]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


SHRINKS = {"task_prerequisite_tasks", "task_try"}     # the only tables a write may remove rows from


def table_counts(con):
    return {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for (t,) in con.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()}


def running_run(db):
    """The run row of the worker running in the trunk now, or None."""
    r = db.execute("SELECT * FROM run WHERE result = 'running' AND worktree IS NULL").fetchone()
    return dict(r) if r else None


WORKTREE_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
STASH_LOCK = threading.Lock()   # git's stash is one for all work trees


def worktree_arg(v):
    if not WORKTREE_NAME.fullmatch(v):
        raise argparse.ArgumentTypeError(f"{v!r}: a work tree's name from [worktrees] in {CONFIG_FILE}")
    return v


class PrefixOut:
    """Output of a work tree's task: each line prefixed with its name; whole lines, so threads don't mix them."""

    def __init__(self, out, prefix):
        self.out, self.prefix, self.buf, self.lock = out, prefix, "", threading.Lock()

    def write(self, s):
        with self.lock:
            self.buf += s
            *lines, self.buf = self.buf.split("\n")
            if lines:
                self.out.write("".join(f"{self.prefix}{l}\n" if l else "\n" for l in lines))
        return len(s)

    def flush(self):
        self.out.flush()


class Tee:
    """`pm run`'s output: the terminal (unless --quiet) and <git dir>/pm-run.log; a failing log write is dropped."""

    def __init__(self, out, log):
        self.out, self.log, self.lock = out, log, threading.RLock()

    def write(self, s):
        with self.lock:
            if self.out:
                self.out.write(s)
            with contextlib.suppress(OSError, ValueError):
                self.log.write(s)
        return len(s)

    def flush(self):
        if self.out:
            self.out.flush()
        with contextlib.suppress(OSError, ValueError):
            self.log.flush()


def memory():
    con = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def allow_dump_sql(action, arg1, *_):
    """Authorizer while a database file runs: no ATTACH (it writes files), no PRAGMA but user_version."""
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH) or (
            action == sqlite3.SQLITE_PRAGMA and arg1 != "user_version"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def load_sql(text):
    """SQL text (a database file, or SCHEMA) in a new in-memory database, in one transaction."""
    con = memory()
    con.set_authorizer(allow_dump_sql)
    try:
        con.executescript(f"BEGIN;\n{text}\nCOMMIT;")
    except BaseException:
        con.close()
        raise
    con.set_authorizer(None)
    return con


@functools.cache
def schema_sql():
    con = load_sql(SCHEMA)
    try:
        return {(r[0], r[1]): r[2] for r in con.execute("SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL")}
    finally:
        con.close()


def schema_difference(con):
    """How the schema of a loaded database file differs from SCHEMA, or None."""
    have = {(r[0], r[1]): r[2] for r in con.execute("SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL")}
    want = schema_sql()
    diff = sorted({k for k in have.keys() | want.keys() if have.get(k) != want.get(k)})
    return "schema differs from pm's in " + ", ".join(f"{t} {n}" for t, n in diff) if diff else None


class Project:
    def __init__(self, root, config=None, out=sys.stdout):
        self.root = Path(root)
        self.config = config or tomllib.loads(CONFIG_TEMPLATE)
        self.db = self.config["database"]
        self.db_path = self.root / self.db
        self.images = os.path.normpath(os.path.join(os.path.dirname(self.db), IMAGES_DIR))
        self.out = out
        self.stopping = False       # `pm run` stops after the current task
        self.idle = False           # `pm run` waits for tasks
        self.crash = None           # run_crash() as `pm run` started
        self.full_quota = False     # `pm run --full-quota`: no stop at stop_at_weekly_usage
        self.stop_reason = None     # why `pm run` stops (stop_for), said last and kept in the run lock
        self.broken_trees = {}      # work tree -> why preparing it failed; its tasks wait for the next `pm run`
        self.cache = None           # (file_key(), the loaded database)
        self.unsaved_migration = None   # (old schema version, pid of the `pm run` that kept it) while only read
        self.mutex = threading.RLock()
        self.locked = False
        self.base = None            # a work tree's task: the trunk's Project (database, `pm run` state)
        self.worktree = None        # its name
        self.killed = None          # `pm run` stops now: the signal's name; its workers are killed
        self.limit_until = None     # a worker waits for the usage limit's reset: start no other task until then
        self.procs = set()          # the running workers' process ids
        self.task_procs = {}        # task id -> its worker's process id
        self.kills = set()          # `pm kill`: task ids whose workers are killed
        self.log_fd = None          # `pm run`: <git dir>/pm-run.log's file descriptor
        self.finished = None        # `pm run`: queue.Queue of (work tree, task id, result, message)
        self.next_push = 0          # `pm run`: time.monotonic() of the next `git push` (push_minutes)
        self.merged = set()         # `pm run`: done prerequisite tasks whose work is in the trunk

    @property
    def top(self):
        """The trunk's Project: `pm run`'s state lives there."""
        return self.base or self

    def child(self, name, path):
        """The Project of task in work tree `name` (checked out at path): git runs there, the database is the main
        checkout's (same file, cache and lock), output lines prefixed with the name."""
        c = Project(path, self.config, out=PrefixOut(self.out, f"[{name}] "))
        c.db_path, c.base, c.worktree = self.db_path, self, name
        c.connect = self.connect
        return c

    def say(self, *args):
        print(*args, file=self.out, flush=True)

    # --- database ----------------------------------------------------------------------------

    @functools.cached_property
    def git_dir(self):
        """The repository's git directory, the same from every work tree."""
        return Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())

    @contextlib.contextmanager
    def lock(self):
        """Exclusive while one pm process changes the database."""
        with open(self.git_dir / "pm.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.locked = True
            try:
                yield
            finally:
                self.locked = False

    def file_key(self):
        try:
            st = self.db_path.stat()
        except FileNotFoundError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size

    @contextlib.contextmanager
    def connect(self, write=False):
        """The database file loaded into memory, foreign keys on; loaded once per process and again only when the
        file changes. write: one transaction under the lock, written back to the file if it changed; rolled back and
        nothing written if the block raises, or if it left a table with fewer rows than SHRINKS allows. No file in
        a new project: the first write creates it."""
        with self.mutex, self.lock() if write else contextlib.nullcontext():
            con = self.loaded()
            if write and self.unsaved_migration:
                version, pid = self.unsaved_migration
                raise FormatError(f"{self.db} has schema {version}, this pm {SCHEMA_VERSION}; it migrates it only while no "
                                  f"other `pm run` works the repository (pid {pid}, maybe an older pm): stop it "
                                  "(`pm stop`), then start `pm run` with this pm")
            before = con.total_changes
            if not con.in_transaction:          # else: nested in a write, which sees its own changes
                con.execute(f"PRAGMA query_only = {'OFF' if write else 'ON'}")
            if write:
                con.execute("BEGIN")
                counts = table_counts(con)
            try:
                yield con
                if con.in_transaction:
                    con.execute("COMMIT")
            except BaseException as e:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                if isinstance(e, sqlite3.IntegrityError):
                    raise FormatError(f"the change breaks the schema, nothing written: {e}") from None
                if isinstance(e, sqlite3.DatabaseError):
                    raise FormatError(f"{self.db}: {e}") from None
                raise
            if write and con.total_changes != before:
                try:
                    if fewer := [t for t, n in table_counts(con).items() if n < counts.get(t, 0) and t not in SHRINKS]:
                        raise FormatError(f"the change would remove rows from {', '.join(fewer)}; nothing written")
                    self.save(dump(con), self.cache[0])
                except BaseException:
                    self.forget()
                    raise
                self.cache = (self.file_key(), con)

    def forget(self):
        if self.cache:
            self.cache[1].close()
        self.cache = None

    def loaded(self):
        """The cached connection, (re)loaded if the file changed since."""
        key = self.file_key()
        if key is None and (self.cache and self.cache[0] is not None or self.tracked()):
            for _ in range(3):      # git (autostash, checkout) may be rewriting it
                time.sleep(0.2)
                if (key := self.file_key()) is not None:
                    break
            else:
                raise FormatError(f"{self.db} is missing, git may be rewriting it; try again")
        if self.cache and self.cache[0] == key:
            return self.cache[1]
        self.forget()
        text = self.db_path.read_text(encoding="utf-8") if key else None
        try:
            con = load_sql(text) if text is not None else load_sql(f"{SCHEMA} PRAGMA user_version = {SCHEMA_VERSION};")
        except sqlite3.Error as e:
            if "not authorized" in str(e):
                raise FormatError(f"{self.db} holds a statement a dump doesn't (ATTACH or a PRAGMA besides "
                                  "user_version); pm doesn't run it. Undo the hand edit") from None
            raise FormatError(f"{self.db}: {e}") from None
        version = con.execute("PRAGMA user_version").fetchone()[0]
        self.unsaved_migration = None
        if version != SCHEMA_VERSION and (pid := self.run_pid()) and pid != os.getpid():
            # Saved, it would stop that `pm run`, maybe an older pm; this process reads the migrated copy.
            con = self.migrate(con, version)
            self.unsaved_migration = (version, pid)
        elif version != SCHEMA_VERSION:
            con = self.migrate(con, version)
            with contextlib.nullcontext() if self.locked else self.lock():
                if self.db_path.read_text(encoding="utf-8") != text:
                    con.close()
                    raise FormatError(f"{self.db} changed while migrating, try again")
                self.save(dump(con), key)
                key = self.file_key()
                self.commit_db(f"{self.db}: schema {version} -> {SCHEMA_VERSION}", running_run(con))
            self.say(f"pm: migrated {self.db} from schema {version} to {SCHEMA_VERSION}")
        elif problem := schema_difference(con):
            con.close()
            raise FormatError(f"{self.db}: {problem}; the schema is pm's (SCHEMA in pm/__init__.py), "
                              f"undo the hand edit or merge")
        con.execute("PRAGMA foreign_keys = ON")
        # The key from before the read: a write since then must reload next time.
        self.cache = (key, con)
        return con

    def migrate(self, old, version):
        """`old` (schema `version`) brought to SCHEMA_VERSION: MIGRATIONS in order, then the rows of the tables and
        columns SCHEMA still has copied into a fresh SCHEMA database, whose constraints check them."""
        if version > SCHEMA_VERSION:
            raise FormatError(f"{self.db}: schema version {version}, this pm knows up to {SCHEMA_VERSION}: update pm "
                              f"({WHICH_PM})")
        missing = [v for v in range(version, SCHEMA_VERSION) if v not in MIGRATIONS]
        if missing:
            raise FormatError(f"{self.db}: schema version {version}, this pm knows {SCHEMA_VERSION} "
                              f"and has no migration from {missing[0]} ({WHICH_PM})")
        try:
            for v in range(version, SCHEMA_VERSION):
                step = MIGRATIONS[v]
                step(old) if callable(step) else old.executescript(step)
            con = load_sql(f"{SCHEMA} PRAGMA user_version = {SCHEMA_VERSION};")
            con.execute("BEGIN")
            for (t,) in con.execute("SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY rowid").fetchall():
                have = {c[1] for c in old.execute(f"PRAGMA table_info({t})")}
                cols = [c[1] for c in con.execute(f"PRAGMA table_info({t})") if c[1] in have]
                if cols:
                    con.executemany(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                    old.execute(f"SELECT {', '.join(cols)} FROM {t}").fetchall())
            con.execute("COMMIT")
        except sqlite3.Error as e:
            raise FormatError(f"{self.db}: migrating from schema {version} failed, nothing written: {e}") from None
        finally:
            old.close()
        return con

    def tracked(self):
        """The database file is in git's index or in HEAD: missing, it isn't a new project."""
        for args in (["ls-files", "--error-unmatch", "--", self.db], ["cat-file", "-e", f"HEAD:./{self.db}"]):
            if subprocess.run(["git", *args], cwd=self.root, capture_output=True).returncode == 0:
                return True
        return False

    def save(self, text, key):
        """Write the file, unless it changed since it was loaded (key: its file_key() then)."""
        tmp = self.db_path.with_name(self.db_path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if self.file_key() != key:
            tmp.unlink()
            raise FormatError(f"{self.db} changed under pm, nothing written; try again")
        os.replace(tmp, self.db_path)

    def commit_db(self, message, running=...):
        """Commit the database file if it changed. Not in a worker, nor while one runs in the trunk: `pm run`
        commits the file with the task. In a work tree: never, the trunk commits it. Returns False if git
        failed."""
        if self.base or os.environ.get("PM_WORKER") or not self.git("status", "--porcelain", "--", self.db,
                                                                     self.images).strip():
            return True
        if running is ...:
            with self.connect() as db:
                running = running_run(db)
        if running:
            self.say(f"pm: task {running['task_id']} is running; {self.db} is committed with it")
            return True
        try:
            self.add_db()
            self.git("commit", "-q", "-m", f"pm: {message}", "--", self.db, *self.image_paths())
            if self.git("diff-tree", "--root", "--no-commit-id", "-r", "--name-only", "--diff-filter=D", "HEAD", "--",
                        self.db).strip():
                self.git("reset", "-q", "--soft", "HEAD^")      # the file vanished in between: undo the deletion
                self.git("reset", "-q", "--", self.db)
                raise subprocess.CalledProcessError(1, "git commit", stderr=f"{self.db} is missing, git may be "
                                                                          "rewriting it")
            self.gc()
            return True
        except subprocess.CalledProcessError as e:
            self.say(f"pm: committing {self.db} failed: {e.stderr.strip()}")
            return False

    def add_db(self):
        """`git add` the database file and the images; missing (git may be rewriting it), its deletion is unstaged
        and refused."""
        self.git("add", "--", self.db, *self.image_paths())
        if self.git("diff", "--cached", "--name-only", "--diff-filter=D", "--", self.db).strip():
            self.git("reset", "-q", "--", self.db)
            raise subprocess.CalledProcessError(1, "git add", stderr=f"{self.db} is missing, git may be rewriting it")

    def image_paths(self):
        """[the images folder] if it exists, for git: tracked with the database."""
        return [self.images] if (self.root / self.images).is_dir() else []

    def image_add(self, data):
        """Store an image (PNG, JPEG, GIF, WebP) in the images folder, named by its hash, and commit it like the
        database; returns its path from the repository's root, for Markdown."""
        ext = next((e for magic, e in IMAGE_TYPES if data.startswith(magic)), None)
        if not ext and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ext = "webp"
        if not ext:
            raise FormatError("not a PNG, JPEG, GIF or WebP image")
        if len(data) > MAX_IMAGE_MB * 1024 * 1024:
            raise FormatError(f"the image has {len(data) / 1024 / 1024:.1f} MB, at most {MAX_IMAGE_MB} MB")
        trunk = self.base or self
        rel = f"{trunk.images}/{hashlib.sha256(data).hexdigest()[:12]}.{ext}"
        path = trunk.root / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        trunk.git("add", "--", rel)
        trunk.commit_db(f"image {rel}")
        return rel

    def images_line(self):
        """For workers: where the images in Markdown are; "" if there are none."""
        trunk = self.base or self
        if not (trunk.root / trunk.images).is_dir():
            return ""
        return (f"\n\nImages in Markdown (`{trunk.images}/<file>`, often the human's screenshots) are files in "
                f"{(trunk.root / trunk.images).resolve()}/: look at each one with the Read tool before you act on the text.")

    def rows(self, sql, *args):
        with self.connect() as db:
            return [dict(r) for r in db.execute(sql, args)]

    @staticmethod
    def get(db, table, rid):
        """The row `rid` of `table`, as a dict."""
        r = db.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
        if r is None:
            raise FormatError(f"no {table} {rid}")
        return dict(r)

    @classmethod
    def block(cls, db, task_id, decision_id):
        cls.get(db, "task", task_id)
        cls.get(db, "decision", decision_id)
        db.execute("INSERT OR IGNORE INTO task_decision VALUES (?, ?)", (task_id, decision_id))

    @staticmethod
    def requires_path(db, start, goal):
        """[start, …, goal] along prerequisite links (start requires … goal), or None."""
        prev, todo = {start: None}, [start]
        while todo:
            x = todo.pop()
            if x == goal:
                path = []
                while x is not None:
                    path, x = [x, *path], prev[x]
                return path
            for (y,) in db.execute("SELECT prerequisite_id FROM task_prerequisite_tasks WHERE task_id = ?", (x,)):
                if y not in prev:
                    prev[y] = x
                    todo.append(y)
        return None

    @classmethod
    def link_prerequisite(cls, db, tid, pid, moving=False):
        """Task tid waits until task pid is done. Refused: a cycle; a dropped pid, unless moving links."""
        if tid == pid:
            raise FormatError(f"task {tid} can't require itself")
        if (st := cls.get(db, "task", pid)["status"]) in ("dropped", "archived") and not moving:
            raise FormatError(f"task {pid} is {st}; require the task that replaces it")
        if path := cls.requires_path(db, pid, tid):
            raise FormatError("a cycle: task " + " requires ".join(map(str, [tid, *path])))
        db.execute("INSERT OR IGNORE INTO task_prerequisite_tasks VALUES (?, ?)", (tid, pid))

    @classmethod
    def move_prerequisites(cls, db, old, new):
        """Task new replaces dropped task old: it requires what old required, and old's open dependents require it."""
        for (pid,) in db.execute("SELECT prerequisite_id FROM task_prerequisite_tasks WHERE task_id = ?", (old,)).fetchall():
            if pid != new:
                cls.link_prerequisite(db, new, pid, moving=True)
        for (did,) in db.execute("SELECT r.task_id FROM task_prerequisite_tasks r JOIN task t ON t.id = r.task_id "
                                 "WHERE r.prerequisite_id = ? AND t.status = 'open'", (old,)).fetchall():
            db.execute("DELETE FROM task_prerequisite_tasks WHERE task_id = ? AND prerequisite_id = ?", (did, old))
            if did != new:
                cls.link_prerequisite(db, did, new, moving=True)

    @staticmethod
    def unmet(db, tid):
        """Ids of task tid's prerequisite tasks that aren't done."""
        return [r[0] for r in db.execute("SELECT q.id FROM task_prerequisite_tasks r JOIN task q ON q.id = r.prerequisite_id "
                                         "WHERE r.task_id = ? AND q.status <> 'done' ORDER BY q.id", (tid,))]

    @staticmethod
    def chain_below(db, tid):
        """[(task id, subject, [what it requires of the chain])]: the open tasks that require task tid, directly or
        further down, nearest first."""
        seen, out, todo = {tid}, {}, [tid]
        while todo:
            x = todo.pop(0)
            for r in db.execute("SELECT t.id, t.subject FROM task_prerequisite_tasks r JOIN task t ON t.id = r.task_id "
                                "WHERE r.prerequisite_id = ? AND t.status = 'open' ORDER BY t.id", (x,)):
                out.setdefault(r["id"], (r["subject"], []))[1].append(x)
                if r["id"] not in seen:
                    seen.add(r["id"])
                    todo.append(r["id"])
        return [(k, subj, via) for k, (subj, via) in out.items()]

    @staticmethod
    def drop_refusal(tid, chain):
        direct = [k for k, _, via in chain if tid in via]
        lines = [f"task {tid}: open tasks require it; say what happens to them:"]
        lines += [f"  task {k}: {subj} (requires {', '.join(map(str, via))})" for k, subj, via in chain]
        lines += [f"- a task replaces it: pm task drop {tid} \"<reason>\" --replaced-by <task>   (they wait for that task)",
                  f"- they don't need it: pm task drop {tid} \"<reason>\" --release   (task{'s' * (len(direct) > 1)} "
                  f"{', '.join(map(str, direct))} no longer wait{'s' * (len(direct) == 1)} for it)",
                  f"- pointless too: drop them first, end of the chain first (pm task drop {chain[-1][0]} \"<reason>\", …)",
                  f"If a decision made task {tid} pointless, check each of them: keep it, rewrite it (pm task set <task> "
                  "--body -), drop it, or raise a decision and make it pending (pm task-pending-decision <task> <d>)."]
        return "\n".join(lines)

    def stuck(self):
        """{open task id: [its dropped or archived prerequisite tasks]}: they wait for good unless the links change."""
        out = {}
        for r in self.rows("SELECT r.task_id, r.prerequisite_id FROM task_prerequisite_tasks r "
                           "JOIN task t ON t.id = r.task_id JOIN task q ON q.id = r.prerequisite_id "
                           "WHERE t.status = 'open' AND q.status IN ('dropped', 'archived') ORDER BY 1, 2"):
            out.setdefault(r["task_id"], []).append(r["prerequisite_id"])
        return out

    def task_requires(self, tid, add=(), remove=()):
        """Open task tid waits until the tasks add are done; remove: no longer. A running task: only by its own
        worker, whose run then ends blocked."""
        with self.connect(write=True) as db:
            if (t := self.get(db, "task", tid))["status"] != "open":
                raise FormatError(f"task {tid} is {t['status']}; a closed task can't be changed")
            if creator() != tid and db.execute("SELECT 1 FROM run WHERE result = 'running' AND task_id = ?",
                                               (tid,)).fetchone():
                raise FormatError(f"task {tid} is running; only its own worker changes what it requires")
            for pid in remove:
                db.execute("DELETE FROM task_prerequisite_tasks WHERE task_id = ? AND prerequisite_id = ?", (tid, pid))
            for pid in add:
                self.link_prerequisite(db, tid, pid)

    def pending(self):
        ds = self.rows("SELECT * FROM decision WHERE status = 'pending' ORDER BY id")
        for d in ds:
            d["options"] = json.loads(d["options"])
        return ds

    def queue(self):
        """[(priority, task id, subject, kind, queue index, work tree)]: the `queue` view."""
        return [tuple(r.values()) for r in self.rows("SELECT * FROM queue")]

    def shown_queue(self):
        """The queue as shown (`pm queue`, the dashboard): [(priority, task id, subject, kind, queue index, work tree,
        unmet prerequisite ids)], with the tasks that wait only for prerequisite tasks (not blocked: they queue), each
        after its prerequisites shown and never first. `pm run` takes only the `queue` view's."""
        rows = self.rows(
            "SELECT coalesce(t.priority, p.priority, 0) AS priority, t.id AS task_id, t.subject, t.kind, "
            "coalesce(m.queue_index, 0) AS queue_index, t.worktree FROM task t "
            "LEFT JOIN plan p ON p.id = t.plan_id LEFT JOIN milestone m ON m.id = p.milestone_id "
            "WHERE (m.status = 'open' OR t.kind = 'exec') AND t.status = 'open' "
            "AND NOT EXISTS (SELECT 1 FROM task_decision td JOIN decision d ON d.id = td.decision_id "
            "WHERE td.task_id = t.id AND d.status = 'pending') "
            "ORDER BY coalesce(m.queue_index, 0), priority DESC, m.id, p.id, t.id")
        unmet = {}
        for r in self.rows("SELECT r.task_id, r.prerequisite_id FROM task_prerequisite_tasks r JOIN task q "
                           "ON q.id = r.prerequisite_id WHERE q.status <> 'done' ORDER BY 1, 2"):
            unmet.setdefault(r["task_id"], []).append(r["prerequisite_id"])
        ids, out, placed = {r["task_id"] for r in rows}, [], set()
        while rows:
            ok = lambda tid: (out or tid not in unmet) and all(x in placed or x not in ids for x in unmet.get(tid, ()))
            i = next((i for i, r in enumerate(rows) if ok(r["task_id"])), 0)
            r = rows.pop(i)
            placed.add(r["task_id"])
            out.append((*r.values(), unmet.get(r["task_id"], [])))
        return out

    # --- git ---------------------------------------------------------------------------------

    def git(self, *args):
        r = subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True)
        if r.returncode:
            raise GitError(r, self.root)
        return r.stdout

    def gc(self):
        """Packs loose objects, in the background, once they exceed REPACK_LOOSE_MB: packed, a copy of the database
        is a delta to the one before."""
        try:
            info = dict(l.split(": ", 1) for l in self.git("count-objects", "-v").splitlines())
            if int(info["size"]) > REPACK_LOOSE_MB * 1024:
                subprocess.Popen([sys.executable, "-I", "-c", REPACK, str(self.git_dir / "pm-repack.lock")],
                                 cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        except (subprocess.CalledProcessError, OSError, KeyError, ValueError):
            pass

    def ignore_db(self):
        """`/<database>` in .ignore, committed: ripgrep (and Claude Code's Grep) skip it in searches."""
        path, line = self.root / ".ignore", f"/{self.db}"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if line in text.splitlines():
            return
        path.write_text(text + ("" if not text or text.endswith("\n") else "\n") + line + "\n", encoding="utf-8")
        try:
            self.git("add", "--", ".ignore")
            self.git("commit", "-q", "-m", f"pm: .ignore {self.db}, so searches skip it", "--", ".ignore")
        except subprocess.CalledProcessError as e:
            self.say(f"pm: committing .ignore failed: {e.stderr.strip()}")

    def dirty(self):
        """Changes besides the database (pm commits that itself)."""
        return any(l[3:] != self.db for l in self.git("status", "--porcelain").splitlines())

    # --- validate ----------------------------------------------------------------------------

    def validate(self):
        """Every problem in the database file (empty: all good): SQL errors, broken rules, missing references."""
        try:
            with self.connect() as db:
                errors = []
                for table, rowid, parent, _ in db.execute("PRAGMA foreign_key_check").fetchall():
                    row = dict(db.execute(f"SELECT * FROM {table} WHERE rowid = ?", (rowid,)).fetchone())
                    key = ", ".join(f"{k} {v}" for k, v in row.items() if k == "id" or k.endswith("_id"))
                    errors.append(f"{table} ({key}): no such {parent}")
                return errors
        except FormatError as e:
            return [str(e)]

    # --- milestones --------------------------------------------------------------------------

    def close_milestones(self):
        """For each open milestone without an open task: queue the cleanup task in its first plan, or, if it had one
        already, mark it implemented. Returns (implemented ids, ids that got the cleanup task)."""
        closed, cleanup = [], []
        with self.connect(write=True) as db:
            for (mid,) in db.execute(
                    "SELECT m.id FROM milestone m WHERE m.status = 'open' "
                    "AND NOT EXISTS (SELECT 1 FROM task t JOIN plan p ON p.id = t.plan_id "
                    "WHERE p.milestone_id = m.id AND t.status = 'open') "
                    "ORDER BY m.id").fetchall():
                done = db.execute("SELECT 1 FROM task t JOIN plan p ON p.id = t.plan_id "
                                  "WHERE p.milestone_id = ? AND t.kind = 'cleanup' AND t.status <> 'archived'",
                                  (mid,)).fetchone()
                pid = db.execute("SELECT min(id) FROM plan WHERE milestone_id = ? AND archived_by_decision IS NULL",
                                 (mid,)).fetchone()[0]
                if pid is not None and not done:
                    m = self.get(db, "milestone", mid)
                    db.execute("INSERT INTO task (plan_id, subject, kind, body, created_by_task) "
                               "VALUES (?, ?, 'cleanup', ?, ?)",
                               (pid, CLEANUP_SUBJECT.format(ref("milestone", mid, m["subject"])),
                                self.prompt("cleanup_prompt", milestone=ref("milestone", mid, m["subject"], True)),
                                creator()))
                    cleanup.append(mid)
                else:
                    db.execute("UPDATE milestone SET status = 'implemented', implemented_at = ? WHERE id = ?",
                               (now(), mid))
                    closed.append(mid)
        return closed, cleanup

    # --- decisions ---------------------------------------------------------------------------

    def resolve(self, did, answer=None, irrelevant=None, kind=None, supersedes=()):
        """Close a pending decision (the human only). Answered: its tasks unblock by themselves. Irrelevant: the open
        tasks it blocks are dropped."""
        human_only("answer, approve or close decisions")
        with self.connect(write=True) as db:
            d = self.get(db, "decision", did)
            if d["status"] != "pending":
                raise FormatError(f"decision {did} is not pending")
            if d["signoff"] and (irrelevant is not None or answer != SIGNOFF_ANSWER):
                raise FormatError(f"decision {did} is a sign-off: its only answer is {SIGNOFF_ANSWER!r}"
                                  + ("; or return it with feedback (pm decision return)"
                                     if d["signoff"] in ("masterplan", "plan") else "") + "; or reject it (pm decision reject)")
            if irrelevant is None:
                db.execute("UPDATE decision SET status = 'answered', answer = ?, closed_at = ?, kind = ? WHERE id = ?",
                           (answer, now(), kind or d["kind"], did))
                for old in supersedes:
                    self.link_supersede(db, did, old)
                self.tries_answered(db, d, answer)
                return
            db.execute("UPDATE decision SET status = 'irrelevant', reason = ?, closed_at = ? WHERE id = ?",
                       (irrelevant, now(), did))
            dropped = [r[0] for r in db.execute("SELECT task_id FROM task_decision td JOIN task t ON t.id = td.task_id "
                                                "WHERE td.decision_id = ? AND t.status = 'open'", (did,))]
            db.execute("UPDATE task SET status = 'dropped', note = ?, retired_at = ? WHERE status = 'open' "
                       "AND id IN (SELECT task_id FROM task_decision WHERE decision_id = ?)",
                       (f"decision {did} irrelevant", now(), did))
            for tid in dropped:
                self.mark_revert(db, tid)

    def decisions(self, answered=False, everything=False, grep=None):
        """`pm decision list`: every pending decision with what it blocks, its context and options. answered: the
        log, newest first: answered lasting questions (kind rule) that nothing fully supersedes. everything: all."""
        if not answered and not everything:
            ds = [d for d in self.pending() if matches(d, grep)]
            return self.decisions_of(ds) or ("No pending decisions" + (" matching " + " or ".join(map(repr, grep)) if grep else "") + ".\n")
        where = "" if everything else "WHERE " + IN_LOG
        ds = [d for d in self.rows(f"SELECT * FROM decision {where} ORDER BY coalesce(closed_at, created_at) DESC, "
                                   "id DESC") if matches(d, grep)]
        return "\n".join(self.log_entry(d) for d in ds) or (
            "No decisions" + (" matching " + " or ".join(map(repr, grep)) if grep else "") + ".\n")

    @staticmethod
    def log_ids(db):
        """Ids of the decisions in the log (`pm decision list --answered`)."""
        return {r[0] for r in db.execute(f"SELECT id FROM decision WHERE {IN_LOG}")}

    def log_entry(self, d):
        """A decision in a few lines: header, answer, consequences, supersede links."""
        out = [f"Decision {d['id']} ({self.decision_tags(d)}): {d['subject']}"]
        if d["answer"] or d["reason"]:
            out.append(f"  → {d['answer'] or d['reason']}".replace("\n", "\n    "))
        if d["consequences"]:
            out.append("  consequences: " + d["consequences"].replace("\n", "\n    "))
        out += ["  " + x for x in self.supersede_lines(d["id"])]
        return "\n".join(out) + "\n"

    @staticmethod
    def decision_tags(d):
        """"rule, answered 2026-10-12 by task 7", "pending, sign-off", …"""
        tags = [d["status"]] if d["signoff"] else [d["kind"], d["status"]]
        if d["closed_at"]:
            tags[-1] += " " + d["closed_at"][:10]
        if d["decided_by_task"]:
            tags[-1] += f" by task {d['decided_by_task']}"
        return ", ".join(tags + ["sign-off"] * bool(d["signoff"]))

    def supersede_lines(self, did):
        """["supersedes decision 28: …", "partly superseded by decision 40: … (scope only)"]."""
        def line(verb, r):
            return (f"{'partly ' if r['note'] else ''}{verb} decision {r['id']}: {r['subject']}"
                    + (f" ({r['note']})" if r["note"] else "") + ("" if r["status"] == "answered" else f" [{r['status']}]"))
        return ([line("supersedes", r) for r in self.rows(
                    "SELECT d.id, d.subject, d.status, s.note FROM decision_supersedes s "
                    "JOIN decision d ON d.id = s.superseded_id WHERE s.decision_id = ? ORDER BY d.id", did)]
                + [line("superseded by", r) for r in self.rows(
                    "SELECT d.id, d.subject, d.status, s.note FROM decision_supersedes s "
                    "JOIN decision d ON d.id = s.decision_id WHERE s.superseded_id = ? ORDER BY d.id", did)])

    def decision_show(self, did):
        """`pm decision show`: everything about one decision."""
        with self.connect() as db:
            d = self.get(db, "decision", did)
            tasks = db.execute("SELECT t.id, t.status, t.subject FROM task_decision td JOIN task t ON t.id = td.task_id "
                               "WHERE td.decision_id = ? ORDER BY t.id", (did,)).fetchall()
        by = f", by task {d['created_by_task']}" if d["created_by_task"] else ""
        out = [f"# Decision {did}: {d['subject']}", "", f"{self.decision_tags(d)}; created {stamp(d['created_at'])}{by}"]
        out += self.supersede_lines(did)
        if d["intro"]:
            out += ["", d["intro"]]
        if d["body"]:
            out += ["", d["body"]]
        if d["signoff"] and d["status"] == "pending":
            out += ["", self.signoff_view(did, d["signoff"])]
        if opts := json.loads(d["options"]):
            out += ["", "Options:"] + option_lines(opts)
        if d["answer"]:
            out += ["", f"Answer ({stamp(d['closed_at'])}" + (f", task {d['decided_by_task']}'s own choice" if
                                                             d["decided_by_task"] else "") + f"): {d['answer']}"]
        elif d["reason"]:
            out += ["", f"{d['status'].capitalize()} ({stamp(d['closed_at'])}): {d['reason']}"]
        if d["consequences"]:
            out += ["", "Consequences:", d["consequences"]]
        if tasks:
            out += ["", "Tasks:"] + [f"  task {t['id']} [{t['status']}] {t['subject']}" for t in tasks]
        return "\n".join(out).rstrip() + "\n"

    def decisions_of(self, ds):
        out = []
        for d in ds:
            out.append(f"Decision {d['id']}{' (sign-off)' if d['signoff'] else ''}: {d['subject']}")
            if d["signoff"]:
                if d["intro"]:
                    out.append("  " + d["intro"].replace("\n", "\n  "))
                if d["body"]:
                    out.append("  " + d["body"].replace("\n", "\n  "))
                out.append("  " + self.signoff_view(d["id"], d["signoff"]).replace("\n", "\n  "))
                out.append(f"  pm decision approve {d['id']}" + (f" [--edit]  |  pm decision return {d['id']} < feedback.md"
                                                               if d["signoff"] in ("masterplan", "plan") else "") + "\n")
                continue
            blocks = [str(r["id"]) for r in self.rows(
                "SELECT t.id FROM task_decision td JOIN task t ON t.id = td.task_id "
                "WHERE td.decision_id = ? AND t.status = 'open' ORDER BY t.id", d["id"])]
            if blocks:
                out.append(f"  blocks task(s) {', '.join(blocks)}")
            if d["intro"]:
                out.append("  " + d["intro"].replace("\n", "\n  "))
            if d["body"]:
                out.append("  " + d["body"].replace("\n", "\n  "))
            out += option_lines(d["options"])
            out.append("")
        return "\n".join(out)

    def decide(self, ask=input):
        """`pm decide`: ask about every pending decision in the terminal; returns how many were closed."""
        closed = 0
        for d in self.pending():
            self.say("\n" + self.decisions_of([d]).rstrip("\n"))
            if d["signoff"]:
                plan = d["signoff"] in ("masterplan", "plan")
                reply = ask(f"Answer [a = {SIGNOFF_ANSWER}, " + ("r <feedback> = return, " if plan else "")
                            + "x [reason] = reject (archive it), s = skip]: ").strip()
                if reply.lower() == "x" or reply.lower().startswith("x "):
                    plans, tasks = self.reject(d["id"], reply[1:])
                    self.say(rejected_text(d["id"], None, plans, tasks))
                    closed += 1
                elif reply.lower() in ("a", SIGNOFF_ANSWER):
                    self.resolve(d["id"], answer=SIGNOFF_ANSWER)
                    closed += 1
                elif plan and reply.lower().startswith("r ") and reply[2:].strip():
                    tid, _ = self.return_signoff(d["id"], reply[2:])
                    self.say(f"decision {d['id']} returned; task {tid} revises the plan")
                    closed += 1
                continue
            hint = f"1-{len(d['options'])}, " if d["options"] else ""
            reply = ask(f"Answer [{hint}your own text, o <answer> = one-off (not in the log), s = skip, "
                        f"x <reason> = irrelevant]: ").strip()
            if not reply or reply.lower() == "s":
                continue
            if reply.lower() == "x" or reply.lower().startswith("x "):
                self.resolve(d["id"], irrelevant=reply[1:].strip() or "no reason given")
            elif reply.lower().startswith("o ") and reply[2:].strip():
                self.answer(d["id"], reply[2:].strip(), kind="once")
            else:
                self.answer(d["id"], reply)
            closed += 1
        return closed

    def approve(self, did, body=None, intro=None):
        """Approve sign-off did. A plan or masterplan sign-off: a body or intro first edits the plan, which is then what
        is approved. Returns the tasks the edit queued: [(id, subject)]."""
        human_only("answer, approve or close decisions")
        with self.connect() as db:
            d = self.get(db, "decision", did)
            if not d["signoff"]:
                raise FormatError(f"decision {did} is not a sign-off; answer it (pm decision answer)")
            if d["status"] != "pending":
                raise FormatError(f"decision {did} is not pending")
            pid = self.signoff_plan(db, did) if body is not None or intro is not None else None
        queued = self.plan_edit(pid, body=body, intro=intro) if pid is not None else []
        self.resolve(did, answer=SIGNOFF_ANSWER)
        return queued

    def signoff_plan(self, db, did):
        """The plan a pending plan or masterplan sign-off approves."""
        d = self.get(db, "decision", did)
        if d["status"] != "pending":
            raise FormatError(f"decision {did} is not pending")
        if d["signoff"] not in ("masterplan", "plan"):
            raise FormatError(f"decision {did} is {'a ' + d['signoff'] + ' sign-off' if d['signoff'] else 'a question'}, "
                              f"not the sign-off of a plan")
        pids = [r[0] for r in db.execute("SELECT DISTINCT t.plan_id FROM task_decision td JOIN task t ON t.id = td.task_id "
                                         "WHERE td.decision_id = ? AND t.status = 'open' AND t.kind = 'split'", (did,))]
        if len(pids) != 1:
            raise FormatError(f"decision {did}: no open task waits for it" if not pids else
                              f"decision {did} waits for plans {', '.join(map(str, pids))}, not one")
        return pids[0]

    def return_signoff(self, did, feedback):
        """Return plan or masterplan sign-off did with the human's feedback: it closes as returned and a revise task of
        the plan gets the feedback (a waiting one: appended). Once revised, the split asks for a new sign-off.
        Returns (task id, subject)."""
        human_only("return sign-offs")
        feedback = (feedback or "").strip()
        if not feedback:
            raise FormatError("returning a sign-off needs feedback: what to change")
        with self.connect(write=True) as db:
            d = self.get(db, "decision", did)
            if d["status"] != "pending":
                raise FormatError(f"decision {did} is not pending")
            pid = self.signoff_plan(db, did)
            db.execute("UPDATE decision SET status = 'returned', reason = ?, closed_at = ? WHERE id = ?",
                       (feedback, now(), did))
            p = self.get(db, "plan", pid)
            quoted = f"# Feedback ({ref('decision', did, d['subject'])})\n\n{feedback}"
            if old := db.execute("SELECT id, subject, body FROM task WHERE plan_id = ? AND kind = 'revise' "
                                 "AND status = 'open' " + NOT_RUNNING, (pid,)).fetchone():
                db.execute("UPDATE task SET body = ? WHERE id = ?", (old[2].rstrip() + "\n\n" + quoted, old[0]))
                return old[0], old[1]
            if self.masterplan(db, p["milestone_id"]) == pid:
                m = self.get(db, "milestone", p["milestone_id"])
                subject = REVISE_MASTERPLAN_SUBJECT.format(ref("milestone", m["id"], m["subject"]))
            else:
                subject = REVISE_PLAN_SUBJECT.format(ref("plan", pid, p["subject"]))
            body = self.prompt("revise_feedback_prompt", plan=ref("plan", pid, p["subject"], True), plan_id=pid,
                               decision=ref("decision", did, d["subject"], True)) + "\n\n" + quoted
            tid = db.execute("INSERT INTO task (plan_id, subject, kind, priority, body, created_by_task) "
                             "VALUES (?, ?, 'revise', ?, ?, NULL)",
                             (pid, subject, self.config["planning_priority"], body)).lastrowid
            return tid, subject

    def reject(self, did, reason=None, tid=None):
        """Reject sign-off did: what it would approve is archived, kept but hidden. Plan or masterplan: the plan, the
        plans below it and their open tasks; a masterplan's milestone goes on hold (resumed: a new masterplan). Task
        queue or web: its open tasks; tid: only that task of a task-queue sign-off, which stays pending for the others.
        Returns (archived plan ids, archived task ids)."""
        human_only("reject sign-offs")
        reason = (reason or "").strip() or None
        with self.connect(write=True) as db:
            d = self.get(db, "decision", did)
            if not d["signoff"]:
                raise FormatError(f"decision {did} is not a sign-off; answer it or close it as irrelevant")
            if d["status"] != "pending":
                raise FormatError(f"decision {did} is not pending")
            waiting = [r[0] for r in db.execute("SELECT t.id FROM task_decision td JOIN task t ON t.id = td.task_id "
                                                "WHERE td.decision_id = ? AND t.status = 'open' ORDER BY t.id", (did,))]
            plans = []
            if tid is not None and d["signoff"] != "task-queue":
                raise FormatError(f"decision {did} is a {d['signoff']} sign-off; only a task-queue sign-off rejects "
                                  f"one task of it")
            if tid is not None and tid not in waiting:
                raise FormatError(f"open task {tid} doesn't wait for decision {did}")
            if d["signoff"] in ("masterplan", "plan"):
                plans = self.plan_tree(db, self.signoff_plan(db, did))
                tasks = [r[0] for r in db.execute(f"SELECT id FROM task WHERE status = 'open' AND plan_id IN "
                                                  f"({', '.join('?' * len(plans))}) ORDER BY id", plans)]
            else:
                tasks = [tid] if tid is not None else waiting
            if running := [r[0] for r in db.execute("SELECT DISTINCT task_id FROM run WHERE result = 'running'")
                           if r[0] in tasks]:
                raise FormatError(f"task(s) {', '.join(map(str, sorted(running)))} running; wait for it, or "
                                  f"`pm kill` it, then reject")
            note, ts = f"rejected in decision {did}" + (f": {reason}" if reason else ""), now()
            for x in tasks:
                db.execute("UPDATE task SET status = 'archived', note = ?, retired_at = ? WHERE id = ?", (note, ts, x))
            for x in plans:
                db.execute("UPDATE plan SET archived_by_decision = ? WHERE id = ?", (did, x))
            if tid is None or not set(waiting) - {tid}:
                db.execute("UPDATE decision SET status = 'rejected', reason = ?, closed_at = ? WHERE id = ?",
                           (reason, ts, did))
            if d["signoff"] == "masterplan":
                db.execute("UPDATE milestone SET status = 'on-hold' WHERE status = 'open' AND id = ?",
                           (self.get(db, "plan", plans[0])["milestone_id"],))
        return plans, tasks

    def archived(self):
        """`pm plan list --archived`: archived plans and tasks, by the rejected sign-off."""
        out = []
        for d in self.rows("SELECT DISTINCT d.* FROM decision d WHERE d.id IN (SELECT archived_by_decision FROM plan) "
                           "OR d.id IN (SELECT td.decision_id FROM task_decision td JOIN task t ON t.id = td.task_id "
                           "WHERE t.status = 'archived') ORDER BY d.id"):
            out.append(f"Decision {d['id']} ({self.decision_tags(d)}): {d['subject']}"
                       + (f" → {d['reason']}" if d["reason"] else ""))
            plans = self.rows("SELECT id, subject FROM plan WHERE archived_by_decision = ? ORDER BY id", d["id"])
            out += [f"  plan {p['id']}: {p['subject']}" for p in plans]
            same = f"rejected in decision {d['id']}" + (f": {d['reason']}" if d["reason"] else "")
            out += [f"  task {t['id']} [{t['kind']}] {t['subject']}" + (f" ({t['note']})" if t["note"] != same else "")
                    for t in self.rows("SELECT id, kind, subject, note FROM task WHERE status = 'archived' AND (plan_id IN "
                                       "(SELECT id FROM plan WHERE archived_by_decision = ?1) OR id IN (SELECT task_id "
                                       "FROM task_decision WHERE decision_id = ?1)) ORDER BY id", d["id"])]
        return "\n".join(out) + "\n" if out else "Nothing archived.\n"

    def returned(self, db, tid):
        """The returned sign-offs of task tid, oldest first."""
        return db.execute("SELECT d.* FROM task_decision td JOIN decision d ON d.id = td.decision_id "
                          "WHERE td.task_id = ? AND d.status = 'returned' ORDER BY d.id", (tid,)).fetchall()

    def answer(self, did, reply, kind=None, supersedes=()):
        """Answer decision did: an option's number or own text. Returns the answer."""
        with self.connect() as db:
            d = self.get(db, "decision", did)
            opts = json.loads(d["options"])
        if d["signoff"] and reply != SIGNOFF_ANSWER:
            raise FormatError(f"decision {did} is a sign-off: approve it (pm decision approve {did})")
        if reply.isdigit() and 1 <= int(reply) <= len(opts):
            reply = opts[int(reply) - 1]
        self.resolve(did, answer=reply, kind=kind, supersedes=supersedes)
        return reply

    def record(self, subject, answer, body=None, kind="rule", supersedes=(), consequences=None, intro=None):
        """`pm decision record`: a decision nobody asked, added answered: the human's, or in a worker its own choice
        (decided_by_task). Returns its id."""
        intro = need_intro(intro, "a decision")
        with self.connect(write=True) as db:
            did = db.execute("INSERT INTO decision (subject, body, intro, status, answer, closed_at, created_by_task, "
                             "kind, decided_by_task) VALUES (?, ?, ?, 'answered', ?, ?, ?, ?, ?)",
                             (subject, (body or "").strip(), intro, answer.strip(), now(), creator(), kind,
                              creator())).lastrowid
            for old in supersedes:
                self.link_supersede(db, did, old)
            if consequences:
                self.add_consequences(db, did, consequences)
            return did

    def supersede(self, new, old, note=""):
        with self.connect(write=True) as db:
            self.link_supersede(db, new, old, note)

    def link_supersede(self, db, new, old, note=""):
        """Decision new's answer replaces old's (partly, when note says what). Both answered questions; in a worker,
        old must be a worker's own choice: a human's answer is superseded only by the human."""
        n, o = self.get(db, "decision", new), self.get(db, "decision", old)
        for d in (n, o):
            if d["signoff"] or d["status"] != "answered":
                raise FormatError(f"decision {d['id']} is {'a sign-off' if d['signoff'] else d['status']}: "
                                  "only answered questions supersede or are superseded")
        if new == old or db.execute(
                "WITH RECURSIVE up(id) AS (SELECT ? UNION SELECT s.superseded_id FROM decision_supersedes s "
                "JOIN up ON s.decision_id = up.id) SELECT 1 FROM up WHERE id = ?", (old, new)).fetchone():
            raise FormatError(f"decision {old} already supersedes decision {new}" if new != old else
                              f"decision {new} can't supersede itself")
        if creator() is not None and o["decided_by_task"] is None:
            raise FormatError(f"decision {old} is the human's: a worker doesn't supersede it. Ask with "
                              f"`pm decision add` (mention decision {old}) and wait for the answer")
        db.execute("INSERT OR REPLACE INTO decision_supersedes VALUES (?, ?, ?)", (new, old, (note or "").strip()))

    def consequences(self, did, text):
        with self.connect(write=True) as db:
            self.add_consequences(db, did, text)

    def add_consequences(self, db, did, text):
        """Append what changed because of decision did's answer, dated, with the task that wrote it."""
        d = self.get(db, "decision", did)
        if d["signoff"] or d["status"] != "answered":
            raise FormatError(f"decision {did} is {'a sign-off' if d['signoff'] else d['status']}: consequences "
                              "belong to answered questions")
        if not (text := (text or "").strip()):
            raise FormatError("no consequences given")
        head = now()[:10] + (f", task {creator()}" if creator() else "")
        while text.startswith(head + ":"):
            text = text[len(head) + 1:].strip()
        db.execute("UPDATE decision SET consequences = ? WHERE id = ?",
                   ("\n\n".join(x for x in (d["consequences"], f"{head}: {text}") if x), did))

    def set_kind(self, did, kind):
        human_only("change a decision's kind")
        with self.connect(write=True) as db:
            if self.get(db, "decision", did)["signoff"]:
                raise FormatError(f"decision {did} is a sign-off; it has no kind")
            db.execute("UPDATE decision SET kind = ? WHERE id = ?", (kind, did))

    # --- sign-offs ---------------------------------------------------------------------------

    def signoff_levels(self, db, t):
        """The sign-offs task t needs under `signoff` in project-manager.toml."""
        if t["kind"] == "split":
            master = db.execute("SELECT 1 FROM task WHERE plan_id = ? AND kind = 'masterplan'", (t["plan_id"],))
            levels = ["masterplan" if master.fetchone() else "plan"]
        else:
            levels = ["task-queue"] if t["kind"] == "work" else []
        levels += ["web"] * bool(t["web"])
        return [x for x in levels if x in [SIGNOFF_LEVELS[c] for c in self.config["signoff"]]]

    def missing_signoff(self, db, t):
        return next((x for x in self.signoff_levels(db, t) if not self.signed_off(db, t["id"], x)), None)

    @staticmethod
    def signed_off(db, tid, level):
        return db.execute("SELECT 1 FROM task_decision td JOIN decision d ON d.id = td.decision_id "
                          "WHERE td.task_id = ? AND d.signoff = ? AND d.status = 'answered'", (tid, level)).fetchone()

    def needs_signoff(self, tid):
        """The sign-off task tid needs and doesn't have yet, or None."""
        with self.connect() as db:
            return self.missing_signoff(db, self.get(db, "task", tid))

    def web_granted(self, tid):
        """Task tid is marked web and needs no web sign-off, or has it."""
        with self.connect() as db:
            t = self.get(db, "task", tid)
            return bool(t["web"]) and ("web" not in self.signoff_levels(db, t) or bool(self.signed_off(db, tid, "web")))

    def request_signoff(self, tid):
        """Make task tid wait for its next sign-off. Plan, masterplan or web: a new decision. Task queue: the pending
        one, else a new one, for every open work task of open milestones without a sign-off. Returns the decision id."""
        with self.connect(write=True) as db:
            t = self.get(db, "task", tid)
            level = self.missing_signoff(db, t)
            did, body = None, ""
            if level == "task-queue":
                did = db.execute("SELECT min(id) FROM decision WHERE signoff = 'task-queue' AND status = 'pending'"
                                 ).fetchone()[0]
                tids = [r[0] for r in db.execute(
                    "SELECT t.id FROM task t JOIN plan p ON p.id = t.plan_id JOIN milestone m ON m.id = p.milestone_id "
                    "WHERE m.status = 'open' AND t.status = 'open' AND t.kind = 'work' ORDER BY t.id").fetchall()
                        if not self.signed_off(db, r[0], level)]
                subject = "Sign off the task queue"
                intro = SIGNOFF_INTROS["task-queue"]
            elif level == "web":
                tids = [tid]
                subject = f"Grant {ref('task', tid, t['subject'])} web access (WebSearch, WebFetch)"
                intro = SIGNOFF_INTROS["web"]
            else:
                p = self.get(db, "plan", t["plan_id"])
                tids = [tid]
                m = self.get(db, "milestone", p["milestone_id"])
                subject = (f"Sign off the masterplan of {ref('milestone', m['id'], m['subject'])}"
                           if level == "masterplan" else f"Sign off {ref('plan', p['id'], p['subject'])}")
                intro = "\n\n".join(x for x in (p["intro"], SIGNOFF_INTROS["plan"]) if x)
                body = "\n\n".join(f"Returned in decision {r['id']} ({stamp(r['closed_at'])}) with this feedback:\n\n"
                                    + "\n".join("> " + x for x in r["reason"].splitlines())
                                    for r in self.returned(db, tid))
            if did is None:
                did = db.execute("INSERT INTO decision (subject, options, signoff, intro, body) VALUES (?, ?, ?, ?, ?)",
                                 (subject, json.dumps([SIGNOFF_ANSWER]), level, intro, body)).lastrowid
            for x in tids:
                self.block(db, x, did)
        return did

    def signoff_view(self, did, level):
        """What a pending sign-off approves, as it is now: the plan, or the waiting tasks by plan."""
        ts = self.rows("SELECT t.id, t.subject, t.body, p.id AS plan_id, p.subject AS plan_subject, p.body AS plan_body "
                       "FROM task_decision td JOIN task t ON t.id = td.task_id JOIN plan p ON p.id = t.plan_id "
                       "WHERE td.decision_id = ? AND t.status = 'open' ORDER BY p.id, t.id", did)
        if not ts:
            return "No open task waits for it."
        if level == "web":
            return "\n\n".join(f"# Task {t['id']}: {t['subject']}\n\n{t['body']}" for t in ts)
        if level != "task-queue":
            return "\n\n".join(f"# Plan {t['plan_id']}: {t['plan_subject']}\n\n{t['plan_body']}" for t in ts)
        out, plan = [], None
        for t in ts:
            if t["plan_id"] != plan:
                plan = t["plan_id"]
                out.append(f"Plan {plan}: {t['plan_subject']}")
            out.append(f"  task {t['id']}: {t['subject']}")
        return "\n".join(out)

    # --- executive summaries -------------------------------------------------------------------

    def summary_request(self):
        """Queue an exec task that writes an executive summary, unless one is open. Returns (its id, newly queued)."""
        if (old := self.open_summary()) is not None:
            return old, False
        return self.task_add(None, SUMMARY_SUBJECT, self.prompt("summary_prompt"), SUMMARY_PRIORITY, "exec"), True

    def open_summary(self):
        """The open exec task that writes an executive summary, or None."""
        rows = self.rows("SELECT id FROM task WHERE kind = 'exec' AND status = 'open' AND subject = ? ORDER BY id",
                         SUMMARY_SUBJECT)
        return rows[0]["id"] if rows else None

    def summary_add(self, body):
        """Store the summary the running exec task wrote. Returns its id."""
        tid = creator()
        with self.connect(write=True) as db:
            if tid is None or (t := self.get(db, "task", tid))["kind"] != "exec" or t["status"] != "open":
                raise FormatError("only the worker of an open exec task adds a summary (`pm summary request`)")
            if not body.strip():
                raise FormatError("the summary is empty")
            return db.execute("INSERT INTO summary (task_id, body, head_commit) VALUES (?, ?, ?)",
                              (tid, body.strip(), self.head())).lastrowid

    def summary_show(self, sid=None):
        """Summary sid, or the newest; with the commit its delta starts from for the next one."""
        rows = self.rows("SELECT * FROM summary WHERE id = ?", sid) if sid else self.rows(
            "SELECT * FROM summary ORDER BY id DESC LIMIT 1")
        if not rows:
            if sid:
                raise FormatError(f"no summary {sid}")
            return "No executive summary yet.\n"
        s = rows[0]
        at = f", at commit {s['head_commit'][:12]}" if s["head_commit"] else ""
        return f"# Executive summary {s['id']} ({stamp(s['created_at'])}, by task {s['task_id']}{at})\n\n{s['body']}\n"

    def summaries(self):
        """`pm summary list`: id, date, commit, first line; newest first."""
        rows = self.rows("SELECT * FROM summary ORDER BY id DESC")
        return "".join(f"{s['id']:4d}  {stamp(s['created_at'])}  {(s['head_commit'] or '')[:7]:<7}  "
                       f"{s['body'].splitlines()[0].lstrip('# ')[:80]}\n" for s in rows) or "No executive summary yet.\n"

    # --- resource use reports ----------------------------------------------------------------

    def report_request(self):
        """Queue an exec task that writes a resource use report, unless one is open. Returns (its id, newly queued)."""
        if (old := self.open_report()) is not None:
            return old, False
        return self.task_add(None, REPORT_SUBJECT, self.prompt("report_prompt", database=self.db), SUMMARY_PRIORITY,
                             "exec"), True

    def open_report(self):
        """The open exec task that writes a resource use report, or None."""
        rows = self.rows("SELECT id FROM task WHERE kind = 'exec' AND status = 'open' AND subject = ? ORDER BY id",
                         REPORT_SUBJECT)
        return rows[0]["id"] if rows else None

    def task_commits(self):
        """{task id: [short hashes of its "task <id>: …" commits]}, oldest first."""
        out = collections.defaultdict(list)
        with contextlib.suppress(subprocess.CalledProcessError):
            for line in reversed(self.git("log", "--format=%h %s").splitlines()):
                if m := re.match(r"\S+ task (\d+): ", line):
                    out[int(m[1])].append(line.split()[0])
        return out

    def report_tasks(self):
        """`pm report tasks`: every done task, for the report's worker: id, kind, its commits, subject, note."""
        commits = self.task_commits()
        rows = self.rows("SELECT id, kind, subject, note FROM task WHERE status = 'done' ORDER BY id")
        return "".join(f"{t['id']:5d}  {t['kind']:<11}  {','.join(commits.get(t['id'], [])) or '-':<8}  {t['subject']}"
                       + (f"  [{t['note']}]" if t["note"] else "") + "\n" for t in rows) or "No done task yet.\n"

    def report_add(self, text):
        """Store the report the running exec task wrote: JSON {"categories": [{"name", "criteria", "tasks": [ids]}]},
        every done task in exactly one category. Returns its id."""
        tid = creator()
        try:
            cats = json.loads(text)["categories"]
            cats = [(c["name"].strip(), c["criteria"].strip(), [int(i) for i in c["tasks"]]) for c in cats]
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise FormatError(f'not a report: {e}; expected {{"categories": [{{"name": "…", "criteria": "…", '
                              f'"tasks": [3, 7]}}]}}') from None
        with self.connect(write=True) as db:
            if tid is None or (t := self.get(db, "task", tid))["kind"] != "exec" or t["status"] != "open":
                raise FormatError("only the worker of an open exec task adds a report (`pm report request`)")
            if not cats or any(not n or not c for n, c, _ in cats):
                raise FormatError("every category needs a name and criteria")
            if len({n for n, _, _ in cats}) < len(cats):
                raise FormatError("two categories have the same name")
            seen = collections.Counter(i for _, _, ts in cats for i in ts)
            done = {r[0] for r in db.execute("SELECT id FROM task WHERE status = 'done'")}
            errors = [f"{label}: {', '.join(map(str, sorted(ids)))}" for label, ids in (
                ("in more than one category", [i for i, n in seen.items() if n > 1]),
                ("not done tasks", seen.keys() - done), ("in no category", done - seen.keys())) if ids]
            if errors:
                raise FormatError("every done task in exactly one category; " + "; ".join(errors))
            rid = db.execute("INSERT INTO resource_use_report (task_id, head_commit) VALUES (?, ?)",
                             (tid, self.head())).lastrowid
            for name, criteria, ts in cats:
                cid = db.execute("INSERT INTO resource_use_category (report_id, name, criteria) VALUES (?, ?, ?)",
                                 (rid, name, criteria)).lastrowid
                db.executemany("INSERT INTO resource_use_task VALUES (?, ?, ?)", [(rid, i, cid) for i in ts])
            return rid

    def report_ask(self, question):
        """Queue an exec task that answers the human's question in one paragraph. Returns (custom report id, task id)."""
        question = question.strip()
        if not question:
            raise FormatError("the question is empty")
        line = question.splitlines()[0]
        tid = self.task_add(None, CUSTOM_REPORT_SUBJECT.format(line if len(line) <= 70 else line[:69].rstrip() + "…"),
                            self.prompt("custom_report_prompt", question=question), SUMMARY_PRIORITY, "exec")
        with self.connect(write=True) as db:
            return db.execute("INSERT INTO custom_report (task_id, question) VALUES (?, ?)", (tid, question)).lastrowid, tid

    def report_answer(self, text):
        """Store the answer of the running exec task's custom report. Returns its id."""
        tid = creator()
        with self.connect(write=True) as db:
            row = db.execute("SELECT id FROM custom_report WHERE task_id = ?", (tid,)).fetchone() if tid else None
            if row is None or self.get(db, "task", tid)["status"] != "open":
                raise FormatError("only the worker of an open custom report's task answers it (`pm report ask`)")
            if not text.strip():
                raise FormatError("the answer is empty")
            db.execute("UPDATE custom_report SET answer = ?, answered_at = ? WHERE id = ?", (text.strip(), now(), row[0]))
            return row[0]

    def custom_report_show(self, cid):
        rows = self.rows("SELECT * FROM custom_report WHERE id = ?", cid)
        if not rows:
            raise FormatError(f"no custom report {cid}")
        c = rows[0]
        return (f"# Custom report {c['id']} ({stamp(c['answered_at'] or c['created_at'])}, by task {c['task_id']})\n\n"
                f"> {c['question']}\n\n{c['answer'] or 'Not answered yet.'}\n")

    def report_rows(self, rid):
        """Per category of report rid, in its order: name, criteria, tasks, seconds, tokens, cost (its tasks' runs)."""
        cats = self.rows("SELECT * FROM resource_use_category WHERE report_id = ? ORDER BY id", rid)
        runs = self.rows("SELECT r.*, u.category_id FROM run r JOIN resource_use_task u ON u.task_id = r.task_id "
                         "AND u.report_id = ? WHERE r.ended_at IS NOT NULL", rid)
        counts = {r["category_id"]: r["n"] for r in self.rows(
            "SELECT category_id, count(*) AS n FROM resource_use_task WHERE report_id = ? GROUP BY category_id", rid)}
        for c in cats:
            rs = [r for r in runs if r["category_id"] == c["id"]]
            c |= {"tasks": counts.get(c["id"], 0), "seconds": sum(seconds(r["started_at"], r["ended_at"]) for r in rs),
                  "tokens": sum(r[k] or 0 for r in rs for k in ("input_tokens", "output_tokens", "cache_read_tokens",
                                                                 "cache_creation_tokens")),
                  "cost": sum(r["cost_usd"] or 0 for r in rs)}
        return cats

    def report_show(self, rid=None):
        """Report rid, or the newest: a table per category, then each category's criteria."""
        rows = self.rows("SELECT * FROM resource_use_report WHERE id = ?", rid) if rid else self.rows(
            "SELECT * FROM resource_use_report ORDER BY id DESC LIMIT 1")
        if not rows:
            if rid:
                raise FormatError(f"no report {rid}")
            return "No resource use report yet.\n"
        r = rows[0]
        cats = self.report_rows(r["id"])
        tot = {k: sum(c[k] for c in cats) for k in ("tasks", "seconds", "tokens", "cost")}
        pct = lambda v, k: f"{100 * v / tot[k]:.0f}%" if tot[k] else "-"
        tok = lambda n: f"{n / 1e6:.1f}M"
        w = max(len("Total"), *(len(c["name"]) for c in cats))
        at = f", at commit {r['head_commit'][:12]}" if r["head_commit"] else ""
        out = [f"# Resource use report {r['id']} ({stamp(r['created_at'])}, by task {r['task_id']}{at})", "",
               f"{'':<{w}}  {'tasks':>5}  {'time':>7}  {'':>4}  {'tokens':>7}  {'cost':>9}  {'':>4}"]
        for c in sorted(cats, key=lambda c: -c["seconds"]) + [{"name": "Total"} | tot]:
            out.append(f"{c['name']:<{w}}  {c['tasks']:>5}  {duration(c['seconds']):>7}  {pct(c['seconds'], 'seconds'):>4}"
                       f"  {tok(c['tokens']):>7}  {f'${c["cost"]:.2f}':>9}  {pct(c['cost'], 'cost'):>4}")
        out += [""] + [f"- **{c['name']}**: {c['criteria']}" for c in cats]
        return "\n".join(out) + "\n"

    def reports(self):
        """`pm report list`: resource use reports (r<id>: categories) and custom reports (c<id>: question); newest first."""
        rows = self.rows("SELECT 'r' || r.id AS ref, r.created_at AS at, group_concat(c.name, ', ') AS text "
                         "FROM resource_use_report r JOIN resource_use_category c ON c.report_id = r.id GROUP BY r.id "
                         "UNION ALL SELECT 'c' || id, coalesce(answered_at, created_at), "
                         "CASE WHEN answer IS NULL THEN '(open) ' ELSE '' END || question FROM custom_report ORDER BY 2 DESC")
        return "".join(f"{r['ref']:>5}  {stamp(r['at'])}  {r['text'].splitlines()[0][:90]}\n"
                       for r in rows) or "No report yet.\n"

    TRY_BUCKETS = ("1st try", "2nd try", "3rd try", "4th+", "human", "dropped")

    def tries_data(self, since=None, plan=None, milestone=None):
        """`pm report tries`: the verified tasks that ended (or wait for the human), grouped by the models their runs
        used ("sonnet→opus/opus"), with per bucket (TRY_BUCKETS) the tasks, their cost and the verify runs' share.
        [{"models", "tasks", "cost", "verify_cost", "buckets": [{"name", "tasks", "share", "cost", "verify_cost",
        "ids"}]}], the largest group first."""
        where, args = ["EXISTS (SELECT 1 FROM task_try x WHERE x.task_id = t.id)"], []
        if since:
            where.append("(SELECT min(created_at) FROM task_try x WHERE x.task_id = t.id) >= ?")
            args.append(since)
        if plan is not None:
            where.append("t.plan_id = ?")
            args.append(plan)
        if milestone is not None:
            where.append("p.milestone_id = ?")
            args.append(milestone)
        tasks = self.rows("SELECT t.* FROM task t LEFT JOIN plan p ON p.id = t.plan_id WHERE " + " AND ".join(where)
                          + " ORDER BY t.id", *args)
        groups = {}
        for t in tasks:
            tid = t["id"]
            tries = self.rows("SELECT * FROM task_try WHERE task_id = ? ORDER BY try", tid)
            runs = self.rows("SELECT kind, coalesce(asked_model, model, '') AS m, coalesce(cost_usd, 0) AS c FROM run "
                             "WHERE task_id = ? ORDER BY id", tid)
            human = self.rows("SELECT status, answer FROM decision WHERE subject LIKE ? ORDER BY id DESC LIMIT 1",
                              TRIES_SUBJECT.format(tid, "%"))
            accepted = next((x["try"] for x in tries if x["verdict"] == "accepted"), None)
            if t["status"] == "dropped":
                bucket = 5
            elif human and (human[0]["status"] == "pending" or human[0]["answer"] == TRIES_OPTIONS[1]) \
                    or t["status"] == "done" and accepted is None:
                bucket = 4
            elif t["status"] == "done":
                bucket = min(accepted, 4) - 1
            else:
                continue
            key = "/".join(ladder_text([r["m"] for r in runs if r["kind"] == k]).replace(" → ", "→") or "?"
                           for k in ("work", "verify"))
            g = groups.setdefault(key, {"models": key, "tasks": 0, "cost": 0.0, "verify_cost": 0.0, "buckets": [
                {"name": n, "tasks": 0, "share": 0.0, "cost": 0.0, "verify_cost": 0.0, "ids": []} for n in self.TRY_BUCKETS]})
            b = g["buckets"][bucket]
            cost, vcost = sum(r["c"] for r in runs), sum(r["c"] for r in runs if r["kind"] == "verify")
            for x in (g, b):
                x["tasks"] += 1
                x["cost"] += cost
                x["verify_cost"] += vcost
            b["ids"].append(tid)
        for g in groups.values():
            for b in g["buckets"]:
                b["share"] = b["tasks"] / g["tasks"]
        return sorted(groups.values(), key=lambda g: (-g["tasks"], g["models"]))

    def tries_report(self, since=None, plan=None, milestone=None):
        """The text of `pm report tries`: a histogram per model combination."""
        groups = self.tries_data(since, plan, milestone)
        if not groups:
            return "No verified task has ended yet.\n"
        out = []
        for g in groups:
            share = f", verify {g['verify_cost'] / g['cost']:.0%}" if g["cost"] else ""
            out.append(f"{g['models']} ({g['tasks']} task{'s' if g['tasks'] != 1 else ''}, ${g['cost']:.2f}{share})")
            for b in g["buckets"]:
                if not b["tasks"] and b["name"] in ("4th+", "dropped"):
                    continue
                bar = "█" * round(b["share"] * 20) if b["tasks"] else ""
                note = "   (decision after max_tries)" if b["name"] == "human" and b["tasks"] else ""
                out.append(f"  {b['name']:<9} {bar:<20} {b['tasks']:>3} {b['share']:>4.0%}  ${b['cost']:>6.2f}"
                           f"  (verify ${b['verify_cost']:.2f}){note}")
            out.append("")
        return "\n".join(out)

    # --- edit commands -----------------------------------------------------------------------

    def edit(self, name, template=""):
        """Open the user's editor (as `git commit` does) on <git dir>/<name> holding `template`. Returns the saved
        text, or None if the editor failed or the file was not saved. No comment lines: '#' starts Markdown headings."""
        path = self.git_dir / name
        path.write_text(template, encoding="utf-8")
        before = path.stat().st_mtime_ns
        editor = self.config["editor"]
        if not editor:
            try:
                editor = self.git("var", "GIT_EDITOR").strip()
            except subprocess.CalledProcessError:
                editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        try:
            if subprocess.run(["sh", "-c", f'{editor} "$@"', editor, str(path)], cwd=self.root).returncode != 0:
                return None
            text = path.read_text(encoding="utf-8")
            if path.stat().st_mtime_ns == before and text == template:
                return None
        finally:
            path.unlink(missing_ok=True)
        return text

    def require(self, table, rid):
        with self.connect() as db:
            self.get(db, table, rid)

    def subject_and_body(self, what, subject):
        """For `pm <what> add`: with a subject, the body from stdin; without, both from the editor (first
        line: subject, the rest: body). None if the editor was quit without saving or saved empty."""
        if subject is not None:
            if sys.stdin.isatty():
                print(f"pm: the body of the {what}, then Ctrl-D (or pipe it: … < body.md):", file=sys.stderr)
            return subject, sys.stdin.read()
        if not sys.stdin.isatty():
            raise FormatError(f"`pm {what} add` without a subject needs a terminal; give the subject and pipe the "
                              "body")
        text = self.edit(f"PM_{what.upper()}")
        if text is None or not text.strip():
            return None
        subject, _, body = text.strip().partition("\n")
        return subject.strip(), body.strip()

    def prompt(self, key, **values):
        text = self.config[key]
        for k, v in values.items():
            text = text.replace("{" + k + "}", str(v))
        return text.strip()

    def milestone_add(self, subject, body="", queue_index=0):
        """A new milestone with its first plan, the masterplan (a stub), and the task that writes it."""
        human_only("add or change milestones (raise a decision instead: pm decision add)")
        with self.connect(write=True) as db:
            mid = db.execute("INSERT INTO milestone (subject, body, queue_index) VALUES (?, ?, ?)",
                             (subject, (body or "").strip(), queue_index or 0)).lastrowid
            self.add_masterplan(db, mid, subject)
        return mid

    def add_masterplan(self, db, mid, subject):
        """Milestone mid's masterplan (a stub) and the task that writes it."""
        pid = db.execute("INSERT INTO plan (milestone_id, subject, priority, body, created_by_task) "
                         "VALUES (?, 'masterplan', ?, 'tbd.', ?)",
                         (mid, self.config["planning_priority"], creator())).lastrowid
        db.execute("INSERT INTO task (plan_id, subject, kind, body, created_by_task) "
                   "VALUES (?, ?, 'masterplan', ?, ?)",
                   (pid, WRITE_MASTERPLAN_SUBJECT.format(ref("milestone", mid, subject)),
                    self.prompt("masterplan_prompt", milestone_id=mid, milestone_subject=subject, plan_id=pid,
                                milestone=ref("milestone", mid, subject, True),
                                plan=ref("plan", pid, "masterplan", True)),
                    creator()))

    def milestone_hold(self, mid, hold):
        """Put a milestone on hold, or resume one on hold."""
        if not hold and self.rows("SELECT 1 FROM milestone WHERE id = ? AND status <> 'on-hold'", mid):
            raise FormatError(f"milestone {mid} is not on hold")
        self.milestone_set(mid, status="on-hold" if hold else "open")

    def milestone_set(self, mid, **fields):
        """Set fields of a milestone (subject, status, body, queue_index); None leaves a field as it is. A changed subject or body
        queues the revision of the masterplan; refused once the milestone is implemented or every plan of it is done.
        Returns the queued tasks: [(id, subject)]."""
        human_only("add or change milestones (raise a decision instead: pm decision add)")
        with self.connect(write=True) as db:
            m = self.get(db, "milestone", mid)
            changed = any(fields.get(k) is not None and fields[k].strip() != m[k] for k in ("subject", "body"))
            master = self.masterplan(db, mid)
            if changed and (m["status"] == "implemented" or master and self.plan_done(db, master)):
                why = "implemented" if m["status"] == "implemented" else "done: every plan of it is done"
                raise FormatError(f"milestone {mid} is {why}; its subject and body can't be changed. "
                                  f"Add a new milestone instead: pm milestone add")
            status = fields.get("status")
            if status is not None and status != m["status"]:
                if m["status"] == "implemented":
                    raise FormatError(f"milestone {mid} is implemented; its status can't change. "
                                      f"Add a new milestone instead: pm milestone add")
                if status not in ("open", "on-hold"):
                    raise FormatError(f"a milestone is implemented by pm, once its tasks are closed; "
                                      f"set open or on-hold")
            for k, v in fields.items():
                if k == "status" and v is not None:
                    db.execute("UPDATE milestone SET status = ?, implemented_at = CASE WHEN ? = 'implemented' "
                               "THEN coalesce(implemented_at, ?) END WHERE id = ?", (v, v, now(), mid))
                elif v is not None:
                    db.execute(f"UPDATE milestone SET {k} = ? WHERE id = ?", (v.strip() if isinstance(v, str) else v, mid))
            if fields.get("subject") is not None:
                self.rename_refs(db, "milestone", mid, m["subject"], fields["subject"].strip())
            if fields.get("status") == "open" and master is None:
                self.add_masterplan(db, mid, self.get(db, "milestone", mid)["subject"])
                return []
            return [q for q in [self.queue_revision(db, master)] if q] if changed and master else []

    # --- plan tree ---------------------------------------------------------------------------
    # The masterplan is the plan with the task "write the masterplan of …". A plan's parent: the plan of the task that wrote
    # it, if in the same milestone; else the masterplan. Done: has tasks, none open, and every child plan is done.

    @staticmethod
    def masterplan(db, mid):
        return db.execute("SELECT min(t.plan_id) FROM task t JOIN plan p ON p.id = t.plan_id "
                          "WHERE p.milestone_id = ? AND t.kind = 'masterplan' AND p.archived_by_decision IS NULL",
                          (mid,)).fetchone()[0]

    def plan_children(self, db, mid):
        """{plan id: [ids of the plans below it]} of milestone mid."""
        master = self.masterplan(db, mid)
        rows = db.execute("SELECT p.id, CASE WHEN q.milestone_id = p.milestone_id AND q.id <> p.id THEN q.id END "
                          "FROM plan p LEFT JOIN task t ON t.id = p.created_by_task LEFT JOIN plan q ON q.id = t.plan_id "
                          "WHERE p.milestone_id = ? AND p.id <> ? AND p.archived_by_decision IS NULL ORDER BY p.id",
                          (mid, master or 0)).fetchall()
        children = {}
        for c, parent in rows:
            if (parent or master) not in (None, c):
                children.setdefault(parent or master, []).append(c)
        return children

    def child_plans(self, db, pid):
        return self.plan_children(db, self.get(db, "plan", pid)["milestone_id"]).get(pid, [])

    def plan_tree(self, db, pid):
        """Plan pid and every plan below it."""
        children, out, todo = self.plan_children(db, self.get(db, "plan", pid)["milestone_id"]), [], [pid]
        while todo:
            if (x := todo.pop()) not in out:
                out.append(x)
                todo += children.get(x, [])
        return sorted(out)

    def plan_done(self, db, pid, children=None, memo=None):
        """Plan pid has tasks, none open, and every plan below it is done. children: plan_children of its milestone;
        memo: answers so far (a cycle counts as done)."""
        if children is None:
            children = self.plan_children(db, self.get(db, "plan", pid)["milestone_id"])
        memo = {} if memo is None else memo
        if pid not in memo:
            memo[pid] = True
            n, open_ = db.execute("SELECT count(*), coalesce(sum(status = 'open'), 0) FROM task WHERE plan_id = ?",
                                  (pid,)).fetchone()
            memo[pid] = bool(n) and not open_ and all(self.plan_done(db, c, children, memo) for c in children.get(pid, []))
        return memo[pid]

    def done_plans(self):
        """Ids of the done plans."""
        with self.connect() as db:
            out = []
            for (mid,) in db.execute("SELECT id FROM milestone ORDER BY id").fetchall():
                children, memo = self.plan_children(db, mid), {}
                out += [pid for (pid,) in db.execute("SELECT id FROM plan WHERE milestone_id = ? "
                                                     "AND archived_by_decision IS NULL", (mid,)).fetchall()
                        if self.plan_done(db, pid, children, memo)]
            return sorted(out)

    def check_plan_open(self, db, pid):
        if (did := self.get(db, "plan", pid)["archived_by_decision"]) is not None:
            raise FormatError(f"plan {pid} is archived (its sign-off was rejected in decision {did}) and can't be "
                              f"changed; add a new plan instead: pm plan add {self.get(db, 'plan', pid)['milestone_id']}")
        if self.plan_done(db, pid):
            mid = self.get(db, "plan", pid)["milestone_id"]
            raise FormatError(f"plan {pid} is done (no open task, nor in the plans below it) and can't be changed; "
                              f"add a new plan instead: pm plan add {mid}")

    @staticmethod
    def rename_refs(db, kind, rid, old, new):
        """A renamed item: its references in open tasks that aren't running and in pending decisions follow."""
        old, new = ref(kind, rid, old), ref(kind, rid, new)
        if old == new:
            return
        db.execute("UPDATE task SET subject = replace(subject, ?1, ?2), body = replace(body, ?1, ?2) "
                   "WHERE status = 'open' " + NOT_RUNNING, (old, new))
        db.execute("UPDATE decision SET subject = replace(subject, ?1, ?2), body = replace(body, ?1, ?2) "
                   "WHERE status = 'pending'", (old, new))

    def queue_revision(self, db, pid, parent=None):
        """Queue the task that brings plan pid in line with its changed milestone (the masterplan) or parent plan,
        unless pid is done. A waiting one gets the new parent text. Returns (id, subject) of a new task, else None."""
        if self.plan_done(db, pid):
            return None
        p = self.get(db, "plan", pid)
        if parent is None:
            m = self.get(db, "milestone", p["milestone_id"])
            subject = REVISE_MASTERPLAN_SUBJECT.format(ref("milestone", m["id"], m["subject"]))
            body = self.prompt("revise_masterplan_prompt", plan_id=pid, plan=ref("plan", pid, p["subject"], True),
                               milestone=ref("milestone", m["id"], m["subject"], True))
            if db.execute("SELECT 1 FROM task WHERE plan_id = ? AND kind IN ('masterplan', 'revise') AND status = 'open' "
                          + NOT_RUNNING, (pid,)).fetchone():
                return None
        else:
            q = self.get(db, "plan", parent)
            subject = REVISE_PLAN_SUBJECT.format(ref("plan", pid, p["subject"]))
            body = (self.prompt("revise_plan_prompt", plan_id=pid, parent_plan_id=parent,
                                plan=ref("plan", pid, p["subject"], True),
                                parent_plan=ref("plan", parent, q["subject"], True))
                    + f"\n\n# Plan {parent}: {q['subject']}\n\n{q['body']}")
            if old := db.execute("SELECT id FROM task WHERE plan_id = ? AND kind = 'revise' AND status = 'open' "
                                 + NOT_RUNNING, (pid,)).fetchone():
                db.execute("UPDATE task SET subject = ?, body = ? WHERE id = ?", (subject, body, old[0]))
                return None
        tid = db.execute("INSERT INTO task (plan_id, subject, kind, priority, body, created_by_task) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (pid, subject, "revise",
                                                       self.config["planning_priority"], body, creator())).lastrowid
        return tid, subject

    def queue_plan_tasks(self, db, pid):
        """Queue the task that splits plan pid into tasks, unless one is waiting. Returns (id, subject) or None."""
        p = self.get(db, "plan", pid)
        subject = PLAN_TASKS_SUBJECT.format(ref("plan", pid, p["subject"]))
        body = self.prompt("plan_tasks_prompt", plan_id=pid, plan_subject=p["subject"],
                           plan=ref("plan", pid, p["subject"], True))
        if old := db.execute("SELECT id FROM task WHERE plan_id = ? AND kind = 'split' AND status = 'open' "
                             + NOT_RUNNING, (pid,)).fetchone():
            db.execute("UPDATE task SET subject = ?, body = ? WHERE id = ?", (subject, body, old[0]))
            return None
        return db.execute("INSERT INTO task (plan_id, subject, kind, priority, body, created_by_task) "
                          "VALUES (?, ?, 'split', ?, ?, ?)",
                          (pid, subject, self.config["planning_priority"], body, creator())).lastrowid, subject

    def plan_add(self, mid, subject, body, prio=None, intro=None):
        intro = need_intro(intro, "a plan")
        with self.connect(write=True) as db:
            self.get(db, "milestone", mid)
            pid = db.execute("INSERT INTO plan (milestone_id, subject, priority, body, intro, created_by_task) "
                             "VALUES (?, ?, ?, ?, ?, ?)", (mid, subject, prio, body.strip(), intro, creator())).lastrowid
            self.queue_plan_tasks(db, pid)
        return pid

    def plan_edit(self, pid, subject=None, body=None, prio=None, intro=None):
        """Change a plan that isn't done; a changed subject or body queues the task that splits it into tasks again and
        the revision of each child plan; the intro alone queues nothing. A worker that changes the body of a plan
        without an intro must give one. prio "none" clears the priority. Returns the queued tasks: [(id, subject)]."""
        with self.connect(write=True) as db:
            p = self.get(db, "plan", pid)
            self.check_plan_open(db, pid)
            if intro is not None:
                db.execute("UPDATE plan SET intro = ? WHERE id = ?", (need_intro(intro, f"plan {pid}"), pid))
            elif creator() is not None and body is not None and not p["intro"]:
                need_intro(None, f"plan {pid}")
            if prio is not None:
                db.execute("UPDATE plan SET priority = ? WHERE id = ?", (None if prio == "none" else prio, pid))
            changed = False
            for k, v in (("subject", subject), ("body", body)):
                if v is not None and v.strip() != p[k]:
                    db.execute(f"UPDATE plan SET {k} = ? WHERE id = ?", (v.strip(), pid))
                    changed = True
            if subject is not None:
                self.rename_refs(db, "plan", pid, p["subject"], subject.strip())
            if not changed:
                return []
            queued = [self.queue_plan_tasks(db, pid)] + [self.queue_revision(db, c, pid) for c in self.child_plans(db, pid)]
            return [q for q in queued if q]

    def task_add(self, pid, subject, body, prio=None, kind="work", web=False, model=None, worktree=None, requires=(),
                 tries=None, verify_model=None, verify=None):
        """A new task; a plan-writing one gets planning_priority unless prio is given. kind exec: the human's, pid None,
        no work tree; any other: a work tree of [worktrees]. requires: it waits until these tasks are done."""
        if prio is None and kind in PLANNING_KINDS:
            prio = self.config["planning_priority"]
        if kind == "exec":
            human_only("add an exec task")
            if worktree is not None:
                raise FormatError("an exec task runs in the trunk, it has no work tree")
        else:
            self.check_worktree(worktree)
        with self.connect(write=True) as db:
            if kind != "exec":
                self.check_plan_open(db, pid)
            tid = db.execute("INSERT INTO task (plan_id, subject, kind, priority, body, created_by_task, web, model, "
                             "worktree, tries, verify_model, verify) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (pid, subject, kind, prio, body.strip(), creator(), int(web), model, worktree, tries,
                              verify_model, verify)).lastrowid
            for r in requires:
                self.link_prerequisite(db, tid, r)
            return tid

    def check_worktree(self, name):
        names = self.config["worktrees"]
        if name not in names:
            raise FormatError(("a task needs its work tree: --worktree <name>" if name is None else f"no work tree {name!r}")
                              + "; [worktrees] in " + CONFIG_FILE + ": "
                              + "; ".join(f"{k}: {v.strip()}" for k, v in names.items()))

    def task_set(self, tid, **fields):
        """Set fields of an open task (status, note, priority, subject, body, web, model, worktree); a value None clears
        it. A running task: only its own worker changes it, and not its subject, body or work tree. replaced_by (with
        status dropped): that open task takes over its prerequisite links; release: the open tasks that require it no
        longer do. Dropping a task that open tasks require needs one of them, unless dependents="keep" (pm's own)."""
        new, release = fields.pop("replaced_by", None), fields.pop("release", False)
        keep = fields.pop("dependents", None) == "keep"
        with self.connect(write=True) as db:
            if (t := self.get(db, "task", tid))["status"] != "open":
                raise FormatError(f"task {tid} is {t['status']}; a closed task can't be changed")
            if db.execute("SELECT 1 FROM run WHERE result = 'running' AND task_id = ?", (tid,)).fetchone():
                if creator() != tid:
                    raise FormatError(f"task {tid} is running; it can't be changed until its run ends")
                if {"subject", "body", "worktree"} & fields.keys():
                    raise FormatError(f"task {tid} is running; its subject, body and work tree can't be changed. "
                                      f"Add a follow-up task instead: pm task add {t['plan_id']}")
            if "worktree" in fields:
                if t["kind"] in TRUNK_KINDS:
                    raise FormatError(f"task {tid} is a{'n' if t['kind'][0] in 'aeiou' else ''} {t['kind']} task: it runs "
                                      "in the trunk, it has no work tree")
                self.check_worktree(fields["worktree"])
            for k, v in fields.items():
                if k == "status":
                    db.execute("UPDATE task SET status = ?, retired_at = CASE WHEN ? <> 'open' THEN ? END WHERE id = ?",
                               (v, v, now(), tid))
                else:
                    db.execute(f"UPDATE task SET {k} = ? WHERE id = ?", (v, tid))
            if fields.get("status") == "dropped":
                self.mark_revert(db, tid)
            if fields.get("subject") is not None:
                self.rename_refs(db, "task", tid, t["subject"], fields["subject"])
            if (new is not None or release) and fields.get("status") != "dropped":
                raise FormatError("--replaced-by and --release go with dropping a task")
            if new is not None and release:
                raise FormatError("--replaced-by or --release, not both")
            if fields.get("status") == "dropped" and new is None and not release and not keep \
                    and (chain := self.chain_below(db, tid)):
                raise FormatError(self.drop_refusal(tid, chain))
            if new is not None:
                if new == tid or self.get(db, "task", new)["status"] != "open":
                    raise FormatError(f"--replaced-by: an open task other than {tid}, when dropping it")
                self.move_prerequisites(db, tid, new)
            if release:
                db.execute("DELETE FROM task_prerequisite_tasks WHERE prerequisite_id = ? AND task_id IN "
                           "(SELECT id FROM task WHERE status = 'open')", (tid,))

    # --- verification ------------------------------------------------------------------------

    def task_done(self, tid, note, evidence=None):
        """`pm task done`. A verified task's worker: needs evidence; the task goes to verifying (a new try), not done.
        The human: done, or verifying with evidence. Returns "done" or "verifying"."""
        with self.connect() as db:
            t = self.get(db, "task", tid)
            verified = self.models_of(t)["verify"] is not None
        if t["status"] == "open" and t["phase"] == "verifying":
            raise FormatError(f"task {tid} is reported done and waits for its verify run: `pm task accept|reject {tid}`")
        if os.environ.get("PM_VERIFY") and creator() == tid:
            raise FormatError(f"a verify run ends with `pm task accept {tid} \"<note>\"` or `pm task reject {tid}`")
        if not verified or creator() is None and evidence is None:
            self.task_set(tid, status="done", note=note)
            return "done"
        if not (evidence or "").strip():
            raise FormatError(f"task {tid} is verified: `pm task done {tid} \"<note>\" --evidence - <<'EOF'`, one line "
                              "per acceptance criterion you inferred: the criterion, what you ran, what it showed")
        self.task_set(tid)     # the checks: open, not someone else's running task
        with self.connect(write=True) as db:
            n = self.try_number(db, tid)
            db.execute("INSERT INTO task_try (task_id, try, note, evidence) VALUES (?, ?, ?, ?)",
                       (tid, n, note, evidence.strip()))
            db.execute("UPDATE task SET phase = 'verifying' WHERE id = ?", (tid,))
        return "verifying"

    def task_verdict(self, tid, accept, text):
        """`pm task accept|reject`: by the task's verify run or the human. Accept: done. Reject: reworking; after
        max_tries (plus the human's extra tries) a decision for the human. Returns a line for the commit message."""
        c = creator()
        if c is not None and not (c == tid and os.environ.get("PM_VERIFY")):
            raise FormatError(f"only task {tid}'s verify run (or the human) accepts or rejects it")
        if not (text or "").strip():
            raise FormatError("the note is empty" if accept else "the findings are empty: what fails, how to check it")
        with self.connect(write=True) as db:
            t = self.get(db, "task", tid)
            if t["status"] != "open" or t["phase"] != "verifying":
                raise FormatError(f"task {tid} is {t['status'] if t['status'] != 'open' else t['phase']}: nothing to verify")
            x = db.execute("SELECT * FROM task_try WHERE task_id = ? AND verdict IS NULL ORDER BY try DESC LIMIT 1",
                           (tid,)).fetchone()
            if not x:
                raise FormatError(f"task {tid} has no try to verify")
            rid = db.execute("SELECT id FROM run WHERE task_id = ? AND result = 'running' AND kind = 'verify'",
                             (tid,)).fetchone() if c else None
            db.execute("UPDATE task_try SET verdict = ?, findings = ?, verify_run = ?, decided_at = ? WHERE id = ?",
                       ("accepted" if accept else "rejected", text.strip(), rid and rid[0], now(), x["id"]))
            if accept:
                db.execute("UPDATE task SET status = 'done', note = ?, retired_at = ? WHERE id = ?",
                           (x["note"] or text.strip(), now(), tid))
                return f"task {tid} accepted (try {x['try']})"
            db.execute("UPDATE task SET phase = 'reworking' WHERE id = ?", (tid,))
            if x["try"] < self.config["max_tries"] + t["extra_tries"]:
                return f"task {tid} rejected (try {x['try']}), reworking"
            did = self.tries_decision(db, t, x["try"])
            return f"task {tid} rejected (try {x['try']}): decision {did}"

    def tries_decision(self, db, t, n):
        """After the last allowed try is rejected: the human's decision, which task t waits for."""
        tries = db.execute("SELECT * FROM task_try WHERE task_id = ? ORDER BY try", (t["id"],)).fetchall()
        body = "\n\n".join(f"## Try {x['try']} ({x['verdict'] or 'to verify'})\n\n" + (x["findings"] or "") for x in tries)
        body = (f"`{ref('task', t['id'], t['subject'])}` was rejected by its verify run {n} times. The findings of every try "
                f"follow; `pm show {t['id']}` has the evidence. Own text: one more try, with your text as more findings.\n\n"
                + body)
        did = db.execute("INSERT INTO decision (subject, options, body, intro, kind, created_by_task) VALUES (?, ?, ?, ?, "
                         "'once', ?)", (TRIES_SUBJECT.format(t["id"], n), json.dumps(TRIES_OPTIONS), body,
                                        "A piece of work was checked independently several times and failed the check "
                                        "each time. Should it get another attempt, be taken as it is, or be dropped?",
                                        creator())).lastrowid
        self.block(db, t["id"], did)
        return did

    def tries_answered(self, db, d, answer):
        """The human answered a decision after max_tries (TRIES_SUBJECT): one more try (own text: with it as more
        findings), accept as is, or drop (its work reverted in its work tree)."""
        m = re.fullmatch(TRIES_SUBJECT.format(r"(\d+)", r"\d+"), d["subject"])
        if not m or d["created_by_task"] is not None and d["created_by_task"] != int(m[1]):
            return
        tid = int(m[1])
        t = self.get(db, "task", tid)
        if t["status"] != "open":
            return
        x = db.execute("SELECT * FROM task_try WHERE task_id = ? ORDER BY try DESC LIMIT 1", (tid,)).fetchone()
        if answer == TRIES_OPTIONS[1]:
            db.execute("UPDATE task SET status = 'done', note = ?, retired_at = ? WHERE id = ?",
                       ((x["note"] if x else "") + f" (accepted as is: decision {d['id']})", now(), tid))
        elif answer == TRIES_OPTIONS[2]:
            db.execute("UPDATE task SET status = 'dropped', note = ?, retired_at = ? WHERE id = ?",
                       (f"rejected after {x['try'] if x else '?'} tries, dropped: decision {d['id']}", now(), tid))
            self.mark_revert(db, tid)
        else:
            db.execute("UPDATE task SET extra_tries = extra_tries + 1 WHERE id = ?", (tid,))
            if answer != TRIES_OPTIONS[0] and x:
                db.execute("UPDATE task_try SET findings = findings || ? WHERE id = ?",
                           (f"\n\nThe owner adds (decision {d['id']}):\n{answer}", x["id"]))

    def mark_revert(self, db, tid):
        """A dropped task with tries never accepted: its commits are reverted in its work tree (revert_dropped)."""
        t = self.get(db, "task", tid)
        if t["status"] == "dropped" and t["worktree"] and t["revert"] is None and db.execute(
                "SELECT 1 FROM task_try WHERE task_id = ?", (tid,)).fetchone() and not db.execute(
                "SELECT 1 FROM task_try WHERE task_id = ? AND verdict = 'accepted'", (tid,)).fetchone():
            db.execute("UPDATE task SET revert = 'pending' WHERE id = ?", (tid,))

    def held_trees(self):
        """Work trees whose branch isn't merged into the trunk: a task there is verifying or reworking, or a dropped
        one's work waits to be reverted."""
        return {r["worktree"] for r in self.rows(
            "SELECT DISTINCT worktree FROM task WHERE worktree IS NOT NULL AND (status = 'open' AND phase <> "
            "'implementing' OR status = 'dropped' AND revert = 'pending')")}

    def revert_dropped(self, child):
        """In work tree child (no task running there): revert the commits of its dropped, never accepted tasks. A
        revert that conflicts is aborted; a task in that work tree undoes them instead. Returns lines to say."""
        out = []
        pending = self.rows("SELECT id, subject, plan_id FROM task WHERE worktree = ? AND status = 'dropped' "
                            "AND revert = 'pending' ORDER BY id", child.worktree)
        if pending and (stash := child.stash_leftovers(f"pm: work tree {child.worktree} left before a revert")):
            out.append(f"[{child.worktree}] {stash}")
        for t in pending:
            shas = child.git("log", "--format=%H", f"--grep=^task {t['id']}: ", "HEAD", "--not", self.head()).split()
            if not shas:
                result = "nothing to revert"
            else:
                try:
                    child.git("revert", "--no-edit", *shas)
                    result = child.head()
                    out.append(f"[{child.worktree}] reverted task {t['id']}'s {len(shas)} commit(s)")
                except subprocess.CalledProcessError:
                    with contextlib.suppress(subprocess.CalledProcessError):
                        child.git("revert", "--abort")
                    with self.connect(write=True) as db:
                        nid = db.execute(
                            "INSERT INTO task (plan_id, subject, kind, body, worktree) VALUES (?, ?, 'work', ?, ?)",
                            (t["plan_id"], f"undo the work of task {t['id']}: {t['subject']}",
                             f"Task {t['id']} was dropped after its tries were rejected; `git revert` of its commits "
                             f"({', '.join(x[:10] for x in shas)}) conflicts with later work in this work tree. Undo "
                             f"what task {t['id']} changed, keep the later tasks' work, and stage the result.",
                             child.worktree)).lastrowid
                    result = f"task {nid}"
                    out.append(f"[{child.worktree}] reverting task {t['id']} conflicts: task {nid} undoes it")
            with self.connect(write=True) as db:
                db.execute("UPDATE task SET revert = ? WHERE id = ?", (result, t["id"]))
        if out:
            self.commit_db("; ".join(out))
        return out

    def revert_idle(self, running):
        """revert_dropped in each work tree that runs no task."""
        for r in self.rows("SELECT DISTINCT worktree FROM task WHERE status = 'dropped' AND revert = 'pending' "
                           "AND worktree IS NOT NULL"):
            name = r["worktree"]
            if name in running or name not in self.config["worktrees"] or name in self.broken_trees:
                continue
            try:
                for line in self.revert_dropped(self.child(name, self.worktree_ensure(name))):
                    self.say(line)
            except (subprocess.CalledProcessError, FormatError) as e:
                self.broken_trees[name] = f"reverting a dropped task failed: {e}"
                self.say(f"[{name}] reverting a dropped task failed: {e}")

    def tree_state(self):
        """What a verify run must leave unchanged: HEAD, the index and tracked files, the database aside."""
        st = [l for l in self.git("status", "--porcelain", "--untracked-files=no").splitlines()
              if l[3:] != self.db and not l[3:].startswith(self.images + "/")]
        return self.head(), tuple(st), self.git("diff", "HEAD", "--", ".", f":(exclude){self.db}", f":(exclude){self.images}")

    def task_pending_decision(self, tid, did):
        with self.connect(write=True) as db:
            self.block(db, tid, did)

    def decision_add(self, subject, body=None, options=(), kind="rule", intro=None):
        intro = need_intro(intro, "a decision")
        with self.connect(write=True) as db:
            return db.execute("INSERT INTO decision (subject, options, body, intro, created_by_task, kind) "
                              "VALUES (?, ?, ?, ?, ?, ?)",
                              (subject, json.dumps(list(options), ensure_ascii=False), (body or "").strip(), intro,
                               creator(), kind)).lastrowid

    # --- show --------------------------------------------------------------------------------

    def show_ref(self, ref):
        """`pm show`: "7" or "t7" (a task), "d32" or "decision 32", "p3" or "plan 3", "m1" or "milestone 1", "s2" or
        "summary 2", "r2" or "report 2", "c2" (a custom report)."""
        m = re.fullmatch(r"(?:(t|task|d|decision|p|plan|m|milestone|s|summary|r|report|c)\s*)?(\d+)",
                         " ".join(ref).strip().lower())
        if not m:
            raise FormatError(f"not a task, decision, plan, milestone, summary or report: {' '.join(ref)!r} "
                              "(e.g. 7, d32, p3, m1, s2, r2, c2)")
        rid = int(m[2])
        return {"d": self.decision_show, "p": self.plan_show, "m": self.milestone_show, "s": self.summary_show,
                "r": self.report_show, "c": self.custom_report_show}.get(
            (m[1] or "t")[0], self.show)(rid)

    def plan_show(self, pid):
        with self.connect() as db:
            p = self.get(db, "plan", pid)
            m = self.get(db, "milestone", p["milestone_id"])
            tasks = db.execute("SELECT id, status, kind, subject FROM task WHERE plan_id = ? ORDER BY id",
                               (pid,)).fetchall()
        by = f", by task {p['created_by_task']}" if p["created_by_task"] else ""
        out = [f"# Plan {pid}: {p['subject']} (milestone {m['id']}: {m['subject']}; priority {p['priority'] or 0}, "
               f"created {stamp(p['created_at'])}{by}{archived_note(p)})", ""] + [p["intro"], ""] * bool(p["intro"]) + [p["body"], ""]
        out += [f"- task {x['id']} [{x['status']}{'' if x['kind'] == 'work' else ', ' + x['kind']}] {x['subject']}"
                for x in tasks]
        return "\n".join(out).rstrip() + "\n"

    def milestone_show(self, mid):
        with self.connect() as db:
            m = self.get(db, "milestone", mid)
            plans = db.execute("SELECT p.id, p.subject, sum(t.status = 'open') AS open, count(t.id) AS n FROM plan p "
                               "LEFT JOIN task t ON t.plan_id = p.id AND t.status <> 'archived' "
                               "WHERE p.milestone_id = ? AND p.archived_by_decision IS NULL GROUP BY p.id ORDER BY p.id",
                               (mid,)).fetchall()
        implemented = f", implemented {stamp(m['implemented_at'])}" if m["implemented_at"] else ""
        out = [f"# Milestone {mid}: {m['subject']} ({m['status']}, queue index {m['queue_index']}, created {stamp(m['created_at'])}{implemented})", "",
               m["body"], ""]
        out += [f"- plan {x['id']}: {x['subject']} ({x['open'] or 0} of {x['n']} task(s) open)" for x in plans]
        return "\n".join(out).rstrip() + "\n"

    def milestones(self):
        """`pm milestone list`: every milestone, one per line: id, queue index, status, closed/all tasks, subject;
        by queue index."""
        rows = self.rows("SELECT m.id, m.queue_index, m.status, m.subject, count(t.id) AS n, coalesce(sum(t.status <> 'open'), 0) AS closed "
                         "FROM milestone m LEFT JOIN plan p ON p.milestone_id = m.id AND p.archived_by_decision IS NULL "
                         "LEFT JOIN task t ON t.plan_id = p.id AND t.status <> 'archived' "
                         "GROUP BY m.id ORDER BY m.queue_index, m.id")
        if not rows:
            return "No milestones (`pm milestone add` starts one).\n"
        return "\n".join(["  id  queue  status       tasks    subject"] + [
            f"{m['id']:4d}  {m['queue_index']:5d}  {m['status']:<11}  {str(m['closed']) + '/' + str(m['n']):<7}  {m['subject']}"
            for m in rows]) + "\n"

    def show(self, tid, evidence=True):
        """The task with its plan and milestone: the context a worker gets. evidence: with the tries' evidence."""
        with self.connect() as db:
            t = self.get(db, "task", tid)
            p = m = None
            if t["plan_id"] is not None:
                p = self.get(db, "plan", t["plan_id"])
                m = self.get(db, "milestone", p["milestone_id"])
                plans = db.execute("SELECT id, subject FROM plan WHERE milestone_id = ? AND (archived_by_decision IS "
                                   "NULL OR id = ?) ORDER BY id", (m["id"], p["id"])).fetchall()
                siblings = db.execute("SELECT id, status, kind, subject FROM task WHERE plan_id = ? "
                                      "AND (status <> 'archived' OR id = ?) ORDER BY id", (p["id"], tid)).fetchall()
            ds = db.execute("SELECT d.* FROM task_decision td JOIN decision d ON d.id = td.decision_id "
                            "WHERE td.task_id = ? ORDER BY d.id", (tid,)).fetchall()
            runs = db.execute("SELECT * FROM run WHERE task_id = ? ORDER BY id", (tid,)).fetchall()
            tries = db.execute("SELECT * FROM task_try WHERE task_id = ? ORDER BY try", (tid,)).fetchall()
            try_now = self.try_number(db, tid)
            requires = db.execute("SELECT t.id, t.status, t.subject FROM task_prerequisite_tasks r JOIN task t "
                                  "ON t.id = r.prerequisite_id WHERE r.task_id = ? ORDER BY t.id", (tid,)).fetchall()
            required_by = db.execute("SELECT t.id, t.status, t.subject FROM task_prerequisite_tasks r JOIN task t "
                                     "ON t.id = r.task_id WHERE r.prerequisite_id = ? ORDER BY t.id", (tid,)).fetchall()
            last_waiting = {r[0] for r in db.execute(
                "SELECT d.id FROM task_decision td JOIN decision d ON d.id = td.decision_id WHERE td.task_id = ? "
                "AND d.status = 'answered' AND d.signoff IS NULL AND d.kind = 'rule' AND NOT EXISTS (SELECT 1 FROM "
                "task_decision o JOIN task t ON t.id = o.task_id WHERE o.decision_id = d.id AND o.task_id <> ? "
                "AND t.status = 'open')", (tid, tid))}
        prio = t["priority"] if t["priority"] is not None else (p and p["priority"]) or 0
        by = lambda r: f", by task {r['created_by_task']}" if r["created_by_task"] else ""
        out = []
        if p:
            implemented = f", implemented {stamp(m['implemented_at'])}" if m["implemented_at"] else ""
            out = [f"# Milestone {m['id']}: {m['subject']} ({m['status']}, created {stamp(m['created_at'])}{implemented})",
                   "", m["body"], "", "Plans: " + ", ".join(f"{x['id']} {x['subject']}" for x in plans), "",
                   f"# Plan {p['id']}: {p['subject']} (priority {p['priority'] or 0}, created {stamp(p['created_at'])}{by(p)}"
                   f"{archived_note(p)})",
                   "", p["body"], ""]
            out += [f"- task {x['id']} [{x['status']}{'' if x['kind'] == 'work' else ', ' + x['kind']}] {x['subject']}"
                    + (" ← this task" if x["id"] == tid else "") for x in siblings] + [""]
        retired = f", retired {stamp(t['retired_at'])}" if t["retired_at"] else ""
        web = (", web access" if self.web_granted(tid) else ", web: needs sign-off") if t["web"] else ""
        ms = self.models_of(t)
        if t["status"] == "open" and self.picks_model():
            model, why = self.model_for(tid)
            web += f", model {model or 'claude default'}" + ("" if why == "set" else f" ({why})")
        elif t["model"]:
            web += f", model {t['model']}"
        if t["worktree"]:
            web += f", work tree {t['worktree']}"
        phase = f"{t['phase']}, try {try_now}, " if t["status"] == "open" and (ms["verify"] or tries) else ""
        out += [f"# Task {tid}: {t['subject']} ({t['status']}, {phase}kind {t['kind']}, priority {prio}{web}, "
                f"created {stamp(t['created_at'])}{retired}{by(t)})", ""]
        if self.picks_model() and t["kind"] in VERIFIABLE_KINDS:
            out.append(self.models_line(t))
        if t["note"]:
            out.append(f"note: {t['note']}")
        out += [t["body"], ""]
        for x in tries:
            verdict = {"accepted": "accepted", "rejected": "rejected"}.get(x["verdict"], "to verify")
            out += [f"Try {x['try']} ({verdict}, reported {stamp(x['created_at'])}"
                    + (f", decided {stamp(x['decided_at'])}" if x["decided_at"] else "") + ")"
                    + (f": {x['note']}" if x["note"] else "")]
            if evidence:
                out += ["  Evidence:"] + ["    " + l for l in x["evidence"].splitlines()]
            if x["verdict"] == "rejected":
                out += ["  Findings:"] + ["    " + l for l in (x["findings"] or "").splitlines()]
            elif x["verdict"] == "accepted" and x["findings"]:
                out.append(f"  Verifier: {x['findings']}")
        if tries:
            out.append("")
        for title, xs in (("Requires (runs once they are done)", requires), ("Required by", required_by)):
            if xs:
                out += [f"{title}:"] + [f"  task {x['id']} [{x['status']}] {x['subject']}" for x in xs] + [""]
        for d in ds:
            said = d["answer"] or d["reason"] or ""
            out.append(f"Decision {d['id']} ({d['status']}{', sign-off' if d['signoff'] else ''}): {d['subject']}"
                       + (f" → {said}" if said else ""))
            if t["status"] == "open" and d["id"] in last_waiting:
                out.append(f"  Task {tid} is the last open task that waited for decision {d['id']}: when done, record "
                           f"what changed because of its answer (fields, files, rules, what no longer holds): "
                           f"pm decision consequences {d['id']} \"<text>\"")
        if runs:
            out += ["", "Runs:"] + ["  " + self.run_line(r) for r in runs]
        return "\n".join(out).rstrip() + "\n"

    @staticmethod
    def run_line(r):
        tokens = sum(r[k] or 0 for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"))
        parts = [f"run {r['id']}" + (" (verify)" if r["kind"] == "verify" else "")
                 + (f", try {r['try']}" if r["try"] else ""), stamp(r["started_at"]),
                 duration(seconds(r["started_at"], r["ended_at"])), r["result"]]
        if r["turns"] is not None:
            parts.append(f"{r['turns']} turns")
        if tokens:
            parts.append(f"{tokens / 1e6:.2f}M tokens" if tokens >= 1e5 else f"{tokens / 1e3:.0f}k tokens")
        if r["cost_usd"] is not None:
            parts.append(f"${r['cost_usd']:.2f}")
        if r["continues_run"]:
            parts.append(f"continues run {r['continues_run']}")
        if r["worktree"]:
            parts.append(f"work tree {r['worktree']}")
        return ", ".join(parts) + (f": {r['reason'].splitlines()[0][:120]}" if r["reason"] else "")

    # --- run ---------------------------------------------------------------------------------

    def plans(self):
        """[(priority, plan id, subject)] of plans with an open task in an open milestone, by the milestone's queue
        index, then highest priority first."""
        return [tuple(r.values()) for r in self.rows(
            "SELECT coalesce(p.priority, 0) AS priority, p.id, p.subject FROM plan p "
            "JOIN milestone m ON m.id = p.milestone_id WHERE m.status = 'open' "
            "AND EXISTS (SELECT 1 FROM task t WHERE t.plan_id = p.id AND t.status = 'open') "
            "ORDER BY m.queue_index, priority DESC, m.id, p.id")]

    def priority_prompts(self):
        return [text for k in PRIORITY_KEYS if (text := self.prompt(k))]

    def worker_command(self, tid, handoff=None, verify=False):
        """(command, prompt): the prompt goes to the worker's stdin; None if the command holds it ("{prompt}").
        handoff (self.handoff, self.rework_resume): resume that run's Claude session. verify: the verify run's."""
        with self.connect() as db:
            t = self.get(db, "task", tid)
            kind, verified, n = t["kind"], self.models_of(t)["verify"] is not None, self.try_number(db, tid)
        finish = (FINISH_VERIFIED if verified else FINISH).format(id=tid)
        if verify:
            prompt = self.verify_prompt(tid, n)
        elif handoff and handoff.get("rework"):
            prompt = REWORK_PROMPT.format(id=tid, prev=n - 1, next=n, findings=handoff["findings"])
        else:
            show = "\n".join([self.show(tid), self.earlier_failure(tid)]).rstrip() + "\n"
            if handoff:
                prompt = HANDOFF_PROMPT.format(prev=handoff["task_id"], id=tid, show=show, finish=finish)
            else:
                planning = (WORKER_PLANNING.format(priorities="\n\n".join(self.priority_prompts())).rstrip() + "\n\n"
                            if kind in WORKER_PLANNING_KINDS else "")
                prompt = WORKER_PROMPT.format(id=tid, db=self.db, show=show, intro_rule=INTRO_RULE, planning=planning,
                                              worktrees=self.worktree_lines(), finish=finish).rstrip()
                if verified and n > 1:
                    base, text = self.task_diff(tid)
                    prompt += REWORK_FRESH.format(id=tid, next=n, diff=f"git diff {base[:12]} HEAD", diff_text=text)
        if self.base and not handoff:
            prompt += (f"\n\nYou work in work tree {self.worktree}: {self.root}, on the branch "
                       f"{WORKTREE_BRANCH}{self.worktree}; other tasks run at the same time in the trunk, "
                       f"{self.base.root}, and the other work trees. Stay in yours"
                       + (": you change nothing here." if verify else ": pm commits what you stage here and "
                          "merges it into the trunk.") + f" pm's commands use the trunk's database; the copy "
                       f"of {self.db} here is stale.")
        prompt += self.images_line()
        hook = {"type": "command", "command": shlex.join([sys.executable, str(GUARD)])}
        permissions = {"deny": [f"Read(/{p.resolve()})" for p in {self.db_path, self.root / self.db}]}
        if self.images_line():
            permissions["allow"] = [f"Read(/{((self.base or self).root / self.images).resolve()}/**)"]
        if self.web_granted(tid):
            permissions["allow"] = permissions.get("allow", []) + WEB_TOOLS
        settings = json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}], "Stop": [{"hooks": [hook]}]},
                               "permissions": permissions, "env": WORKER_ENV})
        w = self.config["worker"]
        cmd = [a.replace("{prompt}", prompt).replace("{settings}", settings) for a in w]
        if handoff:
            cmd[1:1] = ["--resume", handoff["session_id"]]
        if self.picks_model() and (model := self.model_for(tid, verify)[0]):
            cmd[1:1] = ["--model", model]
        return cmd, None if any("{prompt}" in a for a in w) else prompt

    def task_diff(self, tid):
        """(base commit, diff text) of the task's work: from its first run's base_commit to HEAD, the database aside,
        cut beyond VERIFY_DIFF_CHARS."""
        r = self.rows("SELECT base_commit FROM run WHERE task_id = ? AND base_commit IS NOT NULL ORDER BY id LIMIT 1", tid)
        base = r[0]["base_commit"] if r else self.head()
        try:
            text = self.git("diff", base, "HEAD", "--", ".", f":(exclude){self.db}", f":(exclude){self.images}")
        except subprocess.CalledProcessError as e:
            text = f"(git diff failed: {e})"
        if len(text) > VERIFY_DIFF_CHARS:
            text = text[:VERIFY_DIFF_CHARS] + f"\n… cut: {len(text)} characters in all; run the command for the rest\n"
        return base, text.rstrip() or "(no changes)"

    def verify_prompt(self, tid, n):
        """The verify run's prompt for try n of task tid."""
        with self.connect() as db:
            t = self.get(db, "task", tid)
            tries = db.execute("SELECT * FROM task_try WHERE task_id = ? ORDER BY try", (tid,)).fetchall()
        cur = next((x for x in tries if x["try"] == n), None)
        earlier = [x for x in tries if x["verdict"] == "rejected"]
        base, text = self.task_diff(tid)
        extra = self.config["verify_prompt"].strip()
        return VERIFY_PROMPT.format(
            id=tid, n=n, show=self.show(tid, evidence=False).rstrip() + "\n", worktree=t["worktree"] or "<name>",
            db=self.db, diff=f"git diff {base[:12]} HEAD", diff_text=text,
            verify_prompt=f"\n# This project's checks\n\n{extra}\n" if extra else "",
            earlier=("\n# Earlier rejected tries\n\nCheck that these findings are fixed too:\n\n" + "\n\n".join(
                f"Try {x['try']}:\n{x['findings']}" for x in earlier) + "\n") if earlier else "",
            evidence=(cur["evidence"] if cur else "(none: the task has no try to verify; reject it)")
            + (f"\n\nThe worker's note: {cur['note']}" if cur and cur["note"] else "")).rstrip()

    def rework_resume(self, tid):
        """A rejected task: the session of its last worker run to resume with the findings, as a handoff dict with
        "rework", "findings" (or None: a fresh session), if the model stays the same."""
        w = self.config["worker"]
        with self.connect() as db:
            t = self.get(db, "task", tid)
            if t["phase"] != "reworking":
                return None
            last = db.execute("SELECT * FROM task_try WHERE task_id = ? AND verdict = 'rejected' ORDER BY try DESC LIMIT 1",
                              (tid,)).fetchone()
            r = db.execute("SELECT * FROM run WHERE task_id = ? AND kind = 'work' AND session_id IS NOT NULL "
                           "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        if not (last and r) or Path(w[0]).name != "claude" or "stream-json" not in w:
            return None
        if self.picks_model() and (r["asked_model"] or "") != self.model_for(tid)[0]:
            return None
        return dict(r) | {"rework": True, "findings": last["findings"]}

    def worktree_lines(self):
        """For workers: the work trees and what belongs in each."""
        return ("Work trees: every task but planning and cleanup runs in one; `pm task add` needs `--worktree <name>`, "
                "by what the task is about. A task's priority orders it only among the tasks of its work tree, and only "
                "as a hint; a task that needs another's result requires it (`--requires`), in any work tree.\n"
                + "\n".join(f"  {k}: {v.strip()}" for k, v in self.config["worktrees"].items()))

    def picks_model(self):
        """pm picks the model ([models]): the worker is claude and its command names none."""
        w = self.config["worker"]
        return Path(w[0]).name == "claude" and not any(a == "--model" or a.startswith("--model=") for a in w)

    def models_of(self, t):
        """The effective models of task row t: {"tries": worker ladder, "verify": verifier ladder or None (not
        verified), "why": "set" (its own) or "kind"}."""
        m = self.config["models"]
        k = m.get(t["kind"])
        table = k if isinstance(k, dict) else {}
        why = "set"
        if t["model"]:
            tries = [t["model"]]
        elif t["tries"]:
            tries = json.loads(t["tries"])
        elif table.get("tries"):
            tries, why = model_list(table["tries"]), "kind"
        else:
            base = k if isinstance(k, str) else m["default"]
            tries, why = [base] + ([m["escalate"]] if m.get("escalate") and m["escalate"] != base else []), "kind"
        verified = bool(t["verify"]) if t["verify"] is not None else table.get("verify", False) is not False
        if t["kind"] not in VERIFIABLE_KINDS:
            verified = False
        verify = None
        if verified:
            verify = (json.loads(t["verify_model"]) if t["verify_model"] else
                      model_list(table["verify"]) if table.get("verify") else [m.get("verify") or "opus"])
        return {"tries": tries, "verify": verify, "why": why}

    def verified(self, tid):
        with self.connect() as db:
            return self.models_of(self.get(db, "task", tid))["verify"] is not None

    @staticmethod
    def try_number(db, tid):
        """The task's current try: 1 + its rejected tries."""
        return 1 + db.execute("SELECT count(*) FROM task_try WHERE task_id = ? AND verdict = 'rejected'", (tid,)).fetchone()[0]

    def rung(self, db, tid):
        """The worker ladder's rung (from 0) of task tid's next run: its rejected tries plus its failed worker runs
        and investigations."""
        failed = db.execute(
            "SELECT (SELECT count(*) FROM run WHERE task_id = ? AND kind = 'work' AND result = 'failed' "
            "AND coalesce(reason, '') NOT LIKE ?) + (SELECT count(*) FROM task WHERE kind = 'investigate' AND subject LIKE ?)",
            (tid, RESUME_FAILED + "%", INVESTIGATE_SUBJECT.format(f"task {tid}: ") + "%")).fetchone()[0]
        return self.try_number(db, tid) - 1 + failed

    def model_for(self, tid, verify=False):
        """(model, why) for task tid's next run: its own ("set"), a later rung of the ladder ("escalated"), its kind's
        or the default ("kind"); verify: the verifier of its current try ("verify"). model "": claude's own default."""
        with self.connect() as db:
            t = self.get(db, "task", tid)
            ms = self.models_of(t)
            if verify:
                return pick(ms["verify"] or [""], self.try_number(db, tid) - 1), "verify"
            n = self.rung(db, tid)
        return pick(ms["tries"], n), "escalated" if n and len(ms["tries"]) > 1 and ms["why"] == "kind" else ms["why"]

    def models_line(self, t):
        """models: sonnet → opus, verified by opus (kind work)"""
        ms = self.models_of(t)
        own = [x for x, k in (("model", "model"), ("tries", "tries"), ("verify", "verify"), ("verify_model", "verify_model"))
               if t[k] is not None]
        line = f"models: {ladder_text(ms['tries'])}" + (f", verified by {ladder_text(ms['verify'])}" if ms["verify"]
                                                        else ", not verified")
        return line + (f" (task's own {', '.join(own)})" if own else f" (kind {t['kind']})")

    def model_warnings(self):
        """`pm validate`: verifiers weaker than the worker of the same try, in the config and in open tasks."""
        m, out = self.config["models"], []

        def check(what, tries, verify):
            for i in range(max(len(tries), len(verify))):
                w, v = pick(tries, i), pick(verify, i)
                if (a := rank(m, w)) is not None and (b := rank(m, v)) is not None and b < a:
                    out.append(f"{what}: try {i + 1}'s verifier {v} is weaker than its worker {w}")
                    return

        for k in VERIFIABLE_KINDS:
            t = {"kind": k, "model": None, "tries": None, "verify": None, "verify_model": None}
            if (ms := self.models_of(t))["verify"]:
                check(f"[models] {k}", ms["tries"], ms["verify"])
        for t in self.rows("SELECT * FROM task WHERE status = 'open' AND (model IS NOT NULL OR tries IS NOT NULL "
                           "OR verify_model IS NOT NULL OR verify IS NOT NULL)"):
            if (ms := self.models_of(t))["verify"]:
                check(f"task {t['id']}", ms["tries"], ms["verify"])
        return out

    def handoff(self, tid):
        """Warm hand-off: the latest run, if task tid can resume its Claude session (run row with task_id,
        session_id), else None. The latest run of the same work tree; both tasks are work tasks of one plan, the
        previous one done by that run less than its cache_minutes (else HANDOFF_MINUTES) ago, the session's context
        then under HANDOFF_CONTEXT, the same model, the worker claude's stream-json."""
        w = self.config["worker"]
        if Path(w[0]).name != "claude" or "stream-json" not in w:
            return None
        with self.connect() as db:
            t = self.get(db, "task", tid)
            r = db.execute("SELECT r.*, t.plan_id, t.kind, t.status FROM run r JOIN task t ON t.id = r.task_id "
                           "WHERE coalesce(r.worktree, '') = coalesce(?, '') AND r.kind = 'work' ORDER BY r.id DESC LIMIT 1",
                           (t["worktree"],)).fetchone()
            if not (r and t["kind"] == r["kind"] == "work" and t["plan_id"] == r["plan_id"] and r["result"] == "done"
                    and r["status"] == "done" and r["session_id"] and r["task_id"] != tid
                    and r["context_tokens"] is not None and r["context_tokens"] < HANDOFF_CONTEXT
                    and seconds(r["ended_at"], None) < (r["cache_minutes"] or HANDOFF_MINUTES) * 60):
                return None
        prev = r["asked_model"] if r["asked_model"] is not None else self.model_for(r["task_id"])[0]
        if self.picks_model() and self.model_for(tid)[0] != prev:
            return None
        return dict(r)

    def worker_warnings(self):
        w = self.config["worker"]
        out = []
        if any("{prompt}" in a for a in w):
            out.append('the worker command holds the prompt ("{prompt}"), so `pkill -f <word in the task>` matches the '
                       'worker itself; drop "{prompt}" and pm passes the prompt on stdin')
        if Path(w[0]).name == "claude" and not any("{settings}" in a for a in w):
            out.append('add "--settings", "{settings}" to the worker command: a hook that blocks `pkill -f` and '
                       '`killall`')
        return ([f"pm: {CONFIG_FILE}: {x} (see `worker` in pm's template, pm/{CONFIG_FILE})" for x in out]
                + [f"pm: {CONFIG_FILE}: {x}" for x in self.config.get("obsolete", [])])

    @property
    def logs(self):
        """log_dir; relative: inside the git dir, so never tracked."""
        return self.git_dir / self.config["log_dir"]

    def run_worker(self, cmd, prompt, log, tid, info, verify=False):
        """Run the worker in its own session, writing its output to the log and a readable form of it to the
        terminal. Returns the exit code; `info` gets what its JSON output (`--output-format stream-json`) says about
        the run (model, tokens, cost, the last tool call) and the last lines shown. Interrupted (Ctrl-C, SIGTERM,
        SIGHUP): `pm run` sends the worker's process group SIGTERM (self.procs)."""
        log.parent.mkdir(parents=True, exist_ok=True)
        info["shown"] = shown_lines = collections.deque(maxlen=15)
        env = os.environ | {"PM_WORKER": "1", "PM_TASK": str(tid), "PM_DB": self.db} | ({"PM_VERIFY": "1"} if verify else {})
        if self.base:
            env["PM_ROOT"] = str(self.base.root)
        procs = self.top.procs
        with open(log, "w", encoding="utf-8", errors="replace") as f, subprocess.Popen(
                cmd, cwd=self.root, env=env,
                stdin=subprocess.DEVNULL if prompt is None else subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
                start_new_session=True) as proc:
            procs.add(proc.pid)
            self.top.task_procs[tid] = proc.pid
            try:
                if self.top.killed or tid in self.top.kills:
                    os.killpg(proc.pid, signal.SIGTERM)
                if prompt is not None:
                    with contextlib.suppress(BrokenPipeError):
                        proc.stdin.write(prompt)
                    with contextlib.suppress(BrokenPipeError):
                        proc.stdin.close()
                for line in proc.stdout:
                    stamp = now()
                    f.write(f"{stamp}\t{line}")
                    f.flush()                   # read live by pm-dashboard
                    shown = self.read_event(line, info)
                    if shown is not None:
                        shown_lines.extend(shown.rstrip("\n").split("\n"))
                        self.out.write(f"{clock(stamp)} " + shown.rstrip("\n").replace("\n", "\n         ") + "\n")
                        self.out.flush()
                return proc.wait()
            except BaseException:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGTERM)
                raise
            finally:
                procs.discard(proc.pid)
                self.top.task_procs.pop(tid, None)

    @staticmethod
    def read_event(line, info):
        """A line of the worker's output: plain text is shown as it is; a JSON event of claude's stream-json adds to
        `info` and is shown as text, tool calls or a summary (None: nothing to show). A log line's timestamp is dropped."""
        line = unstamp(line)[1]
        try:
            e = json.loads(line)
        except ValueError:
            return line
        if not isinstance(e, dict):
            return line
        info["stream_json"] = True
        if e.get("type") == "system" and e.get("subtype") == "init":
            info["model"] = e.get("model")
        elif e.get("type") == "assistant":
            msg = e.get("message") or {}
            if not e.get("parent_tool_use_id") and (e.get("error") or msg.get("model") == "<synthetic>"):
                info["api_error"] = e.get("error") or "unknown"
                info["api_error_text"] = " ".join(c.get("text", "") for c in msg.get("content") or []
                                                  if c.get("type") == "text").strip()
            elif not e.get("parent_tool_use_id") and (u := msg.get("usage")):
                info["context_tokens"] = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens",
                                                                    "cache_creation_input_tokens", "output_tokens"))
                if (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens"):
                    info["cache_minutes"] = 60
                elif u.get("cache_creation_input_tokens") or u.get("cache_read_input_tokens"):
                    info.setdefault("cache_minutes", 5)
            out = []
            for c in (e.get("message") or {}).get("content") or []:
                if c.get("type") == "text" and c.get("text", "").strip():
                    out.append(c["text"].strip())
                    info["last_text"] = c["text"].strip()
                elif c.get("type") == "tool_use":
                    i = c.get("input") or {}
                    arg = i.get("command") or i.get("file_path") or i.get("pattern") or json.dumps(i)[:100]
                    first = str(arg).splitlines()[0] if str(arg).strip() else ""
                    out.append(f"  → {c.get('name')}: {first[:150]}")
                    info["last_tool"] = f"{c.get('name')}: {first[:300]}"
                    info["last_arg"] = str(arg)[:4000]
            return "".join(o + "\n" for o in out) or None
        elif e.get("type") == "result":
            u = e.get("usage") or {}
            info.update(session_id=e.get("session_id"), turns=e.get("num_turns"), cost_usd=e.get("total_cost_usd"),
                        input_tokens=u.get("input_tokens"), output_tokens=u.get("output_tokens"),
                        cache_read_tokens=u.get("cache_read_input_tokens"),
                        cache_creation_tokens=u.get("cache_creation_input_tokens"), result=e.get("result"),
                        is_error=bool(e.get("is_error")) or e.get("subtype", "success") != "success")
            cost = f", ${e['total_cost_usd']:.2f}" if e.get("total_cost_usd") is not None else ""
            # Claude Code reports e.g. a failed login as subtype "success" with is_error set
            label = "error" if info["is_error"] and e.get("subtype", "success") == "success" else e.get("subtype", "result")
            return f"[{label}: {e.get('num_turns')} turns{cost}]\n"
        return None

    @staticmethod
    def limit_line(log, code, info):
        """The usage-limit message of a failed run (exit code or an error result), or None. stream-json: the API error
        Claude Code marks as rate_limit; else one of the log's last 5 plain lines. A run that succeeded hit no limit."""
        if code == 0 and not info.get("is_error"):
            return None
        if info.get("stream_json"):
            if info.get("api_error") == "rate_limit":
                return info.get("api_error_text") or info.get("result") or "rate limit"
            if info.get("api_error") != "unknown":
                return None
        for l in error_lines(info, log):
            if any(w in l.lower() for w in LIMIT_WORDS) and "resets " in l.lower():
                return l
        return None

    def wait_until(self, when):
        """Sleep until `when` by the wall clock, so a suspended machine still wakes up on time."""
        while not self.top.stopping and (left := (when - datetime.datetime.now(when.tzinfo)).total_seconds()) > 0:
            time.sleep(min(left, 60))

    def head(self):
        try:
            return self.git("rev-parse", "HEAD").strip()
        except subprocess.CalledProcessError:
            return None

    def start_run(self, tid, continues=None, verify=False):
        """The run row of the task now running (result 'running'); returns its id."""
        asked = self.model_for(tid, verify)[0] if self.picks_model() else None
        with self.connect(write=True) as db:
            n = self.try_number(db, tid) if verify or self.models_of(self.get(db, "task", tid))["verify"] else None
            return db.execute("INSERT INTO run (task_id, started_at, result, base_commit, pid, continues_run, worktree, "
                              "kind, try, asked_model) VALUES (?, ?, 'running', ?, ?, ?, ?, ?, ?, ?)",
                              (tid, now(), self.head(), os.getpid(), continues, self.worktree,
                               "verify" if verify else "work", n, asked)).lastrowid

    def record_run(self, rid, code, info, result, reason=None):
        cols = ("model", "session_id", "turns", "input_tokens", "output_tokens", "cache_read_tokens",
                "cache_creation_tokens", "cost_usd", "context_tokens", "cache_minutes")
        with self.connect(write=True) as db:
            db.execute(f"UPDATE run SET ended_at = ?, result = ?, reason = ?, exit_code = ?, "
                       f"{', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                       (now(), result, reason, code, *(info.get(c) for c in cols), rid))

    @contextlib.contextmanager
    def run_lock(self):
        """Held for the whole `pm run`: one per repository. The kernel drops it when the process ends."""
        fd = os.open(self.git_dir / "pm-run.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise FormatError(f"`pm run` (pid {os.pread(fd, 32, 0).decode().strip()}) is working this repository; "
                                  "`pm stop` stops it after its task") from None
            self.crash = parse_crash(os.pread(fd, 4096, 0))
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
            try:
                yield
                if self.stop_reason:
                    with contextlib.suppress(OSError):
                        os.pwrite(fd, f"{os.getpid()}\n{now()}\n{STOPPED}{self.stop_reason}\n".encode(errors="replace"), 0)
            except Exception as e:
                # Into the lock file's own block, which needs no new space (a full disk is a likely cause).
                msg = "".join(traceback.format_exception_only(e)).strip()[:2000]
                with contextlib.suppress(OSError):
                    os.pwrite(fd, f"{os.getpid()}\n{now()}\n{msg}\n".encode(errors="replace"), 0)
                raise
        finally:
            os.close(fd)

    def run_pid(self):
        """The pid of the `pm run` working this repository, or None."""
        try:
            fd = os.open(self.git_dir / "pm-run.lock", os.O_RDONLY)
        except FileNotFoundError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return None
        except BlockingIOError:
            pid = os.pread(fd, 32, 0).decode().split("\n")[0].strip()
            return int(pid) if pid.isdigit() else None
        finally:
            os.close(fd)

    def run_crash(self):
        """While no `pm run` lives: how the last one crashed or why it stopped, {"pid", "at", "stopped", "error"}, or
        None."""
        try:
            fd = os.open(self.git_dir / "pm-run.lock", os.O_RDONLY)
        except FileNotFoundError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return parse_crash(os.pread(fd, 4096, 0))
        except BlockingIOError:
            return None
        finally:
            os.close(fd)

    def close_stale_run(self):
        """Under the run lock, a 'running' run is one whose `pm run` died, or that lost its end (an older pm's aborted
        merge reset the database): done if its task is closed and committed since the run started, else failed; what
        a failed one left in its work tree is stashed for the task's next run. Committed."""
        rs = self.rows("SELECT r.*, t.status FROM run r JOIN task t ON t.id = r.task_id WHERE r.result = 'running' "
                       "ORDER BY r.id")
        if not rs:
            return
        crashed = self.crash and not self.crash["stopped"]
        done = {r["id"]: c for r in rs if r["status"] != "open" and (c := self.task_commit(r))}
        with self.connect(write=True) as db:
            for r in rs:
                if r["id"] in done:
                    db.execute("UPDATE run SET ended_at = ?, result = 'done', reason = ? WHERE id = ?",
                               (done[r["id"]][1], f"closed after the fact: task {r['status']}, committed in "
                                                  f"{done[r['id']][0][:12]}", r["id"]))
                else:
                    db.execute("UPDATE run SET ended_at = ?, result = 'failed', reason = ? WHERE id = ?",
                               (now(), f"pm run crashed: {self.crash['error']}" if crashed else "interrupted", r["id"]))
        failed = [r for r in rs if r["id"] not in done]
        for r in failed:
            if r["worktree"] and (path := self.worktree_path(r["worktree"])) in self.worktrees():
                with contextlib.suppress(subprocess.CalledProcessError, OSError):
                    if stash := self.child(r["worktree"], path).stash_leftovers(
                            f"pm: task {r['task_id']} run {r['id']} failed"):
                        self.say(f"[{r['worktree']}] {stash}")
        self.commit_db("; ".join(filter(None, (
            ", ".join(f"run {r['id']} (task {r['task_id']})" for r in rs if r["id"] in done) + " done"
            if done else "",
            ", ".join(f"run {r['id']} (task {r['task_id']})" for r in failed) + (" crashed" if crashed else " interrupted")
            if failed else ""))))

    def task_commit(self, run):
        """(sha, commit time) of the commit "task <id>: …" on the trunk or the run's work tree branch, made since the
        run started (not in its base commit), or None."""
        refs = ["HEAD"] + ([f"refs/heads/{WORKTREE_BRANCH}{run['worktree']}"] if run["worktree"] else [])
        for ref in refs:
            r = subprocess.run(["git", "log", "-1", "--format=%H %cI", f"--grep=^task {run['task_id']}: ", ref,
                                *(["--not", run["base_commit"]] if run["base_commit"] else [])],
                               cwd=self.root, capture_output=True, text=True)
            if not r.returncode and r.stdout.strip():
                sha, at = r.stdout.split()
                at = datetime.datetime.fromisoformat(at).astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                return sha, at
        return None

    # --- work trees --------------------------------------------------------------------------

    def worktree_path(self, name):
        return (self.root / self.config["worktree_dir"].replace("{repo}", self.root.name) / name).resolve()

    def worktrees(self):
        """The paths of the repository's git work trees."""
        return {Path(l[9:]).resolve() for l in self.git("worktree", "list", "--porcelain").splitlines()
                if l.startswith("worktree ")}

    def worktree_ensure(self, name):
        """Work tree name's checkout, on its branch; made from the trunk's HEAD if missing. Returns its path."""
        path, branch = self.worktree_path(name), WORKTREE_BRANCH + name
        if path in self.worktrees():
            return path
        self.git("worktree", "prune")
        if path.exists():
            raise FormatError(f"{path} is in the way of work tree {name}: move it away")
        path.parent.mkdir(parents=True, exist_ok=True)
        have = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}"], cwd=self.root,
                              capture_output=True).returncode == 0
        self.git("worktree", "add", "-q", *([str(path), branch] if have else ["-b", branch, str(path), "HEAD"]))
        return path

    def trunk_ref(self):
        """The trunk's branch, or its HEAD if detached: what a work tree merges."""
        r = subprocess.run(["git", "symbolic-ref", "-q", "--short", "HEAD"], cwd=self.root, capture_output=True, text=True)
        return r.stdout.strip() or self.head()

    def update_worktree(self, child, tid):
        """Before task tid in a work tree: what was left there stashed, then the trunk merged in. False on a conflict:
        a merge task is queued there."""
        name = child.worktree
        if stash := child.stash_leftovers(f"pm: work tree {name} left before task {tid}"):
            child.say(stash)
        try:
            child.git("merge", "-q", "--no-edit", "-m", f"pm: merge the trunk into work tree {name}", self.head())
            return True
        except subprocess.CalledProcessError as e:
            conflict = child.merging() and child.git("diff", "--name-only", "--diff-filter=U").split()
            if child.merging():
                child.git("merge", "--abort")
            if not conflict:
                raise FormatError(f"[{name}] merging the trunk failed: {((e.stdout or '') + (e.stderr or '')).strip()}")
        self.queue_merge(name, conflict)
        return False

    def merging(self):
        """A merge is in progress in this checkout."""
        return (self.root / self.git("rev-parse", "--git-path", "MERGE_HEAD").strip()).exists()

    def merge_task(self, name):
        """The open task that merges the trunk and work tree name, or None."""
        r = self.rows("SELECT id FROM task WHERE kind = 'merge' AND status = 'open' AND worktree = ?", name)
        return r[0]["id"] if r else None

    def merge_worktrees(self):
        """While no task runs in the trunk and nothing is staged there: merge the work trees' branches that the trunk
        lacks, one after another; one that conflicts gets a merge task. A merge left in progress is aborted first."""
        if self.merging() and not self.abort_merge(""):
            return
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=self.root).returncode:
            if self.merge_errors.get("") != "staged":
                self.merge_errors[""] = "staged"
                self.say("The trunk has staged changes: work trees are merged once they are committed or unstaged.")
            return
        self.merge_errors.pop("", None)
        held = self.held_trees()
        for name in self.config["worktrees"]:
            if name in held:
                continue
            branch = WORKTREE_BRANCH + name
            sha = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}"], cwd=self.root,
                                 capture_output=True, text=True).stdout.strip()
            if not sha or self.merge_task(name) or subprocess.run(
                    ["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=self.root).returncode == 0:
                continue
            self.merge_worktree(name, sha)

    def merge_worktree(self, name, sha):
        """Merge work tree name's branch (at sha) into the trunk, with the database. A conflict is aborted and queues
        a merge task in the work tree; git's index lock held by another process is waited for (INDEX_LOCK_SECONDS);
        another failure is reported once and tried again later. An aborted merge keeps the database as it was."""
        ids = sorted({int(m[1]) for l in self.git("log", "--format=%s", f"HEAD..{sha}").splitlines()
                      if (m := re.match(r"task (\d+): ", l))})
        message = f"pm: merge work tree {name}" + (f": task {', '.join(map(str, ids))}" if ids else "")
        deadline = time.monotonic() + INDEX_LOCK_SECONDS
        while True:
            self.wait_index_lock(deadline)
            try:
                self.git("merge", "--no-ff", "--no-commit", sha)
                self.add_db()
                self.git("commit", "-q", "-m", message)
                break
            except subprocess.CalledProcessError as e:
                err = ((e.stdout or "") + (e.stderr or "")).strip()
                conflict = self.merging() and self.git("diff", "--name-only", "--diff-filter=U").split()
                if self.merging() and not self.abort_merge(name):
                    return
                if conflict:
                    self.queue_merge(name, conflict)
                    return
                if INDEX_LOCKED in err and time.monotonic() < deadline:
                    continue
                if self.merge_errors.get(name) != err:
                    self.merge_errors[name] = err
                    self.say(f"[{name}] merging into the trunk failed; pm tries again later:\n  {err}")
                return
        self.merge_errors.pop(name, None)
        self.gc()
        self.say(f"[{name}] merged into the trunk" + (f" (task {', '.join(map(str, ids))})" if ids else ""))

    def wait_index_lock(self, deadline):
        """Until git's index lock is gone (another git process holds it), at most until deadline (time.monotonic())."""
        while (self.root / self.git("rev-parse", "--git-path", "index.lock").strip()).exists() \
                and time.monotonic() < deadline:
            time.sleep(1)

    def abort_merge(self, name):
        """`git merge --abort` in the trunk, the database kept: the abort resets a staged database to HEAD's, which
        would lose what pm wrote since its last commit (a done run would be 'running' again). False if git failed
        (said once): the merge stays in progress, merge_worktrees aborts it next time."""
        deadline = time.monotonic() + INDEX_LOCK_SECONDS
        with self.mutex, self.lock():
            keep = self.db_path.read_bytes() if self.db_path.exists() else None
            if images := self.image_paths():
                with contextlib.suppress(subprocess.CalledProcessError):
                    self.git("reset", "-q", "--", *images)     # new images stay, untracked
            while True:
                self.wait_index_lock(deadline)
                try:
                    self.git("merge", "--abort")
                    break
                except subprocess.CalledProcessError as e:
                    if INDEX_LOCKED in (e.stderr or "") and time.monotonic() < deadline:
                        time.sleep(1)
                        continue
                    if self.merge_errors.get(name) != (err := (e.stderr or "").strip()):
                        self.merge_errors[name] = err
                        self.say(f"[{name or 'trunk'}] aborting the merge into the trunk failed; pm tries again later:\n  {err}")
                    return False
            if keep is not None and (not self.db_path.exists() or self.db_path.read_bytes() != keep):
                tmp = self.db_path.with_name(self.db_path.name + ".tmp")
                tmp.write_bytes(keep)
                os.replace(tmp, self.db_path)
        return True

    def queue_merge(self, name, files):
        """A merge task in work tree name, in the plan of its last task, above it; commits the database."""
        with self.connect(write=True) as db:
            t = db.execute("SELECT t.* FROM run r JOIN task t ON t.id = r.task_id WHERE r.worktree = ? "
                           "AND t.plan_id IS NOT NULL ORDER BY r.id DESC LIMIT 1", (name,)).fetchone() or db.execute(
                "SELECT * FROM task WHERE worktree = ? AND status = 'open' ORDER BY id LIMIT 1", (name,)).fetchone()
            if t is None:
                self.say(f"[{name}] the trunk and work tree {name} conflict ({', '.join(files)}); no task to queue the "
                         f"merge with: merge them yourself, `git merge {self.trunk_ref()}` in {self.worktree_path(name)}")
                return None
            p = self.get(db, "plan", t["plan_id"])
            prio = t["priority"] if t["priority"] is not None else p["priority"] or 0
            branch = WORKTREE_BRANCH + name
            tasks = [db.execute("SELECT id, subject FROM task WHERE id = ?", (int(m[1]),)).fetchone()
                     for l in self.git("log", "--format=%s", f"HEAD..{branch}").splitlines()
                     if (m := re.match(r"task (\d+): ", l))]
            body = self.prompt("merge_prompt", worktree=name, branch=branch, trunk=self.trunk_ref(),
                               tasks=", ".join(ref("task", r["id"], r["subject"], True) for r in tasks if r) or "no task yet")
            body += "\n\nConflicting files: " + ", ".join(files)
            tid = db.execute("INSERT INTO task (plan_id, subject, kind, priority, body, worktree) "
                             "VALUES (?, ?, 'merge', ?, ?, ?)",
                             (t["plan_id"], MERGE_SUBJECT.format(name), prio + 2, body, name)).lastrowid
        self.say(f"[{name}] the trunk and work tree {name} conflict ({', '.join(files)}); task {tid} merges them")
        self.commit_db(f"work tree {name}: task {tid} merges the trunk")
        return tid

    def misplaced(self):
        """Open tasks that can't run where they are: [(task id, why)]."""
        names = self.config["worktrees"]
        return [(r["id"], f"work tree {r['worktree']!r} isn't in [worktrees]" if r["worktree"] else "needs a work tree")
                for r in self.rows("SELECT id, kind, worktree FROM task WHERE status = 'open' ORDER BY id")
                if r["worktree"] not in names and (r["worktree"] or r["kind"] not in (*TRUNK_KINDS, "investigate"))]

    def work(self, tid):
        """Run the worker for a task until no usage limit stops it; record each run and commit the task.
        Returns ("done" | "blocked" | "failed" | "error" | "limit", message); "failed": the task's own failure,
        "error": one that stops the run (the database, git, Claude needs the human). Claude's passing errors (network,
        overload, a limit without a reset time): the same task again, now, then after RETRY_MINUTES."""
        self.top.kills.discard(tid)
        verify, handoff = self.next_run(tid)
        cmd, prompt = self.worker_command(tid, handoff, verify)
        before = self.planning_snapshot()
        tree = self.tree_state() if verify else None
        attempt = 0
        while True:
            started, rid = now(), self.start_run(tid, handoff and handoff["id"], verify)
            log = self.run_log(tid, rid)
            self.say(f"\n== task {tid}, run {rid} (log: {log})"
                     + (f", continues run {handoff['id']} (task {handoff['task_id']})" if handoff else ""))
            info = {}
            try:
                code = self.run_worker(cmd, prompt, log, tid, info, verify)
            except OSError as e:
                return "error", self.failed(tid, rid, f"the worker command can't start: {e}", None, info, started)[1]
            if tid in self.top.kills:
                return "killed", self.killed_run(tid, rid, code, info)
            if self.top.killed:
                return "interrupted", self.failed(tid, rid, f"interrupted ({self.top.killed})", code, info, started, log,
                                                  cause="`pm run` stopped now")[1]
            if handoff:
                handoff = None
                cmd, prompt = self.worker_command(tid)
                if (code != 0 or info.get("is_error")) and not info.get("last_tool") and not self.unstaged() \
                        and self.task_status(tid) == "open" and not self.limit_line(log, code, info):
                    line = info.get("result") or next(reversed(plain_tail(log, 1)), "no output")
                    line = line.strip()[:300]
                    self.record_run(rid, code, info, "failed", f"{RESUME_FAILED}, the task runs fresh: {line}")
                    self.commit_db(f"task {tid}: resuming the session failed", running=None)
                    self.say(f"Resuming the session failed ({line}); the task runs fresh.")
                    continue
            limit = self.limit_line(log, code, info)
            if limit and (reset := limit_reset(limit)) is not None:
                self.record_run(rid, code, info, "limit", limit.strip())
                margin = datetime.timedelta(minutes=self.config["limit_margin_minutes"])
                until = max(reset + margin, datetime.datetime.now(reset.tzinfo) + margin)
                self.say(f"Usage limit ({limit.strip()}). Waiting until {until:%Y-%m-%d %H:%M %Z}, then the same task "
                         "again.")
                self.top.limit_until = max(until, self.top.limit_until or until)
                self.wait_until(until)
                if self.top.stopping:
                    return "limit", "stopped while waiting for the usage limit's reset"
                continue
            if limit:
                trouble = "transient", f"rate limit without a readable reset time: {limit.strip()}"
            elif (code != 0 or info.get("is_error")) and (self.unstaged() or self.task_status(tid) == "open"):
                trouble = claude_trouble(info, log)
            else:
                trouble = None
            if not trouble:
                break
            what, line = trouble
            summary = self.failed(tid, rid, f"Claude: {line}", code, info, started, log)[1]
            if what == "fatal":
                return "error", summary + "\nthis needs you; the task stays as it is"
            delay = RETRY_MINUTES[min(attempt, len(RETRY_MINUTES) - 1)]
            attempt += 1
            until = datetime.datetime.now().astimezone() + datetime.timedelta(minutes=delay)
            self.say(f"Claude: {line}\nThe same task again " + (f"at {until:%H:%M}." if delay else "now."))
            self.wait_until(until)
            if self.top.stopping:
                return "limit", "stopped while waiting to retry after a Claude error"
        if errors := self.validate():
            msg = "the database is no longer valid:\n  " + "\n  ".join(errors)
            try:
                self.record_run(rid, code, info, "failed", msg)
            except FormatError:
                msg += "\nthe run is not recorded"
            if stash := self.stash_leftovers(f"pm: task {tid} run {rid} failed"):
                msg += "\n" + stash
            return "error", msg
        if verify:
            return self.verify_result(tid, rid, code, info, started, log, tree)
        left = self.unstaged()
        if code != 0 and (left or self.task_status(tid) == "open"):
            return self.failed(tid, rid, exit_text(code), code, info, started, log)
        with self.connect() as db:
            t = self.get(db, "task", tid)
            blocked = [str(r[0]) for r in db.execute(
                "SELECT d.id FROM task_decision td JOIN decision d ON d.id = td.decision_id "
                "WHERE td.task_id = ? AND d.status = 'pending' ORDER BY d.id", (tid,))]
            unmet = self.unmet(db, tid)
        if t["status"] != "open":
            result = "done", t["status"] + (f": {t['note']}" if t["note"] else "") + (
                f" ({exit_text(code)} after closing it, everything staged)" if code else "")
        elif t["phase"] == "verifying":
            with self.connect() as db:
                n = self.try_number(db, tid)
            result = "verifying", f"try {n} reported done, a verify run checks it"
        elif blocked or unmet:
            result = "blocked", "waits for " + "; ".join(
                ([f"decision(s) {', '.join(blocked)}"] if blocked else []) + ([f"task(s) {', '.join(map(str, unmet))}"] if unmet else []))
        else:
            return self.failed(tid, rid, "exit 0, but the task is still open and not blocked", code, info, started, log,
                               cause=f"the worker ended without `pm task done|drop {tid}`, a pending decision or a prerequisite task"
                               + (f"; its last message: {info['last_text'].splitlines()[-1][:200]}"
                                  if info.get("last_text") else ""))
        if t["status"] == "done" and (missing := self.planning_missing(t, before)):
            return self.failed(tid, rid, f"task {tid} is done, but it {missing}", code, info, started, log)
        self.record_run(rid, code, info, "done" if result[0] == "verifying" else result[0])
        try:
            self.commit_task(tid, t["subject"], result[1])
        except subprocess.CalledProcessError as e:
            return "error", f"git commit failed:\n{(e.stdout or '') + (e.stderr or '')}".rstrip()
        if t["status"] != "open" and (dropped := self.drop_task_stashes(tid)):
            self.say(f"dropped the stash(es) of task {tid}'s earlier runs: {', '.join(dropped)}")
        if left:
            note = self.put_aside_leftovers(tid, rid, t["status"], left)
            if note.startswith("stashing failed") or note.startswith("branching failed"):
                return "error", f"committed task {tid}; the worker left changes that are not staged, {note}"
            result = result[0], f"{result[1]}; {note}"
        return result

    def verify_result(self, tid, rid, code, info, started, log, tree):
        """After a verify run: failed if it changed tracked files (they are stashed away) or ended without a verdict;
        else recorded, the database committed. Returns ("done" | "rejected" | "failed", message)."""
        if self.tree_state() != tree:
            return self.failed(tid, rid, "the verify run changed tracked files or the index; they are discarded "
                               "(stashed)", code, info, started, log, cause="a verify run is read-only")
        with self.connect() as db:
            t = self.get(db, "task", tid)
            x = db.execute("SELECT * FROM task_try WHERE task_id = ? ORDER BY try DESC LIMIT 1", (tid,)).fetchone()
            waits = [r[0] for r in db.execute("SELECT d.id FROM task_decision td JOIN decision d ON d.id = "
                                              "td.decision_id WHERE td.task_id = ? AND d.status = 'pending'", (tid,))]
        if not (x and x["verify_run"] == rid and x["verdict"]):
            return self.failed(tid, rid, "the verify run ended without `pm task accept|reject`" + (
                f", {exit_text(code)}" if code else ""), code, info, started, log)
        if x["verdict"] == "accepted":
            result = "done", f"accepted, try {x['try']}: {x['findings']}"
        else:
            result = "rejected", f"try {x['try']} rejected" + (
                f", waits for decision {', '.join(map(str, waits))}" if waits else ", reworking") + ": " + (
                x["findings"] or "").strip().splitlines()[0][:200]
        self.record_run(rid, code, info, "done")
        try:
            self.commit_task(tid, t["subject"], result[1])
        except subprocess.CalledProcessError as e:
            return "error", f"git commit failed:\n{(e.stdout or '') + (e.stderr or '')}".rstrip()
        if t["status"] == "done" and (dropped := self.drop_task_stashes(tid)):
            self.say(f"dropped the stash(es) of task {tid}'s earlier runs: {', '.join(dropped)}")
        return result

    def next_run(self, tid):
        """(verify, handoff) of task tid's next run: a verify run (fresh), a rework (its worker's session resumed, if
        it can be), or a first try (warm hand-off, if it can be)."""
        with self.connect() as db:
            t = self.get(db, "task", tid)
            fresh = not db.execute("SELECT 1 FROM task_try WHERE task_id = ?", (tid,)).fetchone()
        if t["phase"] == "verifying":
            return True, None
        return False, self.rework_resume(tid) if t["phase"] == "reworking" else self.handoff(tid) if fresh else None

    def put_aside_leftovers(self, tid, rid, status, left):
        """Changes a worker left unstaged after a task it closed or that waits for a decision. Waiting: stashed for
        the task's next run (task_stashes). Closed: committed on a branch, with a decision to look into it. Notes it
        on the run, commits the database; returns the note."""
        n = f"{len(left)} file{'s' if len(left) > 1 else ''}"
        if status == "open":
            stash = self.stash_leftovers(f"pm: task {tid} run {rid} left")
            if not stash:
                return "nothing left to stash"
            if "stashed as" not in stash:
                return stash.split(", ", 1)[1]
            note = f"left {n} unstaged, stashed as {re.search(r'stashed as (\w+)', stash)[1]} for the task's next run"
        else:
            branch, closed = f"pm/task-{tid}-run-{rid}-left", "drop" if status == "dropped" else status
            try:
                self.branch_leftovers(branch, f"task {tid} run {rid}: changes left unstaged after `pm task {closed}`")
            except subprocess.CalledProcessError as e:
                return f"branching failed: {e.stderr.strip()}"
            did = self.decision_add(
                f"Task {tid} left unstaged changes after `pm task {closed}`: investigate",
                f"Run {rid} of task {tid} closed the task but left {n} unstaged. pm committed them on the branch "
                f"`{branch}` and cleaned the tree.\n\n" + "\n".join(f"    {l}" for l in left[:30])
                + (f"\n    … and {len(left) - 30} more" if len(left) > 30 else "")
                + f"\n\nLook: `git show {branch}`. Keep: `git merge {branch}`. Then `git branch -D {branch}`.",
                kind="once", intro="A piece of automated work finished but left changes behind that it didn't hand in. "
                "They were set aside, nothing is lost. Decide whether to keep them or throw them away.")
            note = f"left {n} unstaged, committed on branch {branch}; decision {did}: investigate"
        with self.connect(write=True) as db:
            db.execute("UPDATE run SET reason = ? WHERE id = ?", (note, rid))
        self.commit_db(f"task {tid}: {note}", running=None)
        return note

    def branch_leftovers(self, branch, message):
        """Commit the working tree's changes, the database aside, on a new branch off HEAD, then clean the tree;
        HEAD and the checkout stay."""
        index = self.git_dir / f"pm-leftovers-{os.getpid()}-{threading.get_ident()}.index"
        env = os.environ | {"GIT_INDEX_FILE": str(index)}
        git = lambda *a: subprocess.run(["git", *a], cwd=self.root, env=env, capture_output=True, text=True,
                                        check=True).stdout.strip()
        rest = ["--", ".", f":(exclude){self.db}", f":(exclude){self.images}"]
        try:
            git("read-tree", "HEAD")
            git("add", "-A", *rest)
            sha = git("commit-tree", git("write-tree"), "-p", "HEAD", "-m", message)
        finally:
            index.unlink(missing_ok=True)
        self.git("branch", branch, sha)
        self.git("restore", "-SW", *rest)
        self.git("clean", "-fdq", *rest)

    def unstaged(self):
        """`git status` lines of changes not staged (untracked included), the database aside."""
        return [l for l in self.git("status", "--porcelain").splitlines() if l[1] != " " and l[3:] != self.db
                and not l[3:].startswith(self.images + "/")]

    def task_status(self, tid):
        with self.connect() as db:
            return self.get(db, "task", tid)["status"]

    def run_log(self, tid, rid):
        """The run's log, task-<id>-run-<run>.log; task-<id>.log links to the task's latest."""
        log = self.logs / f"task-{tid}-run-{rid}.log"
        latest, tmp = self.logs / f"task-{tid}.log", self.logs / f".task-{tid}.log.tmp"
        log.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
            tmp.symlink_to(log.name)
            os.replace(tmp, latest)
        return log

    def failed(self, tid, rid, what, code=None, info=None, started=None, log=None, cause=None):
        """A failed run: stash what the worker left (the database aside), record the run with a summary of what
        happened, commit the database alone. Returns ("failed", the summary and the last lines shown)."""
        info = info or {}
        head = [what]
        if started:
            head.append(f"after {duration(seconds(started, None))}")
        if info.get("turns") is not None:
            head.append(f"{info['turns']} turns")
        if info.get("model") and "result" not in info:
            head.append("no result")
        lines = [", ".join(head)]
        if info.get("last_tool"):
            lines.append(f"last tool call: {info['last_tool']}")
        if cause is None and exit_signal(code):
            cause = ("the worker's own kill command matched its process"
                     if re.search(r"\b(pkill|killall|kill)\b", info.get("last_arg") or "")
                     else "killed from outside (out of memory, Ctrl-C, another process)")
        if cause:
            lines.append(f"likely cause: {cause}")
        if stash := self.stash_leftovers(f"pm: task {tid} run {rid} failed"):
            lines.append(stash)
        with self.connect(write=True) as db:
            t = self.get(db, "task", tid)
            work_run = self.get(db, "run", rid)["kind"] == "work"
            if t["status"] == "done" and work_run:
                db.execute("UPDATE task SET status = 'open', note = NULL, retired_at = NULL WHERE id = ?", (tid,))
                lines.append(f"task {tid} was marked done in this run; reopened, so its work isn't lost")
            elif not work_run and db.execute("SELECT 1 FROM task_try WHERE verify_run = ?", (rid,)).fetchone():
                db.execute("UPDATE task_try SET verdict = NULL, findings = NULL, verify_run = NULL, decided_at = NULL "
                           "WHERE verify_run = ?", (rid,))
                db.execute("UPDATE task SET status = 'open', phase = 'verifying', note = NULL, retired_at = NULL "
                           "WHERE id = ?", (tid,))
                db.execute("DELETE FROM task_decision WHERE task_id = ? AND decision_id IN (SELECT id FROM decision "
                           "WHERE status = 'pending' AND subject LIKE ?)", (tid, TRIES_SUBJECT.format(tid, "%")))
                lines.append(f"the verdict of this failed verify run is undone; task {tid} is verified again")
            elif t["status"] == "open" and t["phase"] == "verifying" and work_run:
                db.execute("DELETE FROM task_try WHERE task_id = ? AND verdict IS NULL", (tid,))
                db.execute("UPDATE task SET phase = CASE WHEN EXISTS (SELECT 1 FROM task_try WHERE task_id = ?) "
                           "THEN 'reworking' ELSE 'implementing' END WHERE id = ?", (tid, tid))
                lines.append(f"task {tid} was reported done in this run; that try is undone, the task runs again")
        if log:
            lines.append(f"log: {log}")
        summary = "\n".join(lines)
        self.record_run(rid, code, info, "failed", summary)
        self.commit_db(f"task {tid} failed")
        if shown := info.get("shown"):
            summary += "\nlast output:\n" + "\n".join("  " + l for l in shown)
        elif log and log.exists():
            summary += "\nlast lines of the log:\n" + "\n".join(
                "  " + l[:300] for l in log.read_text(encoding="utf-8", errors="replace").splitlines()[-15:])
        return "failed", summary

    def killed_run(self, tid, rid, code, info):
        """A run `pm kill` ended: its leftovers stashed for `pm task redo`, the task dropped, no investigation."""
        self.top.kills.discard(tid)
        stash = self.stash_leftovers(f"pm: task {tid} run {rid} killed")
        self.record_run(rid, code, info, "killed", "killed by `pm kill`" + (f"\n{stash}" if stash else ""))
        with self.connect(write=True) as db:
            db.execute("UPDATE task SET status = 'dropped', note = ?, retired_at = ? WHERE id = ?",
                       (f"killed (run {rid})", now(), tid))
        self.commit_db(f"task {tid} killed: dropped")
        return f"killed, dropped; `pm task redo {tid}` queues it again" + (f"\n{stash}" if stash else "")

    def task_stashes(self, tid):
        """[(ref, sha)] of the stashes runs of task tid left (stash_leftovers), newest first."""
        try:
            lines = self.git("stash", "list", "--format=%gd%x00%H%x00%s").splitlines()
        except subprocess.CalledProcessError:
            return []
        return [(ref, sha) for ref, sha, subject in (l.split("\0", 2) for l in lines)
                if re.search(rf"pm: task {tid} run \d+ (failed|left|killed)$", subject)]

    def drop_task_stashes(self, tid):
        """Drop task tid's stashes (its work is committed or dropped); returns their short shas."""
        dropped = []
        with STASH_LOCK:
            for ref, sha in reversed(self.task_stashes(tid)):   # oldest first: the newer refs keep their index
                with contextlib.suppress(subprocess.CalledProcessError):
                    self.git("stash", "drop", "-q", ref)
                    dropped.append(sha[:7])
        return dropped

    def earlier_failure(self, tid):
        """For the worker's prompt: the last failed run's summary, if the task's last run failed, and the stashes
        earlier runs left. Empty if neither."""
        last = (self.rows("SELECT id, result, reason FROM run WHERE task_id = ? AND result NOT IN ('running', 'limit') "
                          "ORDER BY id DESC LIMIT 1", tid) or [None])[0]
        stashes = self.task_stashes(tid)
        out = []
        if last and last["result"] == "failed":
            out += [f"# Run {last['id']} of this task failed", "",
                    *[f"    {l}" for l in (last["reason"] or "no reason recorded").splitlines()], ""]
        if stashes:
            out.append("Earlier runs of this task left work in git stashes, newest first:")
            for _, sha in stashes:
                try:
                    files = self.git("stash", "show", "--name-only", "--include-untracked", sha).split()
                except subprocess.CalledProcessError:
                    files = []
                more = f" … and {len(files) - 15} more" if len(files) > 15 else ""
                out.append(f"  {sha[:7]}: {', '.join(files[:15])}{more}")
            out += ["Before you start, look at each (`git stash show -p --include-untracked <sha>`), apply what is "
                    "still good (`git stash apply <sha>`) and fix or undo the rest. Treat what it marks as done or "
                    "checked as unchecked until your own check passes. Don't drop the stashes: pm drops them when the "
                    "task is done or dropped.", ""]
        return "\n".join(out)

    def stash_leftovers(self, message):
        """Stash the working tree's changes, the database aside, so the next `pm run` starts clean; a merge in progress
        is aborted first. Returns a line saying what was stashed and how to get it back, or None if nothing was left."""
        if self.merging():
            with contextlib.suppress(subprocess.CalledProcessError):
                self.git("merge", "--abort")
        changed = lambda: [l[3:] for l in self.git("status", "--porcelain").splitlines()
                           if l[3:] != self.db and not l[3:].startswith(self.images + "/")]
        if not (files := changed()):
            return None
        n = f"{len(files)} file{'s' if len(files) > 1 else ''}"
        try:
            with STASH_LOCK:
                self.git("stash", "push", "-q", "--include-untracked", "-m", message, "--", ".", f":(exclude){self.db}",
                         f":(exclude){self.images}")
                sha = self.git("rev-parse", "--short", "stash@{0}").strip()
                if same := self.same_stash():
                    self.git("stash", "drop", "-q", "stash@{0}")
                    sha = same
                still = changed()
        except subprocess.CalledProcessError as e:
            return f"left behind: {n}, stashing failed: {e}"
        out = (f"left behind: {n}, the same changes as stash {sha}, not stashed again" if same else
               f"left behind: {n}, stashed as {sha} ({message})") + f"; get them back with `git stash apply {sha}`"
        if still:
            paths = " ".join(shlex.quote(f) for f in still[:20]) + (" …" if len(still) > 20 else "")
            out += (f"\nStill listed as changed after the stash, so the work tree stays dirty: {paths}\n"
                    "Probably identical content that a changed .gitattributes filter (e.g. LFS) sees as changed; "
                    f"fix: `git add --renormalize -- {paths}` and commit")
        return out

    def same_stash(self):
        """The short sha of stash@{1} if pm left it for the same task as stash@{0} and it holds the same changes and
        files, else None. Untracked files count as the same only with the same content."""
        def untracked(s):
            r = subprocess.run(["git", "rev-parse", "-q", "--verify", f"{s}^3^{{tree}}"], cwd=self.root,
                               capture_output=True, text=True)
            return r.stdout.strip() if not r.returncode else None
        try:
            subjects = self.git("stash", "list", "-2", "--format=%s").splitlines()
            tasks = {m[1] if (m := re.search(r"pm: task (\d+) run \d+ ", x)) else None for x in subjects}
            if len(subjects) < 2 or len(tasks) > 1 or None in tasks:
                return None
            new, old = ([self.git("diff", "--binary", f"{s}^1", s), untracked(s)] for s in ("stash@{0}", "stash@{1}"))
        except subprocess.CalledProcessError:
            return None
        return self.git("rev-parse", "--short", "stash@{1}").strip() if new == old else None

    def planning_snapshot(self):
        """The plans: to tell whether a plan-writing task changed them."""
        return self.rows("SELECT * FROM plan ORDER BY id")

    def planning_missing(self, t, before):
        """What a done task of a planning kind failed to do, or None."""
        if t["kind"] in ("plan", "masterplan") and self.planning_snapshot() == before:
            return "added or changed no plan"
        if t["kind"] == "split" and not self.rows("SELECT 1 FROM task WHERE plan_id = ? AND kind IN ('work', 'plan')",
                                                  t["plan_id"]):
            return "left its plan without tasks"
        return None

    def commit_task(self, tid, subject, body):
        """Commit what the worker staged, with the database (in a work tree: without), as "task <id>: <subject>"; a
        merge the worker started is committed even if it changes nothing."""
        if not self.base:
            self.add_db()
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=self.root).returncode or self.merging():
            self.git("commit", "-q", "-m", f"task {tid}: {subject}", "-m", body)
            self.gc()

    def close_and_commit(self):
        closed, cleanup = self.close_milestones()
        done = [f"milestone {mid}: post-milestone cleanup queued" for mid in cleanup] + \
               [f"milestone {mid} implemented" for mid in closed]
        for line in done:
            self.say(line)
        if done:
            self.commit_db(", ".join(done))

    @contextlib.contextmanager
    def run_output(self, quiet):
        """`pm run`'s output also goes to <git dir>/pm-run.log, a new one per run (the dashboard shows it); quiet: only
        there. <git dir>/pm-run.stopping exists while it stops (`run_stopping`)."""
        with contextlib.suppress(OSError):
            (self.git_dir / "pm-run.stopping").unlink()
        out = self.out
        try:
            log = open(self.git_dir / "pm-run.log", "w", encoding="utf-8", buffering=1)
        except OSError:
            log = open(os.devnull, "w", encoding="utf-8")
        self.out, self.log_fd = Tee(None if quiet else out, log), log.fileno()
        try:
            yield
        except Exception as e:
            with contextlib.suppress(OSError):
                log.write(f"pm: {e}\n" if isinstance(e, FormatError) else traceback.format_exc())
            raise
        finally:
            self.out, self.log_fd = out, None
            with contextlib.suppress(OSError):
                log.close()
            with contextlib.suppress(OSError):
                (self.git_dir / "pm-run.stopping").unlink()

    def run_stopping(self):
        """The running `pm run` was told to stop (`pm stop`, Ctrl-C, SIGTERM)."""
        return self.run_pid() is not None and (self.git_dir / "pm-run.stopping").exists()

    def run(self, once=False, dry_run=False, quiet=False, full_quota=False):
        """Work the queue, a task per work tree at a time (the trunk is one). The first Ctrl-C (SIGINT) or a
        SIGUSR1 (`pm stop`): start nothing new, stop after the running tasks; a second Ctrl-C, SIGTERM or SIGHUP: stop
        now, the workers get SIGTERM. SIGUSR2 (`pm kill`): the tasks in <git dir>/pm-kill are killed."""
        self.full_quota = full_quota
        def say_now(msg):
            # Not through self.out: a signal handler may interrupt its write.
            for fd in ([] if quiet else [2]) + ([self.log_fd] if self.log_fd is not None else []):
                with contextlib.suppress(OSError):
                    os.write(fd, msg)

        def stop_later(sig, _):
            if sig != signal.SIGUSR2 and not dry_run:
                with contextlib.suppress(OSError):
                    (self.git_dir / "pm-run.stopping").touch()
            if sig in (signal.SIGTERM, signal.SIGHUP) or sig == signal.SIGINT and self.stopping:
                self.stopping, self.killed = True, signal.Signals(sig).name
                say_now(f"\n== stopping now ({self.killed})\n".encode())
                for pid in list(self.procs):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(pid, signal.SIGTERM)
            elif sig == signal.SIGUSR2:
                self.take_kills()
            elif not self.stopping:
                self.stopping = True
                if not self.idle:
                    say_now(b"\n== stopping after the running task(s) (Ctrl-C again: stop now)\n")
        old = {sig: signal.signal(sig, stop_later) for sig in (signal.SIGINT, signal.SIGUSR1, signal.SIGUSR2, signal.SIGTERM, signal.SIGHUP)}
        try:
            if dry_run:
                return self.work_queue(once, dry_run)
            with self.run_lock(), self.run_output(quiet):
                self.ignore_db()
                code = self.work_queue(once, dry_run)
                if code and self.stop_reason:
                    self.say(f"\n{STOPPED}{self.stop_reason}")
                return code
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)

    def wait_for_change(self, timeout=None):
        """Sleep until tasks.sql changes or timeout seconds passed; False if `pm stop` or Ctrl-C came first."""
        def key():
            with contextlib.suppress(OSError):
                st = self.db_path.stat()
                return st.st_ino, st.st_mtime_ns, st.st_size
        before, self.idle, end = key(), True, time.monotonic() + (timeout or float("inf"))
        try:
            while not self.stopping:
                time.sleep(IDLE_POLL_SECONDS)
                if key() != before or time.monotonic() > end:
                    return True
            return False
        finally:
            self.idle = False

    def wait_event(self):
        """While tasks run: until one ends, the database changes, `pm run` is to stop or RECHECK_SECONDS passed (a
        commit in the trunk changes no database)."""
        before, stopping, end = self.file_key(), self.stopping, time.monotonic() + RECHECK_SECONDS
        while time.monotonic() < end:
            try:
                self.finished.put(self.finished.get(timeout=IDLE_POLL_SECONDS))
                return
            except queue.Empty:
                pass
            if self.file_key() != before or self.stopping != stopping:
                return

    def work_queue(self, once, dry_run):
        for w in self.worker_warnings():
            self.say(w)
        if dry_run:
            if errors := self.validate():
                self.say("the database has errors:\n  " + "\n  ".join(errors))
                return 1
            q = self.queue()
            if not q:
                self.say("Queue empty.")
            elif level := self.needs_signoff(q[0][1]):
                self.say(f"task {q[0][1]} needs a sign-off ({level}); `pm run` would request it")
            else:
                verify, handoff = self.next_run(q[0][1])
                cmd, prompt = self.worker_command(q[0][1], handoff, verify)
                self.say(shlex.join(cmd) + ("" if prompt is None else f"\n\nstdin:\n{prompt}"))
            return 0
        self.finished, self.merge_errors, self.said = queue.Queue(), {}, set()
        running = {}                # work tree ("": the trunk) -> (thread, task id)
        code, last, waiting, told = 0, None, None, None
        self.git("worktree", "prune")
        self.close_stale_run()
        if bad := self.misplaced():
            if len(names := list(self.config["worktrees"])) == 1 and all(why == "needs a work tree" for _, why in bad):
                with self.connect(write=True) as db:
                    db.executemany("UPDATE task SET worktree = ? WHERE id = ?", [(names[0], t) for t, _ in bad])
                self.commit_db(f"open tasks: work tree {names[0]}")
                self.say(f"Open tasks without a work tree go to work tree {names[0]}, the only one: "
                         + ", ".join(str(t) for t, _ in bad))
            else:
                self.say("Open tasks that can't run: give each a work tree of [worktrees] in "
                         f"{CONFIG_FILE} (`pm task set <id> --worktree <name>`):\n"
                         + "\n".join(f"  task {t}: {why}" for t, why in bad))
                return self.stop_for("open tasks can't run (see above); give each a work tree, then `pm run`")
        while True:
            while not self.finished.empty():
                tree, tid, result, message = self.finished.get()
                running.pop(tree)[0].join()
                last = result
                code = self.finished_task(tree, tid, result, message) or code
                if not code and not self.full_quota:
                    code = self.quota_stop(tid)
            if self.killed:
                if running:
                    self.wait_event()
                    continue
                self.say("\nStopped. `pm run` continues with the same task(s).")
                return 130
            self.revert_idle(running)
            if "" not in running:
                self.merge_worktrees()
                self.close_and_commit()
                self.push()
            if not code and (errors := self.validate()):
                self.say("the database has errors:\n  " + "\n  ".join(errors))
                code = self.stop_for("the database has errors (see above); fix them, then `pm run`")
            if once and last is not None and not running:
                return code or int(last == "failed")
            if code or self.stopping:
                if running:
                    if code and self.stop_reason and not told:
                        told = self.stop_reason
                        self.say(f"Stopping once the running task(s) finish: {told.splitlines()[0]}")
                    self.wait_event()
                    continue
                if not code:
                    self.say("Stopped as asked; `pm run` continues with the queue.")
                return code
            code = self.start_tasks(running, once)
            if not code and not running and self.broken_trees:
                code = self.stop_for("\n".join(f"preparing work tree {t} failed: {e}" for t, e in self.broken_trees.items())
                                     + "\nFix it, then `pm run`.")
            if code or running:
                waiting = None
                if running:
                    self.wait_event()
                continue
            q = self.queue()
            if not q:
                if not self.rows("SELECT 1 FROM milestone WHERE status = 'open'"):
                    held = [r["id"] for r in self.rows("SELECT id FROM milestone WHERE status = 'on-hold' ORDER BY id")]
                    msg = "No open milestone (`pm milestone add` starts one)." + (
                        f" On hold: milestone(s) {', '.join(map(str, held))} (`pm milestone resume <id>`)." if held else "")
                else:
                    n = len(self.pending())
                    msg = f"Queue empty; {n} pending decision(s)." + (" Answer them with `pm decide`." if n else "")
            else:
                msg = f"{len(q)} task(s) queued, none can start (see above)."
            if once:
                self.say(msg)
                return 0
            if msg != waiting:
                self.say(msg + " Waiting for tasks (Ctrl-C or `pm stop` ends it).")
                waiting = msg
            due = self.next_push - time.monotonic() if self.config["push_minutes"] and self.unpushed() else None
            if not self.wait_for_change(timeout=min((t for t in (30 if q else None, due) if t is not None), default=None)):
                self.say("Stopped as asked.")
                return 0

    def upstream(self):
        """The trunk's branch's upstream as (remote, ref), or None (detached HEAD, no upstream)."""
        try:
            branch = self.git("symbolic-ref", "--short", "-q", "HEAD").strip()
            return self.git("config", f"branch.{branch}.remote").strip(), self.git("config", f"branch.{branch}.merge").strip()
        except subprocess.CalledProcessError:
            return None

    def unpushed(self):
        """The trunk has commits its upstream doesn't."""
        try:
            return self.upstream() is not None and self.git("rev-list", "--count", "@{u}..HEAD").strip() != "0"
        except subprocess.CalledProcessError:
            return False

    def push(self):
        """`git push` of the trunk's branch to its upstream, at most every push_minutes (0: never), never forced; a
        failure is said and retried next time."""
        if not (every := self.config["push_minutes"]) or time.monotonic() < self.next_push or not self.unpushed():
            return
        self.next_push = time.monotonic() + every * 60
        remote, ref = self.upstream()
        env = os.environ | {"GIT_TERMINAL_PROMPT": "0"}
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
        try:
            subprocess.run(["git", "push", "-q", remote, f"HEAD:{ref}"], cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, check=True, timeout=300)
            self.say(f"pushed to {remote}")
        except subprocess.CalledProcessError as e:
            self.say(f"git push to {remote} failed, retrying in {every} min: {e.stderr.strip()}")
        except subprocess.TimeoutExpired:
            self.say(f"git push to {remote} timed out, retrying in {every} min")

    def start_tasks(self, running, once):
        """Start the first queued task of the trunk and of each work tree that runs nothing, within the lowest milestone
        queue index in the queue, up to max_parallel (once: one task); none while a worker waits for the usage limit.
        A task waits while a planning task above it is queued (planning_holds). A work tree with an open merge task runs
        only that; the trunk's tasks wait while it has changes. A work tree that can't be prepared is skipped for the
        rest of the run (broken_trees); the others go on. Returns 1 if `pm run` has to stop, else 0."""
        if (until := self.limit_until) and datetime.datetime.now(until.tzinfo) < until:
            return 0
        q = self.queue()
        limit = 1 if once else self.config["max_parallel"]
        seen, holds = set(), self.planning_holds(q)
        trunk_dirty = "" not in running and self.dirty()   # planning tasks run in the trunk
        for tid, dropped in self.stuck().items():
            self.say_once(f"task {tid} waits for dropped or archived task(s) {', '.join(map(str, dropped))}: `pm task redo <id>`, "
                          f"`pm task requires {tid} --remove <id>` or `pm task drop {tid}`")
        focus = {r["id"] for r in self.rows("SELECT id FROM task WHERE status = 'open' AND phase <> 'implementing' "
                                            "AND worktree IS NOT NULL")} & {r[1] for r in q}
        base = q[0][4] if q else 0
        for _, tid, _, kind, index, tree in [r for r in q if r[1] in focus] + [r for r in q if r[1] not in focus]:
            if len(running) >= limit:
                break
            if index != base and tid not in focus:
                continue
            tree = tree or ""
            if tree in seen:
                continue
            if tid in holds:
                self.say_once(f"task {tid} waits for task {holds[tid]}, which plans above it and may rewrite it"
                              + (", and which waits for the trunk's uncommitted changes" if trunk_dirty else ""))
                continue
            if unmerged := self.unmerged_prerequisites(tid, tree):
                self.say_once(f"task {tid} waits until the work of task(s) {', '.join(map(str, unmerged))} is merged "
                              "into the trunk")
                continue
            seen.add(tree)
            if tree in running or tree in self.broken_trees:
                continue
            if tree and tree not in self.config["worktrees"] or not tree and kind not in (*TRUNK_KINDS, "investigate"):
                self.say_once(f"task {tid} can't run: " + (f"work tree {tree!r} isn't in [worktrees]" if tree else
                              "it needs a work tree") + f"; `pm task set {tid} --worktree <name>`")
                continue
            if tree and kind != "merge" and (mid := self.merge_task(tree)):
                self.say_once(f"[{tree}] task {mid} merges the trunk first")
                continue
            if level := self.needs_signoff(tid):
                did = self.request_signoff(tid)
                self.say(f"task {tid} waits for sign-off: decision {did} ({level})")
                self.commit_db(f"sign-off requested: decision {did}")
                continue
            if not tree:
                if trunk_dirty:
                    waiting = [t for t, p in holds.items() if p == tid]
                    self.say_once(self.dirty_message() + f"\nUntil then the trunk's next task, {tid}, can't start"
                                  + (f", nor the {len(waiting)} task(s) it may rewrite: {', '.join(map(str, waiting[:10]))}"
                                     + (" …" if len(waiting) > 10 else "") if waiting else "") + ".")
                    continue
                if not self.commit_db("uncommitted changes"):
                    return self.stop_for(f"committing {self.db} in the trunk failed (see above)")
                project = self
            else:
                try:
                    project = self.child(tree, self.worktree_ensure(tree))
                    if kind != "merge" and tid not in focus and not self.update_worktree(project, tid):
                        continue
                except (subprocess.CalledProcessError, FormatError) as e:
                    self.broken_trees[tree] = str(e).strip()
                    self.say(f"[{tree}] preparing the work tree failed: {e}".rstrip()
                             + f"\nIts tasks wait for the next `pm run`; the other work trees go on.")
                    continue
            self.said.clear()
            thread = threading.Thread(target=self.run_task, args=(project, tree, tid), name=f"task {tid}", daemon=True)
            running[tree] = thread, tid
            thread.start()
        return 0

    def unmerged_prerequisites(self, tid, tree):
        """Task tid's done prerequisite tasks of other work trees whose commit isn't in the trunk yet."""
        out = []
        for r in self.rows("SELECT q.id, q.worktree FROM task_prerequisite_tasks r JOIN task q ON q.id = r.prerequisite_id "
                           "WHERE r.task_id = ? AND q.status = 'done' AND q.worktree IS NOT NULL AND q.worktree <> ? "
                           "ORDER BY q.id", tid, tree):
            if r["id"] in self.merged:
                continue
            log = subprocess.run(["git", "log", "-1", "--format=%H", f"--grep=^task {r['id']}: ",
                                  f"refs/heads/{WORKTREE_BRANCH}{r['worktree']}", "--not", "HEAD"],
                                 cwd=self.root, capture_output=True, text=True)
            if log.returncode or not log.stdout.strip():
                self.merged.add(r["id"])
            else:
                out.append(r["id"])
        return out

    def planning_holds(self, q):
        """{task id: planning task id} for the queued tasks (q) that a queued masterplan, split or revise task of their
        plan or a plan above it may rewrite; merge and investigate tasks aside. Within one plan a planning task waits
        only for one before it in `order` (split after the others, then older first), so two never hold each other."""
        queued = {r[1] for r in q}
        with self.connect() as db:
            rows = [r for r in db.execute("SELECT t.id, t.plan_id, t.kind, p.milestone_id FROM task t "
                                          "JOIN plan p ON p.id = t.plan_id WHERE t.status = 'open'") if r[0] in queued]
            planners, order = {}, {}
            for tid, pid, kind, _ in rows:
                if kind in REPLANNING_KINDS:
                    planners.setdefault(pid, []).append(tid)
                    order[tid] = (kind == "split", tid)
            if not planners:
                return {}
            parent = {c: p for mid in {r[3] for r in rows} for p, cs in self.plan_children(db, mid).items() for c in cs}
        holds = {}
        for tid, pid, kind, _ in rows:
            seen = set()
            while kind not in ("merge", "investigate") and pid is not None and pid not in seen:
                seen.add(pid)
                if b := [x for x in planners.get(pid, ()) if x != tid and (tid not in order or len(seen) > 1
                                                                            or order[x] < order[tid])]:
                    holds[tid] = min(b, key=order.get)
                    break
                pid = parent.get(pid)
        return holds

    def quota_stop(self, tid):
        """After task tid: stop if its log says the weekly usage reached stop_at_weekly_usage. Returns 1 then, else 0."""
        if not (limit := self.config["stop_at_weekly_usage"]) or (u := weekly_usage(self.logs / f"task-{tid}.log")) is None:
            return 0
        if u * 100 < limit:
            return 0
        return self.stop_for(f"weekly usage is at {u * 100:.0f}% (stop_at_weekly_usage = {limit}). "
                             "Run in the dashboard or `pm run --full-quota` uses up the rest.")

    def stop_for(self, reason):
        """`pm run` stops: the first reason is kept (stop_reason). Returns 1, the exit code."""
        self.stop_reason = self.stop_reason or reason
        return 1

    def say_once(self, msg):
        """Say it unless said since a task last started."""
        if msg not in self.said:
            self.said.add(msg)
            self.say(msg)

    def run_task(self, project, tree, tid):
        """A task's thread: the worker, then its result to `pm run` (self.finished)."""
        try:
            result, message = project.work(tid)
        except FormatError as e:
            result, message = "error", str(e)
        except Exception:  # noqa: BLE001 — reported, then `pm run` stops
            result, message = "error", traceback.format_exc().rstrip()
        self.finished.put((tree, tid, result, message))

    def finished_task(self, tree, tid, result, message):
        """After a task's thread: a failure handled. Returns 1 if `pm run` has to stop."""
        at = f"[{tree}] " if tree else ""
        if result == "error":
            self.say(f"\n{at}task {tid} failed: {message}\nStopping: this may hit every task.")
            return self.stop_for(f"{at}task {tid} failed with an error that may hit every task (see above): "
                                 f"{message.strip().splitlines()[-1] if message.strip() else 'no message'}")
        if result == "interrupted":
            self.say(f"\n{at}task {tid}: {message.splitlines()[0]}")
        elif result == "killed":
            self.say(f"\n{at}task {tid} {message}")
        elif result == "failed":
            self.say(f"\n{at}task {tid} failed: {message}")
            with self.connect() as db:
                n = self.try_number(db, tid)
                last = db.execute("SELECT kind FROM run WHERE task_id = ? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                failed = db.execute("SELECT count(*) FROM run WHERE task_id = ? AND kind = 'verify' AND try = ? "
                                    "AND result = 'failed'", (tid, n)).fetchone()[0]
            if last and last[0] == "verify" and failed % 2:
                self.say(f"{at}task {tid}'s verify run failed; it runs once more before an investigation")
            elif self.task_kind(tid) == "exec":
                self.task_set(tid, status="dropped", note="failed: " + message.splitlines()[0][:200], dependents="keep")
                self.drop_task_stashes(tid)
                self.commit_db(f"task {tid} failed: dropped")
                self.say(f"task {tid} has no plan to investigate in: dropped")
            elif self.task_kind(tid) == "investigate":
                return self.stop_for(f"{at}task {tid} investigated a failure and failed itself; pm doesn't investigate "
                                     "an investigation (see above)")
            elif not (iid := self.investigate(tid, message)):
                return self.stop_for(f"{at}task {tid} failed again after {MAX_INVESTIGATIONS} investigations (see above)")
            else:
                self.say(f"{at}task {iid} investigates it first")
        else:
            self.say(f"\n{at}task {tid}: {result} ({message})")
        return 0

    def task_kind(self, tid):
        with self.connect() as db:
            return self.get(db, "task", tid)["kind"]

    def investigate(self, tid, summary):
        """Queue the investigation of failed task tid: in its plan, a prerequisite of it, so it and the fixes it adds
        (prerequisites too) run before task tid again. Returns its id; None after MAX_INVESTIGATIONS of the task, so it can't loop."""
        with self.connect(write=True) as db:
            t = self.get(db, "task", tid)
            p = self.get(db, "plan", t["plan_id"])
            prio = t["priority"] if t["priority"] is not None else p["priority"] or 0
            earlier = db.execute("SELECT id, status, note FROM task WHERE kind = 'investigate' AND subject LIKE ? "
                                 "ORDER BY id", (INVESTIGATE_SUBJECT.format(f"task {tid}: ") + "%",)).fetchall()
            if len(earlier) >= MAX_INVESTIGATIONS:
                return None
            body = self.prompt("investigate_prompt", task=ref("task", tid, t["subject"], True), task_id=tid,
                               plan_id=t["plan_id"], fix_priority=prio + 1)
            body += "\n\n# The failure\n\n" + "\n".join(f"    {l}" for l in summary.splitlines())
            if earlier:
                body += "\n\n# Earlier investigations of this task\n\n" + "\n".join(
                    f"- task {r['id']} ({r['status']}): {r['note'] or 'no note'}" for r in earlier)
            iid = db.execute("INSERT INTO task (plan_id, subject, kind, priority, body, created_by_task, worktree) "
                             "VALUES (?, ?, 'investigate', ?, ?, ?, ?)",
                             (t["plan_id"], INVESTIGATE_SUBJECT.format(ref("task", tid, t["subject"])), prio + 2, body,
                              creator(), t["worktree"])).lastrowid
            self.link_prerequisite(db, tid, iid)
        self.commit_db(f"task {tid} failed: task {iid} investigates")
        return iid

    def stop(self):
        """Ask the running `pm run` to stop after its current task."""
        pid = self.run_pid()
        try:
            os.kill(pid, signal.SIGUSR1)
        except (TypeError, ProcessLookupError):
            raise FormatError("no `pm run` is working this repository") from None
        rs = [str(r["task_id"]) for r in self.rows("SELECT task_id FROM run WHERE result = 'running' ORDER BY id")]
        self.say(f"`pm run` (pid {pid}) stops " + (f"after task(s) {', '.join(rs)}" if rs else "before its next task"))

    def kill(self, tid):
        """Have the running `pm run` kill task tid's worker: the run is recorded as killed, the task dropped, what it
        left stashed for `pm task redo`; no investigation."""
        human_only("kill a task")
        if not self.rows("SELECT 1 FROM run WHERE result = 'running' AND task_id = ?", tid):
            raise FormatError(f"task {tid} isn't running")
        pid = self.run_pid()
        with open(self.git_dir / "pm-kill", "a", encoding="utf-8") as f:
            f.write(f"{tid}\n")
        try:
            os.kill(pid, signal.SIGUSR2)
        except (TypeError, ProcessLookupError):
            raise FormatError("no `pm run` is working this repository") from None
        self.say(f"`pm run` (pid {pid}) kills task {tid}")

    def take_kills(self):
        """SIGUSR2 in `pm run`: the task ids `pm kill` wrote; their workers get SIGTERM."""
        path = self.git_dir / "pm-kill"
        try:
            ids = {int(l) for l in path.read_text(encoding="utf-8").split() if l.isdigit()}
            path.unlink()
        except OSError:
            return
        self.kills |= ids
        for tid in ids:
            if (pid := self.task_procs.get(tid)) is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, signal.SIGTERM)

    def task_redo(self, tid):
        """A new open task like dropped task tid (plan, subject, body, kind, priority, web, model, work tree), with the
        stashes its runs left and its prerequisite links, both ways. Returns its id."""
        human_only("redo a task")
        with self.connect(write=True) as db:
            t = self.get(db, "task", tid)
            if t["status"] != "dropped":
                raise FormatError(f"task {tid} is {t['status']}; only a dropped task is redone")
            if t["kind"] != "exec":
                self.check_plan_open(db, t["plan_id"])
            if t["worktree"] is not None:
                self.check_worktree(t["worktree"])
            new = db.execute("INSERT INTO task (plan_id, subject, kind, priority, body, created_by_task, web, model, "
                             "worktree) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (t["plan_id"], t["subject"], t["kind"], t["priority"], t["body"], creator(), t["web"],
                              t["model"], t["worktree"])).lastrowid
            self.move_prerequisites(db, tid, new)
        with STASH_LOCK:
            for _, sha in reversed(self.task_stashes(tid)):   # a stash's message is its commit's: a copy, renamed
                with contextlib.suppress(subprocess.CalledProcessError):
                    msg = re.sub(r"pm: task \d+ ", f"pm: task {new} ", self.git("log", "-1", "--format=%s", sha).strip())
                    parents = self.git("rev-list", "--parents", "-n1", sha).split()[1:]
                    copy = self.git("commit-tree", f"{sha}^{{tree}}", *[x for p in parents for x in ("-p", p)],
                                    "-m", msg).strip()
                    self.git("stash", "store", "-m", msg, copy)
                    self.git("stash", "drop", "-q", next(r for r, s in self.task_stashes(tid) if s == sha))
        return new

    def dirty_message(self):
        files = [l for l in self.git("status", "--porcelain").splitlines() if l[3:] != self.db]
        out = [f"The working tree has {len(files)} uncommitted change(s); commit or stash them first:"]
        out += ["  " + l for l in files[:10]] + ([f"  … and {len(files) - 10} more"] if len(files) > 10 else [])
        last = (self.rows("SELECT * FROM run WHERE ended_at IS NOT NULL ORDER BY id DESC LIMIT 1") or [None])[0]
        if last and last["result"] == "failed":
            out.append(f"The last run, {last['id']} of task {last['task_id']}, failed; they may be its leftovers.")
        out += ["  keep them aside:  git stash push --include-untracked", "  drop them:        git restore -SW . && git clean -fd"]
        return "\n".join(out)

    # --- status ------------------------------------------------------------------------------

    def status(self):
        for r in self.rows("SELECT * FROM run WHERE result = 'running'"):
            gone = "" if self.run_pid() else "; its `pm run` is gone, the next one closes it (done if its task was closed and committed, else failed)"
            where = f" in work tree {r['worktree']}" if r["worktree"] else ""
            what = f", verify run, try {r['try']}" if r["kind"] == "verify" else f", try {r['try']}" if r["try"] else ""
            self.say(f"Running: task {r['task_id']}{where} (run {r['id']}{what}, pid {r['pid']}) since {stamp(r['started_at'])}, "
                     f"{duration(seconds(r['started_at'], None))}{gone}")
        if (c := self.run_crash()) and not self.run_pid():
            self.say(f"`pm run` (pid {c['pid']}) {'stopped' if c['stopped'] else 'crashed'} at {stamp(c['at'])}: {c['error']}")
        for m in self.rows(
                "SELECT m.id, m.subject, m.status, m.created_at, m.queue_index, "
                "(SELECT count(*) FROM plan p WHERE p.milestone_id = m.id AND p.archived_by_decision IS NULL) AS plans, "
                "(SELECT count(*) FROM task t JOIN plan p ON p.id = t.plan_id WHERE p.milestone_id = m.id "
                "AND t.status <> 'archived' AND p.archived_by_decision IS NULL) AS tasks, "
                "(SELECT count(*) FROM task t JOIN plan p ON p.id = t.plan_id WHERE p.milestone_id = m.id "
                "AND t.status NOT IN ('open', 'archived') AND p.archived_by_decision IS NULL) AS closed, "
                "(SELECT count(*) FROM run r JOIN task t ON t.id = r.task_id JOIN plan p ON p.id = t.plan_id "
                "WHERE p.milestone_id = m.id) AS runs, "
                "(SELECT count(*) FROM run r JOIN task t ON t.id = r.task_id JOIN plan p ON p.id = t.plan_id "
                "WHERE p.milestone_id = m.id AND r.result = 'failed') AS failed, "
                "(SELECT total(r.cost_usd) FROM run r JOIN task t ON t.id = r.task_id JOIN plan p ON p.id = t.plan_id "
                "WHERE p.milestone_id = m.id) AS cost "
                "FROM milestone m WHERE m.status <> 'implemented' ORDER BY m.queue_index, m.id"):
            held = ", on hold" if m["status"] == "on-hold" else ""
            self.say(f"Milestone {m['id']}: {m['subject']} (queue index {m['queue_index']}, created {stamp(m['created_at'])}{held}): {m['plans']} plan(s), "
                     f"{m['closed']}/{m['tasks']} tasks closed, {m['runs']} run(s) ({m['failed']} failed), "
                     f"${m['cost']:.2f}")
        self.print_queue(limit=10)
        if stuck := self.stuck():
            self.say("\nWaiting for dropped or archived prerequisite tasks, for good: "
                     + ", ".join(f"task {t} ({', '.join(map(str, ps))})" for t, ps in stuck.items()))
        pending = self.pending()
        self.say(f"\nPending decisions ({len(pending)}):")
        for d in pending:
            self.say(f"  {d['id']}: {d['subject']}")

    def print_runs(self, tid=None):
        """`pm runs`: every worker run, or a task's; then the totals per task kind."""
        where, args = ("WHERE r.task_id = ?", (tid,)) if tid else ("", ())
        runs = self.rows(f"SELECT r.*, t.kind FROM run r JOIN task t ON t.id = r.task_id {where} ORDER BY r.id", *args)
        for r in runs:
            self.say(f"task {r['task_id']:>4}  " + self.run_line(r))
        totals = {}
        for r in runs:
            n, secs, cost = totals.get(r["kind"], (0, 0, 0.0))
            secs += seconds(r["started_at"], r["ended_at"])
            totals[r["kind"]] = (n + 1, secs, cost + (r["cost_usd"] or 0))
        if totals:
            self.say("\nPer kind: " + "; ".join(f"{k} {n} run(s), {duration(s)}, ${c:.2f}"
                                                  for k, (n, s, c) in sorted(totals.items())))
        else:
            self.say("No runs yet.")

    def print_plans(self, new=None, file=None):
        """`pm plan list`: id, priority, subject; `new` marked."""
        lines = ["  id   prio  subject"] + [f"{pid:4d}  {prio:5d}  {subject}" + ("   ← new" if pid == new else "")
                                          for prio, pid, subject in self.plans()]
        print("\n".join(lines), file=file or self.out, flush=True)

    def phases(self):
        """{task id: "verifying, try 2"} for the open tasks past their first implementing try or verifying."""
        return {r["id"]: f"{r['phase']}, try {r['n']}" for r in self.rows(
            "SELECT t.id, t.phase, 1 + (SELECT count(*) FROM task_try x WHERE x.task_id = t.id AND x.verdict = 'rejected') "
            "AS n FROM task t WHERE t.status = 'open' AND (t.phase <> 'implementing' "
            "OR EXISTS (SELECT 1 FROM task_try x WHERE x.task_id = t.id))")}

    def print_queue(self, limit=None):
        q = self.shown_queue()
        phases = self.phases()
        self.say(f"\nQueue ({len(q)}):")
        for prio, tid, subject, kind, _, tree, unmet in q[:limit]:
            subject += ("" if kind == "work" else f" ({kind})") + (f" [{tree}]" if tree else "") + (
                f" ({phases[tid]})" if tid in phases else "") + (
                f", waits for task {', '.join(map(str, unmet))}" if unmet else "")
            self.say(f"  {prio:+6d}  task {tid}: {subject}" if prio else f"          task {tid}: {subject}")
        if limit and len(q) > limit:
            self.say(f"  … {len(q) - limit} more (`pm queue`)")


def git_root():
    """PM_ROOT (a worker in a work tree: the trunk, whose database it uses), else the repository around the
    current directory."""
    if os.environ.get("PM_ROOT"):
        return os.environ["PM_ROOT"]
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def text_arg(v):
    """A text option: '-' reads stdin."""
    return sys.stdin.read() if v == "-" else v


def prio_arg(v):
    return None if v == "none" else int(v)


MODEL_HELP = "claude --model for its worker, e.g. opus for a task that needs deep reasoning; default: by kind ([models])"


WORKTREE_HELP = ("the work tree it runs in, a name of [worktrees] in the config: tasks of different work trees run in "
                 "parallel, each work tree merged into the trunk after its task")


def model_arg(v):
    v = v.strip()
    if not v:
        raise argparse.ArgumentTypeError("empty model")
    return None if v == "none" else v


TRIES_HELP = "worker per try, e.g. sonnet,opus: a ladder whose last rung repeats; default: by kind ([models])"
VERIFY_MODEL_HELP = "verifier per try, e.g. opus or sonnet,opus; default: by kind ([models])"
VERIFY_HELP = "--no-verify: no verify run (e.g. evidence is a script's exit code); --verify: verified; default: by kind"


def models_arg(v):
    """sonnet,opus as JSON ["sonnet", "opus"]; none: None."""
    if v.strip() == "none":
        return None
    xs = [x.strip() for x in v.split(",")]
    if not all(xs):
        raise argparse.ArgumentTypeError("models, comma-separated, e.g. sonnet,opus")
    return json.dumps(xs)


def print_queued(queued):
    for tid, subject in queued:
        print(f"queued task {tid}: {subject}")


def main(argv=None):
    if saved := os.environ.pop("PM_PYTHONPATH", None):     # the Nix wrapper set it aside (flake.nix)
        os.environ["PYTHONPATH"] = saved
    ap = argparse.ArgumentParser(prog="pm", description=__doc__, epilog=EPILOG,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"{WHICH_PM}, database schema {SCHEMA_VERSION}")
    ap.add_argument("--root", help="the project's git repository (default: the one around the current directory)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in [("init", f"write {CONFIG_FILE} (if missing), AGENTS.md and CLAUDE.md (if neither exists) and commit them; the first command that changes the database writes it"),
                       ("status", "open and on-hold milestones, the queue, pending decisions"), ("queue", "the whole queue"),
                       ("validate", "check the database"),
                       ("decide", "answer pending decisions in the terminal, one by one")]:
        sub.add_parser(name, help=text)
    ins = sub.add_parser("instructions", help="the reference for agents: rules, every command, topics for details")
    ins.add_argument("topic", nargs="?", choices=INSTRUCTION_TOPICS, help="one topic in detail, with examples")
    ins.add_argument("--all", action="store_true", help="the whole reference: rules, commands and every topic")
    s = sub.add_parser("show", help="a task with its plan, milestone, decisions and runs; or a decision (d32, "
                       "decision 32), plan (p3) or milestone (m1)")
    s.add_argument("ref", nargs="+", help="7 or t7: task 7; d32, decision 32; p3, plan 3; m1, milestone 1")
    rs = sub.add_parser("runs", help="worker runs (time, result, tokens, cost) and totals per task kind")
    rs.add_argument("task", type=int, nargs="?", help="only this task's runs")
    r = sub.add_parser("run", help="work the queue with the worker command (claude -p)")
    r.add_argument("--once", action="store_true", help="stop after one task")
    r.add_argument("--dry-run", action="store_true", help="print the next worker command; change nothing")
    r.add_argument("--quiet", action="store_true", help="no output but errors; it still goes to .git/pm-run.log")
    r.add_argument("--full-quota", action="store_true", help="don't stop at stop_at_weekly_usage: use up the weekly "
                   "quota (the dashboard's Run does)")
    sub.add_parser("stop", help="have the running `pm run` stop after its running task(s)")
    sub.add_parser("kill", help="have the running `pm run` kill a running task: dropped, no investigation; its "
                   "leftovers stashed for `pm task redo`").add_argument("task", type=int)

    ms = sub.add_parser("milestone", aliases=["milestones"], help="add, change, list or show milestones").add_subparsers(dest="action", required=True)
    ma = ms.add_parser("add", help="new open milestone: a goal and a list of constraints; prints its id. Without a subject: write it in your editor "
                       "(first line: subject, the rest: body); with a subject: the body is read from stdin")
    ma.add_argument("subject", nargs="?")
    ma.add_argument("--queue", type=int, default=0, help="queue index: tasks of lower ones are worked first (default 0)")
    mset = ms.add_parser("set", help="set milestone fields; a new subject or body queues the revision of the masterplan")
    mset.add_argument("milestone", type=int)
    mset.add_argument("--subject")
    mset.add_argument("--status", choices=("open", "on-hold"))
    mset.add_argument("--body", type=text_arg)
    mset.add_argument("--queue", type=int, help="queue index: tasks of lower ones are worked first")
    for name, text in [("hold", "put a milestone on hold: its plans and tasks leave the queue; a running task finishes"),
                       ("resume", "resume a milestone on hold: its tasks are queued again")]:
        ms.add_parser(name, help=text).add_argument("milestone", type=int)
    ms.add_parser("list", help="every milestone, one per line: id, queue index, status, closed/all tasks, subject")
    ms.add_parser("show", help="one milestone: body, plans with their open tasks (also `pm show m1`)").add_argument(
        "milestone", type=int)

    p = sub.add_parser("plan", aliases=["plans"], help="add, change or list plans").add_subparsers(
        dest="action", required=True)
    pa = p.add_parser("add", help="new plan; prints its id and queues the task that splits it into tasks")
    pa.add_argument("milestone", type=int)
    pa.add_argument("subject", nargs="?", help="then the body (Markdown) is read from stdin; without: editor")
    pa.add_argument("--priority", type=int)
    pa.add_argument("--intro", type=text_arg, help="required: what the plan is about, in plain English for an outsider")
    pe = p.add_parser("edit", help="change a plan that isn't done; a new subject or body queues the task that splits it "
                      "again and the revision of the plans below it")
    pe.add_argument("plan", type=int)
    pe.add_argument("--subject")
    pe.add_argument("--body", type=text_arg)
    pe.add_argument("--intro", type=text_arg, help="plain English for an outsider; queues nothing")
    pe.add_argument("--priority", type=lambda v: v if v == "none" else int(v), help="integer, or none for 0")
    p.add_parser("list", help="plans with open tasks in open milestones, one per line: priority, id, subject; by the "
                  "milestone's queue index, then highest priority first").add_argument(
        "--archived", action="store_true", help="instead: archived plans and tasks, by the sign-off that rejected them")

    t = sub.add_parser("task", help="add or change tasks").add_subparsers(dest="action", required=True)
    a = t.add_parser("add", help="new task; prints its id. `pm task add --exec [<subject>]`: an exec task, no plan")
    a.add_argument("plan", nargs="?", help="the plan's id; none with --exec")
    a.add_argument("subject", nargs="?", help="then the body (Markdown) is read from stdin; without: editor")
    a.add_argument("--exec", action="store_true", help="an executive intervention: no plan, no milestone, queued as "
                   "if at queue index 0; only the human adds one")
    a.add_argument("--priority", type=int, help="default: the plan's; for --kind plan: planning_priority")
    a.add_argument("--kind", choices=("work", "plan"), default="work", help="plan: the task writes a plan")
    a.add_argument("--web", action="store_true", help="its worker gets WebSearch and WebFetch (sign-off: web)")
    a.add_argument("--model", type=model_arg, help=MODEL_HELP)
    a.add_argument("--tries", type=models_arg, help=TRIES_HELP)
    a.add_argument("--verify-model", type=models_arg, help=VERIFY_MODEL_HELP)
    a.add_argument("--verify", action=argparse.BooleanOptionalAction, default=None, help=VERIFY_HELP)
    a.add_argument("--worktree", type=worktree_arg, help="required, but not with --exec: " + WORKTREE_HELP)
    a.add_argument("--requires", type=int, action="append", default=[], metavar="TASK",
                   help="repeat; it runs only once these tasks are done, whatever the priorities")
    for verb, text in [("done", "note: date, files or commit"), ("drop", "reason")]:
        x = t.add_parser(verb)
        x.add_argument("task", type=int)
        x.add_argument("note", help=text)
        if verb == "done":
            x.add_argument("--evidence", type=text_arg, help="required for a verified task's worker; - reads stdin: one "
                           "line per inferred acceptance criterion: the criterion, what was run, what it showed. The "
                           "task then waits for its verify run")
    x = t.add_parser("accept", help="in a verify run (or the human): the task passes; it is done and merged")
    x.add_argument("task", type=int)
    x.add_argument("note", help="one line: what was checked")
    x = t.add_parser("reject", help="in a verify run (or the human): the task fails; its worker continues with the "
                     "findings (stdin)")
    x.add_argument("task", type=int)
    x.add_argument("findings", nargs="?", default="-", type=text_arg, help="what fails and how to check it; - "
                   "(default) reads stdin")
    x.add_argument("--replaced-by", type=int, metavar="TASK", help="this open task takes over what it requires and "
                   "the tasks that require it")
    x.add_argument("--release", action="store_true", help="the open tasks that require it no longer do; without this "
                   "or --replaced-by, a task that open tasks require can't be dropped")
    tr = t.add_parser("requires", help="the task runs only once these tasks are done, whatever the priorities; "
                      "open tasks; a running one only by its own worker, whose run then ends blocked")
    tr.add_argument("task", type=int)
    tr.add_argument("prerequisites", type=int, nargs="*", metavar="TASK")
    tr.add_argument("--remove", type=int, action="append", default=[], metavar="TASK", help="repeat; no longer")
    t.add_parser("redo", help="a dropped task again: a new open task like it, with its stashed leftovers; prints "
                 "its id").add_argument("task", type=int)
    ts = t.add_parser("set", help="change an open task that isn't running: subject, body, priority, web, model, "
                      "work tree")
    ts.add_argument("task", type=int)
    ts.add_argument("--subject")
    ts.add_argument("--body", type=text_arg)
    ts.add_argument("--priority", type=prio_arg, default=argparse.SUPPRESS, help="integer, or none for the plan's")
    ts.add_argument("--web", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
                    help="its worker gets WebSearch and WebFetch (sign-off: web)")
    ts.add_argument("--model", type=model_arg, default=argparse.SUPPRESS, help=MODEL_HELP + "; none: by kind again")
    ts.add_argument("--tries", type=models_arg, default=argparse.SUPPRESS, help=TRIES_HELP + "; none: by kind again")
    ts.add_argument("--verify-model", type=models_arg, default=argparse.SUPPRESS, help=VERIFY_MODEL_HELP
                    + "; none: by kind again")
    ts.add_argument("--verify", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS, help=VERIFY_HELP)
    ts.add_argument("--worktree", type=worktree_arg, default=argparse.SUPPRESS, help=WORKTREE_HELP)
    tp = t.add_parser("priority", help="integer, or none for the plan's")
    tp.add_argument("task", type=int)
    tp.add_argument("priority", type=prio_arg)

    d = sub.add_parser("decision", aliases=["decisions"], help="ask the human; the human's answers: the project's "
                       "decision log").add_subparsers(dest="action", required=True)
    da = d.add_parser("add", help="new pending decision; prints its id")
    da.add_argument("subject", help="the question")
    da.add_argument("--intro", type=text_arg, help="required: what has to be decided, in plain English for an outsider")
    da.add_argument("--body", type=text_arg, help="context for the human")
    da.add_argument("--option", action="append", default=[], help="repeat; the recommended one first")
    da.add_argument("--once", action="store_true", help="a one-off go-ahead or check, not a lasting rule")
    dl = d.add_parser("list", help="pending decisions with their context, options and the tasks they block; "
                      "--answered: the decision log")
    dl.add_argument("--answered", action="store_true", help="the log: answered lasting decisions nothing fully "
                    "supersedes, newest first")
    dl.add_argument("--all", action="store_true", help="every decision: pending, one-off, superseded, irrelevant, "
                    "sign-offs")
    dl.add_argument("--grep", action="append", default=[], help="only decisions that mention this text (any case); "
                    "repeat: any of them")
    dsh = d.add_parser("show", help="one decision: context, options, answer, consequences, tasks, supersede links")
    dsh.add_argument("decision", type=int)
    dr = d.add_parser("record", help="a decision nobody asked, added answered; prints its id. In a worker: your own "
                      "choice, which the human can supersede")
    dr.add_argument("subject")
    dr.add_argument("--answer", type=text_arg, required=True, help="the decision")
    dr.add_argument("--intro", type=text_arg, help="required: what was decided and why, in plain English for an outsider")
    dr.add_argument("--body", type=text_arg, help="context: why, what was considered")
    dr.add_argument("--once", action="store_true", help="a one-off, not a lasting rule")
    dr.add_argument("--supersedes", type=int, action="append", default=[], help="repeat; decisions it replaces")
    dr.add_argument("--consequences", type=text_arg, help="what changed because of it")
    dn = d.add_parser("answer", help="the human's answer; its tasks become workable")
    dn.add_argument("decision", type=int)
    dn.add_argument("answer", help="an option's number, or own text")
    dn.add_argument("--once", action="store_true", help="a one-off, not a lasting rule")
    dn.add_argument("--supersedes", type=int, action="append", default=[], help="repeat; decisions it replaces")
    dsu = d.add_parser("supersede", help="decision NEW's answer replaces OLD's")
    dsu.add_argument("new", type=int)
    dsu.add_argument("old", type=int)
    dsu.add_argument("--note", default="", help="replaces only part of it, e.g. \"scope only\"")
    dc = d.add_parser("consequences", help="append what changed because of an answered decision")
    dc.add_argument("decision", type=int)
    dc.add_argument("text", type=text_arg, help="fields, files, rules; what no longer holds; - reads stdin")
    dk = d.add_parser("kind", help="rule: a lasting decision, in the log; once: a one-off go-ahead or check")
    dk.add_argument("decision", type=int)
    dk.add_argument("kind", choices=("rule", "once"))
    dap = d.add_parser("approve", help="approve a sign-off")
    dap.add_argument("decision", type=int)
    dap.add_argument("--edit", action="store_true", help="plan or masterplan sign-off: edit the plan's body in the "
                     "editor first, and approve the edited version")
    dre = d.add_parser("return", help="return a plan or masterplan sign-off with feedback: a revise task changes the "
                       "plan, then pm asks for the sign-off again")
    dre.add_argument("decision", type=int)
    dre.add_argument("feedback", nargs="?", type=text_arg, help="what to change (Markdown); - reads stdin; "
                     "without: editor")
    drj = d.add_parser("reject", help="reject a sign-off: archive what it would approve (kept, hidden): a plan with the "
                       "plans below it and their open tasks (a masterplan: its milestone goes on hold), or its tasks")
    drj.add_argument("decision", type=int)
    drj.add_argument("reason", nargs="?", help="optional: why")
    drj.add_argument("--task", type=int, help="task-queue sign-off: archive only this task of it")
    di = d.add_parser("irrelevant", help="close without answer; drops the open tasks it blocks")
    di.add_argument("decision", type=int)
    di.add_argument("reason")
    su = sub.add_parser("summary", aliases=["summaries"], help="executive summaries of the project").add_subparsers(
        dest="action", required=True)
    su.add_parser("request", help=f"queue an exec task that writes one (priority {SUMMARY_PRIORITY}), unless one is open; prints its id")
    su.add_parser("add", help="in an exec task's worker: store the summary (Markdown, stdin); prints its id")
    su.add_parser("show", help="the newest summary, or one (also `pm show s2`)").add_argument("summary", type=int, nargs="?")
    su.add_parser("list", help="every summary, newest first: id, date, commit, first line")
    rp = sub.add_parser("report", aliases=["reports"], help="resource use reports: where time, tokens and cost went"
                        ).add_subparsers(dest="action", required=True)
    rp.add_parser("request", help=f"queue an exec task that writes one (priority {SUMMARY_PRIORITY}), unless one is open; prints its id")
    rp.add_parser("tasks", help="for its worker: every done task with kind, commits, subject, note")
    rp.add_parser("add", help='in an exec task\'s worker: store the report (JSON, stdin: {"categories": [{"name", '
                  '"criteria", "tasks": [ids]}]}, every done task in exactly one); prints its id')
    rp.add_parser("ask", help=f"queue an exec task (priority {SUMMARY_PRIORITY}) that answers a question in one "
                  "plain paragraph; prints the custom report's id").add_argument("question")
    rp.add_parser("answer", help="in that task's worker: store the answer (Markdown, stdin); also `pm show c2`")
    rp.add_parser("show", help="the newest report, or one (also `pm show r2`)").add_argument("report", type=int, nargs="?")
    rp.add_parser("list", help="resource use (r2) and custom (c2) reports, newest first")
    rt = rp.add_parser("tries", help="verified tasks: how many tries they needed, per model combination (worker/"
                       "verifier), with tasks and cost per bucket; no Claude call")
    rt.add_argument("--since", help="only tasks first reported done on or after this date, e.g. 2026-11-01")
    rt.add_argument("--plan", type=int)
    rt.add_argument("--milestone", type=int)
    im = sub.add_parser("image", aliases=["images"], help=f"images for Markdown, in {IMAGES_DIR}/ next to the database"
                        ).add_subparsers(dest="action", required=True)
    im.add_parser("add", help=f"store an image (PNG, JPEG, GIF, WebP; at most {MAX_IMAGE_MB} MB; - reads stdin) and "
                  "commit it; prints the Markdown that shows it").add_argument("file")
    tpd = sub.add_parser("task-pending-decision", help="the task waits until the decision is answered")
    tpd.add_argument("task", type=int)
    tpd.add_argument("decision", type=int)

    args = ap.parse_args(argv)
    if args.cmd == "instructions":
        names = (["index", *INSTRUCTION_TOPICS] if args.all else [args.topic or "index"])
        print("\n".join((INSTRUCTIONS / f"{n}.md").read_text(encoding="utf-8") for n in names), end="")
        if "queue" in names:
            root = args.root or git_root()
            try:
                pm = Project(root, load_config(root)) if root else Project(".")
            except FormatError:
                pm = Project(".")
            if texts := pm.priority_prompts():
                print("\n## Priorities (project-manager.toml)\n\n" + "\n\n".join(texts))
        return 0
    root = args.root or git_root()
    if root is None:
        print("pm: not inside a git repository (or pass --root)")
        return 2
    try:
        if args.cmd == "init":
            init(root)
            return 0
        pm = Project(root, load_config(root))
        if args.cmd == "validate":
            errors = pm.validate()
            print("\n".join(errors) if errors else f"{pm.db} is valid")
            for w in pm.model_warnings():
                print(f"warning: {w}")
            return 1 if errors else 0
        if args.cmd != "run" and (errors := pm.validate()):
            print("the database has errors (`pm validate`):\n  " + "\n  ".join(errors))
            return 1
        msg = None
        if args.cmd == "status":
            pm.status()
        elif args.cmd == "queue":
            pm.print_queue()
        elif args.cmd == "show":
            print(pm.show_ref(args.ref), end="")
        elif args.cmd == "runs":
            pm.print_runs(args.task)
        elif args.cmd == "decide":
            msg = pm.decide() and "decisions answered"
        elif args.cmd == "run":
            return pm.run(once=args.once, dry_run=args.dry_run, quiet=args.quiet, full_quota=args.full_quota)
        elif args.cmd == "stop":
            pm.stop()
        elif args.cmd in ("image", "images"):
            data = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            print(f"![]({pm.image_add(data)})")
        elif args.cmd == "kill":
            pm.kill(args.task)
        elif args.cmd in ("milestone", "milestones"):
            if args.action == "list":
                print(pm.milestones(), end="")
            elif args.action == "show":
                print(pm.milestone_show(args.milestone), end="")
            elif args.action == "add":
                if not (entry := pm.subject_and_body("milestone", args.subject)):
                    print("pm: aborted, no milestone added")
                    return 1
                mid = pm.milestone_add(*entry, args.queue)
                print(mid)
                msg = f"milestone {mid} added: {entry[0]}"
            elif args.action in ("hold", "resume"):
                pm.milestone_hold(args.milestone, args.action == "hold")
                msg = f"milestone {args.milestone} " + ("on hold" if args.action == "hold" else "resumed")
            else:
                print_queued(pm.milestone_set(args.milestone, subject=args.subject, status=args.status,
                                              body=args.body, queue_index=args.queue))
                msg = f"milestone {args.milestone} changed"
        elif args.cmd in ("plan", "plans"):
            if args.action == "list" and args.archived:
                print(pm.archived(), end="")
            elif args.action == "list":
                pm.print_plans()
            elif args.action == "add":
                pm.require("milestone", args.milestone)
                need_intro(args.intro, "a plan")
                if not (entry := pm.subject_and_body("plan", args.subject)):
                    print("pm: aborted, no plan added")
                    return 1
                pid = pm.plan_add(args.milestone, *entry, args.priority, args.intro)
                print(pid)
                pm.print_plans(new=pid, file=sys.stderr)
                print(f"Compare plan {pid} with these plans. If it must clearly run before or after one of them, "
                      f"change its priority: pm plan edit {pid} --priority N", file=sys.stderr)
                msg = f"plan {pid} added: {entry[0]}"
            else:
                print_queued(pm.plan_edit(args.plan, args.subject, args.body, args.priority, args.intro))
                msg = f"plan {args.plan} changed"
        elif args.cmd == "task":
            if args.action == "add":
                if args.exec:
                    if args.subject is not None or args.kind != "work":
                        raise FormatError("an exec task has no plan or other kind: pm task add --exec \"<subject>\"")
                    plan, subject, kind = None, args.plan, "exec"
                else:
                    if args.plan is None or not args.plan.isdigit():
                        raise FormatError("the plan's id is missing (an exec task: --exec)")
                    plan, subject, kind = int(args.plan), args.subject, args.kind
                    pm.require("plan", plan)
                    pm.check_worktree(args.worktree)
                if not (entry := pm.subject_and_body("task", subject)):
                    print("pm: aborted, no task added")
                    return 1
                tid = pm.task_add(plan, *entry, args.priority, kind, args.web, args.model, args.worktree, args.requires,
                                  args.tries, args.verify_model, None if args.verify is None else int(args.verify))
                print(tid)
                msg = f"task {tid} added: {entry[0]}"
            elif args.action == "redo":
                tid = pm.task_redo(args.task)
                print(tid)
                msg = f"task {tid}: task {args.task} again"
            elif args.action == "done":
                phase = pm.task_done(args.task, args.note, args.evidence)
                msg = f"task {args.task} done" if phase == "done" else f"task {args.task} reported done, to verify"
            elif args.action in ("accept", "reject"):
                msg = pm.task_verdict(args.task, args.action == "accept",
                                      args.note if args.action == "accept" else args.findings)
            elif args.action in ("done", "drop"):
                new, release = getattr(args, "replaced_by", None), getattr(args, "release", False)
                pm.task_set(args.task, status="done" if args.action == "done" else "dropped", note=args.note,
                            **({"replaced_by": new} if new is not None else {}), **({"release": True} if release else {}))
                msg = f"task {args.task} {args.action}" + (f", replaced by task {new}" if new is not None else "") \
                    + (", its dependents released" if release else "")
            elif args.action == "requires":
                if not args.prerequisites and not args.remove:
                    raise FormatError("name the tasks it requires, or --remove <task>")
                pm.task_requires(args.task, args.prerequisites, args.remove)
                msg = "; ".join([*([f"task {args.task} requires {', '.join(map(str, args.prerequisites))}"] if args.prerequisites else []),
                                 *([f"task {args.task} no longer requires {', '.join(map(str, args.remove))}"] if args.remove else [])])
            elif args.action == "set":
                fields = {k: v.strip() for k in ("subject", "body") if (v := getattr(args, k)) is not None}
                if "priority" in args:
                    fields["priority"] = args.priority
                if "web" in args:
                    fields["web"] = int(args.web)
                if "model" in args:
                    fields["model"] = args.model
                for k in ("tries", "verify_model"):
                    if k in args:
                        fields[k] = args.__dict__[k]
                if "verify" in args:
                    fields["verify"] = int(args.verify)
                if "worktree" in args:
                    fields["worktree"] = args.worktree
                if not fields:
                    raise FormatError("nothing to change: --subject, --body, --priority, --web, --model, --tries, "
                                      "--verify-model, --verify or --worktree")
                if fields.get("subject") == "":
                    raise FormatError("the subject can't be empty")
                pm.task_set(args.task, **fields)
                msg = f"task {args.task} changed"
            else:
                pm.task_set(args.task, priority=args.priority)
                msg = f"task {args.task} priority"
        elif args.cmd in ("decision", "decisions"):
            if args.action == "list":
                print(pm.decisions(args.answered, args.all, args.grep), end="")
            elif args.action == "show":
                print(pm.decision_show(args.decision), end="")
            elif args.action == "answer":
                said = pm.answer(args.decision, args.answer, "once" if args.once else None, args.supersedes)
                msg = f"decision {args.decision} answered: {said}"
            elif args.action == "record":
                did = pm.record(args.subject, args.answer, args.body, "once" if args.once else "rule", args.supersedes,
                                args.consequences, args.intro)
                print(did)
                msg = f"decision {did} recorded: {args.subject}"
            elif args.action == "supersede":
                pm.supersede(args.new, args.old, args.note)
                msg = f"decision {args.new} supersedes decision {args.old}" + (f" ({args.note})" if args.note else "")
            elif args.action == "consequences":
                pm.consequences(args.decision, args.text)
                msg = f"decision {args.decision}: consequences"
            elif args.action == "kind":
                pm.set_kind(args.decision, args.kind)
                msg = f"decision {args.decision}: kind {args.kind}"
            elif args.action == "approve":
                body = None
                if args.edit:
                    with pm.connect() as db:
                        pid = pm.signoff_plan(db, args.decision)
                        old = pm.get(db, "plan", pid)["body"]
                    if (body := pm.edit("PM_PLAN", old + "\n")) is None:
                        raise FormatError("editor quit without saving; nothing approved")
                pm.approve(args.decision, body=body)
                msg = f"decision {args.decision} approved" + (f", plan {pid} edited" if body is not None
                                                              and body.strip() != old else "")
            elif args.action == "return":
                feedback = args.feedback
                if feedback is None and (feedback := pm.edit("PM_FEEDBACK")) is None:
                    raise FormatError("editor quit without saving; nothing returned")
                tid, subject = pm.return_signoff(args.decision, feedback)
                msg = f"decision {args.decision} returned; task {tid}: {subject}"
            elif args.action == "reject":
                plans, tasks = pm.reject(args.decision, args.reason, args.task)
                msg = rejected_text(args.decision, args.task, plans, tasks)
            elif args.action == "irrelevant":
                pm.resolve(args.decision, irrelevant=args.reason)
                msg = f"decision {args.decision} irrelevant: {args.reason}"
            else:
                did = pm.decision_add(args.subject, args.body, args.option, "once" if args.once else "rule", args.intro)
                print(did)
                msg = f"decision {did} added: {args.subject}"
        elif args.cmd in ("summary", "summaries"):
            if args.action == "request":
                tid, new = pm.summary_request()
                print(tid)
                if new:
                    msg = f"task {tid} queued: {SUMMARY_SUBJECT}"
                else:
                    print(f"task {tid} already writes one", file=sys.stderr)
            elif args.action == "add":
                sid = pm.summary_add(sys.stdin.read())
                print(sid)
                msg = f"summary {sid} added"
            elif args.action == "show":
                print(pm.summary_show(args.summary), end="")
            else:
                print(pm.summaries(), end="")
        elif args.cmd in ("report", "reports"):
            if args.action == "request":
                tid, new = pm.report_request()
                print(tid)
                if new:
                    msg = f"task {tid} queued: {REPORT_SUBJECT}"
                else:
                    print(f"task {tid} already writes one", file=sys.stderr)
            elif args.action == "tasks":
                print(pm.report_tasks(), end="")
            elif args.action == "add":
                rid = pm.report_add(sys.stdin.read())
                print(rid)
                msg = f"resource use report {rid} added"
            elif args.action == "ask":
                cid, tid = pm.report_ask(args.question)
                print(cid)
                msg = f"task {tid} queued: custom report {cid}"
            elif args.action == "answer":
                cid = pm.report_answer(sys.stdin.read())
                print(cid)
                msg = f"custom report {cid} answered"
            elif args.action == "tries":
                print(pm.tries_report(args.since, args.plan, args.milestone), end="")
            elif args.action == "show":
                print(pm.report_show(args.report), end="")
            else:
                print(pm.reports(), end="")
        elif args.cmd == "task-pending-decision":
            pm.task_pending_decision(args.task, args.decision)
            msg = f"task {args.task} waits for decision {args.decision}"
        if msg:
            pm.commit_db(msg)
        return 0
    except FormatError as e:
        print(f"pm: {e}")
        return 1
    except BrokenPipeError:  # `pm queue | head`
        return 0
    except KeyboardInterrupt:
        print("\nStopped. `pm run` continues with the same task.")
        return 130

