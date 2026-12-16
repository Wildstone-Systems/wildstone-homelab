# Compose project validation fixture

This harmless project defines the checked-in convention for every Wildstone-managed project beneath `platform/` or `catalog/`:

- `compose.yaml` is the production-shaped project and pins every image by SHA-256 digest.
- `compose.fixture.env` contains scrubbed, non-secret values sufficient for `docker compose config`; secret-like values are forbidden, while secret file variables may point to `/dev/null`.
- `compose.contract.json` declares exact persistence and media bind sources and targets, file-backed service secrets, and media read-only policy. Every declared bind must use normalized long syntax with `bind.create_host_path=false`.
- Production deployments supply their own untracked environment and secret files. The fixture is never deployed.

The validator renders Compose into normalized JSON before checking the contract. Keep fixture paths and identifiers generic; never copy deployment data or credentials here.
