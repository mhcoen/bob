# Orchestra

Orchestra is a tool for controlling how multiple LLMs interact. You
declare a workflow — who drafts, who critiques, who reconciles, who
acts — and Orchestra runs it. The workflow is a small declarative
file, and the models, prompts, and parameters are configuration.
Swapping a single-model edit for a draft-then-adjudicate pair, or a
five-model council, is a config change, not a rewrite.

It comes with a library of standard architectures and the ability to
write your own. It is built to be embedded in other systems as a
library, and it has a CLI for direct interactive use.

## Two ways to use it

**As a library, embedded in other tools.** Other systems call
`orchestra.run_workflow(...)` at decision points where one model is
not enough.
[McLoop](https://github.com/mhcoen/bob/tree/main/packages/mcloop)
(an autonomous coding loop) uses Orchestra to route each per-edit
invocation through a draft-then-adjudicate pair or a
propose-critique-synthesize trio instead of a single model.
[Duplo](https://github.com/mhcoen/bob/tree/main/packages/duplo)
(a planning tool) uses it for plan-extraction decisions.
Anything that calls into Orchestra inherits the same workflow library
and configuration surface.

**Directly, from the command line.** A REPL and a verb-style CLI for
testing models, comparing how different patterns answer the same
question, and building intuition for which architectures help on
which problems. This is the right surface when the goal is to
understand what the models do — not to ship something. Configuration
is shared with the library surface, so a binding tested at the CLI
moves into a library consumer unchanged.

## Why Orchestra exists

LLMs make mistakes. They confidently produce wrong answers, miss
edge cases, fixate on bad approaches, and hallucinate facts that
look plausible. Every current model does this, including the
strongest ones. A single model call has no mechanism for catching
these mistakes before they propagate, and the result is exactly the
buggy unmaintainable junk that gives AI-generated code its
reputation.

Multi-model architectures are not an optimization. They are a
requirement for getting usable output from these tools. A drafter
writes; an adjudicator reads the draft with fresh eyes and the
original problem statement, and rewrites what is wrong. A proposer
takes a position; a critic argues against it; a synthesizer
reconciles. A council surfaces a structured set of named
perspectives and a chairman synthesizes them. An iterative loop
refines a draft until it meets a standard. Each of these adds a
checkpoint that catches a class of mistake the prior step would
otherwise ship.

This structure is not novel. Careful human teams already work this
way. A senior engineer reviews a junior's pull request. A design
document goes through multiple readers before being committed to.
A bug report is investigated by one person and verified by another
before code changes. The mistake-catching is the whole point.
Orchestra applies the same structure to LLM workflows because the
alternative — trusting a single model's first output on real coding,
design, and debugging tasks — does not produce maintainable code.

Orchestra exists because this is the difference between LLM tools
you can ship with and LLM tools you cannot.

## Where Orchestra fits

Orchestra is designed to be embeddable in any tool that needs
multi-model coordination, with the configuration surface shared
across all consumers. It ships as a standalone package and runs
fine in isolation — the CLI and REPL are first-class surfaces, not
afterthoughts on a library.

Orchestra is also one of the four packages in the
[bob ecosystem](https://github.com/mhcoen/bob), a deterministic
control plane for stochastic agents. Inside that ecosystem, McLoop
routes per-edit invocations through Orchestra's `code_edit`
workflow, and Duplo routes plan-generation and plan-reauthoring work
through Orchestra's council mode. Both consumers share the global
`~/.orchestra/config.json`, so bindings authored once apply
everywhere.

Nothing about Orchestra requires the rest of bob. Embed it in
anything you build; the workflow library and the configuration
schema are self-contained.

## Models and providers

Orchestra does not necessarily call model APIs directly. It can
drive CLI tools the user already has installed and pays for. The
Claude Code and Codex adapters use subscriptions by default. See
[Bob's billing choices](../../README.md#choosing-how-to-pay-for-model-access)
for the one-run flag and per-provider user defaults. Any
role in any workflow, a Council panelist, a draft-then-adjudicate
drafter, anything, binds to either by name. Set `adapter` to
`claude_code_text` or `claude_code_agent` for Claude Code, or
`codex_text` or `codex_agent` for Codex. One-line example role
binding:

```json
{"roles": {"proposer": {"adapter": "codex_text", "model": "gpt-6.2-astra"}}}
```

The `*_text` adapters are read-only and used for synthesis or
discussion roles. The `*_agent` adapters can edit the workspace and
are used for the single mutating step in a code-edit workflow.
The Claude text adapter selects its built-in tools with `--tools Read,Glob,Grep`.
`--allowedTools` preapproves those tools; it does not remove other tools inherited
from local settings. The adapter also disables inherited MCP servers. See the
[Claude CLI reference](https://code.claude.com/docs/en/cli-usage).

Claude can continue a long response after reaching an output limit. Its final
result record may contain only the last fragment. The adapters assemble text
across explicit `max_tokens` continuations before passing it to the workflow.
Text from earlier tool turns is excluded from that assembly.
If the model restarts an unfinished JSON document, the adapter selects the last
complete document beginning at a message boundary. A prose prefix is preserved.
Interrupting the subprocess wait loop terminates its child process group before
removing the watchdog, so a stopped workflow does not leave the model CLI running.

Codex text calls can remain silent while producing a long response. They use
the configured total call limit for the inactivity timer too. Their response
comes from the CLI's final-message file. A missing final message fails the call;
diagnostic output stays in the local log and cannot become the next design draft.

Third-party models are reached by pointing Claude Code at the
provider's own Anthropic-compatible endpoint: the shipped bindings
route Kimi to `api.moonshot.ai` with `MOONSHOT_API_KEY` and DeepSeek
to `api.deepseek.com` with `DEEPSEEK_API_KEY`, billed per token by
the provider directly. The role binding mechanism is the same
regardless of billing — the model name in the binding determines the
provider, and environment variables determine the endpoint.

Some providers offer free access. Hugging Face's Inference API has a
free tier covering many open-weight models. Google's Gemini has a
free tier with rate limits. Local servers like Ollama are free at the
cost of running the model on your own hardware. Any of these can be
plugged in by pointing the adapter's base URL at the appropriate
endpoint.

DeepSeek and Kimi (Moonshot) deserve a specific mention. Both are
orders of magnitude cheaper per token than Claude Opus or Sonnet,
and on the [bug-finding example](#choosing-model-bindings) below
Kimi found more unique bugs than Opus did. One observation does not
generalize, but the price difference is enough that they are worth
trying for any role where you would otherwise default to a premium
model.

Models currently in development use:

- **Claude Opus** and **Claude Sonnet** (Anthropic, via subscription).
  Used for synthesis-shaped roles where the goal is reconciling or
  judging.
- **Kimi K2.6** (Moonshot, direct endpoint). Used for divergent-thinking
  roles — drafter, proposer, contrarian.
- **DeepSeek V4 Pro** (DeepSeek, direct endpoint). Used as a third
  opinion when confirmation matters more than novelty.

This is a snapshot of what works on this codebase today, not a
recommendation. Model versions change. Providers add and remove
endpoints. Re-evaluate before relying on any specific binding.

## The architectures

These are the patterns that ship today. All of them are concrete
`.orc` files and all of them run on the same executor.

### Single

One model answers. Useful as a parity baseline and for queries where
deliberation is not worth the latency.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/single.png" alt="Single architecture" width="50%">
</p>

### Draft then Adjudicate

A drafter writes a first answer. An adjudicator reviews and revises.
The adjudicator catches the drafter's obvious mistakes before they
ship. Three model calls.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/draft_then_adjudicate.png" alt="Draft then Adjudicate architecture" width="70%">
</p>

### Propose, Critique, Synthesize

A proposer takes a position. A critic argues against it. A
synthesizer reconciles the two. Useful for contested or open-ended
questions where the value comes from the disagreement, not the
agreement. Four model calls.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/propose_critique_synthesize.png" alt="Propose, Critique, Synthesize architecture" width="85%">
</p>

### Council

A framer reformulates the question. Five lens advisors (contrarian,
first principles, expansionist, outsider, executor) answer in
parallel. A chairman receives the panel outputs with their roles
known and synthesizes a verdict. Seven model calls. Useful for
high-leverage decisions where the value comes from a structured
set of named perspectives.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/council.png" alt="Council architecture" width="85%">
</p>

### Anonymous Reviewers

A framer reformulates the question. Five panelists (typically
different models, or the same model under different prompts) answer
in parallel. Their outputs are anonymized to letters A through E.
Five reviewers critique the anonymized panel. A synthesizer
reconciles the reviews into a verdict. Twelve model calls. Useful
when the goal is to evaluate the substance of competing answers
without knowing which model or which role produced each one.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/anonymous_reviewers.png" alt="Anonymous Reviewers architecture" width="85%">
</p>

### Iterate Until Acceptable

A proposer writes a draft, a reviewer critiques it, and a judge
decides whether it is good enough. If not, the judge sends it back
with feedback for another round, capped at N rounds. Each slot is an
ordinary role binding, so any configured model can fill any slot;
composing whole workflows into the slots (a council as the proposer)
is a design direction, not something the shipped `.orc` implements.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/iterate_until_acceptable.png" alt="Iterate Until Acceptable architecture" width="90%">
</p>

### Parallel Thinking

A framer shapes the question, then five panelists analyze it in
parallel. The panelist slots are deliberately underspecified: a
panelist can be doing analysis, summarization, translation, scoring,
or anything else expressible as a prompt. The shipped `.orc` collects
the five perspectives verbatim (the closing step is a bookkeeping
transform, not a synthesis model call) — the caller reads the
panelists' outputs side by side. A reconciler state that synthesizes,
votes, or measures inter-model agreement is a natural extension but
is not part of the shipped workflow.

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/figures/parallel_thinking.png" alt="Parallel Thinking architecture (N=2 and N=3)" width="70%">
</p>

### Custom architectures

The architectures above are the ones in the library. They are not
the ones you are limited to. A workflow is a `.orc` file with named
states, roles, and transitions; the surface syntax is documented in
`design/orchestra-grammar.md`. Writing one looks like writing a small
state machine. The packaged workflows in `orchestra/workflows/` are
the working examples.

The point of the library is not to enumerate every useful pattern.
It is to make the patterns trivial to express, so the interesting
question is not "how do I wire three models together" but "which
three models, with which prompts, for this problem."

## Quick start

Requires Python 3.12+.

Standalone install:

```bash
pip install -e '.[dev]'
```

Or, as part of the bob workspace (which installs Orchestra editable
alongside McLoop, Duplo, and bob-tools in a single `.venv/`):

```bash
git clone https://github.com/mhcoen/bob.git
cd bob
uv sync --locked --all-packages --all-extras
source .venv/bin/activate
```

Create `~/.orchestra/config.json`:

```json
{
  "verbs": {
    "ask":       { "workflow": "ask_single" },
    "refine":    { "workflow": "ask_propose_critique_synthesize" },
    "council":   { "workflow": "ask_council" },
    "anonymous": { "workflow": "ask_anonymous_reviewers" },
    "pair":      { "workflow": "ask_draft_then_adjudicate" }
  },
  "roles": {
    "responder":   { "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "drafter":     { "adapter": "claude_code_text", "model": "kimi-k3.1-pro", "parameters": {} },
    "adjudicator": { "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "proposer":    { "adapter": "claude_code_text", "model": "kimi-k3.1-pro", "parameters": {} },
    "critic":      { "adapter": "claude_code_text", "model": "sonnet", "parameters": {} },
    "synthesizer": { "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "framer":          { "adapter": "claude_code_text", "model": "sonnet", "parameters": {} },
    "contrarian":      { "adapter": "claude_code_text", "model": "kimi-k3.1-pro", "parameters": {} },
    "first_principles":{ "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "expansionist":    { "adapter": "claude_code_text", "model": "sonnet", "parameters": {} },
    "outsider":        { "adapter": "claude_code_text", "model": "kimi-k3.1-pro", "parameters": {} },
    "executor_lens":   { "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "chairman":        { "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "panelist_1":      { "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "panelist_2":      { "adapter": "claude_code_text", "model": "kimi-k3.1-pro", "parameters": {} },
    "panelist_3":      { "adapter": "claude_code_text", "model": "sonnet", "parameters": {} },
    "panelist_4":      { "adapter": "claude_code_text", "model": "deepseek-v4-pro", "parameters": {} },
    "panelist_5":      { "adapter": "claude_code_text", "model": "opus", "parameters": {} },
    "reviewer":        { "adapter": "claude_code_text", "model": "opus", "parameters": {} }
  },
  "workflows": {
    "ask_single":                       { "pattern": "ask_single" },
    "ask_propose_critique_synthesize":  { "pattern": "ask_propose_critique_synthesize" },
    "ask_council":                      { "pattern": "ask_council" },
    "ask_anonymous_reviewers":          { "pattern": "ask_anonymous_reviewers" },
    "ask_draft_then_adjudicate":        { "pattern": "ask_draft_then_adjudicate" }
  }
}
```

Then:

```
orchestra ask what is the capital of france
orchestra pair explain liskov substitution to someone who knows oop basics
orchestra council should I rewrite this service in rust or stay in go
orchestra anonymous which of these three architectures is most defensible
```

The model's response is the only thing printed. The full multi-model
log lands at `~/.orchestra/runs/<run_id>/log.jsonl` if you want to see
the intermediate steps.

Each verb has its own required role bindings. `ask_council` needs
seven (framer, the five lens roles, chairman). `ask_anonymous_reviewers`
needs eight (framer, panelist_1 through panelist_5, reviewer,
synthesizer). The validator rejects an invocation that does not bind
every required role for the chosen workflow. The other conversational
verbs need fewer: `ask` only `responder`; `refine` needs `proposer`,
`critic`, `synthesizer`, and `responder` (a final answer state);
`pair` needs `drafter`, `adjudicator`, and `responder`. Drop the
bindings a workflow does not require.

## CLI surface

### Verb invocations

```
orchestra <verb> <question>
```

No quoting around the question. The verb names a workflow; the rest
of the line is the question. Verbs are user-defined in
`~/.orchestra/config.json` — rename, add, remove freely, with three
reserved names: `run`, `resume`, and `help` are built-in commands and
shadow any same-named verb.

While a verb runs, orchestra prints one line to stderr per role as
each sequential state starts and finishes:

```
$ orchestra council should I rewrite this service in rust
[1/7] framer (claude_code_text:opus) ... starting
[1/7] framer (claude_code_text:opus) ... done in 2.4s
[2-6/7] 5 framer children starting in parallel:
   contrarian (claude_code_text:kimi-k3.1-pro)
   first_principles (claude_code_text:opus)
   expansionist (claude_code_text:sonnet)
   outsider (claude_code_text:kimi-k3.1-pro)
   executor_lens (claude_code_text:opus)
[2-6/7] contrarian done in 4.1s
[2-6/7] expansionist done in 4.8s
[2-6/7] outsider done in 5.2s
[2-6/7] first_principles done in 6.0s
[2-6/7] executor_lens done in 6.3s
[2-6/7] all 5 done, parallel wall-clock 6.3s
[7/7] chairman (claude_code_text:opus) ... starting
[7/7] chairman (claude_code_text:opus) ... done in 5.1s
[final answer prints here on stdout]
```

Parallel groups (fan-out) get a header listing every child binding
up front, individual completion lines as each finishes (in completion
order, not start order), and a closing summary whose elapsed value is
the longest individual child duration (parallel wall-clock), not the
sum.

Stdout still carries only the final answer so piping
`orchestra ask "..." | something` keeps working. The per-state
lines always go to stderr; redirect with `2>/dev/null` when scripting
if you want them silenced for one invocation.

### Interactive REPL

Bare `orchestra` (no arguments) drops you into a prompt:

```
$ orchestra
orchestra REPL. /help for commands, /exit to quit.
orchestra> what is the capital of france
Paris.
orchestra> what about its population
About 2.1 million in the city proper.
orchestra> /use council
workflow -> council
orchestra (council)> should I rewrite this service in rust
[council answer, with the prior two turns threaded in as context]
orchestra (council)> /save session.md
saved 3 turn(s) to session.md
```

The REPL threads the running transcript into each prompt as a
`Prior conversation:` block, so models see what was just discussed.

You can also dispatch a single turn to a different workflow without
switching the session, by typing the workflow name as the first word
of the line:

```
orchestra> council should I rewrite this service in rust
[council answer]
orchestra> what about latency
[ask answer; session workflow is still ask, council was per-turn]
```

Slash commands (in-process, no model calls):

- `/help` — list slash commands and configured workflows.
- `/use [name]` — show or switch the active workflow.
- `/clear` — drop the in-memory transcript.
- `/history` — print the transcript so far.
- `/save <path>` — write the transcript to disk. `.json` for JSON,
  anything else for markdown.
- `/exit`, `/quit` — leave the REPL. Ctrl-D also exits.

A single Ctrl-C cancels the current input line. A second Ctrl-C
within one second exits the REPL.

The REPL also streams the per-state progress lines to stderr while a
verb runs, in the same format the CLI uses. The final answer prints
to stdout.

### Direct workflow execution

Bypass verbs and run a workflow file directly:

```
orchestra run path/to/workflow.orc --input key=value
orchestra resume <run_id>
```

Useful for custom `.orc` files not named in a verb binding, or for
debugging.

`orchestra run` and `orchestra resume` cover text, mock model, human,
and shell states only. Workflows whose states call out to `actor
agent` (Claude Code agent, Codex agent) or `actor transform` (any
registered transform such as `anonymize_outputs`) must be invoked
through the verb surface (`orchestra <verb>`) or through the library
API (`orchestra.run_workflow`). The direct surface refuses such
workflows up front with a targeted error naming the offending
state and kind, so the failure mode is a clear refusal rather than
an opaque "unknown actor backing" message mid-validation.

### Help

```
orchestra help
orchestra help <verb>
```

The first lists every configured verb and the workflow it runs. The
second shows the required roles for that verb's workflow and the
binding configured for each, flagging unbound roles as
`NOT CONFIGURED`.

## Library surface

Embed Orchestra in another tool by importing `run_workflow`:

```python
from pathlib import Path
from orchestra import run_workflow
from orchestra.config import load_config

result = run_workflow(
    "code_edit",
    inputs={
        "instruction": "...",
        "context": "...",
        "prior_errors": "",
        "eliminated": [],
        "project_dir": "/path/to/project",
        "description": "...",
        "task_label": "T1",
        "task_id": "T-000001",
        "check_commands": ["pytest"],
        "is_bug_task": False,
    },
    config=load_config(Path("/path/to/project")),
    invocation_options={
        "model": "opus",
        "timeout": 1800,
        "log_dir": "/path/to/project/logs",
    },
)
print(result.summary)
```

`load_config(project_dir)` returns the merged view of the global and
project configs; `load_config()` with no argument returns the global
config alone. The library API is opaque to where the config came
from — it runs against whatever config object you pass in.

When neither a global nor a project config exists, `code_edit`
defaults to the `single` pattern with a default editor binding so
consumers like McLoop work out of the box without configuration.

McLoop integrates through this surface. See
`design/orchestra-mcloop-integration-plan.md` for the contract.

### Progress reporting (default-on)

`run_workflow` prints per-state progress to stderr by default, in the
same format the CLI uses (sequential `[N/M] role (adapter:model) ...
starting / done in Xs` lines plus parallel-block headers and
per-completion lines for fan-out groups). This makes library calls
visible during integration and active testing.

To suppress, pass `quiet=True`:

```python
result = run_workflow("code_edit", inputs, config, quiet=True)
```

To install a custom reporter (useful when embedding inside a TUI or a
log forwarder), pass `progress_callback`:

```python
from orchestra.progress import ProgressEvent

def my_reporter(event: ProgressEvent) -> None:
    ...  # your handling

result = run_workflow(
    "code_edit", inputs, config, progress_callback=my_reporter
)
```

`quiet=True` always wins over a passed `progress_callback`. Library
consumers control progress visibility through these two arguments;
at the CLI level there is no flag to suppress the per-state lines
(redirect stderr if you need a quiet pipeline).

## Configuration

Orchestra is configured through `~/.orchestra/config.json`. This is
the canonical config surface and the only file most users need. It
holds your roles, verbs, and workflows, and every project mcloop or
any other consumer runs against picks up the same bindings.

```json
{
  "roles": {
    "responder": { "adapter": "claude_code_text",  "model": "opus", "parameters": {} },
    "editor":    { "adapter": "claude_code_agent", "model": "opus", "tools": "default", "parameters": {} }
  },
  "workflows": {
    "code_edit": { "pattern": "draft_then_adjudicate" }
  }
}
```

### Project-local overrides (advanced)

A second file at `<project>/.orchestra/config.json` is supported as
an advanced override for individual projects that genuinely need
different bindings (an experiment, a one-off model pin, a workflow
the global config does not declare). Most projects should not have
this file. McLoop prints a multi-line stderr banner (once per
process, and again at the start of every later run) when it detects
a project-local override, until the file is acknowledged with
`mcloop ack-orchestra-override` — so an accidentally-checked-in file
does not silently shadow the global config.

The merge rule is replace, not nest: a role, verb, or workflow
defined in the project config replaces the global entry of the same
name in full. Entries the project does not redefine are inherited
from the global config.

A project that wants to override only the editor model:

```json
{
  "roles": {
    "editor": {
      "adapter": "claude_code_agent",
      "model": "deepseek-v4-pro",
      "tools": "default",
      "parameters": {}
    }
  }
}
```

That project keeps every other role from the global config and just
swaps the editor's binding for itself.

### Verbs

Verb names are user-defined. Each verb names which workflow runs.

```json
"verbs": {
  "fast":    { "workflow": "ask_single" },
  "careful": { "workflow": "ask_propose_critique_synthesize" }
}
```

Then `orchestra fast ...` and `orchestra careful ...` work.

### Roles

A role binding has three required keys (plus an optional fourth):

- `adapter` — which adapter implementation. Currently shipped:
  `claude_code_text` (read-only Claude Code, used for text-role
  states), `claude_code_agent` (full edit-capable Claude Code, used
  for edit-agent states), their Codex counterparts `codex_text` and
  `codex_agent`, and the direct-endpoint text variants
  `claude_code_text_kimi` and `claude_code_text_deepseek`.
- `model` — model name passed to the adapter (`fable`, `opus`,
  `sonnet`, `kimi-k3.1-pro`, `deepseek-v4-pro`, etc.).
- `parameters` — adapter-specific extras, usually `{}`.
- `tools` — edit-agent roles only. Tool restriction for the agent,
  e.g. `"default"` for the standard McLoop tool set.

The packaged ask workflows use `responder` for the final-answer state
(read-only, text adapter). The packaged code-edit workflows use
`editor` for the final-edit state (workspace-mutating, agent
adapter). Different role names keep the two adapter kinds from
colliding under one binding. A single config can define both:

```json
"roles": {
  "responder": { "adapter": "claude_code_text",  "model": "opus", "parameters": {} },
  "editor":    { "adapter": "claude_code_agent", "model": "opus", "tools": "default", "parameters": {} }
}
```

### Compound role bindings

The `role_bindings` table wraps a workflow plus a nested table of
leaf role bindings under one logical role name, consumed by
`orchestra.run_role(name, ...)`. Library callers like Duplo invoke a
compound role rather than naming a specific workflow: the role
identity (`design`) is stable, while the underlying pattern and
per-role actors are policy.

```json
"role_bindings": {
  "design": {
    "pattern": "design_loop",
    "judge_role": { "model": "fable" },
    "reviewer":   { "model": "codex" },
    "max_rounds": 4
  }
}
```

The shipped `design` binding wraps the `design_loop` workflow. Its
judge uses Fable 5.2; its reviewer uses Codex. Workflow
start refuses to run when both bindings resolve to the same actor,
so the reviewer's independence is enforced rather than left to
configuration discipline.

### Model identifier resolution

A compound role binding leaf may name a short model identifier in
place of spelling out `adapter` and `model` separately:

```json
"judge_role": { "model": "opus" }
```

Each identifier resolves to an `(adapter, model)` tuple through
orchestra's `ProfileRegistry`, the same registry that backs every
`.orc` workflow's actor lookup. `orchestra.run_role` performs the
lookup at workflow start; an identifier not registered fails
startup with an error naming both the missing identifier and the
available identifiers, so a typo never reaches the executor.

The identifiers shipped today are:

| Identifier    | Adapter                        | Model            |
| ------------- | ------------------------------ | ---------------- |
| `fable`       | `claude_code_text`             | `claude-fable-5-2[1m]` |
| `opus`        | `claude_code_text`             | `opus`           |
| `sonnet`      | `claude_code_text`             | `sonnet`         |
| `haiku`       | `claude_code_text`             | `haiku`          |
| `kimi`        | `claude_code_text_kimi`        | `kimi-k3.1-pro`      |
| `deepseek`    | `claude_code_text_deepseek`    | `deepseek-v4-pro`|
| `codex`       | `codex_text`                   | `gpt-6.2-astra`        |
| `gpt-5-codex` | `codex_text`                   | `gpt-5-codex`    |

Long-form bindings (`{"adapter": "...", "model": "..."}`) still
work and bypass the lookup; the short form is a convenience for
the common cases. Both forms compose with the same `parameters`,
`tools`, and `instruction_template` keys.

The bare `codex` identifier resolves to `gpt-6.2-astra`, a model that
ChatGPT-account Codex serves. `gpt-5-codex` is rejected by
ChatGPT-account Codex with a 400, so it is never the value behind
the bare identifier. Accounts whose Codex access does permit it can
opt in by naming the `gpt-5-codex` identifier (or any explicit
long-form binding) directly. The shipped `design` compound binding
defaults its reviewer to `codex`. The independence check still
applies: the judge and reviewer must not resolve to the same actor.

## Choosing model bindings

The role-to-model bindings in the quick-start config are not
arbitrary, but they are not benchmarks either. A small example
illustrates the kind of model-complementarity these patterns are
designed to exploit:

<p align="center">
  <img src="https://raw.githubusercontent.com/mhcoen/bob/main/packages/orchestra/design/images/model-bug-finding-matrix.png" alt="Bug-finding scorecard" width="60%">
</p>

In this one example, four models each looked for bugs in the McLoop
codebase independently. Different models surfaced different bugs.
That is the kind of complementarity `draft_then_adjudicate` and
`propose_critique_synthesize` are meant to exploit — pairing models
whose failure modes don't overlap.

This is one observation on one codebase. It is not a benchmark, and
the rankings will differ on other tasks and as model versions update.
Re-evaluate before relying on any specific binding.

## Layout

```
orchestra/
  loader/         # parser + validator + workflow lookup
  store/          # artifact store (SQLite-backed)
  registry/       # profile registry
  executor/       # state machine + parser dispatch
  adapters/       # subprocess session layer + Claude Code and Codex
                  # adapters (text/agent) + mocks
  log/            # JSONL logger and reader
  resume/         # log replay + resume hook dispatch
  workflows/      # packaged .orc files and prompt templates
  prompts.py      # prompt builders (verbatim lifts from McLoop)
  api/            # run_workflow entry point + WorkflowRunResult
                  # (dispatch, registry, bindings, validators, transcript)
  config.py       # .orchestra/config.json schema, loader, merge
  cli.py          # command-line entry point
tests/
  fixtures/slice1/   # echo.orc and prompt files
  test_*.py          # unit, end-to-end, and parity tests
design/              # design documents and figures
```

## Tests

```
pytest
ruff check .
mypy orchestra
```

All three pass on every commit.

## Design documents

In `design/`:

1. `orchestra-design.md` — conceptual model.
2. `orchestra-result-schemas.md` — the result envelope.
3. `orchestra-grammar.md` — surface syntax.
4. `orchestra-runner.md` — runtime architecture.
5. `orchestra-implementation-plan.md` — what slice 1 covers.
6. `orchestra-mcloop-integration-plan.md` — the McLoop integration
   contract.
7. `orchestra-shared-role-bindings-proposal.md` — the two-tier config
   schema and the global-plus-project merge layer above it.

Where the code disagrees with a design document, the design document
is the source of truth and the code is wrong.

## License

MIT.

## Author

**Michael H. Coen**  
mhcoen@gmail.com | mhcoen@alum.mit.edu  
[@mhcoen](https://github.com/mhcoen)

Native Claude calls without a model, or with `fable` or `fable[1m]`,
use `claude-fable-5-2[1m]`. Explicit Opus, Sonnet and provider model
selections remain in effect. Saved role settings override defaults.
