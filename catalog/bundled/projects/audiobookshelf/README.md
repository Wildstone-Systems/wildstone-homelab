# Audiobookshelf bundled project

This reviewed project packages Audiobookshelf release **v2.38.0**, upstream commit `1430c9fc642d586ff91c8d4cbed20aab2c47e473`, for `linux/amd64`. The image is immutable and Caddy reaches the `audiobookshelf` alias on the external `wildstone-routing` network; the application publishes no host port.

## Storage and media boundary

`/config` and `/metadata` are writable persistent state. `/audiobooks` and `/podcasts` are required, externally managed, read-only library mounts. Every bind sets `create_host_path: false`; a missing host path must refuse deployment rather than becoming an empty Docker-created directory.

Podcasts in this profile are externally managed: in-app podcast downloading is intentionally unsupported. Add and update podcast files outside Audiobookshelf, then let the application scan the read-only library.

## Routing and Homarr

The reviewed household route is `audiobooks.wildstone.home.arpa` to `audiobookshelf:80`. Add its **Audiobooks** household link using conflict-preserving manual Homarr onboarding through Homarr's supported administration UI. Do not edit Homarr's database. No Homarr import or reconciler is authorized, and household-owned boards or items must not be reset. No Caddy reconciler is introduced; Caddy route installation remains an explicit reviewed platform operation.

## Backup and recovery

Stop Audiobookshelf before backing up `config` and then `metadata`. Encrypt every backup and apply the operator retention policy. Recovery requires configuration custody, secret custody (even though this project currently declares no application secret), and application data. Fence the original writer, restore `config` and then `metadata`, validate the required read-only libraries, and start exactly one writer through direct Compose. Arcane, Homarr, Caddy, and shared sign-in are not recovery dependencies.

`latest_restore_evidence` remains `null`; issue #376 owns real encrypted off-host restore evidence.

## Runtime qualification

The pinned v2.38.0 amd64 image passed the isolated real-container gate with numeric `1000:1000`, `no-new-privileges`, all capabilities dropped, read-only root, a bounded 64 MiB `/tmp` tmpfs, 1 GiB memory, 1 CPU, and 512 PIDs. Repeated qualification measured the cgroup peak below 100 MiB across startup, fixture scan, playback, backup, upgrade, and recreation. The normalized-model validator permits only the exact reviewed `mem_limit: 1g` and `cpus: 1.0` source shapes (normalized as `1073741824` and `1`) and rejects alternate, hostile, or over-budget forms.

The gate initialized one root through `/init`, created one library through the supported API, scanned one generated audio fixture, exercised playback, wrote and read known 50% progress, created an in-app metadata backup, and proved exact state across direct-Compose rerun and force recreation while Arcane was absent. A v2.37.2 fixture upgraded to v2.38.0 with user, library, item, and progress intact; a qualified direct downgrade also preserved that state before the final return to v2.38.0. Physical reboot remains deployment-time evidence, and encrypted off-host restore remains issue #376 scope.

## Upgrade coupling

An upgrade is one reviewed change: update the documented upstream release and commit, immutable image pin, checked-in normalized Compose model, catalog project version, image pin, and project digest together. Regenerate `compose.rendered.json` with the repository-pinned Compose CLI and recompute the digest with `canonical_project_digest`; never update one element independently.
