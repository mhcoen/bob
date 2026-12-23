# Bob

<p align="center">
  <img src="images/bob-poster.png" alt="Bob is back. Vibe coding does not have Bob." width="40%">
<p align="center">
<video width="320" height="240" controls>
  <source src="videos/bob_is_back_dont_let_friends_vibe_code.mp4" type="video/mp4">
  Your browser does not support the video tag.
</video>
</p>

Bob puts deliberate software design before autonomous implementation.
It is built for projects that must remain understandable and maintainable
as their requirements change.

Software engineering used to have a guy named Bob. Bob's job was to
look at what you were doing, ask why, and tell you to slow the hell
down. Bob read the spec before the code. Bob read the code before the
commit. Bob read the commit before the deploy. Bob was annoying. Bob
was correct. I miss Bob.

Vibe coding does not have Bob.

Working code is only part of software engineering. A system can meet
immediate requirements while its structure makes later changes expensive.
Designing for maintainability and longevity requires examining assumptions
and dependencies before they become embedded in the implementation.
An agent's ability to generate code or an architecture document does not
establish that this work has been done.

## What Bob actually believes

This is the part that makes Bob different from every coding agent you
have been sold, so it gets said plainly.

A language model is a slot machine that talks. Every call is one
sample: confident, fluent, and wrong often enough to matter. No prompt
fixes this, because it is a property of sampling, not of skill. The
fashionable response is to hand that slot machine *more* control. Let
the agent decide what to do next, manage its own memory, steer its own
loop. Bob thinks that is exactly backwards. You do not put the
unreliable thing in charge of deciding what happens next.

So here is Bob's one rule, the one everything else falls out of:

> **The stochastic actor never holds the control flow. The framework
> is deterministic. The model is sealed inside a replaceable cell with
> a decidable check on the door. Nothing the model produces is trusted
> until something that is not a model has checked it.**

What that buys you, and what nobody shipping a single-agent IDE has:

- **The design is the program.** Plan quality is causally and
  unfakeably linked to output quality, because the agent interprets a
  plan instead of inventing one. A bad plan fails loudly; it cannot be
  charmed into looking good.
- **The repo is the only state.** No hidden conversational memory. The
  process is replayable and crash-proof because there is nothing to
  corrupt that git does not already hold.
- **Disagreement is a primitive, not a product.** Drafting, critique,
  and reconciliation are configuration. Substitutability (a council
  *is* a responder, a pair *is* a judge) is a first-class property,
  not an afterthought bolted on later.
- **The audit runs on evidence.** A typed, deterministic, append-only
  ledger lets a plan be re-derived from execution history. The drift
  detector fires on explicit events, never a hunch, because in a drift
  detector a false positive just trains you to ignore it.

And the part that is easy to miss: **Bob is not a better agent. Bob is
not an agent at all.** Claude Code, Cursor, and the rest of the
autonomous-IDE pack are instances of the exact thing Bob refuses to
do. They let the model drive. They are point tools. Bob is a process
with a position, assembled end to end. There is no peer to line it up
against feature by feature, because the comparison is a category
error: you do not benchmark a seatbelt against a faster car.

None of the individual mechanisms is new, and Bob will be the first to
say so. Acceptance gates are old. Replayable state is old. Ensembling
and adjudication are an active research line. Careful human teams have
always worked this way. A senior reviews the junior's PR, a design
doc gets read before it is committed to, one person finds the bug and
another verifies the fix. The mistake-catching long predates LLMs.
What Bob contributes is the synthesis: those four things, combined
under the single rule that the model never steers, applied across the
whole loop. No piece survives a "show me the prior art" challenge
alone. The combination, end to end, is the contribution, and Bob
would rather state that honestly than oversell it.

The sophistication here is not a clever algorithm. It is the choice of
what to hold fixed: repo-as-only-state, text-file contracts with a
typed marker grammar, design and execution separated by making the
design executable, exactly one mutating step per attempt, a
deterministic projector over an append-only log. A less disciplined
design meets the same requirements with a database, a session manager,
and an orchestration framework, and then cannot survive being killed
mid-run. The restraint is the point.

## Where agents and skills fit

Most readers arrive fluent in a vocabulary Bob does not use. Agents,
skills, hosted schedulers, and managed sandboxes all have obvious
places in other stacks. Three of them are positions Bob took on
purpose. One is a question it has not answered.

**Agents.** In the vendor sense, an agent is the model holding the
control flow. It picks the next action, it decides when to delegate,
and it decides when to stop. Bob's one rule forbids exactly that, so
the absence is a position and not a gap waiting to be closed. Bob does
fan out. Orchestra runs parallel actors in `parallel_thinking` and
`council_four`, but at the workflow level, where every invocation
crosses the executor and lands in the log as a checkable, resumable
event. A subagent spawned inside a single CLI session does model work
that never crosses that chokepoint. It is unlogged and unresumable,
and nothing outside the model has checked it.

**Skills.** A skill is static text loaded on demand. It takes no
control flow, so nothing in the thesis rules it out, and Bob still
does not use one. Conventions live in CLAUDE.md instead, which is the
always-loaded version of the same idea. The tradeoff is real and
unresolved. A manifest is paid on every task whether or not it is
relevant, where a skill is paid only when the model reaches for it.
Turning skills on means adding one entry to the allowed-tools lists
that McLoop and Orchestra's agent adapter deliberately keep mirrored.
Nobody has measured whether it helps. The question is open, and it is
written down here so its absence does not read as an oversight.

**Hosted schedulers.** That role is Vroom's, the layer above McLoop
that owns the backlog, dispatches work, and reads the result. Designed
and partly built. It is not yet closed, and the Status section says
where it stands. The boundary holds either way, because it is an architectural
claim and not a status one. Deciding when to run belongs to the
caller. A managed cron does not invoke McLoop at all. It fires
sessions into a vendor's container, solving the problem from outside
the stack and billing per token against the subscription the fallover
chain exists to protect.

**Hosted sandboxes.** Bob's acceptance gate is your test suite, run on
your working tree, with the diff's own lines proven executed against a
pre-edit baseline. Moving execution into a managed container moves the
gate away from the thing being gated.

The same pattern runs through the rest of this file. Bob is not
missing these primitives. It declined most of them deliberately, and
it says out loud which one it did not.


## Bob's four main interacting components

Each is the rule above applied at a different scale. They interact: McLoop runs against plans Duplo authored, Orchestra wraps McLoop's per-task edits, and McLoop calls Duplo back to re-author the plan when the ledger says the current approach is not working.

[Duplo](packages/duplo/) is Bob developing the design. The design document
should explain why the system has its proposed structure and how that
structure supports anticipated changes. Developing it requires clarifying
requirements and examining alternatives. Responsibilities and interfaces
need explicit boundaries. Assumptions must be exposed, and the consequences
of important tradeoffs considered before implementation begins. The phased
build plan follows from that reasoning.

Tell Duplo what you want, point it at a
product URL, drop in screenshots, PDFs, or a demo video, whatever you
have. Duplo produces a phased build plan. The quality of the output is
a direct function of the quality of the plan, and that is on purpose.
The plan is not notes for the agent. The plan *is* the program; the
agent is just the thing that runs it. Write a vague plan and you get
vague code, plainly, with nowhere for the model to hide it. That is
the incentive to design carefully, which the field has been busy
losing.

[McLoop](packages/mcloop/) is Bob running, testing, and debugging the build while you
sleep or binge Netflix. Autonomous coding sessions for hours or days:
fresh context per task, tests and lint after every change, only clean
code committed, automatic audit when the queue is done. Fresh context
per task is not a performance trick. It is the whole game. The state
is the repository and its git history, nothing else. There is no
private conversation only the model has seen, which is why a `kill -9`
is a shrug instead of a catastrophe. McLoop builds what Duplo
designed, and it never lets the model decide what happens next.

[Orchestra](packages/orchestra/) is grumpy Bob fighting LLM slop. Any single LLM can fail
spectacularly and sound delighted doing it. Bob doesn't like that.
Orchestra hands different models different jobs and makes them argue,
interact, and sing harmonies before anything touches the workspace.
And the argument is not hardcoded: a council can be collapsed to a
single responder, a pair promoted to a judge, a one-model edit swapped
for a five-model brawl, by changing configuration, not by rewriting
anything. Multi-model disagreement is a dial Bob can turn, not a
feature someone soldered on.

Vroom is Bob continually auditing, enhancing, and correcting what
shipped. Vroom runs parallel auditors over the work, coalesces
what they find, and proposes enhancements and corrections from the
evidence. Every run leaves a typed, append-only ledger, so each audit
can be grounded in what actually happened, including the results of
earlier corrections. Eventually Vroom
is Bob running the whole loop himself: proposing changes on branches,
gating them on verification, merging what survives. You sleep through
that too. (How done that actually is: see Status, below. Bob does not
lie about status.)

Bring the kind of skepticism the field used to have before it fired
Bob.

## The Loop

```text
reference material
  -> Duplo: spec and phased plan        (the design becomes the program)
  -> McLoop: implementation, tests, commits   (sealed cells, gated)
  -> Orchestra: multi-model review and judgment  (composed, configurable)
  -> Vroom: continual audit, enhancement, correction  (ledger-driven)
```

Every arrow crosses a check. Nothing stochastic gets across without
passing something deterministic. Vroom keeps the loop running: audit
the work, enhance and correct it, verify the changes, record the results
in the ledger, and audit again.

## Why This Exists

AI coding tools are powerful, but a single model acting alone is not a
software engineering process. It can skip design, miss edge cases,
hallucinate APIs, repeat bad approaches, and commit plausible
nonsense, cheerfully. The problem is not that the model is weak. It
is that nothing deterministic stands between the model's output and
your repository.

A passing test establishes that an implementation met the test's assertions
under the tested conditions. The assertions themselves may encode incorrect
expectations. Tests also leave questions about decomposition and the cost
of future changes unanswered. Bob treats those questions as design work
that continues through implementation and audit.

Bob is the missing process layer:

- design before execution, the plan is the program
- fresh context per task, state is the repo, not a chat log
- tests and lint after every change, a real check on every boundary
- review before trust, independent draws where one gate is not enough
- continual audit, enhancement, and correction, guided by ledger evidence
- explicit recovery when something breaks, because the only state is
  on disk and in git, there is always a defined state to recover to

The point is not to make coding faster at any cost. It is to make
autonomous coding slower where it must be slower and faster where it
can be faster, and to put design back at the front of software
engineering, where it lived before the field stopped writing specs.

## Status (Bob does not lie about this)

- **Duplo, McLoop, Orchestra**, in active use and built with each
  other. Real, used daily, building this.
- **The Plan Ledger**, shipped, in `bob-tools`, with its projector
  and threshold rules. This is the evidence substrate Vroom stands on.
- **Vroom as the fully closed loop**, Bob proposing changes on
  branches, gating them, merging what survives, unattended, is the
  designed end state and is being closed, not yet closed. The
  scaffolding is real; the last quarter of the loop is still being
  wired, and that is stated here on purpose, because epistemic
  discipline is the entire point of the project.

## Demo Flow

1. Start from a product URL, screenshot, PDF, video, or prose request.
2. Use Duplo to produce a spec and phased PLAN.md.
3. Use McLoop to execute the plan task by task.
4. Show tests, lint, commits, notifications, and crash recovery.
5. Use Orchestra to route a decision through multi-model disagreement.
6. Use Vroom to audit an artifact and identify enhancements and corrections.
7. Verify those changes, record the results in the ledger, and repeat the audit.

## Thesis

A coding agent is not a software engineering process. A deterministic
framework that confines, gates, and composes stochastic actors is,
and that framework, not the actors inside it, is where every
correctness guarantee in this system lives. Bob is that framework.
Also, Bob would have caught that bug in review.

## Packages

The bob ecosystem lives in this repository as a uv workspace. Each
tool is a package under `packages/`:

- **[Duplo](packages/duplo/)**, design extraction and phased plan
  generation.
- **[McLoop](packages/mcloop/)**, the autonomous execution loop.
- **[Orchestra](packages/orchestra/)**, the declarative multi-model
  workflow runner.
- **[bob-tools](packages/bob-tools/)**, shared infrastructure; the
  Plan Ledger and the formal `PLAN.md` library live here.
- **Vroom**, post-ship audit and the closing of the loop, part of
  the ecosystem, not yet public.

Each package carries its own README with the full surface and its own
honest status.

Each package also carries its own `PLAN.md`, the canonical,
machine-owned build document that package is developed against. Plans
are per-package, not one global plan: McLoop advances each package's
own `PLAN.md` independently. (Orchestra adopted a `PLAN.md` only late in its development; its
earlier design material still lives under
`packages/orchestra/design/`.)

## Installation

Bob is a uv workspace. With Python 3.12+ and uv installed, clone and sync
all workspace packages, then activate the environment:

```bash
git clone https://github.com/mhcoen/bob.git
cd bob
uv sync --locked --all-packages
source .venv/bin/activate
```

This installs every package (Duplo, McLoop, Orchestra, bob-tools) in
editable mode, with internal cross-package dependencies resolved locally.
Activation puts the CLIs (`duplo`, `mcloop`, `orchestra`, `bob`, `bob-plan`)
on `PATH` for the current shell. You can then change into a separate target
project and run them there. Alternatively, invoke `/path/to/bob/.venv/bin/duplo`
(or another CLI) directly. For development checks, sync with
`uv sync --locked --all-packages --all-extras` to include every package's dev tools.

To add Bob's optional Claude Code hook for token-saving command
compression and remote approval of tool calls, run `bob install` after
syncing. See [Combined Telegram and RTK hook](#combined-telegram-and-rtk-hook)
below.

For contributor verification of built distributions, see the
[installed-wheel smoke test](scripts/README.md). It tests fresh wheel installs
outside the checkout and records remaining installer resource limitations.

Try the [independently verified change example](examples/verified-change/README.md)
to see a correct edit accepted, misleading passing tests rejected, and an
interrupted commit reconciled without repeating the edit. The default walkthrough
uses deterministic editors and makes no model calls.

## Choosing how to pay for model access

McLoop, Orchestra and Duplo default to subscription access for native OpenAI
and Anthropic calls. Bob checks the CLI login before sending a subscription
request. A failed check stops that route. Putting keys in your shell does
not opt you into API billing.

To authorize one provider for one command, put `--api-for-run openai` or
`--api-for-run anthropic` first, before the subcommand or other options.
For example, `mcloop --api-for-run openai --cli codex` allows paid OpenAI
calls throughout that command, including retries. The choice ends when the
command exits. Separate processes and resumed commands need their own
authorization. The flag does not set a spending cap.

To save a default, merge a `billing` entry into your **user** file
`~/.mcloop/config.json`. This example authorizes OpenAI API use by default
and keeps Anthropic on a subscription.

```json
{"billing": {"openai": "api", "anthropic": "subscription"}}
```

An omitted provider defaults to subscription. The older `"billing": "api"`
setting authorizes both providers. A project file cannot grant this permission.
Keep keys out of config files. For paid Codex runs Bob uses `CODEX_API_KEY`,
or maps `OPENAI_API_KEY` to that name if needed. Paid Claude Code runs use
`ANTHROPIC_API_KEY`. Missing credentials stop the selected route. Use API mode
only with trusted projects and tools that can safely handle the credential.

Explicitly routed third-party models such as Kimi and DeepSeek use their own
configured provider credentials. OpenAI and Anthropic models identified by
provider slugs through an intermediary require authorization for the named
provider. An authorization allows the configured route to spend credits.
It does not change account-level overage settings or enable the separate
simulated Bob pilot.

## Subscribe

Subscribe at
[buttondown.com/bringbackbob](https://buttondown.com/bringbackbob)
for releases, demos, and first invitations to use it. Announcements
only.

## Built By

Bob is built by [Michael Coen](https://github.com/mhcoen), a computer
scientist and ML researcher whose work spans software agents,
self-supervised learning, AI security, and LLM infrastructure. He
earned his S.B., S.M., and Ph.D. from MIT, received the Sprowls
Award for outstanding dissertation in computer science, was on the
faculty at the University of Wisconsin-Madison, and co-founded
several fintech startups.

His current work focuses on hardening AI systems and working toward
1,000 useful commits/day on GitHub.

Bob is built with Bob. The system is its own existence proof: a
non-trivial multi-package codebase carried through the
Duplo → McLoop → Orchestra path is the most direct evidence available
that a deterministic framework around stochastic actors produces code
good enough to build the framework.

## Combined Telegram and RTK hook

McLoop installs one Claude Code `PreToolUse` hook that does two jobs.

**Approval.** In a McLoop session, any tool call you have not whitelisted
is sent to Telegram so you can approve or deny it from your phone.

**Compression.** It rewrites shell commands to run through
[RTK](https://github.com/rtk-ai/rtk), a CLI proxy that compresses command
output before it reaches the agent and cuts token use by 60-90%.

It is one hook by design. Both jobs have to run as a `PreToolUse` hook, and
Claude Code does not run two of them together correctly, a known bug
Anthropic refuses to fix. Folding both into one hook sidesteps it. RTK is
optional: when `rtk` is not on `PATH`, compression is skipped and the
Telegram approval still works.

Install the hook with `bob install`. It copies the hook into
`~/.claude/hooks/`, registers it in `~/.claude/settings.json`, backs up your
existing settings, and is safe to run more than once.

## License

Each package carries its own license. The narrative and coordination
material in this workspace, including the abstract, the loop
description, and the framing of the Bob toolchain, is copyright 2026
Michael Coen, all rights reserved.
