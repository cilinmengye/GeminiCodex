# Conductor Task Brief Template

Save each round's brief as `<bus_dir>/tasks/<msg_id>_brief.md` before queuing
it to Codex. Adapt the bracketed placeholders and remove optional sections that
do not apply.

```markdown
# Conductor Task Brief (<msg_id>): <Short Action-Oriented Title>

## 1. Role, Scope & Stop Rule
- **Conductor (Antigravity / Gemini)**: Owns overall design, cross-round
  verification, strategy pivots, and final user approval.
- **Worker (Codex on `<target_host>`)**: Executes engineering, testing, and
  measurement directly inside `<workspace_path>`.
- **Round scope**: Execute **ONLY `<msg_id>`**. When finished (or blocked),
  immediately send the callback below and wait for Conductor review. **Do NOT
  start later phases on your own.**

## 2. Prior Round Verdict & Context
*(Omit on Step 0; keep concise on later rounds.)*
- Accepted conclusions from previous round: `<2-4 crisp facts / metrics>`
- Strategic pivot / focus for this round: `<exact decision>`

## 3. Environment & Hard Safety Constraints
- **Target repo / workspace**: `<path>` (base branch/commit: `<branch>@<sha>`).
- **Repo cleanliness**: `<e.g., Keep target repo 100% clean; write all scratch scripts, logs, and results under <work_dir>/` OR `Work on feature branch <branch_name> only; zero untracked scratch files inside repo.>`.
- **Environment / hardware pinning**: `<venv/python path, GPU/CPU/NUMA pinning, proxy rules if needed>`.
- **Forbidden actions**:
  - **NEVER run `git push`** or create/modify public PRs/issues.
  - **NEVER commit directly on `main`** *(and do NOT run `git commit` until
    Conductor/user approves, unless this brief explicitly requests a local-only
    commit)*.
  - **NEVER modify out-of-scope files** or weaken/delete existing tests to make
    a suite pass.
  - **NEVER fabricate, smooth, or omit failing checks**; report raw failures
    and attribute pre-existing failures against the unmodified base commit.
- **Language & conventions**: `<e.g., 100% English in code/comments/commits; match repository lint/format config>`.

## 4. Exact Deliverables & Verification Gates

### Deliverable A: `<Concrete item>`
1. `<Exact file(s), symbol(s), or experiment matrix>`
2. `<Explicit guardrails / edge cases to preserve>`

### Verification Gates (All Mandatory Before Replying)
1. **Correctness first**: `<exact unit tests / byte-level checks / assertions>`
2. **Negative check** *(for implementation rounds)*: Temporarily verify (without
   leaving any hack in the repo) that the new test fails when the new fast path
   or fix is bypassed.
3. **Baseline attribution**: If any unrelated pre-existing test fails, verify
   the same failure reproduces on the unmodified base commit and leave it
   untouched.
4. **Lint / static checks**: `<exact pre-commit / linter / formatter commands>`
5. **Reproducible metrics** *(if applicable)*: Save raw samples to
   `<work_dir>/results/<msg_id>_metrics.json` and human-readable summary tables
   to `<work_dir>/results/<msg_id>_report.md`.

## 5. Artifacts & Zero-Polling Callback

Save full report to: `<work_dir>/results/<msg_id>_report.md`

Immediately upon completion (or if blocked, set `--status blocked` and attach
the exact error log + options), run:

```bash
python3 <bus_dir>/remote_bridge.py reply \
  --msg-id <msg_id> \
  --port <port> \
  --status done \
  --summary "<concise headline: status, exact files/SHA, test counts, key metrics, caveats>" \
  --report-file <work_dir>/results/<msg_id>_report.md
```
```

*(For `local-windows` mode, replace the callback block with:)*

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<skill_dir>\scripts\codex_bridge.ps1" `
  reply -MsgId "<msg_id>" -Port <port> -BusDir "<bus_dir>" -Status done `
  -Summary "<concise headline>" -ReportFile "<work_dir>\results\<msg_id>_report.md"
```

## Brief Authoring Rules

- **Be surgical on safety & boundaries; leave implementation freedom where safe.**
  Specify exact invariants, forbidden files, and required verification gates,
  without micromanaging trivial helper code.
- **Keep callback commands copy-pasteable**: Use resolved paths (or explicit
  `~/...`), exact `--msg-id`, exact `--port`, and exact `--report-file`.
- **Always allow `status=blocked` early exit**: Tell the Worker explicitly that
  reporting a blocker early is better than improvising risky workarounds.
