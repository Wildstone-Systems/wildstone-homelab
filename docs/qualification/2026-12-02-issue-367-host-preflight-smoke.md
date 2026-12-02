# Issue #367 Ubuntu 24.04 host-preflight smoke

- **Run:** 2026-12-02T06:22:40Z
- **Tested revision:** `5f829768887705f63a7f6464fd20885e270ef1c2`
- **Environment:** KVM guest, Ubuntu Server 24.04.3 LTS, x86-64
- **Kernel:** `6.8.0-151-generic`
- **Docker Engine:** client/server `29.1.3`
- **Docker Compose:** `2.40.3+ds1-0ubuntu1~24.04.1`
- **Policy SHA-256:** `969a566df778027a93287381d091190e1c71d05e7dc7e00556985d07afe018c9`

The qualification policy used only scrubbed values. It required Ubuntu 24.04
x86-64, Docker Engine 26.0.0 or newer, Compose 2.27.0 or newer, successful
`localhost` resolution, synchronized systemd-timesyncd state, 1 GiB free on
root and the nearest existing ancestor of a deliberately absent local state
path, no planned ports, and no required external mounts.

## Procedure

1. Confirm the proposed local state path is absent.
2. Capture before inventories for:
   - relevant filesystem objects and absence of the proposed state path;
   - mounted filesystems;
   - active systemd services;
   - Docker containers, networks, and volumes; and
   - listening TCP and UDP sockets.
3. Run `python3 -m bootstrap.preflight --policy <scrubbed-policy>` twice.
4. Capture the same inventories after both runs.
5. Compare both reports byte for byte and compare the before/after inventories.
6. Confirm the proposed state path was not created and
   `systemd-timedated.service` remained inactive.

Raw evidence remained local because live listener, process, network, and Docker
inventories contain deployment identifiers that repository policy forbids
committing.

## Result

- First run: exit `0`, report result `pass`.
- Second run: exit `0`, report result `pass`.
- Findings on each run: **14 pass, 0 warn, 0 refuse**.
- Reports: byte-identical.
- Filesystem, mount, active-service, Docker-object, and listening-socket
  inventories: identical before and after.
- Proposed local state path: absent before and after.
- `systemd-timedated.service`: inactive before and after; the preflight uses the
  descriptor-safe `/run/systemd/timesync/synchronized` marker and performs no
  D-Bus time-status query.

This satisfies the issue's Ubuntu 24.04 VM smoke and run-twice no-mutation
acceptance check for the clean-host policy used here.
