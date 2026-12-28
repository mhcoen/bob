# McLoop:

McLoop lets you run AI coding agents for hours at a time without babysitting them. You write a task list in `PLAN.md`. McLoop works through it continuously, launching a fresh CLI session per task. Each session writes unit tests for the code it generates, runs your tests and linter, and fixes any failures before moving on. Only clean, passing code is committed. After all tasks complete, McLoop audits the entire codebase for bugs, verifies each finding, and fixes confirmed defects. You get notified of progress throughout. When it needs authorization to run a command, it sends you a Telegram message with Approve and Deny buttons so you can respond from your phone. McLoop supports Claude Code and OpenAI Codex as backends.

## What makes McLoop different

Every other agent runner treats the task file as a hint to the model. McLoop treats it as a specification.

`PLAN.md` is a formal document with a defined grammar, canonical structure, and machine-enforced consistency rules. Tasks carry stable identifiers (`T-NNNNNN`) that persist across edits and are how the system refers to them in commits, logs, and the audit trail. Phases have IDs and provenance. Mutations go through a deterministic API that refuses invalid states — you cannot accidentally check off a task whose children are incomplete, introduce a duplicate ID, or break a phase boundary, because the operations reject those moves. The file round-trips through its canonical form on every save, so diffs between runs are semantically meaningful rather than noise from whitespace or reordering.

What this buys you: the agent's stochastic output is forced through a deterministic gate before any state changes. The agent can be confused, can produce edits that look right but aren't, can hallucinate completion — none of that matters at the plan layer, because the plan layer doesn't trust the agent's word for anything. It trusts the diff, the tests, the commit, and the canonical structure of the file. Stochastic agent on top, deterministic control plane underneath.

You still author `PLAN.md` as a markdown checklist with prose descriptions. The hand-written surface is unchanged. What's changed is what happens once McLoop touches the file: on first run it canonicalizes the document (assigns task IDs, normalizes structure), and from that point forward the file is a structured artifact that the system reasons about precisely. Most users don't need to think about that day-to-day. The point is that it's true, and it's why McLoop works on real projects of real size, where naive agent runners produce confident garbage.

### Features at a glance

- **Continuous task execution** against a formally structured plan, with a fresh context per session and rolling summaries between tasks
- **Deterministic mutation** of plan state — task completion, phase advancement, bug filing, and retry resets all go through validated API calls that refuse invalid moves
- **Automatic bug audit** after all tasks complete: find, verify, and fix confirmed defects in two rounds
- **Telegram notifications** for progress, failures, and remote command approval from your phone
- **Interrupt and recover** using task state and durable completion receipts; ambiguous commit outcomes stop for explicit reconciliation
- **Investigation mode** for runtime bugs that survive the build/test cycle
- **Builds self-healing apps** with automatic crash instrumentation (Swift and Python)
- **Task batching** with `[BATCH]` to combine well-specified subtasks into a single session
- **Failed approach tracking** with `[RULEDOUT]` so the agent never repeats what already failed
- **Model fallback** from a cheaper model to a stronger one when tasks fail or hit rate limits
- **Stages** for phased execution with testing between stages
- **Continuous code review** of every commit via a second AI model, without blocking the main loop
- **Multi-model coding patterns** via [Orchestra](https://github.com/mhcoen/bob/tree/main/packages/orchestra) integration: opt-in per project to route each edit attempt through a draft-then-adjudicate or propose-critique-synthesize pattern instead of a single-model invocation
- **Targeted testing** after each task (full suite only at stage boundaries)
- **Syncing** PLAN.md with the codebase after manual changes
- **Visual verification** with deterministic app screenshots
- **Guided setup** with `mcloop install` and `mcloop uninstall`
- **Token auditing** with `bin/mcloop-audit` for per-task cost breakdowns
- **Maintain mode** (`mcloop maintain`) enforces invariants from `MAINTAIN.md` independently of the main task loop
- **Ideas scratchpad** (`mcloop idea "..."`) appends timestamped notes to `IDEAS.md` for capturing future work without polluting `PLAN.md`
- **Structured run artifacts** written to `.mcloop/runs/` after every run, with a stable `latest.json` for automation and postmortems

Because McLoop runs CLI sessions continuously, it will use
your plan allowance faster than if you used the agent interactively. See
[Best practices](#best-practices) for how to get the most from it.

Each session starts with a clean context, with no memory of previous sessions. The CLI sees your project description, the current task (identified by its task ID), and whatever is in your codebase: source files, markdown docs, tests, configuration. That's it. This also keeps token usage low, since each session pays only for the current task's context rather than accumulating conversation history from every previous task. Good results depend on the code and docs in your repo being the source of truth, not on conversation history.

## Where McLoop fits

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/triad.png" alt="McLoop architecture" width="60%">
</p>

The diagram is McLoop's runtime shape. Each labeled element corresponds to a real code path:

- **Input** is the current `PLAN.md`. McLoop's loop pulls the next actionable task (`bob_tools.planfile.next_tasks`) and hands it to the Architect role.
- **Architect** is the planning surface that decides what happens next. In McLoop today this is the combination of the canonical `PLAN.md` (the design), the threshold evaluator in `mcloop.ledger_pause.evaluate_and_maybe_pause` (which reads the Plan Ledger after every task settles), and — when a threshold rule fires — the recursive invocation of [Duplo's re-author path](https://github.com/mhcoen/bob/tree/main/packages/duplo) via `mcloop.ledger_pause.auto_reauthor` &rarr; `duplo.reauthor.reauthor_plan`. The plan changes when the evidence in the ledger says the current approach is not working. This is the dotted blue arrow at the bottom of the figure: McLoop &rarr; Duplo &rarr; new Input.
- **Reviewers** are McLoop's pre- and post-commit review surfaces. The pre-commit reviewers are the orchestra-backed multi-model coding patterns described below (`draft_then_adjudicate`, `propose_critique_synthesize`, the council patterns) — a configurable number of reviewer roles read the Architect's framing and produce text-only critiques before any file is touched. The post-commit reviewer is the continuous code reviewer (`mcloop.reviewer`, enabled per project) that sends each commit's diff to a second model and writes findings to `.mcloop/reviews/` for the next loop iteration to absorb.
- **Coders** are the per-task code-edit sessions (`mcloop.code_edit.invoke_code_edit`). Each task launches a fresh CLI session with a clean context. When orchestra is configured, the coder role is the edit-agent at the end of a multi-role workflow; otherwise it is a direct Claude Code or Codex invocation. Either way exactly one invocation per attempt mutates the workspace.
- **Worktree** is the project tree the coder writes into. McLoop's investigation mode (`mcloop investigate`) creates a sibling git worktree per investigation (`mcloop.worktree.create`), isolating exploratory work from the main branch.
- **Git** records implementation commits after the configured verification gate. The subsequent canonical mutation through `bob_tools.planfile` updates `PLAN.md` separately. Completion receipts expose interruptions between the commit, plan update, and ledger settlement.
- The **loop arc** wrapping McLoop is the iteration: tasks settle, evidence accumulates in the Plan Ledger, the threshold evaluator fires when warranted, Duplo re-authors, McLoop continues against the new plan. This is the recursive invocation that distinguishes McLoop from agent runners that treat the task file as a static input.

McLoop is part of the [bob ecosystem](https://github.com/mhcoen/bob), a deterministic control plane for stochastic agents. The other components:

- **[bob-tools](https://github.com/mhcoen/bob/tree/main/packages/bob-tools)** provides the `planfile` library that defines `PLAN.md`'s formal grammar, the canonical-form validator, the mutation API, and the everything log that captures every action the system takes. McLoop is built on this foundation.
- **[duplo](https://github.com/mhcoen/bob/tree/main/packages/duplo)** generates plans from product specifications and re-authors plans against accumulated execution evidence. McLoop calls into duplo when re-author thresholds fire.
- **[orchestra](https://github.com/mhcoen/bob/tree/main/packages/orchestra)** is the workflow runtime McLoop uses for multi-model coding patterns (draft-then-adjudicate, council, anonymous reviewers).

McLoop runs against your project. The rest of the bob stack runs under it. Install the full ecosystem by cloning the bob workspace and running `uv sync --locked --all-packages`.

## State files

McLoop maintains files in your project that serve as shared memory
between sessions:

- **PLAN.md**: The authoritative build document. A formal structured plan after McLoop canonicalizes it (assigns task IDs, normalizes structure), but it remains hand-editable — you can add tasks, reorder them, write `[RULEDOUT]` lines, change descriptions. McLoop re-validates on every load and refuses to operate on a malformed file.
- **BUGS.md**: A standalone bug backlog with checkbox items, populated by
  the reviewer (when enabled) and by the crash-handler diagnostic flow.
  When BUGS.md has unchecked items, McLoop enters bug-only mode and works
  those tasks before any feature work in PLAN.md. Same formal-document
  semantics as PLAN.md.
- **CLAUDE.md**: A manifest describing every source file. Sessions read
  it first to understand the codebase without searching, and update it
  when they add or change files.
- **NOTES.md**: Observations, edge cases, and design decisions that
  sessions notice during tasks. Accumulates across sessions for you to
  review.
- **`.mcloop/audit-report.md`**: The structured prose output written by the
  audit cycle for human review. Distinct from BUGS.md (the audit does not
  use the checklist mechanism).
- **IDEAS.md**: A flat scratchpad for ideas not yet ready to become
  PLAN.md tasks. Unlike the files above, McLoop never reads or modifies
  IDEAS.md during runs — it is purely human-owned state. Use
  `mcloop idea "some text"` to append a timestamped entry from the
  command line, or edit the file directly. When an idea matures, pipe
  it into [duplo](https://github.com/mhcoen/bob/tree/main/packages/duplo)
  to generate an implementable PLAN.md
  (`echo "idea text" | duplo init --from-description -`,
  then `duplo`), or move it into PLAN.md as a task by hand.
- **MAINTAIN.md**: A list of invariants — statements of desired state
  that should always hold. Unlike PLAN.md, which is a feature backlog
  of tasks to execute once, MAINTAIN.md is a set of ongoing constraints
  to enforce repeatedly. Run `mcloop maintain` to check each invariant
  in its own session: if it holds, nothing happens; if it's broken, the
  session fixes it and commits. Failures don't stop the run. Results
  are logged to `.mcloop/maintain-log.json`.

  Invariants are not limited to simple style or structural checks.
  Each runs in a full Claude Code session with the standard tool set
  plus WebFetch, so an invariant can do real work: query an external
  catalog and upgrade a dependency, verify a config file matches the
  latest API schema, ensure the project uses the most capable current
  release of a model from a provider, regenerate a manifest from the
  current source tree, check that pinned versions match the latest
  stable releases, or anything else that can be expressed as "the
  desired state is X; check it; fix it if it isn't." Sessions run
  with the same Telegram permission hook as ordinary tasks, so a
  session that reaches for a gated tool pauses for your approval
  (auto-denied after ten minutes); there is no separate
  ask-a-question channel, so write invariants decisively enough that
  the model can act on its own judgment.

  Example invariants:

  ```markdown
  - [ ] Every .py file in mcloop/ has a corresponding entry in CLAUDE.md
  - [ ] The reviewer model in .mcloop/config.json is the most capable
        current DeepSeek model on OpenRouter (use WebFetch on
        https://openrouter.ai/api/v1/models to verify, update if newer
        is available)
  - [ ] pyproject.toml requires Python 3.11 or newer
  - [ ] No deprecated ruff rules are enabled in pyproject.toml
  ```

These files live in the repo alongside your code and are the mechanism
by which one session's knowledge reaches the next.

**CLAUDE.md is tracked in git on purpose.** It contains project build
instructions, conventions, and the source-file manifest, not personal
configuration or transient state. It updates infrequently, only when
the build, platform, or application functionality changes in a way
collaborators need to see. Anyone working on the project benefits from
reading it, whether or not they use Claude Code.

McLoop is designed for the long haul. Start with a few tasks, let it run
while you do something else, add more tasks when you think of them, re-run.
It's a persistent task queue backed by a formally structured document,
not a one-shot build script. Plans, source, and committed history survive a
clone; ignored `.mcloop/` and `.duplo/` state require separate preservation.
On restart, an unresolved completion receipt stops the bare loop before
provider preflight or retry handling. Use `mcloop recover` to inspect it.
Other interruptions retain the existing retry/describe/skip prompt; resuming
can rerun an editor and is not a guarantee of exactly-once execution.

**Do not edit PLAN.md or BUGS.md while mcloop is running.** McLoop
reads, modifies, and commits these files during execution (checking off
tasks, auto-checking parents, safety checkpoints). Edits made while mcloop
is running can be silently overwritten by an in-progress mutation. Kill
mcloop first, make your edits, then restart.

## Design first, then execute

A longstanding rule of thumb in software engineering is to spend
two-thirds of your time on design before starting any significant
coding effort. Many developers cut this short. Among those doing
AI-assisted "vibe coding," where you sit down at a prompt and start
building immediately, the percentage is likely much higher.

McLoop turns this on its head by making the design phase directly
executable. The PLAN.md is your design document: the decomposition,
the ordering, the constraints, the desired behavior. But instead of
handing it to a developer to interpret, McLoop hands it to Claude
Code to execute literally. This restores the incentive to design
carefully, because the quality of the output is a direct function of
the quality of the plan. A vague task produces vague code. A
well-decomposed task with clear constraints produces exactly what you
described.

The plan doesn't need to come from you alone. There are several ways
to create one:

- **AI-assisted design.** Use one or more AIs to help write the plan.
  Bounce it between Claude, ChatGPT, Gemini, whatever. Each brings
  different perspectives. Iterate on the design until you're
  satisfied.
- **Human-directed design.** You write the plan yourself, or take an
  AI-generated plan and reshape it. You decide the decomposition, the
  ordering, the constraints. The AI coding tool is purely an executor
  of your design decisions.
- **Automated extraction with [duplo](https://github.com/mhcoen/bob/tree/main/packages/duplo).**
  Point duplo at a product URL and it scrapes the site, downloading
  text, images, and demo videos. It extracts frames from videos at
  scene-change points, analyzes screenshots for visual design details
  (colors, fonts, layout), pulls features from documentation, and
  generates a phased PLAN.md for McLoop to execute. This lets you
  reproduce existing software, SaaS products, or websites by letting
  duplo do the design extraction and plan generation automatically.
- **Hybrid.** Start with AI-generated plans, edit them, add your own
  tasks, remove what you don't want, reorder priorities. The plan is a
  living text file you own completely.

In each case, the human controls the design. McLoop separates
design from execution cleanly enough that you can use whatever process
works for you on the design side, and the execution is mechanical.

McLoop is also not limited to building code from scratch. Any sequence
of well-defined steps that an AI coding agent can execute is a valid plan:
refactoring a module, migrating a database schema, setting up CI/CD,
auditing dependencies, generating documentation, running a series of
analyses, or performing scheduled maintenance. If you can describe it
clearly enough for a person to follow, McLoop can execute it.

## Install

McLoop is part of the bob workspace and is not installable standalone. Clone the bob repo and run `uv sync --locked --all-packages`:

```bash
git clone https://github.com/mhcoen/bob.git
cd bob
uv sync --locked --all-packages --all-extras
source .venv/bin/activate
```

This installs every workspace package (McLoop, Duplo, Orchestra, bob-tools) in editable mode with internal cross-package dependencies resolved locally. The `mcloop`, `duplo`, `orchestra`, and `bob-plan` CLIs are on `PATH` after activation in the current shell.

## Quickstart

Flags on the bare loop configure how that run executes:

```bash
mcloop                    # Run (reads PLAN.md by default)
mcloop --file other.md    # Use a different file
mcloop --dry-run          # Show what would run, don't execute
mcloop --max-retries 5    # Retry failed tasks up to 5 times (default: 3)
mcloop --model opus       # Use a specific Claude model
mcloop --cli codex        # Use Codex instead of Claude Code
mcloop --no-audit         # Skip the post-completion bug audit
mcloop --reviewer         # Enable background code reviewer
mcloop --allow-web-tools  # Enable WebFetch and WebSearch tools for sessions
mcloop --retry            # Reset failed [!] markers and retry
mcloop --stop-after-stage # Complete current stage then exit
mcloop --stop-after-one   # Run exactly one task then exit
mcloop --timeout 1800     # Per-task timeout in seconds (default: 3600)
mcloop --no-plan-ledger   # Disable Plan Ledger writes for this run
mcloop --no-auto-reauthor # Disable automatic Plan re-author on threshold crossing
mcloop --model sonnet --fallback-model opus    # Fall back to opus if sonnet fails
```

These bare-loop flags ONLY apply to the bare-loop action. Using one
with an unrelated subcommand is a parser error (e.g.
`mcloop --dry-run sync` is wrong; write `mcloop sync --dry-run`).

Subcommands change what runs. Each has its own flags:

```bash
mcloop sync               # Sync PLAN.md with the codebase
mcloop sync --dry-run     # Show sync changes without applying
mcloop audit              # Run a standalone bug audit
mcloop investigate "crash on wake from sleep"  # Debug a specific bug
mcloop investigate --log crash.log             # Debug from a log file
mcloop wrap                                    # Instrument an existing project for error capture
mcloop maintain                                # Enforce invariants from MAINTAIN.md
mcloop maintain --cli codex                    # Run maintain with the Codex backend
mcloop maintain --model opus --stop-after-one  # One maintain task, with model override
mcloop idea "some thought"                     # Append a timestamped idea to IDEAS.md
mcloop install            # Guided setup: hooks, sandbox, Telegram, permissions
mcloop install --dry-run  # Show what install would do without changing anything
mcloop uninstall          # Remove hooks and credentials installed by mcloop
mcloop uninstall --dry-run                     # Preview what uninstall would remove
```

## Revising a stopped build

New Duplo plans establish an executable application scaffold and end each phase
with an integration milestone. Each milestone names the outcome it demonstrates,
any simulated dependencies and the simulations it replaces. McLoop executes its
acceptance command and stops on failure. Compilation alone does not demonstrate
an application path. Existing unmarked plans retain their behavior.

For an existing build, let Duplo generate and review the candidate:

```sh
duplo revise-plan
```

The default objective introduces an executable scaffold and subsequent application
milestones. `--objective "..."` supplies a different revision objective. Duplo reads
the accepted design, current plan and completion records, asks the configured plan
author for task edits, and sends the proposal to GLM through OpenRouter. It applies
those edits to a candidate through the typed plan APIs, with one correction round.
No external assistant or project-specific rewrite script is required.

`mcloop revise-plan --candidate /path/to/candidate-PLAN.md` remains available for
importing an independently authored candidate.

This creates a proposal under `.mcloop/plan-revisions/`, containing `PLAN.md`,
`changes.diff`, `REVIEW.md` and a receipt. It leaves the active plan unchanged.
After reviewing the proposal, apply its receipt:

```sh
mcloop revise-plan --apply .mcloop/plan-revisions/REVISION/receipt.json
```

Both commands require a stopped project and resolved completion receipts. Apply
refuses changes to the project since preparation. Completed task content and
statuses remain intact; existing IDs and phase ownership are preserved. Pending
tasks can be edited or resequenced within their phases, and new tasks can be
inserted. Cross-phase moves use Duplo's ledger-aware reauthoring path. If applying
is interrupted, repeat the apply command to reconcile the receipt before running
McLoop. The command does not commit or push the revised plan.

The [milestone contract](../../docs/design/scaffolded-plans.md) describes the
annotations and the point at which an existing plan adopts them.

## Writing a PLAN.md

A `PLAN.md` has two parts: a **project description**, then a **checklist**.

```markdown
# McLoop

McLoop lets you run AI coding agents for hours at a time without
babysitting them. You write a task list in PLAN.md. McLoop works through
it continuously, launching a fresh CLI session per task, running your
tests and linter, committing only if everything passes, and notifying
you of progress.

Python 3.11+, stdlib only, no external dependencies. Ruff for linting, pytest
for tests. Each task should leave the repo in a passing state: ruff check and
pytest must both pass before a commit is made. Prefer small, focused changes
per task. Write unit tests for new functionality. Keep modules short and avoid
over-abstraction.

- [ ] Project scaffolding (pyproject.toml, .gitignore, loop package, __main__.py)
- [ ] Markdown checklist parser (parse tasks, find next unchecked, check off items)
- [ ] Telegram and iMessage notifications
- [ ] Auto-detect and run project test/lint suites
- [ ] Rate limit detection and CLI fallover
- [ ] CLI subprocess runner with logging
- [ ] Main loop: parse, execute, verify, commit, notify, repeat
```

This is the PLAN.md that was used to bootstrap the initial version
of McLoop. See [PLAN.EXAMPLE.md](PLAN.EXAMPLE.md) for the current
version with subtasks.

The description runs from the top of the file down to the first checkbox. It's
included in every CLI invocation, so every session has context about what the
project is, what technologies to use, and what constraints matter. **Without a
description, the CLI has no context and will make worse decisions.**

You don't need to duplicate your README or code comments in the description.
Most of the context the agent needs is already in your codebase: the README,
CLAUDE.md, inline comments, and the code itself. Claude reads these during
each session. That said, a reasonably detailed description is fine and often
helpful, especially for technology choices, constraints, conventions, or
anything you want every session to keep in mind.

Because each session starts fresh, the CLI can only work from what's in the
repo at that moment. Keep your description, inline comments, and any other
markdown docs current. They are the CLI's only memory of decisions made in
previous sessions.

PLAN.md is a task queue, not a complete record of how the project was built.
Changes made outside McLoop, whether in an editor, an interactive
session, or by hand, are not reflected in the file. The codebase itself is the
source of truth. PLAN.md drives what happens next, but it cannot reproduce what
already happened.

You can close this gap with `mcloop sync`, which launches a
session to review the codebase and git history, check off tasks that are
already implemented, append items for work not yet in the plan, and flag
discrepancies. See [Syncing PLAN.md](#syncing-planmd) for details.

The checklist is what McLoop executes. Each item should be a meaningful unit of
work, such as a feature, a subsystem, or a named refactor, not a single function
or line.

**You don't have to write the whole checklist upfront.** McLoop picks up
wherever you left off. Add tasks as you think of them, reorder them, break
them into subtasks. When McLoop finishes the current queue, just add more and
re-run. This makes it equally useful for iterative refinement of an existing
codebase as for building something from scratch.

**Tip:** You can use your favorite chat interface (e.g., Claude, ChatGPT) to
help write the PLAN.md file. Feed it the README.md along with a description of
your project, have it ask any questions it has, and output the markdown file.

**Do not write separate "add tests" tasks.** Every task session is
instructed to write unit tests as part of its work. A dedicated test
task at the end of a group will find the tests already written,
produce no file changes, and fail as a no-op. If specific test
coverage matters, include it in the implementation task (e.g.
"Implement X with unit tests covering Y and Z").

### Task identifiers

The first time McLoop processes a PLAN.md, it assigns each task a stable identifier of the form `T-NNNNNN`. The identifier persists across edits — you can reorder, rephrase, or recategorize tasks and the ID stays the same. Commits reference tasks by ID. Every entry in McLoop's audit log tags back to the task ID that produced it. The ID is the durable name for a unit of work.

You don't write the IDs yourself. McLoop assigns them on the first canonical save. You can see them in the file afterward; if you add new tasks by hand, the next canonicalization pass assigns IDs to those too.

### Subtasks

Nest subtasks with indentation. McLoop completes children before
parents, and auto-checks the parent when all children are done.
The parent task text is never sent to a CLI session. It serves as
a label for grouping. Only leaf children (the deepest unchecked
tasks) are executed.

```markdown
- [ ] Set up database
  - [ ] Create users table
  - [ ] Create sessions table
  - [ ] Add indexes
- [ ] Write login endpoint
```

The deterministic API behind McLoop refuses to manually check off a parent whose subtasks are incomplete. Parents auto-check when (and only when) all their children check off.

### Task markers

| Marker | Meaning |
|--------|---------|
| `- [ ]` | Pending. McLoop will pick this up. |
| `- [x]` | Completed |
| `- [!]` | Failed. McLoop gave up after max retries. |
| `[USER]` | Requires human action. McLoop pauses and sends a Telegram notification. |
| `[AUTO:<action>]` | Automated observation (process monitor, app interaction). |
| `[BATCH]` | Combines a parent and its subtasks into a single session. |
| `[RULEDOUT]` | Records a failed approach so it is not repeated. |

Markers must appear at the beginning of the task description, immediately after the task ID. Inline mentions in prose are not interpreted as markers; the grammar is strictly leading-position. You can manually edit the checkbox state. To retry a failed task, change `[!]` back to `[ ]` and re-run, or use `mcloop --retry` to reset all failed tasks at once.

An `[AUTO:run_cli]` task with `[accept: command-exit: ...]` executes that
annotation's command. Backticks in its description can name files without
changing the command. Tasks without a command-exit annotation retain the
backtick-command and bare-command forms.

## How McLoop works

```
1. Safety commit all tracked modified files (skipped if clean)
while unchecked items remain in PLAN.md or BUGS.md:
    2. Find next unchecked item (BUGS.md first, then PLAN.md)
    3. Launch a fresh CLI session with a clean context.
       The agent receives: project description + current task + your codebase.
       On retries, the previous error output is included so Claude can fix it.
    4. Verify the session produced meaningful file changes
    5. Run targeted checks (lint + tests for changed files only)
    6. If checks pass  -> commit, push, check the box (via the deterministic
                          mutation API), notify, continue
    7. If checks fail  -> retry with error context (up to --max-retries)
    8. If retries exhausted -> mark [!], notify, stop
    9. If rate-limited -> pause, wait for reset, resume
       If session-limited -> poll every 10 minutes, resume when limit resets
   10. At a phase boundary (current phase fully checked):
       run full test suite, run build. If both pass, advance to the
       next phase and continue. If `--stop-after-stage` is set, break
       here instead. If the completed phase was the last phase, break
       and fall through to the audit cycle.
11. When all phases are complete, run bug audit/fix cycle (unless --no-audit)
12. Print summary with elapsed time and whitelist suggestions
```

Checking off a task is not a string replacement. It's a mutation through the deterministic planfile API: the task's state field is updated, the canonical form is rewritten, the audit log records the transition with the task ID, and the file is committed. The agent never writes to PLAN.md directly; only McLoop's mutation path does, and that path enforces every invariant the grammar requires.

Tasks within a single run share a rolling session context. After each task
completes, McLoop summarizes what changed, including which files were
created or modified, and feeds that summary into the next task's prompt.
This gives later tasks awareness of what earlier tasks did without
carrying over the full conversation history. This rolling summary
resets when you restart McLoop, though McLoop does remember what it
was doing if interrupted (see [Interrupting and resuming](#interrupting-and-resuming)).

Each task is numbered (e.g., "Task 3.2)"). Direct CLI sessions report every
30 seconds with elapsed time, the age of the latest output, and the latest
reported action with its age. Codex uses JSON events to distinguish running
commands from completed commands and file changes. Pending Telegram approvals
remain visible. If no action has been reported, the update says so. Raw tool
output stays in the session log. Elapsed time is also shown for each completed
task and in the final summary.

When a task or check fails, McLoop prints the error output directly in the
terminal and includes it in the prompt for the next retry so Claude can fix
the problem rather than repeating the same mistake.

Swift packages declaring `.testTarget(...)` now include `swift test` in their
default project checks, including checks at phase boundaries. Packages without
test targets retain the build check. Failed task entries in run summaries retain
`failure_detail`, containing the check output or review failure that stopped them.

A task's `[accept: command-exit: ...]` command is included in the editor's
permitted check commands alongside project checks. For example, a Swift task
requiring `swift test` must not restrict its editor to `swift build` alone.
McLoop reruns acceptance independently after editing. Task summaries count
actual editor sessions, including repairs; resuming checks without editing
adds no editor attempt.

A failed declared acceptance check gets at most one repair attempt when the
current model tier has an attempt left under `--max-retries`. McLoop supplies
the error output and preserves the existing requirement evidence. The repair
must keep completed implementation work and preserve the acceptance criteria.
If that repair fails, McLoop stops with the task incomplete. `--max-retries 1`
retains immediate failure without a repair attempt.

McLoop stops when a task fails all retries. It does not continue to the next
task, since tasks may have implicit dependencies.

### Interrupting and resuming

When you press Ctrl-C (or Ctrl-Z, or send SIGTERM), McLoop
immediately acknowledges the interrupt, saves its state to
`.mcloop/interrupted.json`, kills the child process group, and
exits. The state includes the task ID of what was running, how long it
had been active, the last 20 lines of output, and what phase McLoop
was in (task session, checks, audit, or user prompt).

After checking for unresolved completion receipts, the next `mcloop` run
detects the saved interrupt state and prompts you:

```
  Previous run was interrupted during task phase (2026-03-13T11:02:44)
  T-000142: Add unit conversion parser
  Running for 3m 12s
  Last output:
    Running pytest... 8 tests failed in test_parser.py

  (r)etry / (d)escribe what went wrong / (s)kip / (q)uit
```

**Retry** resumes normal scheduling from the current unchecked tasks.
**Describe** lets you type what went wrong. McLoop records your
description as a `[RULEDOUT]` entry in PLAN.md under the task and
appends it to `.mcloop/eliminated.json`, so the next attempt knows
not to repeat the same approach. **Skip** marks the task as failed
(`[!]`) and moves on. **Quit** exits.

The interrupt hint records a task ID, but the legacy describe/skip actions still
match task text. Review the current plan before choosing an action, especially
if tasks were edited while stopped. The hint alone does not prove whether Git
or ledger operations completed.

The prompt adapts to the interrupted phase. Audit interruptions
offer resume/skip/quit. User prompt interruptions resume
automatically with no prompt.

### Reconciling a completion interruption

Verified single-task commits (including declared acceptance) and batch commits
write versioned `.mcloop/completions/<id>.json` receipts before invoking Git.
They record task identities, the prior plan, baseline when available, check
command/output, observed HEAD/status, the returned commit hash, plan update,
and successful ledger event IDs. Batch receipts explicitly record that the
existing batch path does not emit ledger events. Receipts remain after success.
The directory ignores its own files so they are not swept into an ordinary
implementation commit; preserve them separately with project runtime state.

A pending receipt blocks the bare loop, including `--retry`, before any model
preflight or task scheduling. A nonblocking project lock prevents two cooperating
bare loops or a loop and a recovery acknowledgement from running together.
Other commands, external editors, and older McLoop versions do not share this
ownership contract. State/recovery refusals exit with code 6; ordinary single-task
commit errors still return failure and retain the receipt for the next startup.

1. Stop project writers. Run `mcloop recover` (or
   `mcloop --file /path/to/PLAN.md recover`) for a read-only JSON report.
2. Compare the recorded baseline and commit against `git status`, `git log`,
   and `git show <sha>`. A push error may have occurred after a local commit.
   Inspect the recorded plan snapshots and configured ledger directory. Check
   for an existing commit event before considering any append. If verification
   applicability is uncertain, run the relevant checks explicitly; the receipt
   does not certify later edits or that Git hooks left the candidate unchanged.
3. Reconcile the actual task status through the plan API. For an independently
   confirmed completed task, `bob-plan done PLAN.md T-000001` is available.
   Resolve missing ledger evidence using its typed API only after checking the
   original events. If evidence is insufficient, keep the task pending or fail
   it explicitly; record that decision instead of declaring success.
4. Record the decision with `mcloop recover --acknowledge <id> --reason
   "Compared Git, plan and ledger; describe the resolution here"`. This retains
   the original receipt plus current evidence and the explanation. It performs
   no commit, push, plan mutation, ledger append, or model call. Then explicitly
   resume `mcloop` when the project is ready.

Malformed, unsupported, or unreadable receipts are preserved and refused. Stop
writers and repair or restore them from a known-good backup; acknowledgement is
not a way around corrupt evidence. Never delete a live ownership lock.

Execution receipts now extend that gate before verification. After read-only
preflight and before the first mutation, the bare loop writes a schema-version-2
run record in the same directory. Task selection, editor attempts, and checkpoint
boundaries append observations. It covers no-diff completions, auto/user tasks,
rate/session-limit checkpoints, and post-run work as part of that run. Abrupt
exit leaves an active receipt even if no signal handler or summary ran. Startup
refuses it before checkpointing or launching another editor.

Normal coordinator return records `returned` with its outcome, including failure;
that means the coordinator handled its exit, not that every task succeeded.
Unhandled errors, signals, and abrupt exits retain the active record. Single-task
completion receipts remain separate: an interrupted run can require reconciling
both IDs. `mcloop recover` reports both kinds, and each pending ID requires an
explicit acknowledgement. Older McLoop versions reject the new execution schema.

The `audit`, `maintain`, and `investigate` CLI commands share the ownership and
execution gate. Maintenance records its input and current invariant;
investigations record worktree paths and child-launch boundaries. Stop surviving
child/worktree processes before acknowledgement. A command that exits abnormally,
including a nonzero `SystemExit`, conservatively requires reconciliation. Direct
library calls and other utility commands are outside this CLI ownership contract.

Checkpoint status/staging/commit failures now propagate. McLoop treats a
checkpoint as a no-op only after successfully observing an empty staged diff;
a failed Git command is not interpreted as “nothing to commit.” Existing
in-process retries of explicitly handled model/check failures remain supported.
A restart after interruption is a separate decision requiring inspection.

This is a conservative reconciliation gate, not automatic replay or rollback.
The record does not bind check output cryptographically to a candidate, coordinate
external writers, or prove the outcome of an unrecorded external effect. See the
[workspace persistence contract](../../design/persistence.md) for failure windows.

### Model fallback

Use `--fallback-model` to automatically escalate to a stronger model
when the primary model fails or is rate-limited:

```bash
mcloop --model sonnet --fallback-model opus
```

The fallback triggers in two situations. First, if the primary model
is rate-limited mid-task, McLoop switches to the fallback model
immediately and continues the retry loop. When the rate limit clears,
it switches back to the primary model. Second, if a task exhausts
all retries on the primary model, McLoop retries the task from
scratch using the fallback model (with the same retry count) before
marking it failed. This lets you run most tasks on a cheaper or
faster model and only use the stronger model for tasks that need
it. If no `--fallback-model` is set, behavior is unchanged.

### Checkpoint exits

Two flags let you limit how far a single mcloop invocation goes:

```bash
mcloop --stop-after-stage   # Complete the current stage, then exit
mcloop --stop-after-one     # Run exactly one task, then exit
```

**`--retry`** resets all failed-task markers (`[!]` back to `[ ]`) in
PLAN.md and BUGS.md before starting, so previously failed tasks
are retried. Use after fixing the underlying cause of a failure. The reset goes through the planfile API and is recorded in the audit log.

**`--stop-after-stage`** runs the current stage to completion (including
the full-suite check and build at the stage boundary), then exits with
success instead of advancing to the next stage. Use this for overnight
runs where you want to review the output of each stage before continuing,
or to validate that a stage passes before committing to the next one.
This flag is ignored in bug-only mode (no stages); mcloop prints a
warning and proceeds normally. Without this flag, mcloop's default at
a phase boundary is to advance to the next phase and continue.

**`--stop-after-one`** runs exactly one checkable leaf task and exits.
If the next task is part of a `[BATCH]` parent, the batching logic is
bypassed: only that single task runs in its own session and is committed
normally. Use this to inspect one change at a time, or to test that the
first task in a plan works before letting mcloop run the rest. This flag
works in all modes including bug-only and maintain.

Both flags produce a distinct exit notification. `--stop-after-one`
emits "Stopped after one task as requested". `--stop-after-stage`
emits "{phase name} complete. Run mcloop again to start {next phase}."
so you can distinguish a stage-checkpoint exit from a normal
completion or a failure. The stop check happens at a clean boundary:
after a successful commit and check-off, before pulling the next task.

After each successful commit, McLoop pushes to the remote. If the
push fails, McLoop stops immediately rather than continuing with
work that has no remote safety net. If no remote exists, the push
step is a no-op — set up an origin yourself if you want the remote
safety net.

Before any tasks run, McLoop commits all pending changes and pushes
them to the remote. If this pre-flight push fails, McLoop exits
with an error telling you to fix the remote. This ensures the remote
is always up to date before new work begins.

## Unattended operation

McLoop is built to run without interaction. The recommended setup uses Claude
Code's sandbox mode combined with the included permission hook.

**Sandbox mode** (`"sandbox": {"enabled": true}` in `settings.json`) restricts
what Claude Code can do. Network access is limited to an allowlist of domains,
and filesystem writes outside the project require explicit permission. This means
McLoop can run for hours without you watching it and can't do anything
catastrophic by accident.

**The permission hook** (`telegram-permission-hook.py`) intercepts every tool
call Claude Code makes as a `PreToolUse` hook:

- **Whitelisted commands** (in `permissions.allow`) pass through automatically.
- **MCP tools** are blocked entirely during McLoop sessions. Claude Code
  sessions should only use local tools (Bash, Read, Edit, Write, etc.).
- **Everything else** sends you a Telegram message with **Approve**, **Deny**,
  and **Allow All Session** buttons describing exactly what Claude Code wants to
  do, then pauses and waits for your response. McLoop resumes immediately once
  you tap a button. **Allow All Session** remembers the approved command pattern
  for 24 hours, so identical commands pass through automatically for the rest of
  the session. If you **deny** a command, McLoop kills the session immediately
  and treats the task as failed. If no response is received within 10 minutes,
  the command is denied automatically.

### Setup

The easiest way to configure unattended operation is `mcloop install`:

```bash
mcloop install            # Interactive guided setup
mcloop install --dry-run  # Preview what would be changed
```

This walks you through the full setup: verifying that Claude Code is
installed, copying hook scripts to `~/.mcloop/hooks/`, merging hook
entries into `~/.claude/settings.json`, prompting for Telegram
credentials (or detecting them from the environment), configuring
the sandbox, and installing a recommended permissions baseline to
`~/.mcloop/recommended-permissions.json` for you to review and merge
manually. It also installs a `SessionStart` hook
(`session-start-hook.py`) that checks for pending relay messages
when a Claude Code session begins.

To undo the setup, run `mcloop uninstall` (or `mcloop uninstall
--dry-run` to preview). This removes hook entries from
`~/.claude/settings.json`, deletes `~/.claude/telegram-hook.env`,
`~/.mcloop/hooks/`, `~/.mcloop/config.json`, and
`~/.mcloop/recommended-permissions.json`. It leaves project-level
`.mcloop/` directories, PLAN.md files, logs, `permissions.allow`
entries, and the sandbox setting untouched.

If you prefer to configure hooks manually, merge a hook block like
the following into `~/.claude/settings.json`, then update the hook
path. This example uses the `"matcher"` wrapper format with a timeout,
while `mcloop install` writes a simpler flat format without
`"matcher"` or `"timeout"`. Both work. The `"matcher": "Bash"` form
restricts the hook to Bash tool calls only, while the flat form runs
on all tool calls. The flat form is what McLoop needs since the
permission hook handles all tool types (including MCP blocking).

Manual hook example:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/mcloop/telegram-permission-hook.py",
            "timeout": 600000
          }
        ]
      }
    ]
  }
}
```

Each shell command gets its own approval. McLoop instructs Claude Code to avoid
chaining commands with `&&` or `;` so every operation is individually gated.

Add any commands you always trust to `permissions.allow` so they pass through
without a notification. Safe read-only commands like `ls`, `cat`, `head`,
`tail`, `which`, and `stat` are good candidates.

If you use [RTK](https://github.com/rtk-ai/rtk) to reduce token usage, the
hook automatically unwraps `rtk proxy` commands before matching. So
`Bash(ruff:*)` in your allowlist will also permit `rtk proxy ruff check .`.

## Runaway protection

Several independent guards keep an unattended run from burning your
allowance on a task that cannot succeed:

- **Circuit breaker.** McLoop fingerprints each gate failure (command
  head plus a normalized digest of the failure tail, with addresses,
  temp paths, and numbers stripped). A task that fails the SAME way
  `max_retries * 2` consecutive times — two tiers' worth — is stopped
  with a notification naming the unsatisfiable gate, instead of
  thrashing every model in the chain on a gate no model can satisfy.
- **Limit backstops.** Task and batch sessions killed by McLoop
  itself (wall-clock timeout, idle kill, or repeated-action stall —
  exit sentinels -102, -103, -200) are never classified as
  rate/session limits, and only the transcript tail is scanned for
  limit vocabulary, so a task that merely *edits* rate-limit code
  cannot be misread as limited. Limit waits are bounded at 50 cycles
  (about 4-8 hours): consecutive cycles for batches and the
  single-tier poll loop (a genuine attempt resets the count), total
  per task on the final chain tier, which is then treated as
  exhausted so the task fails loudly. Note the deliberate tradeoff:
  a genuine weekly cap whose reset is further out than that will
  trip the backstop — re-run after the reset.
- **Batch rollback.** A failed or limited batch attempt has its
  uncommitted changes selectively rolled back — including staged
  files and renames — so nothing unverified leaks into the next
  attempt's baseline or gets laundered into a later commit.
- **Scoped checks honor excludes.** Both the autofixers and the
  scoped verification commands pass `--force-exclude` to ruff, so a
  changed file the project deliberately excludes can neither be
  reformatted behind your back nor wedge the acceptance gate.

## Notifications

McLoop sends Telegram notifications for task completions, failures, rate limits,
permission requests, and when all tasks are done.

When a run ends in error, McLoop attempts one Telegram stop alert. It includes
the host, project, available task ID and a short error category. Logs and
review text stay local. Retries, manual stops and successful runs do not
trigger this alert. Existing progress and warning messages are separate.
Bob also detects unexpected worker exits while supervising the process or
when it next checks the run. A standalone command killed before cleanup
cannot send its own alert. Delivery is best effort. Set `MCLOOP_NOTIFY=0`
before launching to disable notifications.

**Tip:** Installing the [Telegram Desktop](https://desktop.telegram.org/)
app alongside the mobile app is highly recommended. Both receive
notifications simultaneously, so you can approve permission requests
from whichever device is nearest. The desktop app is particularly
convenient when you are already at your computer and McLoop is
running in another terminal.

Create `~/.claude/telegram-hook.env`:

```
TELEGRAM_BOT_TOKEN=your-bot-token
TELEGRAM_CHAT_ID=your-chat-id
IMESSAGE_ID=your-email
```

All fields are optional. Telegram requires both `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID`. iMessage requires `IMESSAGE_ID` (Apple ID email)
and only works on macOS. You can also set these as environment variables.

## Project checks

McLoop automatically detects how to check your project based on files
it finds (like `pyproject.toml` or `package.json`). No configuration
is needed for common setups. Use `mcloop.json` at the project root to
override or extend the defaults.

To avoid running the entire test suite after every task, McLoop runs
targeted tests after each task: only tests corresponding to changed
files (e.g., changes to `hasher.py` runs `test_hasher.py`). The full
test suite runs at stage boundaries and at the end of the run. This
keeps individual tasks fast while still catching cross-module
regressions before moving on.

### Explicit checks

If `mcloop.json` has a `checks` array, McLoop runs those commands in
order and skips auto-detection entirely:

```json
{
  "checks": ["ruff check .", "ruff format --check .", "pytest"]
}
```

```json
{
  "checks": ["ruff check .", "ruff format --check .", "pytest"],
  "check_timeout": 600
}
```

The `check_timeout` key sets the per-command timeout in seconds
(default: 300). Increase this for projects with large test suites.
`[AUTO:run_cli]` commands use this same deadline and run in the plan's
project directory. Silence does not trigger an early termination. They print
elapsed time and output age every thirty seconds; expiry reports `TIMEOUT` and
leaves the task pending. Ordinary nonzero exits report `FAILED`; negative signal
exits report `CRASHED`. Structured JSON check failures appear before the full
command output, including any reported reason for incomplete evidence.
`--stop-after-one` also stops after a successful AUTO task.

Check commands run sequentially in list order and stop at the first
failure, so a broken lint never buries the test failure that matters
under later noise — order your fastest checks first. (An earlier
parallel implementation was removed because it violated this
short-circuit contract.)

### Auto-detection rules

If no `checks` array is present (or `mcloop.json` doesn't exist),
McLoop auto-detects from built-in rules (Python via `pyproject.toml`,
Node via `package.json`) and from marker-based rules in the `detect`
array:

```json
{
  "detect": [
    {"marker": "Cargo.toml", "commands": ["cargo clippy -- -D warnings", "cargo test"]},
    {"marker": "Package.swift", "commands": ["swift build"]},
    {"marker": "go.mod", "commands": ["go vet ./...", "go test ./..."]},
    {"marker": "Makefile", "commands": ["make check"]}
  ]
}
```

Each rule maps a marker file to a list of commands. If the marker
exists in the project directory, the commands are added to the check
list. Add rules for any language by editing this file.

### Build and run

After all tasks and the audit complete, McLoop runs the `build`
command and shows the `run` command in the summary:

```json
{
  "build": "./build-app.sh",
  "run": "open MarkdownLook.app"
}
```

If `build` succeeds, the summary prints "To run: open MarkdownLook.app"
so you know exactly how to launch what was built. Both fields are
optional.

See [CHECKS.md](CHECKS.md) for complete examples.

### Pytest optimizations

At the start of every run, mcloop checks the target project's
`pyproject.toml` for parallel test execution support. If
`pytest-xdist` is not configured, mcloop adds it along with
`pytest-timeout` to the project's dependencies and configures
`addopts = "-n auto"` and a 60-second per-test timeout in
`[tool.pytest.ini_options]`. This is idempotent and ensures every
project mcloop works on benefits from parallel, timeout-guarded
tests from the first run.

### Stages

PLAN.md can be divided into stages using `## Stage N:` headers. At
each stage boundary McLoop runs the full (unscoped) test suite and
the build, then advances into the next stage and keeps going by
default. Pass `--stop-after-stage` to stop at the boundary instead —
useful when you want to test and give feedback between stages.

```markdown
## Stage 1: Scaffold
- [ ] Create project structure
- [ ] Add empty window

## Stage 2: Core feature
- [ ] Add audio recording
- [ ] Add playback
```

Stages are part of the formal grammar. Each stage has a stable phase identifier that McLoop's audit log records against every action taken during that stage. Without stage headers, McLoop runs all tasks in one go as before.

McLoop also verifies that each task produces meaningful file changes beyond
PLAN.md and logs. If a session completes without writing any code, the task
is treated as failed and retried.

## Advanced plan features

### User tasks

Mark any task with `[USER]` when it requires human action that Claude
Code cannot perform: testing Ctrl-C in a terminal, observing a GUI,
confirming behavior on a physical device. When McLoop reaches a
`[USER]` task, it pauses, prints instructions in the terminal, and
sends a Telegram notification so you know to check in. You type your
observation at the terminal, finish it with an empty line, and answer `yes`
to approve completion. An empty observation, missing verdict or interrupted
prompt leaves the task pending and stops the run before dependent work. An
explicit `no` records the observation in BUGS.md and leaves the task pending.

Include the files to examine, the expected outcomes and where to record
disagreements in the task instructions. For a review, name the specification,
design and review report; state what the reviewer is being asked to approve.

This is not limited to the investigation system. Any task in any
PLAN.md can use `[USER]`:

```markdown
- [ ] [USER] Verify the app launches and the menu bar icon appears
- [ ] [USER] Test Ctrl-C, Ctrl-Z, and kill on a live run
```

### Batching subtasks

Mark a parent task with `[BATCH]` to combine all its unchecked
children into a single CLI session:

```markdown
- [ ] [BATCH] mcloop install and uninstall subcommands
  - [ ] Add subcommands to parser with --dry-run flags
  - [ ] Check claude is on PATH, print version
  - [ ] Copy hooks to ~/.mcloop/hooks/
  - [ ] Merge settings.json entries
  - [ ] Prompt for Telegram credentials
  - [ ] [USER] Manual verification
```

McLoop collects all unchecked children up to the first `[USER]`
or `[AUTO]` boundary, combines their text into a single numbered
prompt ("Do all of the following in order: 1. ... 2. ... 3. ..."),
and runs one session. If checks pass, all batched children are
checked off in a single commit. If the batch exhausts its retries,
the parent and every child are marked failed and the run stops —
McLoop deliberately does not fall back to per-subtask execution,
because a batch body is written as a coherent unit whose subtasks
may not stand alone. Between attempts, the batch's uncommitted
changes (including anything it staged) are selectively rolled back
so no unverified edit survives into the next attempt's baseline.

Batching is most effective for late-stage, well-specified tasks
where each subtask is essentially pseudocode. Early-stage tasks
with significant design decisions should not be batched. Without
a `[BATCH]` tag, behavior is unchanged: each subtask runs in its
own session.

### Recording failed approaches

When an approach has been tried and ruled out, add a `[RULEDOUT]`
line under the task. McLoop parses these and injects them into the
task prompt so the agent knows not to repeat them:

```markdown
- [ ] Fix Ctrl-C: prevent claude from stealing the terminal foreground
  [RULEDOUT] pty isolation via pty.openpty(): Ctrl-C still ignored
  [RULEDOUT] tcsetpgrp/_reclaim_foreground: race condition
  - [x] Rewrite _run_session with stdin=DEVNULL
  - [x] Add signal handlers
```

Subtasks inherit `[RULEDOUT]` entries from their parent. The agent
sees the full list of ruled out approaches for the current task and
all its ancestors, with an explicit instruction not to repeat any
of them.

You can add `[RULEDOUT]` lines manually, or McLoop can add them
automatically when you describe a failure during the interrupt
resumption prompt (see [Interrupting and resuming](#interrupting-and-resuming)).

## Bug audit

After all phases complete, McLoop automatically runs two rounds of bug
auditing (unless `--no-audit` is passed). Each round follows the
same cycle:

1. **Find bugs.** A session reads the entire codebase and writes
   findings to `.mcloop/audit-report.md`. Only actual defects are
   included: crashes, incorrect behavior, unhandled errors, and
   security issues. Style issues and refactoring suggestions are
   excluded. If the report already exists, new findings are appended
   rather than replacing what's there.

2. **Verify they are real.** A separate session reads each reported bug
   and checks it against the actual source code. Bugs that are incorrect
   are removed. The terminal shows which bugs were confirmed and which
   were removed with reasons.

3. **Fix them.** A fix session addresses only the confirmed bugs.

4. **Verify the fixes.** A post-fix review session examines the changed
   files to verify the fixes didn't introduce new bugs. If problems are
   found, they're fed back into the fix loop.

5. **Test.** The checks run. If a test fails because of the bug fix,
   the fix session corrects the test.

The second round catches bugs introduced by the first round's fixes.
After both rounds complete, the audit hash is saved.

If McLoop starts and finds an existing `.mcloop/audit-report.md`, it
skips the audit and resumes the fix cycle directly.

The audit report file is distinct from BUGS.md. BUGS.md is the
checkbox-driven backlog the run loop pulls tasks from (populated by the
reviewer and crash diagnostics); `.mcloop/audit-report.md` is the
structured prose output the audit cycle produces and consumes
internally.

To prevent the audit from running on unchanged code, McLoop writes the
current git hash to `.mcloop-last-audit` after a successful audit cycle.
On the next run, if no source files have changed since that hash, the
audit is skipped. Delete `.mcloop-last-audit` to force a re-audit, or
run `mcloop audit` for a standalone audit at any time.

## Investigating bugs

The build/test/audit cycle catches most defects, but some bugs only
appear at runtime: a menu bar icon that vanishes after sleep, a
crash triggered by specific user input, a deadlock under load.
These require a different approach. You need to reproduce the
problem, observe what happens, form hypotheses, and eliminate them
one by one. `mcloop investigate` does this.

```bash
mcloop investigate "menu bar icon disappears after wake from sleep"
mcloop investigate --log ~/Library/Logs/DiagnosticReports/MyApp-*.ips
cat traceback.txt | mcloop investigate "segfault on resize"
```

McLoop gathers bug context from every source it can find: the
description you provide, macOS crash reports from
`~/Library/Logs/DiagnosticReports/`, the most recent mcloop task
log, a log file you point to with `--log`, and anything piped to
stdin. It then searches the web for the specific errors, stack
traces, and symptoms in the bug report. If the crash log mentions
`EXC_BAD_ACCESS` in `NSStatusBarButton`, it searches for that. If
the traceback shows a specific framework API failing, it searches
for known issues with that API. This is how a person would debug:
start by understanding what other people have encountered with the
same symptoms before writing any code.

From this context, McLoop generates an investigation plan that
follows a strict debugging playbook:

1. **Reproduce** the problem with a minimal trigger.
2. **Instrument** at stage boundaries to narrow the location.
3. **Isolate** subsystems with standalone probes.
4. **Inspect** live runtime behavior (process sampling, crash
   reports, UI state).
5. **Fix** the production code only after the cause is confirmed.
6. **Clean up** temporary scaffolding.

The investigation runs in an isolated git worktree
(`../project-investigate-slug/`) so it cannot damage the main
codebase. McLoop creates a branch, copies your project settings,
generates the investigation PLAN.md, and runs it.

Some investigation steps require human observation: "Launch the
app, put the machine to sleep for 10 seconds, wake it, and
describe what you see." These are marked `[USER]` in the plan.
When McLoop reaches one, it pauses with clearly formatted
instructions and waits for you to type your observation at the
terminal. Your response is fed into the next session's context.

Other steps can be performed automatically. McLoop includes a
process monitor that can launch apps, detect crashes and hangs
(via macOS `sample`), and read crash reports. It also includes
an app interaction layer that can click buttons, read UI elements,
and take screenshots using macOS accessibility APIs. Every app
built by McLoop is instrumented with accessibility identifiers
from the start, which makes this programmatic interaction
possible.

Investigation sessions have WebFetch and WebSearch tools enabled
by default so the agent can research APIs and look up known issues.
For regular task sessions, these tools are disabled unless you pass
`--allow-web-tools`.

After the investigation produces a fix, McLoop automatically
launches the app, replays the reproduction steps, and verifies
the app survives without crashing or hanging. If verification
fails, it feeds the new failure back into the investigation for
another round (up to three). If it passes, McLoop shows the diff
and offers to merge the investigation branch back into main.

If the investigation does not fully resolve the bug, McLoop
prints what was learned (from NOTES.md), what tasks remain, and
leaves the worktree in place. Run `mcloop investigate` again
with the same description to resume where it left off.

## Self-healing apps

Every app McLoop builds is automatically instrumented with crash
handlers. You do not need to do anything to enable this. After the
first task that produces a runnable app, McLoop injects
error-catching hooks into the source code. If the app crashes during
normal use, the instrumentation captures the full context and tells
you exactly what to do:

```
[McLoop] Crash captured: SIGABRT in Qwen3ASREngine.loadModel()
  Run mcloop from ~/proj/mcwhisper to fix this bug.
```

The next time you run `mcloop`, it reads the captured errors before
doing anything else:

```
2 runtime bugs detected:

  1. SIGABRT in Qwen3ASREngine.loadModel() -- model path was nil
     when selecting Parakeet TDT model (3 hours ago)

  2. Audio levels stuck at 0.0 during push-to-talk recording,
     waveform never animated (1 hour ago)

Fix these bugs before continuing? [Y/n]
```

If you say yes, McLoop runs a diagnostic session per error, inserts
fix tasks into BUGS.md, and works only those tasks. It does not touch
feature tasks in PLAN.md, start the next phase, or run the
audit cycle. It fixes, verifies (by relaunching the app to confirm the
error no longer occurs), and exits. You run `mcloop` again for feature
work once bugs are clear.

If you say no, McLoop skips the bugs and continues with normal
feature work. The bugs stay in `.mcloop/errors.json` for next time.

Bug tasks (from BUGS.md) are treated differently from feature tasks:

- **Mandatory code changes.** Bug tasks receive a prompt that
  explicitly states the described behavior is confirmed broken and
  code modifications are required. A session that exits without
  changing files is treated as a failure, not as "already satisfied."
  This prevents sessions from falsely concluding a bug is fixed
  because a named function already exists.

- **No auto-check on zero diff.** For feature tasks, if a session
  produces no file changes but all checks pass, mcloop infers the
  work was already done and auto-checks the task. This heuristic
  is disabled for bug tasks. If you filed a bug, it's broken;
  a zero-diff session means the fix wasn't applied.

BUGS.md has absolute priority. If it contains unchecked items,
`find_next` returns those before any feature tasks in PLAN.md.

### How it works

McLoop detects the project language and injects error-catching
code into source files, delimited with markers
(`// mcloop:wrap:begin` / `// mcloop:wrap:end` for Swift,
`# mcloop:wrap:begin` / `# mcloop:wrap:end` for Python). The
canonical wrapper source is stored in `.mcloop/wrap/` so McLoop
can re-inject it if the agent strips the markers during a task.

Swift instrumentation includes `NSSetUncaughtExceptionHandler`,
signal handlers (SIGSEGV, SIGABRT, SIGBUS), and an app-state dump
that captures relevant `@Published` properties at crash time.

Python instrumentation includes `sys.excepthook`, signal handlers,
and logging integration that captures unhandled exceptions with
full tracebacks and local variables in the crashing frame.

Both write structured error reports to `.mcloop/errors.json` with
stack traces, app state, timestamps, crash location, and a one-line
description. The project directory path is baked into the handler
at injection time so the crash message can tell the user where to
run mcloop.

After every task that modifies instrumented source files, McLoop
checks whether the markers are intact and re-injects from
`.mcloop/wrap/` if they were removed. The wrapper survives Claude
Code edits automatically.

The same error gets at most three diagnostic attempts; when a fourth
would begin, McLoop marks it unresolvable and prints the context.
The run aborts only when every open error is unresolvable —
otherwise it continues, skipping the stuck one.

To instrument a project that was NOT built by McLoop, use
`mcloop wrap` manually from that project's directory.

## Requirement review before completion

Projects with `SOFTWARE_DESIGN.md` require a task review before McLoop commits
completion or checks off coding tasks. This applies to every source language,
including declared command acceptance, legacy checks and batches. Other projects
can enable it explicitly. Automated observations and human acceptance tasks keep
their existing handling.

Configure the reviewer in `.mcloop/config.json` or `~/.mcloop/config.json`:

```json
{
  "task_review": {
    "enabled": true,
    "model": "z-ai/glm-5.3-flash",
    "base_url": "https://openrouter.ai/api/v1",
    "api_key_env": "OPENROUTER_API_KEY",
    "documents": ["SPEC.md", "SOFTWARE_DESIGN.md"]
  }
}
```

Use a different model from the editor. The endpoint accepts OpenAI-compatible
chat completions. Credentials come from the named environment variable.
Configuration and accepted documents are captured before editing begins.
Missing configuration stops the run before an editing session starts.
`"enabled": false` explicitly disables this check. Projects without
`SOFTWARE_DESIGN.md` retain their existing behavior unless review is enabled.

McLoop asks the editor to write `.mcloop/task-evidence.json`. Its `requirements`
array maps each task obligation to `design`, `implementation`, and `verification`
references. Use a file path, `relative/path#symbol`, or a Markdown heading such
as `SOFTWARE_DESIGN.md#D-005`. Bob resolves line ranges and assembles the packet.
Python anchors accept a unique bare name or a qualified name such as
`tests.py#OwnershipChecksTests.test_publication`. Qualified names follow enclosing
classes and functions. When several declarations match, Bob supplies the complete
file so the reviewer can examine every candidate.
Python symbols select the complete declaration, including decorators.
Legacy `relative/path:START-END` references remain supported. When the local parser
cannot resolve a code anchor, Bob supplies the complete file and records the
requested anchor and diagnostic in `anchor_resolution`. The reviewer must assess
the requirement from the contents without assuming that symbol exists. Missing
files, invalid line ranges and unresolved design headings still block assembly.
The editor need not count lines or bytes,
inspect Bob's implementation or write packet-assembly scripts.

Bob sends the resolved contents with the full task and its changes. Bob assigns each
requirement an ID and requires one assessment per ID. The reviewer need not
repeat the requirement wording; missing, duplicate or unknown IDs block completion.
Declaration-only work may cite declarations for inspection. Behavioral claims need supporting
assertions or observations. A module-name smoke test cannot establish that port
signatures implement an accepted contract.

Each review uses no tools. A transient timeout, connection failure or HTTP
408/429/500/502/503/504 response permits one retry with unchanged inputs.
`Retry-After` values longer than five seconds and authentication errors stop the
request stage. Incomplete JSON, missing requirement assessments and responses
ending with `finish_reason: length` also permit one retry, using 9,000 output
tokens. Transport and verdict retries have separate allowances, with at most
three requests per part. The initial request allows 3,000 output tokens.
After an incomplete response, Bob records the 9,000-token allowance for that
exact part, model, endpoint and review instructions. Resuming unchanged input
uses that allowance immediately. A response that exhausts 9,000 tokens stops
the part; Bob does not repeat it with the same limit. Partial responses cannot pass.
OpenRouter requests use low reasoning effort and JSON output; reasoning consumes
part of the output allowance.

The default per-request input budget is 256,000 UTF-8 bytes. Set
`task_review.max_input_bytes` in `.mcloop/config.json` to change it, from 1 through
1,024,000 bytes. Bob partitions oversized packets into at most four parts. It first
tries supplying all requirements and cited passages to every part. If that does
not fit, it assigns requirements to parts, keeping each requirement's complete
cited context and supplying all cited design passages to every part. Each part
also receives the complete task and requirement inventory. Changed files are
distributed across the parts; a count and digest identify the complete change set
without repeating thousands of paths in every request.

For this second form, paths share directory prefixes, and generated JSON under
`evidence/` shares repeated field names and string values through decoding tables.
Every report field and value remains available, including failed observations.
The original report text remains in the receipt. Source content is unchanged by
this encoding. Bob checks the reconstructed reports, changed-file coverage and
requirement coverage before sending the requests. Every part must accept, and
the combined verdict must assess every requirement. If complete contexts and
changes still cannot fit, assembly returns a diagnostic for evidence repair.
It never silently discards a change or a cited passage.
The provider can impose a lower context limit than the configured byte budget.

A review admits no further requests after ten minutes. Each network operation has
a 180-second process deadline, including response reads and keepalives. An
in-flight operation may outlast the ten-minute admission deadline, so request
time is bounded by thirteen minutes.
The maximum is twelve requests and 108,000 requested output tokens across four
parts, including retries and previously increased allowances. These are request
ceilings; receipts record actual returned usage. Provider charges can be unknown after a timeout.
Receipts record each attempt before transmission and retain returned usage.
Completed review parts are cached by packet, reviewer endpoint/model and review
instructions. An interrupted later part does not require repeating earlier parts
when their inputs remain unchanged.
New source and test files are supplied in full. Uncited `.log` files under
`evidence/` carry a complete-file hash and byte count, plus their last 4,000 bytes.
The packet states the omitted byte count. Full logs stay in the project, and any
change to their contents invalidates the review. Cited logs keep every cited
passage. A log excerpt does not establish that omitted output contains no errors;
McLoop's separately recorded check result establishes the command outcome.
For existing files, Bob uses a complete unified
diff with 20 lines of surrounding context when the diff and every cited passage
are smaller than the full file. Removed lines remain visible in the diff.
Cited passages are included in full even when they fall outside its hunks.
A hash of the complete current file detects changes during review, including
changes outside the supplied context. The reviewer must reject when the supplied
context cannot support a judgment. This selection is independent of the input
budget; partitioning uses the assembled content without weakening its coverage.
Python symbols use Python's parser. Swift symbols use `swiftc -frontend -dump-parse`
to select complete declarations, retaining their enclosing type or extension.
Swift anchors support initializers, destructors, properties, subscripts, enum cases
and associated types as well as functions and named types.
With the compiler available, qualified anchors such as `Checks.test_publication`
distinguish methods declared in different types. Overloads sharing the same
enclosing declaration supply that complete declaration once, including every
overload. Matches in different declarations supply the complete file.
Compiler results are cached within the process. Conditional compilation, missing
compiler support or unrecognized parse output preserves the whole file.
Qualified symbols keep the packet smaller. Other languages retain whole-file context.
Repeated and overlapping references share one excerpt; all cited lines remain included. A citation into a file supplied in full points to
that content, so its text is not sent again as an excerpt.
A substantive rejection or an evidence assembly error receives one editor repair
attempt when the task's retry allowance permits it. Single tasks and batches use
the same repair limit. Findings are returned to the editor with instructions to
preserve accepted contracts and assertions. The repaired work must pass checks
and independent review. Exhausted provider or response retries leave the task
pending with completed work preserved.

Successful checks are saved under `.mcloop/checkpoints/checks/` with their command,
full output and fingerprints of project files, executable metadata, review
configuration and process environment. Ignored files are fingerprinted too,
except McLoop state and logs. Their contents are hashed locally and are not
added to the review packet. Unchanged inputs reuse the observed result without executing checks
again or generating another set of evidence files. Changes invalidate that result.
Failed checks are never cached. Review verdicts are retained separately under
`.mcloop/review-cache/`; a cached verdict must still validate against its packet.

The reviewer receives McLoop's check command and result after editing, alongside
the implementation evidence. Editor notes about tests left unrun in that session
therefore do not erase subsequent check results. The packet includes up to 4,000
bytes from the end of check output and states any omitted byte count. The review
receipt retains the full output. Waivers keep their waiver designation; a passing
command does not establish that its assertions match the accepted design.

The `.mcloop/review-resume/` checkpoint retains the original baseline, editor model
and a fingerprint of project files and review policy. It survives a startup Git
checkpoint and permits edits to `.mcloop/task-evidence.json`. Editing is saved
before checks, and the checkpoint is refreshed after checks finish. Changes to code, tests,
accepted documents or review policy require a fresh editor attempt. For new
checkpoints, changing only `max_input_bytes` preserves completed editing. A checkpoint
is never evidence of acceptance. Review fingerprints cover the `task_review`
settings, so editor-chain, timeout and formatting changes do not invalidate review.
Changes to frozen review settings or accepted documents block without launching
a code-repair attempt. Compatible older editor checkpoints remain resumable. Check-result caches from
the old fingerprint format are recomputed once.
Existing `mcloop recover` handling still applies
after an unclean interruption.
Results and the reviewed packet are saved under `.mcloop/task-reviews/`.
Receipts retain provider response IDs, model names and the complete `usage` object
when supplied. That includes token counts, cache accounting and provider-reported
cost fields. Usage is also printed after review. Missing accounting is left absent;
Bob does not estimate token counts from bytes. Accounting survives malformed
verdicts and responses stopped by the output limit.

The reviewer assesses evidence selected by the editor and can miss an omitted
constraint. Its judgment supplements the executed checks. Neither establishes
software correctness. Hardware and human checks remain necessary where the
design requires them. The background reviewer below continues to serve its
separate role after commits.

## Continuous code reviewer

McLoop can run a second AI model as a reviewer on every commit. After
each successful commit, McLoop spawns a background process that sends
the diff out for review. The reviewer checks for bugs, logic errors,
unhandled exceptions, resource leaks, and missing edge cases. This
never blocks the main loop. The review runs in a detached subprocess
while McLoop continues to the next task.

Three review backends ship today, selected by the `backend` field in
the reviewer config:

- `rest` (the default): hits any OpenAI-compatible HTTP endpoint
  (OpenRouter, a direct provider API, Ollama). Requires `base_url`
  in the config and `OPENROUTER_API_KEY` in the environment. Bills
  per token through whichever endpoint you point it at.
- `claude_code` and `codex` use the Orchestra text adapters. They follow
  the [session billing choice](#session-environment). A separately launched
  background reviewer reads the saved user default.

Findings are written to `.mcloop/reviews/` as JSON. At the start of
each loop iteration, McLoop collects any completed reviews. Low- and
medium-confidence findings are added to the rolling session context so
the next task is aware of them. If a single commit produces three or
more high-confidence error-severity findings, McLoop escalates by
appending a fix task to BUGS.md, which has absolute priority over
feature tasks in PLAN.md.

The reviewer sends both the diff and the enclosing functions from
each changed file (imports plus only the functions containing
changes, with line numbers). This gives the model enough context to
avoid false positives about undefined variables or missing imports
without sending entire files.

The reviewer is disabled by default. To enable it, add a `reviewer`
section to `.mcloop/config.json` in your project directory with
`"enabled": true`. The required fields depend on the backend.

Rest backend (the default when `backend` is omitted):

```json
{
  "reviewer": {
    "enabled": true,
    "model": "deepseek/deepseek-v3.2",
    "base_url": "https://openrouter.ai/api/v1"
  }
}
```

```bash
export OPENROUTER_API_KEY=your-key-here
```

Claude Code subscription backend:

```json
{
  "reviewer": {
    "enabled": true,
    "backend": "claude_code",
    "model": "claude-opus-4-7"
  }
}
```

Codex (ChatGPT subscription) backend:

```json
{
  "reviewer": {
    "enabled": true,
    "backend": "codex",
    "model": "gpt-6.2-astra"
  }
}
```

The two subscription backends do not consume API tokens. They reuse
the auth your `claude` or `codex` CLI already holds, so you pay once
through the subscription rather than per-review. The `base_url` and
`OPENROUTER_API_KEY` fields are ignored for these backends.

Alternatively, pass `--reviewer` on the command line to enable the
reviewer without setting `"enabled": true` in the config.

For the rest backend, any OpenAI-compatible endpoint works:
[OpenRouter](https://openrouter.ai), a direct provider API, or a
local server like [Ollama](https://ollama.com) (set `base_url` to
`http://localhost:11434/v1` and `OPENROUTER_API_KEY` to any non-empty
string). The model is your choice. A fast, cheap model works well
since it only reviews diffs and surrounding functions, not full
codebases.

McLoop prints the reviewer status at startup when configured. The
status format depends on the backend: `Reviewer: deepseek/deepseek-v3.2
via openrouter.ai (API key set)` for rest, `Reviewer: gpt-6.2-astra via
Codex (subscription)` for codex, `Reviewer: claude-opus-4-7 via Claude
Code (subscription)` for claude_code. Stale review files older than 24
hours are cleaned up automatically.

If an application's [provider switches](#provider-switches-from-an-application)
turn the reviewer's provider off, McLoop records the review in
`.mcloop/skipped-reviews/` and sends nothing. It runs that review once, against
its original commit, when it next works on a task with the provider available.
Several run one at a time. An attempt that was cut off after it started is not
repeated, because it may already have been sent.

A reviewer request that fails is currently reported as a review without
findings.

## Multi-model coding patterns via Orchestra

McLoop can route the per-edit invocation through
[Orchestra](https://github.com/mhcoen/bob/tree/main/packages/orchestra),
a deterministic runner that coordinates multiple models per coding
decision. Instead of one model writing each fix, two or three text
models advise on the approach before a single edit-capable model
performs the actual file changes. The outer loop (retry, rate-limit
detection, success classification, Telegram approval, audit cycle) is
unchanged. Only the inner edit invocation goes through Orchestra.

Three patterns ship out of the box:

- **`single`**: one edit-agent performs the edit. Equivalent to the
  default direct backend; useful as a parity baseline.
- **`draft_then_adjudicate`**: a text-role drafts the approach, a
  second text-role adjudicates or rewrites it, then one edit-agent
  performs the edit. Three model calls per edit attempt.
- **`propose_critique_synthesize`**: a text-role proposes, a
  text-role critiques, a text-role synthesizes, then one edit-agent
  performs the edit. Four model calls per edit attempt.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/draft_then_adjudicate.png" alt="Draft then Adjudicate architecture" width="75%">
</p>

Draft then Adjudicate, illustrated above, is the natural default for
McLoop. The drafter writes a candidate edit; the adjudicator reads
the drafter's output with the original problem statement in hand and
revises before any file is touched. The edit-agent at the end is the
only invocation that mutates the workspace.

For every pattern, exactly one invocation per attempt mutates the
workspace; the earlier roles produce text-only advice that the
final edit-agent receives in its prompt. This avoids needing
multi-writer arbitration, which Orchestra defers.

### Why this helps

The single-model failure mode that costs McLoop the most retries is
"confident draft, wrong approach." A model produces an edit that
looks reasonable, makes the change, fails the checks, then retries
with a slightly different version of the same wrong idea. A
separate adjudicator reading the draft with the original problem
statement in hand catches a class of these mistakes before any
file is touched.

A small example illustrates the idea:

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/mcloop/design/images/model-bug-finding-matrix.png" alt="Bug-finding scorecard" width="75%">
</p>

In this one example, Kimi and Opus surfaced different bugs, which is the kind of
complementarity `draft_then_adjudicate` is meant to exploit. One run on one
codebase is not evidence that any particular pairing generalizes; rerun before
relying on it. The orchestra README has the longer discussion at
[Choosing model bindings](https://github.com/mhcoen/bob/tree/main/packages/orchestra#choosing-model-bindings).

### Enabling Orchestra

Orchestra is enabled by configuring it once at `~/.orchestra/config.json`.
McLoop reads that global config to decide whether to dispatch the inner
edit through orchestra. The selection rules are simple. If the global
config declares a `code_edit` workflow with a pattern other than
`direct`, McLoop dispatches through orchestra. If the workflow is
absent or set to `direct`, McLoop uses the direct backend. Any error
loading the config falls back to direct with a stderr warning so a
misconfigured environment still makes progress.

Both Claude Code and Codex coding sessions use this dispatch. The selected
coding chain tier supplies the editor's adapter and model for that attempt.
Other workflow roles retain their configured models. Switching adapters resets
adapter-specific tools and parameters to their defaults. An explicit custom
`allowed_tools` list uses the direct backend and prints a bypass warning.

A project-local `<project>/.orchestra/config.json` is supported as an
advanced override for individual projects that genuinely need
different bindings, but most setups should not use one. When McLoop
sees a project-local file at the start of a run, it prints a
multi-line banner to stderr that names the file and reminds the user
that the project is shadowing the global config. Delete the local
file if the override was unintended. `mcloop install` performs the
same check at install time and surfaces the banner there too, so an
accidental override does not slip past install.

If you created the local file deliberately, run
`mcloop ack-orchestra-override` from the project directory to
acknowledge it. The command writes a sha256 fingerprint of the
local config bytes to `<project>/.mcloop/orchestra-override-ack`
and silences the per-run banner from then on. Edits to the local
config change the fingerprint, invalidate the ack, and the banner
returns on the next run until you re-acknowledge.

Prerequisites:

- Install orchestra in the same Python environment as mcloop. If you
  cloned the bob workspace, `uv sync --locked --all-packages` already handles this; otherwise
  `pip install -e /path/to/orchestra`. McLoop imports orchestra
  directly via `from orchestra import run_workflow`. There is no
  subprocess boundary; orchestra has to be importable.
- A populated `~/.orchestra/config.json` with role bindings and the
  workflow pattern you want.

Minimal global config that wires `code_edit` to the
`draft_then_adjudicate` pattern with sensible defaults:

```json
{
  "roles": {
    "drafter":     { "adapter": "claude_code_text",  "model": "kimi-k3.1-pro", "parameters": {} },
    "adjudicator": { "adapter": "claude_code_text",  "model": "opus",     "parameters": {} },
    "editor":      { "adapter": "claude_code_agent", "model": "opus",     "tools": "default", "parameters": {} }
  },
  "workflows": {
    "code_edit": { "pattern": "draft_then_adjudicate" }
  }
}
```

Save that to `~/.orchestra/config.json` and every project mcloop runs
against will pick it up. No per-project setup is required.

The `claude_code_text` adapter runs Claude Code in a constrained,
read-only configuration (no Edit, Write, Bash, or web tools). Only
the `claude_code_agent` adapter for the `editor` role mutates the
workspace. This is the workflow contract: text roles advise, the
agent role acts.

Orchestra also ships `codex_text` and `codex_agent` adapters that
run OpenAI Codex through a ChatGPT subscription, with no API
tokens consumed. They follow the same contract — `codex_text` is
read-only, `codex_agent` mutates the workspace under
`--sandbox workspace-write`. Any role in any pattern can be bound
to Codex by swapping the adapter name. For example, a Codex-driven
drafter with a Claude adjudicator:

```json
{
  "roles": {
    "drafter":     { "adapter": "codex_text",        "model": "gpt-6.2-astra",  "parameters": {} },
    "adjudicator": { "adapter": "claude_code_text",  "model": "opus",     "parameters": {} },
    "editor":      { "adapter": "claude_code_agent", "model": "opus",     "tools": "default", "parameters": {} }
  }
}
```

This is the cross-vendor feedback loop multi-model architectures are
designed for: the drafter and adjudicator come from different model
families, with different training data and different failure modes,
so each catches mistakes the other misses.

To run the same pattern on a different model mix without editing
the global config, use `role_overrides` in the project config:

```json
{
  "workflows": {
    "code_edit": {
      "pattern": "draft_then_adjudicate",
      "role_overrides": {
        "drafter": { "model": "deepseek-v4-pro" }
      }
    }
  }
}
```

Overrides replace top-level binding keys for that workflow only.
See orchestra's README for the full two-tier merge rules.

### Verifying the integration

After enabling orchestra, mcloop's per-task log file shows
additional records when the orchestra backend ran (state
transitions, per-state durations, per-model invocation summaries).
The `CodeEditResult` mcloop receives back carries the same
`success`, `exit_code`, `log_path`, and `changed_files` fields the
direct backend produces, so retry and rate-limit logic are
unchanged. If the orchestra backend produces a structured summary,
mcloop surfaces it in the run summary at `.mcloop/runs/latest.json`
under the task's entry.

To opt out for a single project after enabling, set the pattern to
`"direct"`:

```json
{
  "workflows": {
    "code_edit": { "pattern": "direct" }
  }
}
```

McLoop falls back to the direct backend with no behavior change
from that project's perspective.

### Bug verification

The `bug_verify` workflow uses the same wiring shape but is not yet
available in orchestra's packaged workflow set. Until it lands,
leave `bug_verify` out of the project config (or explicitly set
`"pattern": "direct"`); the direct bug-verify path remains the
working default.

Note that orchestra's `orchestra run <workflow.orc>` CLI is
restricted to mock, human, and shell workflows; packaged workflows
that use `agent` actors or built-in transforms must go through the
verb surface or the library API. Mcloop uses the library API
(`from orchestra import run_workflow`) and is unaffected, but it is
worth knowing if you are exploring orchestra workflows directly
from a shell.

### Cost and latency

Multi-role patterns multiply the per-edit token usage and wall
clock by the number of roles. `draft_then_adjudicate` is roughly
3x a single-model edit; `propose_critique_synthesize` is roughly
4x. The retries-saved benefit has to outweigh that cost for the
pattern to pay off. Run on a representative task batch and
compare the run summaries before deciding which pattern to keep
on for production work.

### Beyond the per-edit patterns

McLoop only uses the three per-edit patterns above, but Orchestra is
a general workflow runner. The same machinery expresses much more
elaborate architectures. Two examples — neither currently wired into
McLoop, but available as part of Orchestra's library — show what the
shape can do.

**Council.** A framer reformulates the question. Five lens advisors
(contrarian, first principles, expansionist, outsider, executor)
answer in parallel. A chairman receives the panel outputs with their
roles known and synthesizes a verdict. Seven model calls per
invocation.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/council.png" alt="Council architecture" width="85%">
</p>

**Anonymous Reviewers.** A framer reformulates the question. Five
panelists (typically different models, or the same model under
different prompts) answer in parallel. Their outputs are anonymized
to letters A through E. Five reviewers critique the anonymized
panel. A synthesizer reconciles the reviews into a verdict. Twelve
model calls per invocation. Useful when the goal is to evaluate the
substance of competing answers without knowing which model or which
role produced each one.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/anonymous_reviewers.png" alt="Anonymous Reviewers architecture" width="85%">
</p>

**Iterate Until Acceptable** *(under development)*. A responder
writes a draft. A judge decides whether it is good enough. If not,
the judge sends it back with feedback for another round, capped at N
rounds. The responder and judge slots are themselves workflows — a
council can play the responder, a draft-then-adjudicate pair can play
the judge. The substitutability is the point.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/iterate_until_acceptable.png" alt="Iterate Until Acceptable architecture" width="90%">
</p>

These exist to illustrate that the per-edit patterns McLoop uses
today are the simple end of what Orchestra can express. Whether any
of these architectures are worth the cost for a given coding task is
an empirical question — measure before relying on one.

## Syncing PLAN.md

Run `mcloop sync` to reconcile PLAN.md with the actual codebase. This
launches a session that reads the project files, git history, and
existing plan, then:

1. Appends checked items for any features, fixes, or changes reflected in the
   code but not yet in PLAN.md, matching the granularity of existing items.
2. Checks off unchecked items that are already implemented in the codebase.
3. Flags problems: checked items with no corresponding code, and descriptions
   that have drifted from what the code actually does.

Before writing, McLoop shows a diff of the proposed changes and asks for
confirmation. No existing items are deleted, and all mutations go through the
deterministic planfile API so the file's canonical structure and task IDs are
preserved.

Use `mcloop sync --dry-run` to see the proposed changes without modifying
PLAN.md.

This is useful for keeping PLAN.md accurate after manual edits,
interactive sessions, or any other changes made outside McLoop.

## Summary and whitelist suggestions

When McLoop finishes (whether all tasks completed or one failed), it prints a
summary showing completed tasks with elapsed times, the failed task with error
details, remaining task count, and total elapsed time.

If you approved any commands via Telegram during the run, McLoop suggests
adding them to your allowlist in the format used by `settings.json`. Dangerous
commands (like `rm`, `sudo`, `chmod`) are never suggested even if approved.

## Phase acceptance

A phase needs an executed check or an explicit human decision on its own
tasks. McLoop matches evidence to the phase, task ID, instructions and
current checkbox. A checked box from a previous run alone provides no
proof. On resume, add or rerun an applicable check if proof is missing.
A final read-only observation or waiver without evidence stays pending.

Place checks on individual tasks. A parent closes automatically when its
children finish. For a window check, declare the expected result in the plan.

```markdown
- [ ] T-000001: [AUTO:window_exists] Recorder [expect: present]
- [ ] T-000002: [USER] Reopen the recording and confirm that all 12 seconds play.
```

Use `[expect: absent]` for a running process with zero windows. If inspection
fails or the expectation is missing, the task remains open. Name-based
checks test window presence only. Use a dedicated command for build-specific
assertions. Launching, clicking, capturing an image and collecting text are
observations. For a browser text observation, supply the URL on the step.
A command check needs a successful exit and a complete, passing result
if it emits a structured `checks` report. A human check requires an
observation and an explicit yes.

## Visual verification

Use bin/appshot to capture one isolated macOS window for inspection.
With --launch, the owner PID and executable must match the new process.
Name-only capture is diagnostic. Ambiguous windows, a changed window
identity or a failed capture leave the destination untouched. There is
no fallback to a desktop rectangle. The helper requires Swift and
macOS Screen Recording permission.

```bash
bin/appshot "AppName" screenshot.png
bin/appshot "AppName" screenshot.png --launch .build/debug/AppName
bin/appshot "AppName" screenshot.png --wait 2
bin/appshot "AppName" screenshot.png --setup 'tell app "AppName" to activate'
```

Claude Code sessions are instructed via CLAUDE.md to use appshot
for visual verification rather than reinventing screenshot capture.
Requires macOS Screen Recording permission (granted once).

## Implementation notes

During each task session, the agent may notice edge cases, design decisions,
assumptions, potential issues, or anything worth revisiting later. When it
does, it appends a note to `NOTES.md` with the current date and a reference
to the task being worked on (e.g., "[T-000034] Parse Markdown to HTML").

McLoop does not act on NOTES.md. It is purely for you to review between runs.
Notes accumulate chronologically across sessions, giving you a running log of
things the agent thought were worth mentioning but weren't part of the task.
When McLoop finishes, it reminds you if NOTES.md exists.

## Logging

One log file per task attempt in `logs/`, named `{timestamp}_{task-slug}.log`.
Each log captures the full CLI output and exit code.

## Run summaries

Every `run_loop()` invocation writes a JSON summary to
`.mcloop/runs/`. The file is written on all exit paths: success,
failure, and interruption. Two files are produced:

- **`YYYYMMDD_HHMMSS_<run_id>_run-summary.json`** — archive with a random UUID
  identity, so runs starting in the same second do not overwrite one another.
- **`latest.json`** — the last published summary so
  automation has a stable filename to read.

Both files publish atomically. They are separate writes: if updating `latest.json`
fails, the dated record can still exist while `latest.json` describes an older run.
Concurrent publishers use last-writer-wins for `latest.json`; its identity is not
a promise of chronological order. A missing or stale summary does not prove
whether a task committed. Inspect the Git history and task/ledger evidence before
retrying mutations. See [persistence and recovery](../../design/persistence.md).

The summary schema:

| Field | Type | Description |
|---|---|---|
| `run_id` | string | Random UUID hex identity of this summary; stable when republished |
| `run_start` | string | ISO 8601 UTC start time |
| `run_end` | string | ISO 8601 UTC end time |
| `elapsed_seconds` | float | Total wall-clock seconds |
| `mode` | string | `"plan"`, `"bug-only"`, or `"maintain"` |
| `tasks` | array | Per-task entries (see below) |
| `checks` | array | Per-check entries |
| `full_suite_passed` | bool/null | Full test suite result |
| `build_passed` | bool/null | Build result |
| `audit_result` | string/null | `"no_bugs"`, `"fixed"`, `"failed"`, `"skipped"` |
| `terminal_status` | string | `"success"`, `"failure"`, `"interrupted"`, or `"stopped"` |
| `failure_detail` | string | Why the run failed (empty on success) |
| `stop_reason` | string | `"stop_after_stage"` or `"stop_after_one"` when `terminal_status == "stopped"`; empty otherwise |
| `stuck` | array | Task IDs and texts that could not be completed |
| `commit_hashes` | array | Git hashes for all commits produced |

Each task entry contains: `task_id`, `label`, `text`, `outcome`
(`"success"`, `"failed"`, or `"skipped"`), `elapsed` (seconds),
`model`, `attempts`, `commit_hash` (empty if the task did not produce
a commit), plus the backend-parity fields `success`, `exit_code`,
`log_path`, and `changed_files`.

Each check entry contains: `command`, `passed`, and `elapsed`
(seconds).

Summary `run_id` values identify these diagnostic records. They are currently
separate from Plan Ledger run IDs; correlate task IDs and commit hashes when
following evidence across the two stores.

## Token auditing

`bin/mcloop-audit` parses log directories and produces per-task cost
breakdowns including model, turn count, token usage, estimated cost,
and RTK adoption. Pass one or more log directories:

```bash
bin/mcloop-audit ~/proj/mcloop/logs ~/proj/duplo/logs
bin/mcloop-audit ~/proj/*/logs     # Glob all projects
```

Output includes per-task detail, per-project summaries, a grand
total, and an RTK report showing whether commands are being
rewritten through the proxy.

## Session environment

McLoop starts each model client with an allowlist for essential paths,
terminal, locale and proxy settings. It omits provider keys by default and
checks the native client's login before a subscription call. A failed check
stops that route. Merely exporting a key never enables API billing.

See [Bob's billing choices](../../README.md#choosing-how-to-pay-for-model-access)
for the shared user configuration. Put `--api-for-run openai` or
`--api-for-run anthropic` first to authorize that provider for a single
command, including retries. The choice does not persist.

The legacy `"billing": "openrouter"` setting uses Claude Code with
`OPENROUTER_API_KEY` and the OpenRouter endpoint. Native Codex cannot use
this setting. Use a per-provider choice to keep native Codex on subscription.
For third-party endpoints, configure the provider's own token variable.
Executor overrides support `ENABLE_TOOL_SEARCH`, `DISABLE_INTERLEAVED_THINKING`,
`MAX_THINKING_TOKENS` and a third-party `CLAUDE_CONFIG_DIR`.

### CLI backend

mcloop supports two CLI backends: Claude Code (default) and OpenAI
Codex. Set the backend with `--cli` or in `~/.mcloop/config.json`:

```bash
mcloop --cli codex
mcloop --cli codex --model gpt-5.4
```

McLoop's direct-path Codex sessions use
`codex --ask-for-approval on-request --sandbox workspace-write exec`.
The subscription probe uses `--ask-for-approval never --sandbox read-only`.
Both place approval flags before `exec`. (The Orchestra `codex_agent`
adapter spells its policy explicitly as `--ask-for-approval never
--sandbox workspace-write`; `codex_text` deliberately runs
`--sandbox read-only`.) Claude Code sessions use PreToolUse hooks
for permission control instead of an OS-level sandbox.

### Model configuration

Set a default model in `~/.mcloop/config.json` so you don't need
`--model` on every invocation:

```json
{
  "model": "sonnet"
}
```

The `--model` flag overrides the config. If the model is not in
mcloop's known-good list for the active CLI, a warning is printed
but execution continues. Both short aliases (`opus`, `sonnet`,
`haiku`, `opusplan`) and full model strings
(`claude-opus-4-6`, `gpt-5.4`) are accepted.

### Provider switches from an application

An application that starts McLoop or Duplo can set `BOB_PROVIDER_POLICY` to the path
of a JSON file listing the providers and models that are off. The engine reads the file
before each Claude, Codex or direct API request. See `bob_tools/provider_policy.py` for
the format. A supervised run waits at that point and continues when the provider is
available again. A command without supervision stops and sends nothing. The same applies
if the file is missing or damaged.

A switch does not interrupt a client session that has already started. One session can
make several requests of its own.

A rule can name one model, or a model family such as Fable that covers each of its
versions.

A rule marked `soft` is a preference to save a provider. The application can list a
provider and a run ID under `allowed` when someone chooses that provider for one run.
That run then passes the soft rule. Every other rule still holds it, and later runs
wait as before.

The application can also set `BOB_PROVIDER_USAGE` to a JSON list with a command that
updates its usage reading. If the file asks for it, the engine starts that command
before a request, at most every five minutes, and waits at most five seconds. Stopping
the run ends the wait.

Commands you run in a terminal ignore an application's switches unless you set the
variable yourself.

### Model fallover chain

GLM 5.3 is available through Claude Code with `--cli claude --model z-ai/glm-5.3`
and `OPENROUTER_API_KEY`.
It can also be used as a chain entry with `"cli": "claude"` and
`"model": "z-ai/glm-5.3"`. Provider API usage is billed separately from a Claude
subscription.

GLM 5.3 Flash (`z-ai/glm-5.3-flash`) and GPT-5.6 Luna
(`openai/gpt-5.6-luna`) also completed a Swift task through this Claude Code
route. Use the full model identifier with `--cli claude` or in a chain entry.
The [GLM and Luna coding trials](GLM-TRIAL.md) record the fixed tests, session
times and actual provider charges. The trials did not change the default chain.

For unattended runs, configure a model fallover chain in
`~/.mcloop/config.json`. McLoop starts each task on the first enabled
tier. If that tier hits a 5-hour cap, a 7-day cap, a session limit, or
another detected quota/rate limit, McLoop marks that CLI unavailable
and advances to the next enabled tier without waiting for human input.
It waits for reset only when every remaining tier is unavailable.

At startup McLoop probes every configured tier before the first task
and *demotes* — drops for this run — any tier that fails its preflight
check, whether the failure is transient (a quota or rate limit) or
permanent (a model the account cannot use, e.g. a Codex model on a
ChatGPT account that rejects it). As long as one tier passes, the run
proceeds on the survivors; only when every tier fails does McLoop
abort. A temporarily unavailable tier therefore never requires editing
config to disable it — it is skipped automatically and is eligible
again on the next run.

Whenever McLoop substitutes one model for another — a tier demoted at
startup, or a mid-run fallover after a limit or failure — it announces
the switch on both the console and Telegram, naming the model being
left, the model taking over, and the reason. A startup demotion also
names the surviving tiers the run will use. The notification fires once
per actual model change; retries that stay on the same model are
silent.

Each `chain` entry is an object with these fields:

| Field | Type | Description |
|-------|------|-------------|
| `comment` | string, optional | Parsed and ignored. Use it to document why the tier exists. |
| `enabled` | bool, optional | Defaults to `true`. Set `false` to leave a tier in place but skip it. |
| `cli` | `"claude"` or `"codex"` | CLI backend for the tier. |
| `model` | string | Model name passed to that CLI. |
| `executor` | object, optional | Per-tier executor routing config. Same shape as the executor config, plus `use_slug_model` and `env_overrides`. |

Worked three-tier example:

```json
{
  "chain": [
    {
      "comment": "Primary Fable tier. Set enabled=false when you intentionally want to skip subscription Fable and start on another backend.",
      "enabled": true,
      "cli": "claude",
      "model": "fable"
    },
    {
      "comment": "Codex fallover tier for Fable 5-hour or 7-day caps. Set enabled=false for Fable-only runs or when Codex should not touch this repo.",
      "enabled": true,
      "cli": "codex",
      "model": "gpt-6.2-astra"
    },
    {
      "comment": "Kimi direct-provider tier for long unattended fallover. Set enabled=false when MOONSHOT_API_KEY is unavailable or you want to avoid direct-provider routing.",
      "enabled": true,
      "cli": "claude",
      "model": "kimi-k3.1-pro",
      "executor": {
        "base_url": "https://api.moonshot.ai/anthropic",
        "auth_token_env": "MOONSHOT_API_KEY",
        "use_slug_model": false,
        "env_overrides": {
          "ENABLE_TOOL_SEARCH": "false",
          "CLAUDE_CONFIG_DIR": "~/.mcloop/claude-kimi"
        }
      }
    },
    {
      "comment": "DeepSeek direct-provider tier via OpenRouter. Final fallover after Fable, Codex, and Kimi are all unavailable. Set enabled=false when OPENROUTER_API_KEY is unavailable.",
      "enabled": true,
      "cli": "claude",
      "model": "deepseek-v4-pro"
    }
  ]
}
```

The same worked example lives at `packages/mcloop/settings.example.json`
and can be copied to `~/.mcloop/config.json`.

Use `enabled` as the normal way to force a narrower run. For example,
to force Fable-only work while keeping the fallover config ready for
later, leave tier 1 enabled and set tiers 2 and 3 to `false`:

```json
{
  "chain": [
    {
      "comment": "Primary Fable tier. Set enabled=false when you intentionally want to skip subscription Fable and start on another backend.",
      "enabled": true,
      "cli": "claude",
      "model": "fable"
    },
    {
      "comment": "Codex fallover tier for Fable 5-hour or 7-day caps. Set enabled=false for Fable-only runs or when Codex should not touch this repo.",
      "enabled": false,
      "cli": "codex",
      "model": "gpt-6.2-astra"
    },
    {
      "comment": "Kimi direct-provider tier for long unattended fallover. Set enabled=false when MOONSHOT_API_KEY is unavailable or you want to avoid direct-provider routing.",
      "enabled": false,
      "cli": "claude",
      "model": "kimi-k3.1-pro",
      "executor": {
        "base_url": "https://api.moonshot.ai/anthropic",
        "auth_token_env": "MOONSHOT_API_KEY",
        "use_slug_model": false,
        "env_overrides": {
          "ENABLE_TOOL_SEARCH": "false",
          "CLAUDE_CONFIG_DIR": "~/.mcloop/claude-kimi"
        }
      }
    },
    {
      "comment": "DeepSeek direct-provider tier via OpenRouter. Final fallover after Fable, Codex, and Kimi are all unavailable. Set enabled=false when OPENROUTER_API_KEY is unavailable.",
      "enabled": false,
      "cli": "claude",
      "model": "deepseek-v4-pro"
    }
  ]
}
```

The optional `executor` block is applied only to that tier. Set
`use_slug_model` to `false` for direct-provider endpoints, such as
Moonshot, that expect the raw model name (`kimi-k3.1-pro`) instead of an
OpenRouter-style provider slug (`moonshotai/kimi-k3.1-pro`). `env_overrides`
is applied after McLoop's standard provider environment block, so it
can override any generated key or inject provider-specific settings
such as `CLAUDE_CONFIG_DIR`, `DISABLE_INTERLEAVED_THINKING`, and
`MAX_THINKING_TOKENS`. When both a per-tier `chain[].executor` block
and a top-level `executor` block are present, the per-tier block wins
for that tier's invocations.

Command-line flags still take precedence. `--model` collapses the
configured chain to a one-off single-tier run using the selected CLI
and model. With no `chain` key, existing `model` and `fallback_model`
configs continue to work and are converted internally to a two-entry
chain using the same CLI. With neither key present, McLoop defaults to
one tier: `{"cli": "claude", "model": "claude-fable-5-2[1m]"}`.
The `fable` and `fable[1m]` aliases resolve to that same version.
Explicit model selections remain in effect, including Sonnet for the
NOTES.md fallback after two failed DeepSeek attempts.

### Configuration reference

All keys in `~/.mcloop/config.json`:

```json
{
  "cli": "claude",
  "model": "sonnet",
  "billing": "subscription",
  "batch": true,
  "executor": {
    "model": "deepseek/deepseek-v4-pro",
    "provider": "deepseek",
    "base_url": "https://openrouter.ai/api",
    "fallback": {"model": "sonnet"}
  },
  "sync": {
    "model": "deepseek/deepseek-v4-flash",
    "provider": "deepseek",
    "base_url": "https://openrouter.ai/api/v1",
    "fallback": {"model": "haiku"}
  },
  "reviewer": {
    "enabled": true,
    "model": "deepseek/deepseek-v3.2",
    "base_url": "https://openrouter.ai/api/v1"
  }
}
```

The legacy flat `model` key and the project-level `reviewer` section
continue to work when the role-based blocks are absent. When the new
schema is present, each role (executor, sync, reviewer) has independent
`model`, `provider`, `base_url`, and `fallback` settings, so you can run
a cheap model for sync, a stronger model for the executor, and a third
for review.

| Key | Values | Default | Description |
|-----|--------|---------|-------------|
| `cli` | `"claude"`, `"codex"` | `"claude"` | CLI backend. Override with `--cli`. |
| `model` | Any model string | None (CLI default) | Default model. Override with `--model`. |
| `fallback_model` | Any model string | None | Legacy second tier when `chain` is absent. |
| `chain` | Array of objects | Legacy `model` / `fallback_model` chain | Ordered model fallover tiers for unattended quota/session-limit recovery. |
| `chain[].comment` | string | `""` | Self-documenting note, parsed and ignored. |
| `chain[].enabled` | `true`, `false` | `true` | Toggle a tier without deleting it. |
| `chain[].cli` | `"claude"`, `"codex"` | Required | CLI backend for this tier. |
| `chain[].model` | Any model string | Required | Model for this tier. |
| `chain[].executor.auth_token_env` | string | `"OPENROUTER_API_KEY"` | Environment variable to read the bearer token from. Set to `MOONSHOT_API_KEY`, `DEEPSEEK_API_KEY`, etc., when routing to a direct provider. |
| `chain[].executor.base_url` | URL | OpenRouter default | Anthropic-compatible endpoint for this tier. Set to the direct-provider URL (e.g. `https://api.moonshot.ai/anthropic`) to bypass OpenRouter. |
| `chain[].executor.env_overrides` | Object of string keys/values | `{}` | Environment overrides applied after standard provider routing variables. |
| `chain[].executor.use_slug_model` | `true`, `false` | `true` | When `false`, export the raw model string instead of prepending a provider prefix. |
| `billing` | Per-provider object or `"subscription"`, `"api"`, `"openrouter"` | `"subscription"` | User-level [session billing](#session-environment). |
| `batch` | `true`, `false` | `true` | Whether `[BATCH]` tags are honored. Set `false` to run all subtasks individually. |
| `executor.model` | Model string | Falls back to flat `model` | Model used for coding tasks. |
| `executor.provider` | `"deepseek"`, `"moonshotai"`, `"openai"`, ... | None (Anthropic) | Third-party provider for the executor. Set when the model string indicates a non-Anthropic provider. |
| `executor.base_url` | URL | `https://openrouter.ai/api` | Anthropic-compatible endpoint for the executor. |
| `executor.fallback.model` | Model string | None | Fallback model for the executor when the primary fails. |
| `sync.model` | Model string | Falls back to `reviewer.model` | Model used for NOTES.md diff summaries. |
| `sync.provider` | Provider name | None | Provider for the sync endpoint. |
| `sync.base_url` | URL | Falls back to `reviewer.base_url` | OpenAI-compatible endpoint for sync. |
| `sync.fallback.model` | Model string | `"sonnet"` | Model passed to the `claude -p` fallback when the primary sync provider fails. |
| `reviewer.enabled` | `true`, `false` | `false` | Enable background code review. |
| `reviewer.model` | Model string | Required if reviewer enabled | Model for the reviewer endpoint. |
| `reviewer.base_url` | URL | Required if reviewer enabled | OpenAI-compatible API endpoint. |

### Routing Claude Code through a third-party provider

To run the executor against a third-party Anthropic-compatible
endpoint (DeepSeek, Moonshot/Kimi, OpenAI, etc.), drop one of these
shell functions into your `~/.zshrc` or `~/.bashrc`. They start a
shell session with the right environment variables so any
`claude` invocation in that subshell talks to the chosen provider:

```bash
deepseek() {
  ANTHROPIC_BASE_URL="https://openrouter.ai/api" \
  ANTHROPIC_AUTH_TOKEN="$OPENROUTER_API_KEY" \
  ANTHROPIC_MODEL="deepseek/deepseek-v4-pro" \
  ANTHROPIC_DEFAULT_OPUS_MODEL="deepseek/deepseek-v4-pro" \
  ANTHROPIC_DEFAULT_SONNET_MODEL="deepseek/deepseek-v4-pro" \
  ANTHROPIC_DEFAULT_HAIKU_MODEL="deepseek/deepseek-v4-flash" \
  CLAUDE_CODE_SUBAGENT_MODEL="deepseek/deepseek-v4-pro" \
  CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1" \
  ENABLE_TOOL_SEARCH="1" \
  zsh
}

kimi_moonshot_fast() {
  CLAUDE_CONFIG_DIR="$HOME/.claude-kimi-fast" \
  ANTHROPIC_BASE_URL="https://api.moonshot.ai/anthropic/" \
  ANTHROPIC_AUTH_TOKEN="$MOONSHOT_API_KEY" \
  ANTHROPIC_MODEL="kimi-k3.1-pro" \
  ANTHROPIC_DEFAULT_SONNET_MODEL="kimi-k3.1-pro" \
  ANTHROPIC_DEFAULT_OPUS_MODEL="kimi-k3.1-pro" \
  ANTHROPIC_DEFAULT_HAIKU_MODEL="kimi-k3.1-pro" \
  CLAUDE_CODE_SUBAGENT_MODEL="kimi-k3.1-pro" \
  CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
  ENABLE_TOOL_SEARCH=false \
  claude "$@"
}
```

What each variable does:

| Variable | Purpose |
|----------|---------|
| `ANTHROPIC_BASE_URL` | Anthropic-compatible endpoint that receives requests instead of api.anthropic.com. |
| `ANTHROPIC_AUTH_TOKEN` | Bearer token sent to the endpoint. Set this when using OpenRouter or another provider that gives you a non-Anthropic key. |
| `ANTHROPIC_MODEL` | Default model id Claude Code asks for. |
| `ANTHROPIC_DEFAULT_OPUS_MODEL` / `_SONNET_MODEL` / `_HAIKU_MODEL` | Routes the `opus` / `sonnet` / `haiku` aliases to provider-specific model ids so existing prompts keep working. |
| `CLAUDE_CODE_SUBAGENT_MODEL` | Model used when Claude Code spawns sub-agents. |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | Suppresses telemetry calls back to Anthropic when you are not using their API. |
| `CLAUDE_CONFIG_DIR` | Points Claude Code at a separate config directory so the third-party provider's credentials and session state do not collide with the subscription-backed install. |
| `DISABLE_INTERLEAVED_THINKING` | Set to `1` to disable interleaved thinking blocks. Needed only for direct-provider endpoints that do not support the Anthropic thinking schema. Do NOT set it for Kimi K3, which reasons by default and returns thinking blocks over Moonshot's Anthropic-compatible endpoint; suppressing thinking gives up the reasoning its coding scores are measured with, and Kimi Code's managed surface routes a thinking-disabled K3 request to K2.6 outright. |
| `MAX_THINKING_TOKENS` | Set to `0` alongside `DISABLE_INTERLEAVED_THINKING=1` to stop the client from reserving a thinking-token budget on third-party endpoints. Same K3 caveat applies: leave both unset on the Kimi tier. |
| `ENABLE_TOOL_SEARCH` | McLoop and Orchestra set this to `false` for third-party model routes, loading tool definitions upfront. Deferred tools can cause HTTP 400 errors on endpoints that do not support them, including Luna through OpenRouter. An executor `env_overrides` entry can enable it for an endpoint with verified support. |

Inside that subshell, `mcloop` will pick up the variables. mcloop also
applies these variables automatically when the executor model string
matches a third-party provider prefix (`deepseek/`, `moonshotai/`,
`openai/`, `z-ai/`) or one of the short aliases (`deepseek-v4-pro`,
`deepseek-v4-flash`, `kimi-k3.1-pro`); the shell function is for invoking
`claude` interactively outside of mcloop.

## Requirements

- Python >= 3.12
- `git` on PATH (McLoop requires git for checkpointing and recovery)
- `claude` CLI on PATH (or `codex` CLI when using `--cli codex`)
- a configured git remote if you want pushes (no remote = pushes are skipped)
- macOS for iMessage notifications (Telegram works anywhere)
- Playwright (optional, for web app investigation only)

## Security notes

Prompts and model outputs may be persisted in several places McLoop
writes during a run:

- per-task transcript logs under the configured `log_dir` (default
  `logs/`), which capture the full subprocess stdout/stderr
- `.mcloop/active-pid` while a session is running, which carries
  the full command line (including the prompt for the direct path)
- when the direct path is active, the prompt also appears in live
  process listings (`ps` output) for the duration of the inner CLI
  invocation. The orchestra-backed path pipes prompts via stdin and
  does not expose them through `ps`.
- when the orchestra wrapper is in use, the JSONL run log
  (`log.jsonl` under the orchestra run directory) records state
  envelopes and adapter outputs for resume. The orchestra run
  directory is created with mode 0700 and prompt-source snapshots
  are written with mode 0600.

McLoop's own run summaries at `.mcloop/runs/latest.json` and the
dated archives record task IDs, labels, outcomes, elapsed times, model
names, commit hashes, and changed-file lists. They do not contain
prompt or model-output content.

Do not run McLoop against codebases containing live credentials,
customer data, or other sensitive material without first reviewing
what gets persisted and where.

## Development

McLoop lives in the bob workspace alongside its sibling packages (Duplo, Orchestra, bob-tools) and cannot be developed against in isolation — its dependencies (`orchestra`, `bob-tools`, `duplo`) resolve through the workspace, not PyPI.

```bash
git clone https://github.com/mhcoen/bob.git
cd bob
uv sync --locked --all-packages --all-extras
source .venv/bin/activate
```

McLoop, its sibling packages, and all dev dependencies are installed editable in a single `.venv/` at the workspace root. Run lint, format, and tests from the McLoop package directory:

```bash
cd packages/mcloop
ruff check .              # Lint
ruff format --check .     # Format check
pytest                    # Tests
```

## Best practices

McLoop does not require its own API key or tokens, does not extract
or borrow OAuth tokens from the CLI, and does not violate
Anthropic's or OpenAI's Terms of Service. It runs the CLI in a
controlled way through the public `claude -p` or `codex exec`
interface, using whatever plan you already have (Pro, Max, etc.).
There is nothing extra to provision.

That said, McLoop will use your plan allowance aggressively. A single
McLoop run can consume in a few hours what you would normally spread
across days of interactive use. Each task launches a full CLI
session that reads files, writes code, runs tests, and iterates on
failures. The audit cycle after task completion adds further usage.
This is by design, but you should be aware of it.

Practical advice for getting the most out of your allowance:

**Use [RTK](https://github.com/rtk-ai/rtk).**  RTK is a CLI proxy
that compresses command output before it reaches the agent's
context, reducing token consumption by 60-90%. Install it and run
`rtk init --global`. McLoop's Telegram permission hook already
handles RTK-wrapped commands, so no additional configuration is
needed. This is one of the most effective ways to extend your plan
usage.

**Write detailed task descriptions.** Vague tasks cause the agent
to explore, guess, and backtrack, all of which burn tokens. A
well-specified task with clear constraints completes faster and in
fewer tokens. Spend time on the plan.

**Break large tasks into small ones.** Each task gets a fresh
context. A task that tries to do too much will hit context limits,
lose track of what it was doing, and waste retries. Small, focused
tasks complete reliably on the first attempt.

**Whitelist safe commands.** Every command that is not whitelisted
sends you a Telegram notification and idles until you respond.
Whitelisting commands you always approve avoids the interruptions
and keeps sessions moving. McLoop prints whitelist suggestions at
the end of each run.

**Use stages for large projects.** Divide PLAN.md into stages with
`## Stage N:` headers, and run with `--stop-after-stage` when you
want a checkpoint: McLoop then completes one stage and stops, giving
you a chance to test and give feedback before it consumes more of
your allowance on the next stage. (Without the flag it advances
through stages automatically, gating each boundary on the full test
suite and build.)

**Run overnight or during off-peak hours.** If your plan has
time-based rate limits, long McLoop runs benefit from starting when
you are not using the CLI interactively.

**Monitor with `rtk gain`.** If RTK is installed, run `rtk gain`
after a McLoop session to see how many tokens were saved. This helps
you gauge whether the compression is working and how much headroom
you have.

## Suggested reviewer models

The continuous reviewer described above sends diffs to an
OpenAI-compatible REST endpoint. That covers OpenRouter, direct
provider APIs, and local servers like Ollama. Subscription-based
Claude Code and Codex are ALSO supported as reviewer backends: set
`"backend": "claude_code"` or `"backend": "codex"` in the reviewer
config and the review runs through the Orchestra adapters on your
subscription, no API key consumed (see "Three review backends"
above).

The reviewer model does not need to generate code, only read diffs
and identify problems, so strong reasoning matters more than code
generation benchmarks. Cheaper models are practical because the
reviewer runs in the background on every commit.

| Model | Provider | Input /1M | Output /1M | SWE-bench | Context | Notes |
|-------|----------|-----------|------------|-----------|---------|-------|
| DeepSeek V3.2 | OpenRouter | $0.28 | $0.42 | 73.1% | 128K | Best value. 90% cache discount on repeated context. |
| GLM-5 | OpenRouter | $0.72 | $2.30 | 95.8% | 200K | Strongest open model. Near-zero hallucination rate. |
| Kimi K2.6 | OpenRouter | $0.50 | $2.80 | 76.8% | 256K | Highest open-source SWE-bench. Strong at debugging. See note below. |
| Gemini 2.5 Flash | Google | $0.30 | $2.50 | N/A | 1M | Fast, cheap, very large context window. |
| Gemini 2.5 Pro | Google | $1.25 | $10.00 | 63.8% | 1M | Strong reasoning, 1M context. Free tier available. |
| GPT-5.5 | OpenAI | $5.00 | $30.00 | 88.7% | 1M | Frontier OpenAI model. Highest published SWE-bench Verified. |
| Claude Sonnet 4.6 | Anthropic | $3.00 | $15.00 | 79.6% | 200K | For comparison. McLoop's default task executor. |
| Claude Opus 4.6 | Anthropic | $5.00 | $25.00 | 80.8% | 200K | For comparison. Strong but superseded by Opus 4.7. |
| Claude Opus 4.7 | Anthropic | $5.00 | $25.00 | 87.6% | 1M | Current Anthropic frontier. Same input price as 4.6, larger context. |

To use any of these as the reviewer, set the model string in
`.mcloop/config.json`:

```json
{"reviewer": {"enabled": true, "model": "z-ai/glm-5", "base_url": "https://openrouter.ai/api/v1"}}
```

OpenRouter model strings: `deepseek/deepseek-v3.2`, `z-ai/glm-5`,
`moonshotai/kimi-k3.1-pro`, `google/gemini-2.5-flash`,
`google/gemini-2.5-pro`, `openai/gpt-5.6-sol`,
`anthropic/claude-opus-4-7`. Pricing may vary by provider and
change over time. Check [OpenRouter](https://openrouter.ai) for
current rates.

Numbers in the table above come from each provider's published
SWE-bench Verified scores (or, in some cases, the closest available
variant); independent third-party benchmarks differ. Treat them as
order-of-magnitude guides, not as an apples-to-apples ranking. For
a local observation about how these models behaved on this codebase
on one occasion, see the bug-finding example in [Multi-model coding
patterns via Orchestra](#multi-model-coding-patterns-via-orchestra).
It is one data point, not a benchmark.

## License

MIT. See [LICENSE](LICENSE).

## Author

**Michael H. Coen**  
mhcoen@gmail.com | mhcoen@alum.mit.edu  
[@mhcoen](https://github.com/mhcoen)


### Task timing

Each coding-task summary records `timings` in seconds for editing, evidence
assembly, independent review and checks. The terminal prints the same breakdown.
`editor` includes tool execution and provider waits; it is not model inference
time. `approval_wait` measures observed Telegram waits within that editor interval,
so it must not be added to the editor total. Unobserved provider-side approval or
queue delays cannot be separated by these records. Review receipts also retain
assembly, request and validation timings.

Orchestra progress reports show `Last activity (Ns ago)` with the most recent
stream event. A completed command remains labeled completed while its age grows.
A repeated heartbeat does not mean the command is running again.


Editor timeouts, idle kills, repeated-action stops and permission stops preserve
work and end the invocation without restarting the editor. An unanswered Telegram
request stops the session after its approval deadline. Resolve the reported cause
before resuming. Explicit deny and ask rules in the global Claude settings take precedence over
allow rules and session approvals. Repository files cannot grant hook permissions.
Failure summaries include the ends of both stdout and stderr when a command emits
both, so build messages cannot hide the test summary.
