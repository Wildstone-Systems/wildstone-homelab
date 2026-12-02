# Issue 367 Host Preflight Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Add a deterministic, read-only Ubuntu 24.04 and Docker Compose host preflight that emits stable machine-readable pass/warn/refuse evidence before any installer mutation.

**Architecture:** Build a standard-library Python module under the new `bootstrap/` root. Keep fact collection behind an injected command runner and filesystem root, keep policy evaluation pure, and serialize one versioned JSON report. Policy comes from an explicit JSON input so future platform slices supply planned ports, paths, mounts, ownership, and qualified thresholds without hard-coding unlanded platform assumptions.

**Tech Stack:** Python 3 standard library, `unittest`, subprocess argument arrays, JSON.

---

### Task 1: Establish the report and base host facts

**Objective:** Create the first real `bootstrap/` code with stable report types, policy parsing, and OS/architecture/CPU/RAM checks.

**Files:**
- Create: `bootstrap/preflight.py`
- Create: `bootstrap/tests/test_preflight.py`
- Create: `bootstrap/tests/__init__.py`

**Steps:**
1. Write tests for deterministic finding aggregation, Ubuntu 24.04 acceptance, unsupported/malformed OS refusal, x86-64 acceptance, unsupported architecture refusal, and CPU/RAM fact collection without invented blocking minima.
2. Run `python3 -m unittest bootstrap.tests.test_preflight -v`; verify failures are caused by missing implementation.
3. Implement immutable facts/findings, stable check IDs, policy validation, filesystem-root injection, and pure evaluation.
4. Re-run the focused suite and verify it passes.

### Task 2: Add Docker, Compose, network, DNS, time, and port checks

**Objective:** Cover the non-storage refusal classes with fake-command tests.

**Files:**
- Modify: `bootstrap/preflight.py`
- Modify: `bootstrap/tests/test_preflight.py`

**Steps:**
1. Add failing tests for missing/unhealthy Docker, missing/malformed/below-minimum Compose, no usable LAN address, failed DNS, unsynchronized time, foreign port collision, and expected rerun ownership.
2. Run the focused tests and verify each new test fails for the missing behavior.
3. Implement bounded read-only probes using argument arrays, explicit timeout handling, `LC_ALL=C`, and no shell.
4. Re-run the focused suite and verify it passes.

### Task 3: Add filesystem, path, mount, and ownership checks

**Objective:** Fail closed on low capacity, unsafe paths, absent or wrong mounts, ordinary-directory fallbacks, and foreign installation ownership.

**Files:**
- Modify: `bootstrap/preflight.py`
- Modify: `bootstrap/tests/test_preflight.py`

**Steps:**
1. Add failing tests for root and `/srv/wildstone` headroom, planned-absent clean-install leaves, wrong path type/symlink, absent mount, normal directory fallback, wrong source/filesystem/access mode/owner, low mount space, and conflicting installation identity.
2. Run the focused tests and verify expected failures.
3. Implement `df`, `findmnt`, and metadata parsing with exact source/filesystem/options checks and explicit policy thresholds.
4. Add a run-twice test that snapshots the fake filesystem and command state and proves byte-identical reports and no mutation calls.
5. Re-run the focused suite and verify it passes.

### Task 4: Add CLI contract, documentation, and CI

**Objective:** Expose the report safely and make the new product tests required.

**Files:**
- Modify: `bootstrap/preflight.py`
- Create: `bootstrap/README.md`
- Create: `bootstrap/fixtures/clean-host-policy.json`
- Modify: `bootstrap/tests/test_preflight.py`
- Modify: `.github/workflows/architecture.yml`
- Modify: `docs/architecture/README.md`
- Modify: `docs/architecture/legacy-inventory.md`

**Steps:**
1. Add failing CLI tests for deterministic JSON on stdout and exit codes `0` acceptable, `1` refusal, `2` invalid policy/untrustworthy invocation.
2. Implement `--policy`, `--root`, and dependency-injected CLI execution without writing a report file.
3. Document schema, policy fields, read-only guarantees, exclusions, exact test commands, and the distinction between historical defaults and explicit policy.
4. Add unconditional bootstrap unit tests to `architecture.yml`; do not add path filters or new secrets.
5. Add the `bootstrap` inventory row and architecture validation command.
6. Run all repository gates:
   - `python3 -m unittest bootstrap.tests.test_preflight -v`
   - `python3 tools/architecture/check_boundaries.py`
   - `python3 tools/architecture/check_compose.py`
   - `python3 -m unittest discover -s tools/architecture -p 'test_*.py' -v`
   - `git diff --check`

### Task 5: Review and qualification boundary

**Objective:** Prove issue scope and identify the remaining VM qualification work honestly.

**Files:**
- Review all changed files.

**Steps:**
1. Run a spec-compliance review against issue #367, ADR-W052, and the accepted product contract.
2. Run a code-quality/security review, including secret leakage, subprocess safety, deterministic output, and legacy-boundary compliance.
3. Prove the new regression tests fail when a representative refusal is disabled, then restore the implementation and pass the suite.
4. Record that the Ubuntu 24.04 VM smoke run remains a separate environment qualification unless a disposable VM is available during this work.
