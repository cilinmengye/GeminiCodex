# Independent Conductor Audit & Acceptance Checklist

Never approve a round solely from Codex's `summary` field. Before advancing to
the next round or presenting deliverables to the user, verify each applicable
dimension directly against raw artifacts on the target host.

## 1. Scope & Cleanliness Audit

- [ ] **Git status & branch**: Verify `git status -sb` shows ONLY expected
      files on the expected branch (`main` untouched). Zero stray logs, JSONs,
      caches, or temporary scripts left inside the target repository.
- [ ] **Exact diff inspection**: Read `git diff --stat` and the actual
      `git diff` (not just a summary). Confirm no unrelated files, formatting
      churn, or unintended behavioral edits slipped in.
- [ ] **Forbidden actions respected**: Confirm no unapproved `git commit`, no
      `git push`, no deleted tests, and no disabled lint rules.
- [ ] **Code & text hygiene**: Confirm language/comment conventions (e.g., zero
      non-ASCII/CJK characters if upstream requires English), clean imports,
      and `git diff --check` exit code `0`.

## 2. Correctness & Test Rigor Audit

- [ ] **Exact test commands & exit codes**: Verify raw test logs / JUnit XML
      for every required test file (pass / skip / fail counts match the report).
- [ ] **Process isolation**: When test files mock global runtime state (GPU
      streams, env vars, module singletons), ensure suites were verified in
      isolated processes if combined runs cross-contaminate state.
- [ ] **Pre-existing failures attributed, never hidden**: If any suite reports
      failures, verify they reproduce identically on the unmodified base commit
      and confirm our diff did not touch those files.
- [ ] **Negative check verified**: Confirm the new test actually fails when the
      new feature/fix is temporarily disabled, proving it guards against
      regressions rather than passing vacuously.
- [ ] **Linters & pre-commit green**: Verify exact pre-commit / linter outputs
      for all changed files.

## 3. Empirical & Performance Sanity Audit *(when applicable)*

- [ ] **Correctness preceded timing**: Confirm byte/output equivalence passed
      for every timed configuration before benchmark loops ran.
- [ ] **Physical / logical consistency**: Cross-check numbers against Stage 0
      baselines (e.g., bandwidth does not exceed hardware link ceiling, control
      cases behave consistently, profiler op counts match expected launches).
- [ ] **Honest reporting of anomalies**: If a control case or edge condition
      shows unexpected delta (e.g., mock/wrapper overhead or tail latency
      spike), diagnose and document the cause honestly rather than hiding or
      rescaling raw numbers.
- [ ] **Hardware / environment contamination check**: Verify no competing
      process occupied the benchmarked device during timed runs.

## 4. Decision Gate & User Handoff

Choose one explicit verdict after the audit:

- **`pass`**: Record accepted facts/metrics and advance to the next bounded
  round (or present final package to user).
- **`pivot`**: Evidence contradicts the prior assumption; explain why clearly
  and redesign the next round around the winning evidence.
- **`fix-required`**: Send a small, surgical follow-up brief (`<msg_id>_fix1`)
  targeting ONLY the specific defects found.
- **`user-decision-needed`**: Present crisp options and trade-offs to the user
  whenever trade-offs, scope changes, or irreversible actions (`git commit`,
  `git push`, PR creation, deployment) require human sign-off.

## 5. Pre-Publication Git & PR Gate *(for Open-Source / Repo Deliverables)*

Only after explicit user approval:
1. Verify `git config user.name`, `git config user.email`, and remote target
   (fork `origin` vs `upstream`).
2. Stage ONLY the exact intended file list (never blind `git add -A`).
3. Create clean commit(s) with repo-compliant title format.
4. Push ONLY the feature branch to the user's fork (`git push -u origin <branch>`).
5. Verify PR metadata/links (e.g., avoid `Closes #<roadmap_issue>` on shared
   tracking issues; avoid backticks around `#12345` when clickable GitHub links
   are desired; check duplicate PRs/issues explicitly).
