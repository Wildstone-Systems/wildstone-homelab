"""Pure-static manual installer CI contract; no guest, Docker or network calls."""
from pathlib import Path
import unittest
from bootstrap.tests.test_foundation_release_workflow import step


WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/e2e.yml'


class InstallerWorkflowTests(unittest.TestCase):
    def test_installer_is_opt_in_and_legacy_defaults_are_preserved(self):
        text = WORKFLOW.read_text()
        self.assertIn('installer_only:\n', text)
        self.assertIn('type: boolean\n        default: false', text)
        for job in ('smoke-local', 'engine-local'):
            block = text.split('  ' + job + ':\n', 1)[1].split('\n\n', 1)[0]
            self.assertIn('if: ${{ !inputs.installer_only }}', block)
        self.assertIn('  installer-acceptance:\n    if: ${{ inputs.installer_only }}', text)
        self.assertIn('runs-on: ubuntu-24.04', text)
        self.assertIn('timeout-minutes: 150', text)

    def test_acceptance_requires_preflight_and_immutable_full_archive(self):
        job = WORKFLOW.read_text().split('  installer-acceptance:\n', 1)[1]
        for token in ('mktemp -d "${RUNNER_TEMP:?}/installer.XXXXXX"',
                      'chmod 700 "$scratch"', 'TMPDIR=$scratch',
                      'qemu-system-x86 qemu-utils openssh-client python3',
                      '28 * 1024**3', '5 * 1024**3', 'MemAvailable:',
                      'check_kvm()', 'git archive --format=tar "$source_commit"',
                      'test "$source_commit" = "$GITHUB_SHA"',
                      'sha256sum source.tar', 'bootstrap/tests/installer_guest.py',
                      'python3 -B -m bootstrap.build_release',
                      'WILDSTONE_INSTALLER_VM: "1"',
                      'python3 -B -m bootstrap.tests.real_installer_smoke',
                      '--require-kvm', '--archive', '--checksum'):
            self.assertIn(token, job)
        self.assertLess(job.index('check_kvm()'), job.index('python3 -B -m bootstrap.tests.real_installer_smoke'))
        for forbidden in ('--baseline-only', '/tmp/', 'docker ', 'secrets.',
                          'self-hosted', 'continue-on-error', 'rm -rf'):
            self.assertNotIn(forbidden, job)

    def test_only_closed_sanitized_evidence_is_retained_even_without_report(self):
        job = WORKFLOW.read_text().split('  installer-acceptance:\n', 1)[1]
        self.assertEqual(step('Export sanitized verdict')['if'], '${{ always() }}')
        self.assertIn('if not source.is_file():', job)
        self.assertIn("'NO-REPORT'", job)
        self.assertIn('unknown report schema refused', job)
        upload = step('Retain only sanitized evidence')['with']
        self.assertEqual(upload['if-no-files-found'], 'warn')
        self.assertEqual(upload['retention-days'], '7')
        paths = upload['path'].splitlines()
        self.assertEqual([line.strip() for line in paths], [
            '${{ env.TMPDIR }}/evidence/report.json',
            '${{ env.TMPDIR }}/evidence/source-commit.txt',
            '${{ env.TMPDIR }}/evidence/source.sha256',
            '${{ env.TMPDIR }}/evidence/archive.sha256',
            '${{ env.TMPDIR }}/evidence/driver.sha256',
            '${{ env.TMPDIR }}/evidence/provenance.json',
            '${{ env.TMPDIR }}/evidence/release-selection.json'])
        self.assertIn("for key in ('cleanup_verified', 'reboot_verified'):", job)
        self.assertNotIn('copytree', job)


if __name__ == '__main__':
    unittest.main()
