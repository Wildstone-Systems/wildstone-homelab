# Audiobookshelf bundled project

This reviewed project packages Audiobookshelf release **v2.38.0**, upstream commit `1430c9fc642d586ff91c8d4cbed20aab2c47e473`, for `linux/amd64`. The image is immutable and Caddy reaches the `audiobookshelf` alias on the external `wildstone-routing` network; the application publishes no host port.

## Storage and media boundary

`/config` and `/metadata` are writable application state. `/audiobooks` and `/podcasts` are dedicated app-owned writable primary media roots. The external archives remain outside Audiobookshelf deletion authority at read-only `/archives/audiobooks` and `/archives/podcasts`. The base household profile requires both archive mounts; a future catalog version may omit them, but must never turn them writable. Every bind sets `create_host_path: false`; a missing host path must refuse deployment rather than becoming an empty Docker-created directory.

In-app upload is supported in `/audiobooks`, and in-app podcast downloading is supported in `/podcasts`. Both features are confined to the dedicated writable roots. Archive files remain externally curated and read-only.

## Routing and Homarr

The reviewed household route is `audiobooks.wildstone.home.arpa` to `audiobookshelf:80`. Add its **Audiobooks** household link using conflict-preserving manual Homarr onboarding through Homarr's supported administration UI. Do not edit Homarr's database. No Homarr import or reconciler is authorized, and household-owned boards or items must not be reset. No Caddy reconciler is introduced; Caddy route installation remains an explicit reviewed platform operation.

## Backup and recovery

Stop Audiobookshelf before backing up all four writable roots. The catalog backup inventory is `audiobooks`, `podcasts`, `config`, and `metadata`; restore bulk roots before state, then validate the two required read-only archives and start exactly one writer through direct Compose. The in-app backup excludes uploaded audiobooks and downloaded podcasts; it is partial state/metadata, not the catalog backup. Encrypt every catalog backup and apply the operator retention policy. Arcane, Homarr, Caddy, and shared sign-in are not recovery dependencies.

`latest_restore_evidence` remains `null`; issue #376 owns encrypted off-host backup and restore execution. This catalog contract does not claim that backend exists.

## Runtime qualification

The pinned v2.38.0 amd64 image passed the isolated real-container gate with numeric `1000:1000`, `no-new-privileges`, all capabilities dropped, read-only root, a bounded 64 MiB `/tmp` tmpfs, 1 GiB memory, 1 CPU, and 512 PIDs. Repeated qualification measured the cgroup peak below 100 MiB across startup, fixture scan, playback, backup, upgrade, and recreation. The normalized-model validator permits only the exact reviewed `mem_limit: 1g` and `cpus: 1.0` source shapes (normalized as `1073741824` and `1`) and rejects alternate, hostile, or over-budget forms.

The gate initialized one root through `/init`, created a non-root uploader with `upload=true` and `delete=false`, and uploaded a generated audio fixture through the supported multipart `/api/upload` endpoint. It verified the uploaded byte hash, `1000:1000` ownership, safe mode and writable-root location, then proved the documented item-delete API was refused and the file unchanged. The documented delete endpoint removes a library item but does not hard-delete its files, so upstream exposes no closed supported hard-delete request to test; the qualification does not claim otherwise.

A deterministic guest-only RSS/audio server was allowlisted by its exact Docker gateway address while the SSRF filter remained enabled. Audiobookshelf created the podcast and downloaded its episode through the supported APIs. Upstream's supported download did not preserve source-byte identity, so source-byte hash equality is not supportable; the gate instead retained the resulting downloaded-file SHA-256 and proved that exact file, `1000:1000` ownership, safe mode, path, user, two libraries, two items, and 50% playback progress across direct-Compose rerun, force recreation, v2.37.2 to v2.38.0 upgrade, qualified downgrade, final upgrade, and an actual disposable QEMU/TCG guest reboot. Arcane remained absent. A household-host physical reboot remains deployment-time evidence; encrypted off-host restore remains issue #376 scope.

## Upgrade coupling

An upgrade is one reviewed change: update the documented upstream release and commit, immutable image pin, checked-in normalized Compose model, catalog project version, image pin, and project digest together. Regenerate `compose.rendered.json` with the repository-pinned Compose CLI and recompute the digest with `canonical_project_digest`; never update one element independently.
