# Host preflight

`bootstrap.preflight` is the read-only, fail-closed host inspection for the
Compose-first bootstrap. It evaluates a caller-supplied JSON policy and emits
one machine-readable report. It does not install, repair, qualify, or mutate a
host.

## Run it

```bash
python3 -m bootstrap.preflight --policy /path/to/qualified-policy.json
python3 -m bootstrap.preflight --policy /path/to/qualified-policy.json --root /path/to/test-root
python3 -m unittest discover -s bootstrap/tests -p 'test_*.py' -v
```

`--policy` is required. Production execution uses the default root, `/`.
`--root` is only for controlled qualification and test execution: it redirects
filesystem observations but does not redirect host command probes. An alternate
root must exist, be a directory, be openable/traversable, and must not itself be
a symlink. Never combine an alternate root with uncontrolled production host
commands. The root is opened once with a no-follow directory descriptor. OS,
memory, cgroup, storage, and installation facts are resolved beneath that same
descriptor with no-follow component traversal; its descriptor and pathname
identity are verified again before completion. Time synchronization is determined
only by descriptor-relative, no-follow inspection of the regular
`/run/systemd/timesync/synchronized` marker beneath that root. A missing, linked,
wrong-type, changed, or unreadable marker is reported as unsynchronized and
refused; preflight never invokes `timedatectl` or D-Bus for this check. The checked-in
[`fixtures/clean-host-policy.json`](fixtures/clean-host-policy.json) is a
scrubbed schema-validation example. Its names, paths, versions, ports, byte
thresholds, IDs, and ownership values are examples, **not qualification
authority** and not approved deployment values.

## Strict policy schema

The top-level object has exactly these fields; unknown or missing fields,
duplicate JSON keys, non-finite numbers, and malformed JSON are rejected.
Every nested object is also exact: no implicit or extension fields are
accepted.

The policy input itself must be a no-follow regular file containing at most
1 MiB of strict UTF-8. Symlinks, FIFOs, sockets, devices, files initially over
the limit, and files that grow over the limit while being read are rejected.
The nonblocking bounded reader never waits for a FIFO writer.

- `schema_version`: integer `1`.
- `host`: `os_id`, `os_version_id`, and a non-empty, duplicate-free
  `architectures` string array.
- `docker`: semantic-version strings `minimum_engine_version` and
  `minimum_compose_version`.
- `network`: non-empty `dns_probe` hostname.
- `planned_ports`: array of exact `{protocol, port,
  expected_compose_project}` objects. Protocol is `tcp` or `udp`; port is
  `1..65535`; each protocol/port pair is unique.
- `storage.root_minimum_free_bytes`: non-negative integer.
- `storage.local_path`: exact `{path, minimum_free_bytes, expected_uid,
  expected_gid}` object. The path is normalized, absolute, and non-root;
  numeric values are non-negative integers.
- `storage.required_mounts`: array of exact `{path, minimum_free_bytes,
  expected_uid, expected_gid, expected_source, filesystems, access_mode}`
  objects. Sources are non-empty, filesystem allowlists are non-empty and
  duplicate-free, paths are unique, and access is `ro` or `rw`.
- `installation`: exact `{identity_path, expected_identity}` object. The
  normalized identity path must be below `storage.local_path`; the expected
  identity is non-empty.

All constants that decide host acceptance are explicit policy fields. A policy
becomes qualified only through the issue-owned VM/bare-metal qualification
process; neither module defaults nor this fixture qualify values.

A planned port is accepted as an installation rerun only when every observed
listener can be tied to the expected Compose project. Container cgroups are
verified directly. For normal bridge-mode published ports whose host listener
runs in `docker.service`, preflight uses only the local rootful Docker socket to
list running candidates and inspect their published protocol/address/port and
`com.docker.compose.project` label. Only the Ubuntu 24.04 unified-cgroup-v2
shape `0::/system.slice/docker.service` authorizes this fallback; extra or mixed
hierarchies are refused. Listener and Docker IP literals are canonicalized.
Specific addresses must match exactly within their address family, while an
`ss` `*` listener matches only Docker's unspecified `0.0.0.0` or `::` binding.
Dual-stack ownership therefore requires Docker metadata for both family
bindings when both listener sockets are observed. The complete candidate list
is validated before inspection: zero, duplicate, non-full IDs, more than 64
candidates, missing or malformed metadata, ambiguous/multiple containers,
foreign projects, and any listener with other than exactly one PID are refused.
The complete list is not truncated, so the documented command-output-size
availability limitation still applies. Process names alone are never treated
as ownership evidence; all Docker commands remain read-only, argument-array,
fixed-environment, and time-bounded probes.

## Report and exit contract

On success, stdout contains exactly one newline-terminated, compact JSON object
with sorted keys. Diagnostics go only to stderr. The report schema is:

```text
{
  "schema_version": 1,
  "result": "pass" | "warn" | "refuse",
  "facts": { ...stable observed host fields... },
  "findings": [
    {"check_id": "...", "status": "pass" | "warn" | "refuse", "summary": "..."}
  ]
}
```

Findings are sorted by `check_id`; `refuse` takes precedence over `warn`, which
takes precedence over `pass`. Exit status is `0` for `pass` or `warn`, `1` for
`refuse`, and `2` for invalid policy/input or when no trustworthy complete
report can be produced. The complete report is serialized before the first
stdout write, and write/flush failures return `2` without exception details.
An operating-system write can accept some bytes before reporting a later
failure, so callers must discard stdout whenever the exit status is `2`.
After a failure on the process's real stdout, the CLI redirects that process
stream to the null device so interpreter shutdown cannot reflush the failed
destination; injected streams are neither replaced nor closed. Unexpected
exception text is not exposed. Diagnostics are best effort: stderr write or
flush failure is suppressed while preserving the intended exit status, and a
failed real process stderr is redirected to the null device to prevent a
shutdown reflush. Argument errors use the same injected-stderr, return-`2`
contract.

## Safety and exclusions

The preflight only reads files and metadata and runs fixed argument-array
inspection commands with a trusted path, fixed locale, no shell, and a five
second timeout. It never writes files, creates directories, formats or mounts
storage, changes services, installs software, reads Docker credentials, or
prints command stderr. Policies must not contain secrets; diagnostics never
repeat policy contents or unexpected exception text.

This slice does **not** perform VM qualification, installation, repair,
service rollout, secret provisioning, destructive testing, or application
readiness checks.

### Bounded-output defense in depth

Identity-file reads are capped at 1 MiB and command execution is time-bounded.
Captured stdout from fixed inspection commands and the resulting listener/fact
arrays are not yet byte/count bounded. Treat that as a known defense-in-depth
limit: run only on a controlled host, retain the timeout, and add explicit
command-output/report-size caps before accepting hostile-host output as a
strong availability boundary.

## Local configuration and secret custody

`bootstrap.secret_custody` initializes the host-local Git repository and keeps
its SOPS/age identity outside that repository. The supported defaults are:

- configuration repository: `/srv/wildstone/config`;
- deployment identity: `/var/lib/wildstone/custody/age.key`; and
- projected plaintext: `/run/wildstone/secrets`.

The repository contains reviewed non-secret intent plus `*.sops.json`
ciphertext. It never contains an age private identity or projected plaintext.
Directories are created only when they hold real intent; placeholder files are
not used. Each encrypted document has the exact versioned JSON shape
`{"schema_version":1,"files":[{"path":"...","content":"..."}]}`. The
projector rejects empty documents, unsafe or duplicate paths, unknown fields,
wrong recipients, malformed ciphertext, failed MAC/decryption, and unsafe
identity permissions before changing the active runtime generation.

Generate a new identity and repository:

```bash
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets initialize
```

Import an operator-provided identity without placing it in an argument:

```bash
python3 -m bootstrap.secret_custody \
  --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets initialize \
  --import-identity /media/offline/deployment.key
```

Seal from standard input, verify all ciphertext, and project one document:

```bash
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets seal foundation < foundation-secrets.json
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets verify
python3 -m bootstrap.secret_custody --repo /srv/wildstone/config \
  --identity /var/lib/wildstone/custody/age.key \
  --runtime /run/wildstone/secrets project foundation
```

Plaintext files are mode `0600` beneath mode `0700` generation directories.
Activation atomically changes the relative `current` symlink only after the
complete generation is written and synced. A failure before the atomic switch
preserves the previous generation; a failure reported after the switch retains
the newly active generation so `current` never dangles. Compose projects consume
file-backed secrets through `current`. Rotating a value therefore requires
deliberate container recreation after projection and health verification.

An age identity grants decryption authority wherever it is copied; age does
not cryptographically bind a key to a machine. Each host therefore receives a
distinct identity, ciphertext is restricted to exactly that recipient, and the
identity is separately escrowed using the recovery procedure in
[`recovery/README.md`](../recovery/README.md).

## Foundation scope preview (not an installer release)

```bash
python3 -B -m bootstrap.install --help
python3 -B -m bootstrap.install --plan
```

This executable first tracer prints the fixed five-service foundation scope,
logical dependency order, existing canonical Compose paths and outstanding
prerequisites. It takes no household inputs or credentials. No fixture or policy
is needed to preview scope; fictional qualification inputs remain the concern of
`bootstrap.preflight`. The preview does **not** run preflight, inspect the host,
install prerequisites, render another Compose model, or change host state.
`-B` also suppresses Python bytecode cache writes. Missing Docker is not treated
as success. Run the existing preflight separately with qualified policy when
ready to inspect a host; the example fixture is not qualification authority.

Exit `0` means only that help/scope was printed, never that installation or host
qualification succeeded. Missing `--plan`, unknown arguments, abbreviated flags,
credentials and `--apply`/`--yes` are refused with exit `2` and no plan output.
Argument diagnostics do not repeat supplied values. Do not put credentials in
arguments even when testing refusal: the operating system can expose them.
There is no approval receipt or apply path, including no no-op apply.

The ordering is a logical prerequisite overview, not commands for deploying the
shared identity project twice. Current Compose definitions remain authoritative
for image digests, mounts, secrets and per-service dependencies. This is not yet
the exact host-specific deployment plan that a later installer must present for
explicit approval. Clean-host package installation, complete secret generation
and reboot projection, private first-account provisioning, supported Homarr
onboarding/private administration board ACLs, safe resume, final read-back,
archive packaging and disposable-VM qualification remain release work. No usable
homepage or successful release is claimed by this slice. Recovery remains
incomplete until off-host backups and a demonstrated restore exist.
