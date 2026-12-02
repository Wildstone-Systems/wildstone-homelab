# Issue 366 Compose Validation Implementation Plan

> **For Hermes:** Implement each validator behavior with a RED → GREEN test cycle.

**Goal:** Establish the smallest Compose-first fixture and validator contract needed to make unsafe future platform and catalog projects fail locally and in required CI.

**Architecture:** A standard-library Python validator discovers tracked `compose.yaml` projects beneath `platform/` and `catalog/`, renders each with its checked-in scrubbed environment fixture through `docker compose config --format json`, and validates the normalized model against a small per-project contract. The first real `catalog/` content is a harmless validator fixture; no application schema or service implementation is introduced.

**Tech stack:** Python `unittest`, Docker Compose v2, JSON contracts, GitHub Actions.

---

### Task 1: Define the project convention with a passing fixture

**Files:**
- Create: `catalog/fixtures/compose-validation/compose.yaml`
- Create: `catalog/fixtures/compose-validation/compose.fixture.env`
- Create: `catalog/fixtures/compose-validation/compose.contract.json`
- Create: `catalog/fixtures/compose-validation/README.md`
- Modify: `docs/architecture/legacy-inventory.md`

Use a real digest-pinned harmless image, `/dev/null` as the non-secret fixture secret-file value, one declared persistence target, and one read-only media target. Document that production Compose projects use the same four-file convention.

### Task 2: Build normalized Compose discovery and rendering

**Files:**
- Create: `tools/architecture/check_compose.py`
- Create: `tools/architecture/test_check_compose.py`

Write failing tests first for discovery, required fixture/contract files, unresolved interpolation variables, deterministic `docker compose config --format json` rendering, and stable diagnostics. Implement only enough standard-library code to pass each test.

### Task 3: Enforce the general safety contract

**Files:**
- Modify: `tools/architecture/check_compose.py`
- Modify: `tools/architecture/test_check_compose.py`

Add one RED → GREEN cycle per rule: immutable SHA-256 image digests, no plaintext secret-like environment or fixture values, required persistence targets, required service secret references backed by file secrets, read-only catalog media targets, and no malformed contract entries. Preserve the existing boundary check as the independent legacy-dependency gate and test that the tracked fixture passes both validators.

### Task 4: Make validation required in CI and document local use

**Files:**
- Modify: `.github/workflows/architecture.yml`
- Modify: `docs/architecture/README.md`

Add an unconditional Compose validation job with a pinned Compose version. Keep the existing boundaries job and all legacy workflows unchanged. Document exact local commands and the expected clean summaries.

### Task 5: Verify and review

Run:

```bash
python3 tools/architecture/check_boundaries.py
python3 tools/architecture/check_compose.py
python3 -m unittest discover -s tools/architecture -p 'test_*.py' -v
git diff --check
```

Then run an independent security and logic review of the complete diff before committing or opening a PR.
