"""Crash-consistency contracts for Arcane's two-file image pin."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "platform" / "arcane" / "pin_transaction.py"
COMPOSE = ROOT / "platform" / "arcane" / "compose.yaml"
LOCK = ROOT / "platform" / "arcane" / "image.lock"


class PinTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.compose = self.root / "compose.yaml"
        self.lock = self.root / "image.lock"
        self.journal = self.root / ".arcane-image-pin-transaction.json"
        self.compose.write_bytes(COMPOSE.read_bytes())
        self.lock.write_bytes(LOCK.read_bytes())
        self.compose.chmod(0o640)
        self.lock.chmod(0o600)
        self.prior = LOCK.read_text(encoding="utf-8").strip()
        self.candidate = "ghcr.io/getarcaneapp/manager:v3.2.1@sha256:" + "9" * 64

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def command(self, action: str, *extra: str) -> list[str]:
        return ["python3", str(HELPER), action, "--compose", str(self.compose), "--lock", str(self.lock), "--journal", str(self.journal), *extra]

    def references(self) -> tuple[str, str]:
        compose_ref = re.search(r"(?m)^\s*image:\s*(\S+)\s*$", self.compose.read_text()).group(1)
        return compose_ref, self.lock.read_text().strip()

    def test_process_death_after_first_replace_is_recovered_on_next_invocation(self) -> None:
        original = {path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) for path in (self.compose, self.lock)}
        died = subprocess.run(self.command("transition", "--prior", self.prior, "--candidate", self.candidate, "--target", "candidate", "--fault", "exit-after-first-publish"))
        self.assertEqual(91, died.returncode)
        self.assertEqual((self.candidate, self.prior), self.references())
        self.assertTrue(self.journal.exists())
        self.assertEqual(0o600, stat.S_IMODE(self.journal.stat().st_mode))
        foreign_artifact = self.root / ".arcane-pin-foreign-transaction"
        foreign_artifact.write_bytes(b"foreign")
        journal = json.loads(self.journal.read_text())
        self.assertEqual({"schema_version", "prior_ref", "candidate_ref", "files"}, set(journal))
        self.assertNotIn(str(self.root), self.journal.read_text())

        subprocess.run(self.command("recover"), check=True)
        self.assertEqual((self.prior, self.prior), self.references())
        for path, (content, mode) in original.items():
            self.assertEqual(content, path.read_bytes())
            self.assertEqual(mode, stat.S_IMODE(path.stat().st_mode))
        self.assertFalse(self.journal.exists())
        self.assertEqual(b"foreign", foreign_artifact.read_bytes())
        owned_artifacts = [path for path in self.root.glob(".arcane-pin-*") if path != foreign_artifact]
        self.assertEqual([], owned_artifacts)

    def test_recover_rejects_third_state_and_retains_journal(self) -> None:
        subprocess.run(self.command("transition", "--prior", self.prior, "--candidate", self.candidate, "--target", "candidate", "--fault", "exit-after-first-publish"))
        third = "ghcr.io/getarcaneapp/manager:v3.2.1@sha256:" + "8" * 64
        self.compose.write_text(self.compose.read_text().replace(self.candidate, third))
        before = (self.compose.read_bytes(), self.lock.read_bytes())
        result = subprocess.run(self.command("recover"), capture_output=True)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(before, (self.compose.read_bytes(), self.lock.read_bytes()))
        self.assertTrue(self.journal.exists())

    def test_explicit_rollback_converges_unjournaled_mixed_state(self) -> None:
        self.compose.write_text(self.compose.read_text().replace(self.prior, self.candidate))
        subprocess.run(self.command("transition", "--prior", self.prior, "--candidate", self.candidate, "--target", "prior"), check=True)
        self.assertEqual((self.prior, self.prior), self.references())
        self.assertFalse(self.journal.exists())
        self.assertEqual([], list(self.root.glob(".arcane-pin-*")))

    def test_transition_rejects_ambiguous_state_before_journal(self) -> None:
        self.compose.write_text(self.compose.read_text() + f"\n# {self.candidate}\n")
        before = (self.compose.read_bytes(), self.lock.read_bytes())
        result = subprocess.run(self.command("transition", "--prior", self.prior, "--candidate", self.candidate, "--target", "candidate"), capture_output=True)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(before, (self.compose.read_bytes(), self.lock.read_bytes()))
        self.assertFalse(self.journal.exists())

    def test_two_process_session_lock_has_one_winner_and_no_lost_update(self) -> None:
        session_lock = self.root / "session.lock"
        ready = self.root / "ready"; release = self.root / "release"
        winner_script = self.root / "winner.sh"
        winner_script.write_text("""#!/bin/bash
set -Eeuo pipefail
exec 9>"$1"
flock -n 9 || exit 73
python3 "$2" transition --compose "$3" --lock "$4" --journal "$5" --prior "$6" --candidate "$7" --target candidate --fault exit-after-first-publish || test $? -eq 91
: > "$8"
while test ! -e "$9"; do sleep 0.02; done
python3 "$2" recover --compose "$3" --lock "$4" --journal "$5"
python3 "$2" transition --compose "$3" --lock "$4" --journal "$5" --prior "$6" --candidate "$7" --target candidate
""")
        winner = subprocess.Popen(["bash", str(winner_script), str(session_lock), str(HELPER), str(self.compose), str(self.lock), str(self.journal), self.prior, self.candidate, str(ready), str(release)])
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline: time.sleep(0.02)
        self.assertTrue(ready.exists())
        mixed = (self.compose.read_bytes(), self.lock.read_bytes(), self.journal.read_bytes())
        loser = subprocess.run(["bash", "-c", 'exec 9>"$1"; flock -n 9 || exit 73; python3 "$2" recover --compose "$3" --lock "$4" --journal "$5"', "bash", str(session_lock), str(HELPER), str(self.compose), str(self.lock), str(self.journal)])
        self.assertEqual(73, loser.returncode)
        self.assertEqual(mixed, (self.compose.read_bytes(), self.lock.read_bytes(), self.journal.read_bytes()))
        release.touch(); self.assertEqual(0, winner.wait(timeout=10))
        self.assertEqual((self.candidate, self.candidate), self.references())
        self.assertFalse(self.journal.exists()); self.assertEqual([], list(self.root.glob(".arcane-pin-*")))


if __name__ == "__main__":
    unittest.main()
