# Development snapshots and foundation alpha archives

Building either archive does not install, qualify or publish anything. Both are
unsigned source archives. Checksums provide integrity, not authenticity or signing.
The development builder is the default; an alpha requires explicit selection and
immutable Git source identity. Never rename a development archive as a release.

## Development mode (unchanged)

From a trusted checkout, with Python 3 (standard library only):

```text
python3 -m bootstrap.build_release --version 0.0.0-dev.1 --output /absolute/new-development-output
```

The existing `build(source, output, version)` API and CLI default read allowlisted
working-tree bytes. Versions are `MAJOR.MINOR.PATCH-dev` or
`MAJOR.MINOR.PATCH-dev.NUMBER`. Output is
`wildstone-development-VERSION.tar.gz` with a matching archive root and an
exact-filename `.tar.gz.sha256` sidecar. Schema 1 retains its development-only
status and qualification limits. Those historical limits are not evidence about
any alpha, nor does a development manifest claim its bytes equal Git HEAD.
Build a stable reviewed snapshot; other workers' edits can otherwise enter it.

## Explicit foundation-alpha mode

Only after the intended source is merged into main and the maintainer has created
the immutable foundation tag, select the alpha builder explicitly:

```text
python3 -m bootstrap.build_release --mode foundation-alpha --tag foundation-v0.1.0-alpha.1 --expected-commit FULL_LOWERCASE_40_HEX_COMMIT --output /absolute/new-alpha-output
```

The placeholder is required to be replaced with the exact expected full Git SHA-1
commit, not an abbreviation or a caller's descriptive annotation. The equivalent
API is `build_foundation_alpha(source, output, tag, expected_commit)`. No tag is
created, moved or fetched by the builder. `--version` is forbidden in alpha mode:
version is derived from `foundation-vMAJOR.MINOR.PATCH-alpha.NUMBER`. Development
mode refuses alpha identity arguments.

The builder peels the exact local `refs/tags/<tag>` to a commit, compares the full
expected commit, and requires that commit to be an ancestor of local
`refs/heads/main`. The maintainer must supply a current merged-main checkout/ref;
this local reachability check does not query GitHub or certify branch protection.
Annotated and lightweight tags work. Missing history, missing main, unmerged
commits and mismatched identities refuse before output creation. This namespace
does not match the independent legacy `v*` release trigger; do not use that trigger
or change the existing legacy latest release for foundation publication.

Every selected file comes from Git objects at the peeled commit, never mutable
checkout files, the index or a later HEAD. Git subprocesses use argument arrays,
no shell, a fixed deadline and bounded reads. Git regular blobs are required;
symlinks, missing files, private-key material and files over 1 MiB refuse, with an
8 MiB total payload bound matching the boot consumer. The toolchain and local
maintainer are trusted; this is not malicious Python/toolchain containment or a
generic Git manager.

Output is `wildstone-foundation-VERSION.tar.gz` with the single
`wildstone-foundation-VERSION/` archive root and an exact-filename
`.tar.gz.sha256` sidecar. The closed schema 2 `MANIFEST.json` contains exactly:

- `schema_version`: integer `2`;
- `product`: `wildstone-foundation`;
- `version`: the numeric alpha version, without the tag prefix;
- `tag`: exactly `foundation-v` followed by that version;
- `source_commit`: the peeled full lowercase commit;
- `scope`: `basic-native-setup`;
- `files`: the exact runtime allowlist, with each file's `size` and `sha256`.

There are no self-asserted qualification booleans. The boot verifier accepts this
explicit identity in addition to the existing schema 1 path; unknown schemas,
extra alpha fields, mismatched identity/version and development masquerading as
alpha refuse even if the internal checksum list is recomputed. It still applies
all file bounds, exact membership and hash checks. Boot copy ownership, collision
preservation, exact approval, offline enable and readback rules are unchanged.
Checksums and a syntactically valid source SHA alone do not authenticate an
archive: acceptance/publication must independently bind expected source and digest.

## Shared deterministic archive and output contract

Both modes use the same literal `PAYLOAD` in `bootstrap/build_release.py` and the
same deterministic writer, not another package catalog or recursive discovery.
`bootstrap/boot_install.py` mirrors the shipped runtime closure without importing
the unshipped builder. `MANIFEST.json` and `SHA256SUMS` are added to that closure.
The latter covers every payload file and the manifest, not itself. Verify the
external sidecar before extracting, then internal checksums from the extracted root.

The output directory must be new, have an existing parent, and neither contain nor
be contained by the source directory. Symlink path components and parent traversal
are refused. Existing files are never replaced; directory and artifact creation
are exclusive. Failure may retain partial own output for inspection. Do not reuse
it as a completed artifact: choose a new directory after resolving the failure.

Tar metadata and gzip timestamps/names are normalized; every file has mode 0644,
zero uid/gid/mtime and empty owner names. Identical selected bytes, manifest identity
and version produce identical bytes on the same Python/zlib implementation.
Cross-toolchain compression identity is not claimed. Development writer byte
compatibility is independent of intentional changes to shipped source/doc bytes.

## Runtime closure and exclusions

The authoritative inventory is `PAYLOAD`, not a file count in prose. It includes:

- The installer, preflight, supported prerequisite policy/acquisition adapters,
  foundation configuration, secret custody and image acquisition modules.
- The four canonical platform Compose projects (five service images), Caddy routes,
  identity configuration, and retained optional Owner/Homarr commissioning modules.
  Inclusion of those optional utilities does not make them part of basic setup.
- The boot helper, offline boot installer, fixed unit template and `BOOT.md`.
  Run extracted commands with `-B`; isolated mode alone does not prevent caches.
- The public Docker signing key and prerequisite qualification metadata, which do
  not by themselves qualify a full installation.
- `LICENSE`, this document, `PREREQUISITES.md` and the bounded basic `OPERATOR.md`
  runbook referenced by the final CLI handoff. Other platform/recovery READMEs are
  not shipped.

The builder, tests, development fixtures, Git metadata, caches, credentials,
runtime state/projections, catalog and unrelated administration helpers are not
shipped. Future runtime imports/resources require an explicit allowlist update and
extracted-artifact coverage. Dynamic platform modules are loaded by file path;
Python's standard-library `platform` module conflicts with that package name.
Development selected inputs remain public-readable single-link regular files with
no symlink components. Private-key checks are accidental-inclusion safeguards, not
a full secret scanner. Review selected bytes and run repository secret checks
before distribution; unselected private files are never read.

## Evidence and release gates

Fixture commands (no actual installation):

```text
python3 -m unittest bootstrap.tests.test_build_release bootstrap.tests.test_foundation_release bootstrap.tests.test_boot_install -v
```

Packaging fixtures check metadata, exact inventory, deterministic bytes, checksums,
source identity/refusals and extracted runtime closure. Alpha fixtures use only
disposable Git repositories with their own main/tags. Extracted boot planning runs
outside the checkout with isolated Python, `-B`, empty tool PATH and poisoned
PYTHONPATH. Existing boot tests exercise systemd tools only against disposable
offline roots; they never restart Docker or contact the system manager. Fake
custody/startup/onboarding coverage is not encryption, real login or installation
evidence. Safe extracted CLI `--help`/`--plan` checks are described in `OPERATOR.md`;
never run setup on a real host merely to test packaging.

The alpha scope is the five-service basic native-setup contract: healthy private
services/routes, technical custody and native credential handoffs plus mandatory
boot gate. Personal accounts, household SSO commissioning, Homarr boards/ACLs,
upgrades, automatic adoption and off-host recovery remain outside this scope.
`BASIC-DEPLOYMENT-READY` means account setup PENDING, not commissioned household
identity or proven recovery.

Qualification evidence is external to this manifest. Publication still requires
exact-head CI/reviews and merged source, full candidate-archive acceptance on a
clean disposable KVM guest (including reboot and cleanup), then publication of
those exact accepted bytes as an explicit prerelease with `latest=false`. A fresh
download of the named published archive/sidecar must undergo full acceptance again.
Record exact source/archive digests and run/attempt evidence; never overwrite a
published tag or asset. A failed release needs a new alpha tag. This slice provides
no published download URL, no new acceptance workflow and no live-host permission.
A historical development-archive PASS is not qualification of a new alpha's bytes.
