# Unified catalog project custody

This is the canonical operator contract for catalog projects. The Arcane,
architecture, product, and recovery runbooks link here instead of defining a
second ownership model. These procedures are review material; they do not
authorize a live deployment.

## One project root and one classifier

Every durable project definition has exactly one canonical path:
`/srv/wildstone/config/projects/<project>`. There is no durable secondary
project root. Arcane may edit a mounted canonical project definition, but Arcane
gets no `.git`, no repository mount, no Git credential, no private key, and no
repository write mount. In exact terms: no repository write mount. It also gets
no separate durable project-definition root. Arcane's direct rootful Docker socket is **host-root-equivalent** authority,
not a security boundary.

The exact state vocabulary is `managed`, `modified`, `custom`, `dirty`, and `pending`.
Their meanings are:

- `managed`: committed bytes, metadata, catalog tuple, and desired digest all
  match the bundled catalog.
- `modified`: committed catalog provenance remains, but the committed project is
  an intentional local derivative of that catalog entry.
- `custom`: the committed project has no catalog provenance.
- `dirty`: tracked, staged, or untracked bytes differ from the committed project.
- `pending`: canonical project bytes exist but no completed custody commit owns
  them yet.

`invalid` is the fail-closed report result, not a project state. Invalid input,
an unknown or unassigned host, duplicate/colliding custody, unreadable metadata,
or an ambiguous observation has precedence over every state and fails closed.
`publish`, `adopt`, and `reset` are deliberate actions, not states.

## Decisions are explicit

**Keep** means preserve the current bytes byte-for-byte and make no custody
change. Inspect only bounded private diff evidence under
`/srv/wildstone/private/catalog-diffs`; never put diff content in CI, Git,
chat, or public evidence. A reviewed change may **publish or adopt** through the
publisher. A **deliberate reset** requires an exact reviewed commit and an exact
private diff review. No inferred adoption is permitted: Arcane edits, matching
bytes, or a successful status read never imply adoption.

Publication never deploys or restarts containers and never mutates application
data. It changes only canonical project configuration and its one local Git commit. Deployment is a separate approval after classification
and exact commit read-back.

## Writer fence and current CLI

One root-owned transaction lock, `/run/lock/wildstone-catalog.lock`, covers the
whole prepare/publish/recover decision. The Arcane writer fence stops Arcane and
observes it stopped before source relocation; Arcane remains stopped through
publication, exact commit read-back, classification, and recovery. The private
transaction root, private quarantine, and private source custody are distinct
mode-`0700` roots outside Git, Arcane writable storage, application data, and
runtime plaintext:

- `/srv/wildstone/private/catalog-publication-transactions`
- `/srv/wildstone/private/catalog-quarantine`
- `/srv/wildstone/private/catalog-source-custody`

Use the CLI implemented and tested by `catalog/__main__.py`. Replace every angle
bracket and exported variable with a reviewed exact value. The allowlist contains
only reviewed definition files; it excludes secrets, state, databases, logs,
volumes, sockets, `.git`, and application data.

```bash
sudo -i
cd /srv/wildstone
exec 9>/run/lock/wildstone-catalog.lock
flock -n 9 || { echo 'catalog transaction already active' >&2; exit 73; }
export WILDSTONE_HOST_ID='<enrolled-host-id>'
export PROJECT='<project>'
export SERVICE_ID='<service-id>'
export SOURCE='/srv/wildstone/private/catalog-source-custody/<transaction>/source'
export ALLOWLIST='/srv/wildstone/private/catalog-source-custody/<transaction>/allowlist'
arcane=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml)
timeout 120 "${arcane[@]}" stop arcane
test -z "$("${arcane[@]}" ps --status running -q arcane)"
python3 -m catalog prepare \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root /srv/wildstone/private/catalog-publication-transactions \
  --source "$SOURCE" --allowlist "$ALLOWLIST" \
  --service-id "$SERVICE_ID" \
  --catalog-source-root /srv/wildstone/config/catalog/bundled \
  --action publish
python3 -m catalog publish \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root /srv/wildstone/private/catalog-publication-transactions \
  --source "$SOURCE" --allowlist "$ALLOWLIST" \
  --service-id "$SERVICE_ID" \
  --catalog-source-root /srv/wildstone/config/catalog/bundled \
  --action publish
python3 -m catalog status \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID"
```

For adoption, preserve the same inputs and add exactly `--action adopt`,
`--adopt-source <reviewed-source-label>`,
`--diff-evidence /srv/wildstone/private/catalog-diffs/<reviewed-file>`, and
`--diff-sha256 <lowercase-sha256>`. The bounded evidence must be reviewed before
invocation. Do not invent a module-level `catalog.publication` command.

## Journal and recovery boundary

The journal uses these exact phases: `prepared`, `candidate-verified`,
`publication-started`, `files-published`, `index-verified`, `commit-attempted`,
`commit-verified`, and `classification-verified`. Each transition is durable.
Success requires the exact expected child commit, clean index/worktree, exact
project tree read-back, authoritative state classification, journal unlink, and
parent-directory fsync.

Recovery runs while holding the same lock and with Arcane stopped:

```bash
python3 -m catalog recover \
  --repo /srv/wildstone/config \
  --catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json \
  --known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json \
  --host "$WILDSTONE_HOST_ID" --project "$PROJECT" \
  --private-root /srv/wildstone/private/catalog-publication-transactions
```

A precommit outcome restores the exact prior Git/index/project namespace,
quarantines partial candidates, and preserves the source without application
mutation. A postcommit outcome finishes exact commit and classification
read-back, preserves the old source, and stops before the separate deployment
approval. If phase, ancestry, bytes, destination, index, or commit outcome is
ambiguous, preserve the journal and all bytes, keep Arcane stopped, and do not
delete, move, or retry anything. Use only stable inspection (`git status`,
`git show --stat`, catalog `status`, descriptor identities, and recorded
digests), then obtain manual recovery review.

## Break-glass and separation

With Arcane, Homarr, identity, and Caddy unavailable, an operator uses SSH and
direct Compose from the canonical path:

```bash
sudo -i
cd /srv/wildstone
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml config
docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml ps
```

Starting, stopping, or recreating that application is a separate approved live
change. The Caddy public root may be referenced where application TLS requires
it; never copy, mount, publish, or reference the Caddy private key.

Homarr remains platform-only in this branch. A later app issue may publish
reviewed links and visibility metadata only, through conflict-preserving manual
onboarding that preserves existing boards and user edits. The empty production
catalog contains no application; do not add Homarr or a placeholder application.
Configuration recovery restores reviewed definitions, ciphertext, evidence, and
age custody. Application-data recovery restores private service payloads under a
separate single-writer procedure and approval.
