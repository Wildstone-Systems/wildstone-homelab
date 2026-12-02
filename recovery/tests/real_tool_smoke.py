"""Real sops/age/git round trip for CI qualification."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from bootstrap.secret_custody import (
    Layout,
    SopsRunner,
    initialize_repository,
    project_document,
    seal_document,
    verify_repository,
)
from recovery.secret_custody import (
    RecoveryRunner,
    export_custody,
    restore,
    snapshot_repository,
)


def _generate_identity(path: Path) -> str:
    age_keygen = os.environ.get("WILDSTONE_AGE_KEYGEN", "age-keygen")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("wb") as stream:
        subprocess.run(
            (age_keygen,),
            check=True,
            stdout=stream,
            stderr=subprocess.DEVNULL,
        )
    os.chmod(path, 0o600)
    return subprocess.run(
        (age_keygen, "-y", str(path)),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="wildstone-custody-") as directory:
        root = Path(directory)
        layout = Layout(root / "config", root / "deployment" / "age.key", root / "runtime")
        bootstrap_runner = SopsRunner(
            sops_path=os.environ.get("WILDSTONE_SOPS", "sops"),
            age_keygen_path=os.environ.get("WILDSTONE_AGE_KEYGEN", "age-keygen"),
        )
        initialize_repository(layout, bootstrap_runner)
        plaintext = json.dumps(
            {
                "schema_version": 1,
                "files": [{"path": "foundation/session", "content": "runtime-canary"}],
            }
        ).encode("utf-8")
        seal_document(layout, bootstrap_runner, "foundation", plaintext)
        project_document(layout, bootstrap_runner, "foundation")
        verify_repository(layout, bootstrap_runner)
        ciphertext = layout.repo / "secrets" / "foundation.sops.json"
        if b"runtime-canary" in ciphertext.read_bytes():
            raise RuntimeError("plaintext entered ciphertext")
        if (layout.runtime / "current" / "foundation" / "session").read_text() != "runtime-canary":
            raise RuntimeError("projected value mismatch")

        wrong_identity = root / "wrong" / "age.key"
        _generate_identity(wrong_identity)
        wrong_layout = Layout(layout.repo, wrong_identity, root / "wrong-runtime")
        try:
            project_document(wrong_layout, bootstrap_runner, "foundation")
        except (RuntimeError, ValueError):
            pass
        else:
            raise RuntimeError("unrelated identity decrypted document")
        if wrong_layout.runtime.exists():
            raise RuntimeError("failed projection created runtime plaintext")

        for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.invalid")):
            subprocess.run(("git", "-C", str(layout.repo), "config", key, value), check=True)
        subprocess.run(("git", "-C", str(layout.repo), "add", "."), check=True)
        subprocess.run(("git", "-C", str(layout.repo), "commit", "--quiet", "-m", "fixture"), check=True)

        recovery_identity = root / "offline" / "recovery.key"
        recovery_recipient = _generate_identity(recovery_identity)
        recovery_runner = RecoveryRunner(
            age_path=os.environ.get("WILDSTONE_AGE", "age"),
            age_keygen_path=os.environ.get("WILDSTONE_AGE_KEYGEN", "age-keygen"),
            sops_path=os.environ.get("WILDSTONE_SOPS", "sops"),
        )
        bundle = root / "exports" / "configuration.bundle"
        escrow = root / "exports" / "deployment-identity.age"
        snapshot_repository(layout.repo, bundle, recovery_runner)
        export_custody(layout.identity, recovery_recipient, escrow, recovery_runner)
        restored = root / "restored"
        restore(bundle, escrow, recovery_identity, restored, recovery_runner)
        if (restored / "custody" / "age.key").read_bytes() != layout.identity.read_bytes():
            raise RuntimeError("restored identity mismatch")
        if (restored / "custody" / "age.key").stat().st_mode & 0o777 != 0o600:
            raise RuntimeError("restored identity permissions are unsafe")

        evidence = root / "evidence"
        evidence.mkdir(mode=0o700)
        (evidence / "result.json").write_text(
            json.dumps(
                {
                    "ciphertext_plaintext_absent": True,
                    "identity_mode": "0600",
                    "result": "pass",
                    "unrelated_identity_refused": True,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        evidence_output = os.environ.get("WILDSTONE_CUSTODY_EVIDENCE")
        if evidence_output:
            destination = Path(evidence_output)
            destination.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(evidence / "result.json", destination / "result.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
