"""Guest-only prerequisite qualification entrypoint, copied into disposable QEMU."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import io
import tarfile
from dataclasses import asdict

from bootstrap import host_packages as hp
from bootstrap import preflight as pf


SNAPSHOT_POLICY = json.loads((Path(__file__).resolve().parents[1] /
    "git-noble-amd64-snapshot-qualification.json").read_text())
SNAPSHOT_RELEASE_SHA256 = SNAPSHOT_POLICY["inrelease_sha256"]
SNAPSHOT_SOURCE_PATH = "/etc/apt/sources.list.d/wildstone-qualification-perl.sources"
SNAPSHOT_PREFERENCES_PATH = "/etc/apt/preferences.d/wildstone-qualification-perl"
SNAPSHOT_SOURCE = ("Types: deb\nURIs: " + SNAPSHOT_POLICY["snapshot_url"] +
    "\nSuites: noble-updates\nComponents: main\nArchitectures: amd64\n"
    "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg " +
    SNAPSHOT_POLICY["signer_fingerprint"] + "\n")
# Deny other snapshot packages even if a live pocket later loses a candidate.
SNAPSHOT_PREFERENCES = ("Package: perl libperl5.38t64 perl-modules-5.38\n"
    "Pin: origin snapshot.ubuntu.com\nPin-Priority: 990\n\n"
    "Package: *\nPin: origin snapshot.ubuntu.com\nPin-Priority: -1\n")


def snapshot_release():
    """Fetch bounded public metadata, never an unsigned package or trust key."""
    from urllib.request import urlopen
    with urlopen(SNAPSHOT_POLICY["snapshot_url"] + "/dists/noble-updates/InRelease", timeout=30) as response:
        content = response.read(1048577)
    if len(content) > 1048576:
        raise ValueError("snapshot release exceeds bound")
    return content


def align_git_snapshot(root, work, original, key, runner):
    """Explicit disposable-guest setup, separate from normal adapter approval.

    Caller has already checked QEMU/root/opt-in. Never rewrite base sources or
    accept a different source inventory. This is not a production package API.
    """
    hp._check_sources(root, hp.PackagePolicy(key=key, **original))
    writes = ((SNAPSHOT_SOURCE_PATH, SNAPSHOT_SOURCE),
              (SNAPSHOT_PREFERENCES_PATH, SNAPSHOT_PREFERENCES))
    for logical, content in writes:
        target = hp._target(root, logical)
        if target.exists() and target.read_text() != content:
            raise ValueError("conflicting qualification snapshot input")
    release = snapshot_release()
    if hashlib.sha256(release).hexdigest() != SNAPSHOT_RELEASE_SHA256:
        raise ValueError("snapshot release hash differs")
    work.mkdir(parents=True, exist_ok=True)
    evidence = work / "snapshot.InRelease"
    evidence.write_bytes(release)
    verification = runner.run(("gpgv", "--status-fd", "1", "--keyring",
        str(root / "usr/share/keyrings/ubuntu-archive-keyring.gpg"), str(evidence)))
    (work / "snapshot-signature.log").write_text(verification.stdout + verification.stderr)
    if (verification.returncode or not any(line.startswith("[GNUPG:] VALIDSIG " +
            SNAPSHOT_POLICY["signer_fingerprint"] + " ") for line in verification.stdout.splitlines())):
        raise ValueError("snapshot signature differs")
    data = dict(original)
    data["packages"] = original["packages"] + SNAPSHOT_POLICY["additional_packages"]
    data["qualification"] = SNAPSHOT_POLICY["scope"]
    data["apt_sources"] = original["apt_sources"] + [[SNAPSHOT_SOURCE_PATH,
        hashlib.sha256(SNAPSHOT_SOURCE.encode()).hexdigest()]]
    hp.PackagePolicy(key=key, **data)  # Validate before any apt input is created.
    for logical, content in writes:
        target = hp._target(root, logical)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x", encoding="ascii") as stream:
            stream.write(content)
        target.chmod(0o644)
    return data


def qualify_runtime(work, runner):
    """Exercise Compose/container lifecycle without another network/image trust input."""
    rootfs = work / "probe-rootfs.tar"
    with tarfile.open(rootfs, "w") as archive:
        for name in ("usr/bin/true", "lib/x86_64-linux-gnu/libc.so.6", "lib64/ld-linux-x86-64.so.2"):
            content = Path("/" + name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(content))
    compose = work / "probe.compose.yaml"
    compose.write_text("services:\n  probe:\n    image: wildstone-prerequisite:qualification\n"
                       "    pull_policy: never\n    command: [/usr/bin/true]\n")
    docker = ("docker", "--host", "unix:///var/run/docker.sock")
    project = (*docker, "compose", "--project-name", "prerequisite-qualification", "--file", str(compose))
    commands = ((*docker, "image", "import", str(rootfs), "wildstone-prerequisite:qualification"),
                (*project, "up", "--pull", "never", "--abort-on-container-exit", "--exit-code-from", "probe"),
                (*docker, "inspect", "--format", "{{.State.ExitCode}}", "prerequisite-qualification-probe-1"))
    exit_code = None
    try:
        for command in commands:
            result = runner.run(command)
            with (work / "runtime.log").open("a") as stream:
                stream.write(json.dumps({"argv": command, "returncode": result.returncode,
                                         "stdout": result.stdout, "stderr": result.stderr}) + "\n")
            if result.returncode:
                raise RuntimeError("runtime lifecycle failed; see runtime.log")
            exit_code = result.stdout.strip()
        if exit_code != "0":
            raise RuntimeError("runtime container did not exit successfully")
        return 0
    finally:
        cleanup = runner.run((*project, "down"))
        if cleanup.returncode:
            raise RuntimeError("runtime Compose cleanup failed")


def preflight_policy(policy, local):
    return pf.PreflightPolicy.from_mapping({
        "schema_version": 1,
        "host": {"os_id": "ubuntu", "os_version_id": "24.04", "architectures": ["x86_64"]},
        "docker": {"minimum_engine_version": policy.engine_version,
                   "minimum_compose_version": policy.compose_version},
        "network": {"dns_probe": "download.docker.com"}, "planned_ports": [],
        "storage": {"root_minimum_free_bytes": 1073741824, "local_path": {
            "path": str(local), "minimum_free_bytes": 1073741824,
            "expected_uid": 0, "expected_gid": 0}, "required_mounts": []},
        "installation": {"identity_path": str(local / "identity.json"),
                         "expected_identity": "prerequisite-qualification"},
    })


def review_discovery(simulation, snapshots, data, *, snapshot):
    """Retain discovery evidence, refusing upgrades/removals just like the adapter."""
    closure = []
    safe = True
    for line in simulation.stdout.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            safe = False
        if line.startswith("Inst "):
            match = re.fullmatch(r"Inst ([a-z0-9][a-z0-9+.-]+) \(([^ ]+) [^\n]+\)", line)
            if not match or match[1] in dict(closure):
                safe = False
            else:
                closure.append([match[1], match[2]])
    ready = (safe and not simulation.returncode and
             sorted(snapshots) == sorted(data["apt_sources"]) and
             sorted(closure) == sorted(data["packages"]) and
             not snapshot)  # Discovery is never installation approval.
    return sorted(closure), ready


def main():
    snapshot_mode = sys.argv[1:] == ["--approved-isolated-guest", "--git-snapshot-discovery"]
    if ((sys.argv[1:] != ["--approved-isolated-guest"] and not snapshot_mode) or os.geteuid() != 0 or
            Path("/sys/class/dmi/id/sys_vendor").read_text().strip() != "QEMU"):
        raise SystemExit("isolated QEMU guest approval required")
    base = Path(__file__).resolve().parents[1]
    data = json.loads((base / "docker-noble-amd64-qualification.json").read_text())
    key = (base / "docker-signing-key.asc").read_text()
    policy = hp.PackagePolicy(key=key, **data)
    work = Path("/var/lib/wildstone-prerequisite-qualification")
    work.mkdir(mode=0o755, exist_ok=True)
    local = work / "storage"  # Planned foundation storage stays absent; no fake identity.
    selected_preflight = preflight_policy(policy, local)
    before = hp.inspect(selected_preflight)
    if before.state == "existing":
        print(json.dumps({"status": "existing", "preflight": asdict(before.preflight)}))
        return
    if before.state != "absent":
        print(json.dumps({"status": "refuse", "preflight": asdict(before.preflight)}))
        return
    runner = hp.PackageCommandRunner()
    if snapshot_mode:
        # Preserve the real dependency/Provides fields, not a sparse reconstruction.
        (work / "initial-dpkg-status").write_bytes(Path("/var/lib/dpkg/status").read_bytes())
        data = align_git_snapshot(Path("/"), work, data, key, runner)
        policy = hp.PackagePolicy(key=key, **data)
    # Qualification discovery only: isolated source/list cache, no package install.
    # Snapshot setup above is separately and explicitly approved guest-only input.
    sources = work / "sources"
    sources.mkdir(exist_ok=True)
    lists = work / "lists"
    (lists / "partial").mkdir(parents=True, exist_ok=True)
    source_paths = sorted(Path("/etc/apt/sources.list.d").glob("*.sources"))
    source_paths += sorted(Path("/etc/apt/sources.list.d").glob("*.list"))
    if Path("/etc/apt/sources.list").exists():
        source_paths.append(Path("/etc/apt/sources.list"))
    snapshots = []
    for index, path in enumerate(source_paths):
        if str(path) == hp.SOURCE_PATH:
            continue
        text = path.read_text()
        snapshots.append([str(path), hashlib.sha256(text.encode()).hexdigest()])
        (sources / (str(index) + path.suffix)).write_text(text)
    public_key = work / "docker.asc"
    public_key.write_text(key)
    (sources / "docker.sources").write_text(hp.SOURCE.replace(hp.KEY_PATH, str(public_key)))
    opts = ("-o", "Dir::Etc::sourcelist=-", "-o", "Dir::Etc::sourceparts=" + str(sources),
            "-o", "Dir::State::lists=" + str(lists), "-o", "APT::Update::Error-Mode=any")
    runner = hp.PackageCommandRunner()
    update = runner.run(("apt-get", *opts, "update"))
    (work / "discovery-update.log").write_text(update.stdout + update.stderr)
    report = {"status": "discovery-failed", "sources": sorted(snapshots),
              "source_contents": {str(path): path.read_text() for path in source_paths},
              "discovery_update_returncode": update.returncode,
              "initial_preflight": asdict(before.preflight)}
    if update.returncode:
        print(json.dumps(report))
        return
    simulation = runner.run(("apt-get", *opts, "--simulate", "--yes", "--no-remove", "--no-upgrade",
                             "--no-install-recommends", "install",
                             *(name + "=" + version for name, version in policy.packages)))
    (work / "discovery-simulate.log").write_text(simulation.stdout + simulation.stderr)
    closure, approved = review_discovery(simulation, snapshots, data, snapshot=snapshot_mode)
    report.update(status="policy-review-required", closure=closure,
                  simulation_returncode=simulation.returncode,
                  snapshot_discovery_only=snapshot_mode,
                  closure_qualified=(not snapshot_mode or SNAPSHOT_POLICY["closure_qualified"]))
    if not approved:
        print(json.dumps(report))
        return
    plan = hp.propose(before, policy)
    protected = [Path(hp.SOURCE_PATH), Path(hp.KEY_PATH)]
    snapshot = [path.read_bytes() if path.exists() else None for path in protected]
    try:
        hp.execute(plan, selected_preflight, approval=None)
    except hp.PackageError:
        pass
    else:
        raise RuntimeError("approval refusal failed")
    if snapshot != [path.read_bytes() if path.exists() else None for path in protected]:
        raise RuntimeError("refusal wrote source/key")
    report["approval_refusal_verified"] = True
    # The opt-in host invocation explicitly authorizes this fixed release-owned
    # operation in an isolated disposable guest, not a user-facing CLI approval.
    class LoggedPackageRunner(hp.PackageCommandRunner):
        def run(self, argv):
            result = super().run(argv)
            with (work / "adapter-commands.jsonl").open("a") as stream:
                stream.write(json.dumps({"argv": argv, "returncode": result.returncode,
                                         "stdout": result.stdout, "stderr": result.stderr}) + "\n")
            return result

    hp.PackageCommandRunner = LoggedPackageRunner
    result = hp.execute(plan, selected_preflight, approval=plan.operation_id)
    report.update(status=result.status, operation_id=plan.operation_id,
                  inspection=asdict(result.inspection) if result.inspection else None)
    if result.status == "ready":
        report["runtime_exit_code"] = qualify_runtime(work, runner)
        preserved = hp.inspect(selected_preflight)
        try:
            hp.propose(preserved, policy)
        except hp.PackageError:
            report["rerun_refusal_verified"] = True
        else:
            raise RuntimeError("existing runtime reproposal accepted")
        try:
            hp.execute(plan, selected_preflight, approval=plan.operation_id)
        except hp.PackageError:
            report["stale_approval_refusal_verified"] = True
        else:
            raise RuntimeError("stale approved operation replay accepted")
    # Diagnostics are retained only inside the guest and exported as local
    # scratch artifacts by the host, not printed by the production adapter.
    print(json.dumps(report))


if __name__ == "__main__":
    main()
