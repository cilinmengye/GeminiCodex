# Gemini (Conductor) + Codex (Worker) Collaboration Methodology

## 1. Why Separate Conductor and Worker?

Running a single agent over a long, execution-heavy task often causes context
saturation, premature implementation before validating assumptions, or silent
scope creep when tests fail. Splitting responsibilities between two specialized
roles solves all three:

| Dimension | Conductor (Gemini / Antigravity) | Worker (Codex Thread) |
| :--- | :--- | :--- |
| **Primary Strength** | High-level planning, cross-source synthesis, architectural scoping, adversarial review, user communication | Deep execution directly on the target host: writing code, running builds/tests/profilers, iterative debugging |
| **Context Window** | Stays clean and strategic; reads only structured reports, targeted diffs, and raw logs needed for decisions | Retains long-horizon execution context inside one persistent `--thread <ID>` across multiple rounds |
| **Authority** | Designs rounds, enforces hard safety rails, pivots strategy, approves transitions, gates external mutations | Executes strictly within the current round brief; reports `done` or `blocked` with reproducible evidence |
| **Verification Duty** | Independently inspects raw artifacts (diffs, logs, baselines); never accepts summaries on faith | Runs correctness checks before measurements and produces machine-readable JSON + Markdown reports |

## 2. Core Principles

1. **Bounded Single-Round Execution**: Never hand an open-ended multi-day goal
   to Codex in one prompt. Break the work into short, verifiable rounds
   (`step0`, `step1`, `step2`, `impl_v1`, ...) with explicit stop rules ("ONLY
   execute this round; report back before starting the next").
2. **Isolated Work Directory**: Store `.codex_bus/`, prototype scripts, raw
   JSON outputs, logs, and profiles in a dedicated side directory outside the
   target code repository (for example `~/work/<project>-bench/`). Keep the
   target repository completely clean during exploration and prototyping.
3. **Correctness Before Optimization / Delivery**: Require deterministic
   verification (unit tests, exact byte/output equivalence, negative checks)
   before trusting performance numbers or declaring implementation complete.
4. **Evidence-Driven Pivoting**: Treat early rounds as falsifiable experiments.
   When raw data disproves the initial hypothesis, the Conductor immediately
   pivots the plan in the next brief instead of forcing the original design.
   - *Concrete example*: In a real KV-cache H2D optimization project, Step 1
     microbenchmarks + profiler traces proved that batching one backend
     (`cudaMemcpyBatchAsync`) regressed latency due to linear CPU descriptor
     setup, while reusing an existing zero-C++ all-layer kernel delivered
     83–92% CPU submission reduction with zero regressions. Gating at Step 1
     prevented shipping a harmful change and pivoted cleanly to a surgical
     6-file PR.
5. **Zero-Polling Event Coordination**: Use kernel-interrupt listeners
   (`wait-reply`) plus reactive task wakeup rather than `sleep` polling loops.
   This uses zero tokens and zero CPU while waiting for long builds, tests, or
   benchmarks.
6. **Human Approval Gate**: External or irreversible mutations (`git push`,
   creating/commenting on public PRs/issues, deleting shared data, deploying to
   production) remain forbidden inside Worker briefs until the Conductor audits
   the final artifacts and the user gives explicit approval.

## 3. Staged De-Risking Model

Adapt the number of stages to task complexity. Small, low-risk tasks may jump
directly to Stage 3 + Stage 4; unfamiliar codebases, performance engineering,
or upstream open-source contributions benefit from all five stages:

| Stage | Goal | Target Repo State | Exit Gate |
| :--- | :--- | :--- | :--- |
| **Stage 0: Baseline & Feasibility** | Verify host environment, toolchains, repo state, hardware/system ceilings, and run minimal smoke tests. | Clean (read-only / synced to base commit) | Environment snapshot + smoke tests pass; physical/logical baselines anchored. |
| **Stage 1: Isolated Validation** | Prototype candidate designs in the isolated work directory; compare alternatives against baseline with strict correctness checks. | Clean (no edits to target repo) | Raw JSON + report prove whether the approach works or whether to pivot. |
| **Stage 2: Realistic Integration & Guard Audit** | Test inside the realistic subsystem/pipeline, check concurrency/side-effect interference, and enumerate every safety guard and fallback boundary. | Clean (runtime hooks/wrappers only, or disposable scratch branch) | Side-effect risk quantified; exact minimal file scope and safety guards locked. |
| **Stage 3: Surgical Implementation & Verification** | Implement the minimal change in a clean feature branch, add focused tests (plus negative regression check), run linters/pre-commit, and collect reproducible validation tables. | Feature branch with minimal edits; **no push** (and uncommitted if user prefers reviewing working tree first) | All targeted tests green, pre-existing failures attributed to base commit, linters clean, diff strictly within scope. |
| **Stage 4: Conductor Audit & User Gate** | Conductor inspects full `git diff`, test logs, and deliverables independently, drafts final summary/PR text, and waits for user approval before commit/push/publish. | Approved by user | Clean commit/push/publication executed only after explicit user sign-off. |

## 4. When NOT to Use Multi-Round Codex Delegation

- Single-file trivial edits or pure Q&A that the Conductor can finish directly
  in 1–2 tool calls.
- Exploratory web search or documentation lookup that requires no execution on
  the target host.
- Tasks where the user explicitly asked for a single agent only.
