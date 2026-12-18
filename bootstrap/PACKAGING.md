# Development archive (not a released installer)

This unsigned source snapshot is for development inspection only. It is not a
qualified five-service installer and has no published download URL, release tag,
or advertised installation command. Building it does not install anything.

## Build and inspect locally

From the checkout, with Python 3 (standard library only):

```text
python3 -m bootstrap.build_release --version 0.0.0-dev.1 --output /absolute/new-development-output
```

The output directory must not exist, must have an existing parent, and must be
outside (and not an ancestor of) the checkout. No existing output is overwritten.
Use a new directory for each build. Build from a stable reviewed source snapshot;
if other workers are editing the checkout, use a separate snapshot of the intended
commit so unrelated uncommitted changes cannot silently enter the artifact.
The manifest binds file bytes, not a claim that the working tree equals Git HEAD.
The version must explicitly be a development
version (`MAJOR.MINOR.PATCH-dev` or `MAJOR.MINOR.PATCH-dev.NUMBER`). A failed build
returns nonzero and may leave its new partial output directory for inspection;
it never cleans or replaces unexpected files. Do not treat partial output as a
completed artifact, and choose another new directory after resolving the error.

The directory contains `wildstone-development-VERSION.tar.gz` and its `.sha256`
sidecar. The archive has a single `wildstone-development-VERSION/` root, a
schema-versioned `MANIFEST.json` with version, per-file SHA-256/size and explicit
qualification limits, plus `SHA256SUMS` covering payload and manifest. Checksums
provide integrity, not authenticity or signing. Compare the sidecar before
extracting; verify the internal checksums from the extracted root. The checksum
list does not recursively hash itself. No build timestamp, checkout path, Git
metadata or host identity is recorded. Tar metadata and gzip timestamps/names are
normalized. Identical allowlisted bytes and version produce identical bytes with
the same Python/zlib implementation; cross-toolchain compression identity is not
claimed. File modification times and source permission differences do not enter
archive metadata (all archived files are non-executable mode 0644).

After extraction into an isolated directory outside the checkout, the safe CLI
checks, from that extracted root, are:

```text
python3 -I -B -c "import runpy,sys; sys.path.insert(0,'.'); sys.argv=['bootstrap.install','--help']; runpy.run_module('bootstrap.install',run_name='__main__')"
python3 -I -B -c "import runpy,sys; sys.path.insert(0,'.'); sys.argv=['bootstrap.install','--plan']; runpy.run_module('bootstrap.install',run_name='__main__')"
```

These are development preview checks, not installation instructions. Do not run
setup on a real host to test packaging.

## Runtime closure and exclusions

`build_release.py` uses a literal file allowlist, not recursive discovery:

- `bootstrap/__init__.py`, `install.py`, `preflight.py`, `foundation.py` and
  `secret_custody.py` provide the current terminal entrypoint, host inspection,
  fixed foundation configuration and SOPS/age custody. `host_packages.py` retains
  the separate reviewed prerequisite adapter. `prerequisites.py`, its
  `ubuntu-24.04-amd64-policy.json` supported profile and `PREREQUISITES.md`
  are included from the reviewed source closure; inclusion does not qualify
  clean-host acquisition or imply CLI wiring.
- `platform/caddy/routes.py` is dynamically imported by foundation; the four
  platform `compose.yaml` files supply the exact digest-pinned five service
  images; the maintenance-only Arcane `image.lock` is not read by this runtime.
  Identity's `config/configuration.yml` is copied into generated config.
- `platform/identity/first_owner.py` is foundation's lazy first-Owner workflow;
  it has standard-library imports only. No test helper is a runtime dependency.
- `bootstrap/boot_install.py` verifies the exact 26-file manifest closure and
  provides the explicitly approved, offline-only fixed-unit installer. The
  builder and installer allowlists must agree exactly; unknown files are never
  admitted as runtime dependencies. Run all extracted commands with `-B`:
  isolated mode alone does not suppress bytecode writes into a trusted release.
- `bootstrap/foundation_boot.py` supplies fixed-profile runtime reprojection;
  `bootstrap/systemd/wildstone-foundation-secrets.service.in` is an unrendered,
  uninstalled Docker dependency template. `bootstrap/BOOT.md` documents its
  custody, installation and recovery boundary. Packaging neither enables the
  unit nor qualifies cold boot.
- `platform/homarr/onboarding.py` supplies the approved foundation onboarding
  adapter; `platform/homarr/session.py` supplies its current private in-memory
  HTTPS session transport. Session specification review is pending. Inclusion is
  development-only, not review approval, live login evidence or CLI stage wiring.
  Load these files with `importlib.util.spec_from_file_location`, not
  `import platform.homarr`: Python's standard-library `platform` module conflicts
  with that namespace. No Homarr test/fixture is a runtime dependency.
- `bootstrap/docker-signing-key.asc` is a public signing key, and
  `docker-noble-amd64-qualification.json` records prerequisite-only pins/evidence.
  Neither is a qualified full-install/default preflight policy. No fixture policy
  is packaged or promoted to production authority.
- `LICENSE` and this document accompany the snapshot. The builder, tests,
  development fixtures, Git metadata, caches, home directories, credentials,
  runtime projections/state, catalog and unrelated administration helpers are
  not in the closure. Future CLI imports/resources require an explicit allowlist
  update and extracted-fixture coverage; this is not a generic dependency scanner.

Source is a trusted developer checkout, not an adversarial concurrently changing
filesystem. Selected source paths must be regular single-link public-readable
files with no symlink components; private-key material is refused. These checks
are accidental-inclusion safeguards, not a full secret scanner or malicious-root
containment. Review selected source bytes and run the repository secret checks
before any actual distribution. Unselected private files are never read.

## Evidence and remaining release gates

Run only the packaging fixture suite:

```text
python3 -m unittest bootstrap.tests.test_build_release -v
```

The exact payload closure is the allowlist in `bootstrap/build_release.py`,
mirrored by the boot verifier, plus `MANIFEST.json` and `SHA256SUMS`. It includes
`bootstrap/OPERATOR.md`, the basic operator runbook referenced by the final CLI
handoff; platform and recovery READMEs outside that allowlist are not shipped.
The suite checks deterministic bytes, exact membership, metadata, source hashes,
manifest/checksums and refusal boundaries. Extracted CLI help/plan and imports run
outside the checkout under Python isolated mode with empty tool PATH and poisoned
PYTHONPATH. Fake preparation resolves all four canonical Compose projects and the
identity configuration, verifies a same-boot rerun, then exercises boot reprojection
and fixed startup callbacks. Homarr coverage reaches the authentication callback
with a deliberately interrupted fake session, checks redaction/pending evidence,
and exercises session fetch serialization with TLS/request seams replaced. It is
not a successful login, completed dashboard, real certificate validation or boot.
The unit is inspected as template text only; this suite does not run systemd tools.
It never invokes Docker, apt, a VM, SOPS or age, opens a live network connection,
or prompts for credentials. Fake custody is not encryption or installation
qualification.

The product contract remains the complete agent-free five-service installation.
This artifact does not establish complete CLI assembly, clean-host Git/SOPS/age
acquisition, Homarr/Arcane startup/onboarding/dashboard/ACLs, real browser SSO,
rerun/interruption/reboot safety or independent backup/restore. Git acquisition
qualification remains blocked; no full-install qualification/default preflight
policy is supplied. Existing Docker-only prerequisite evidence is not full
qualification. Publication, trusted release delivery and clean disposable-VM
acceptance using the final archive are still required. Primary VM/operator trial
must wait for the release gates; no build authorizes mutating that VM.
