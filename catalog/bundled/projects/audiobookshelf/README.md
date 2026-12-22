# Audiobookshelf bundled project

This reviewed project packages Audiobookshelf release **v2.38.0**, upstream commit `1430c9fc642d586ff91c8d4cbed20aab2c47e473`, for `linux/amd64`. The image is immutable and Caddy reaches the `audiobookshelf` alias on the external `wildstone-routing` network; the application publishes no host port.

## Install

Run the checked-in installer from this directory. The application root must already exist; the two archive directories must already exist and remain externally managed. The installer creates only `config`, `metadata`, `audiobooks`, and `podcasts` directly below the application root, as `1000:1000` mode `0750`:

```bash
sudo python3 install.py \
  --app-root /srv/wildstone/apps/audiobookshelf \
  --audiobook-archive /srv/wildstone/media/audiobooks \
  --podcast-archive /srv/wildstone/media/podcasts \
  --url https://audiobooks.wildstone.home.arpa \
  --host-id host_0123456789abcdef0123456789abcdef \
  --homarr-url https://homarr.wildstone.home.arpa \
  --homarr-board Home \
  --homarr-api-key-file /root/.config/wildstone/homarr-audiobooks.key \
  --timezone America/Chicago
```

`--host-id` is required and must be the canonical designated-host identifier `host_` followed by 32 lowercase hexadecimal characters; it has no implicit default. `--wait-timeout` defaults to 180 seconds and accepts 10–900 seconds. Root is needed when the private installer config or any of the four app-owned directories is missing; an unprivileged rerun is supported once those files and directories exist with their reviewed ownership and modes. The command writes `config/.wildstone-audiobookshelf.env` as a non-secret `1000:1000` mode `0640` file, validates Compose through that file, requires the external `wildstone-routing` network to preexist before any application storage/config write, starts the fixed project with `docker compose up -d --wait`, verifies the one service is healthy with the exact six requested binds, and prints the URL and four backup roots.

The persisted config contains schema version 1, the installer-input digest, `HOST_ID`, all six canonical bind paths, `TZ`, `PUBLIC_URL`, `HOMARR_URL`, and `HOMARR_BOARD`; it never contains the Homarr API key. Rerunning with the same inputs validates the exact config and preserves data while Compose retains an unchanged healthy container. Any changed config input is refused before Docker is invoked. There is deliberately no uninstall or delete command. The installer does not install systemd units, edit Arcane state or Homarr's database directly, or create a deployment framework.

For break-glass direct Compose operation with Arcane unavailable, run these commands from this project directory. They use the exact persisted installer configuration and require no Homarr credential:

```bash
docker compose --env-file /srv/wildstone/apps/audiobookshelf/config/.wildstone-audiobookshelf.env -f compose.yaml config
docker compose --env-file /srv/wildstone/apps/audiobookshelf/config/.wildstone-audiobookshelf.env -f compose.yaml up -d --wait --wait-timeout 180
docker compose --env-file /srv/wildstone/apps/audiobookshelf/config/.wildstone-audiobookshelf.env -f compose.yaml ps
```

For the separately approved shared publication/deployment path, see `catalog/INSTALLATION.md` in the repository. Its checked-in `PublishedAdapter` takes the canonical published project directory and all six explicit roots; app-owned roots may be disjoint. Exact equivalent legacy roots retain the existing installer-input digest and config bytes. Shared stage receipts are private backend state outside both the project and publisher session namespace.

## Storage and media boundary

`/config` and `/metadata` are writable application state. `/audiobooks` and `/podcasts` are dedicated app-owned writable primary media roots. Project metadata v3 lets installation clients select only the six declared canonical source paths and the reviewed time zone; it retains all access, ownership, mode, creation, and mountpoint rules as catalog authority. The four app-owned leaves are `1000:1000` mode `0750` and use `create-leaf`. The external archives remain outside Audiobookshelf deletion authority at read-only `/archives/audiobooks` and `/archives/podcasts`; both use `require-existing` and must be mountpoints. No exact mount source or filesystem is pinned for these archives. The household contract requires both external archive mounts; neither is optional. Every bind sets `create_host_path: false`; a missing host path must refuse deployment rather than becoming an empty Docker-created directory.

In-app upload is supported in `/audiobooks`, and in-app podcast downloading is supported in `/podcasts`. Both features are confined to the dedicated writable roots. Archive files remain externally curated and read-only.

## Routing and Homarr

The reviewed household route is `audiobooks.wildstone.home.arpa` to `audiobookshelf:80`. Before installing, create a Homarr v2 API key whose account can modify all applications and the selected board. Store the single `<id>.<token>` line in a root-owned mode `0600` regular file; the installer reads it directly and never places it in argv, environment, output, or the receipt.

After Audiobookshelf is healthy, the installer uses Homarr's supported APIs to require one exact board, create the exact **Audiobooks** application, and add its 2×2 app tile at Homarr's first free position. It never replaces board content or modifies/deletes existing apps or items. The reviewed icon is Audiobookshelf's official `https://audiobookshelf.org/img/Logo.png`. A non-secret mode `0640`, owner `1000:1000` receipt at `config/.wildstone-audiobookshelf-homarr.json` records the exact inputs and either `prepared` or `complete` phase. The prepared phase is durable before the board-item POST; a retry after an unknown POST outcome refuses with a manual-recovery message rather than risking a duplicate. An exact pre-existing app without an installer receipt also refuses as ambiguous. A complete receipt plus exact board, app and selected-board item makes normal reruns idempotent without any unpublished board-read API. No Homarr database access or full-board PUT is used. Item verification uses the supported API-key authenticated GET query `board.getItems` with exact `boardId` and `itemId`, not an invented REST item-list endpoint or whole-board read/repair. The pinned [v2.15.0 query implementation](https://github.com/homarr-labs/homarr/blob/v2.15.0/packages/api/src/router/board.ts) and [API-key GET transport](https://github.com/homarr-labs/homarr/blob/v2.15.0/apps/nextjs/src/app/api/trpc/%5Btrpc%5D/route.ts) are its authority. No Caddy reconciler is introduced; Caddy route installation remains an explicit reviewed platform operation.

The supported API path was also qualified against the pinned Homarr **v2.15.0** live fixture exposing OpenAPI version **1.1.0**: the installer created one app and one tile, then reran from the complete receipt without another POST. That earlier evidence predates the selected-item GET verification added for #391. The new shared published-project adapter and GET read-back currently have synthetic-fixture qualification only; milestone 3 must separately qualify them against an isolated real ABS/Homarr pair.

## Backup and recovery

Stop Audiobookshelf before backing up all four writable roots. The catalog backup inventory is `audiobooks`, `podcasts`, `config`, and `metadata`; the `config` root includes both `config/.wildstone-audiobookshelf.env` and `config/.wildstone-audiobookshelf-homarr.json`. Restoring the `config` root preserves direct-Compose inputs and the Homarr ownership receipt, so a post-restore installer rerun remains idempotent. Restore bulk roots before state, then validate the two required read-only archives and start exactly one writer through direct Compose. The in-app backup excludes uploaded audiobooks and downloaded podcasts; it is partial state/metadata, not the catalog backup. Encrypt every catalog backup and apply the operator retention policy. Arcane, Homarr, Caddy, and shared sign-in are not recovery dependencies.

`latest_restore_evidence` remains `null`; issue #376 owns encrypted off-host backup and restore execution. This catalog contract does not claim that backend exists.

## Runtime qualification

The pinned v2.38.0 amd64 image passed the isolated real-container gate with numeric `1000:1000`, `no-new-privileges`, all capabilities dropped, read-only root, a bounded 64 MiB `/tmp` tmpfs, 1 GiB memory, 1 CPU, and 512 PIDs. Repeated qualification measured the cgroup peak below 100 MiB across startup, fixture scan, playback, backup, upgrade, and recreation. The normalized-model validator permits only the exact reviewed `mem_limit: 1g` and `cpus: 1.0` source shapes (normalized as `1073741824` and `1`) and rejects alternate, hostile, or over-budget forms.

The gate initialized one root through `/init`, created a non-root uploader with `upload=true` and `delete=false`, and uploaded a generated audio fixture through the supported multipart `/api/upload` endpoint. It verified the uploaded byte hash, `1000:1000` ownership, safe mode and writable-root location, then proved the documented item-delete API was refused and the file unchanged. The documented delete endpoint removes a library item but does not hard-delete its files, so upstream exposes no closed supported hard-delete request to test; the qualification does not claim otherwise.

A deterministic guest-only RSS/audio server was allowlisted by its exact Docker gateway address while the SSRF filter remained enabled. Audiobookshelf created the podcast and downloaded its episode through the supported APIs. Upstream's supported download did not preserve source-byte identity, so source-byte hash equality is not supportable; the gate instead retained the resulting downloaded-file SHA-256 and proved that exact file, `1000:1000` ownership, safe mode, path, user, two libraries, two items, and 50% playback progress across direct-Compose rerun, force recreation, v2.37.2 to v2.38.0 upgrade, qualified downgrade, final upgrade, and an actual disposable QEMU/TCG guest reboot. Arcane remained absent. A household-host physical reboot remains deployment-time evidence; encrypted off-host restore remains issue #376 scope.

## Upgrade coupling

An upgrade is one reviewed change: update the documented upstream release and commit, immutable image pin, checked-in normalized Compose model, catalog project version, image pin, and project digest together. Regenerate `compose.rendered.json` with the repository-pinned Compose CLI and recompute the digest with `canonical_project_digest`; never update one element independently.
