import json
import tempfile
import unittest
from pathlib import Path

from bootstrap.preflight import (
    Finding,
    HostFacts,
    PolicyError,
    PreflightPolicy,
    aggregate_report,
    run_preflight,
)


POLICY_DATA = {
    "schema_version": 1,
    "host": {
        "os_id": "ubuntu",
        "os_version_id": "24.04",
        "architectures": ["x86_64"],
    },
}


class PreflightTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        (self.root / "etc").mkdir()
        (self.root / "proc").mkdir()
        self.policy = PreflightPolicy.from_mapping(POLICY_DATA)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def write_os_release(self, content):
        (self.root / "etc" / "os-release").write_text(content, encoding="utf-8")

    def write_meminfo(self, kibibytes=8_388_608):
        (self.root / "proc" / "meminfo").write_text(
            f"MemTotal:       {kibibytes} kB\n", encoding="ascii"
        )

    def preflight(self, architecture="x86_64", cpu_count=4):
        return run_preflight(
            self.policy,
            root=self.root,
            architecture=architecture,
            cpu_count=cpu_count,
        )


class ReportTests(unittest.TestCase):
    def test_aggregation_is_deterministic_and_refusal_takes_precedence(self):
        facts = HostFacts(
            os_id="ubuntu",
            os_version_id="24.04",
            architecture="x86_64",
            cpu_count=4,
            memory_bytes=8_589_934_592,
        )
        findings = [
            Finding("host.memory", "pass", "Memory detected"),
            Finding("host.os", "refuse", "Unsupported operating system"),
            Finding("host.cpu", "warn", "CPU count unavailable"),
        ]

        first = aggregate_report(facts, findings)
        second = aggregate_report(facts, reversed(findings))

        self.assertEqual("refuse", first.result)
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(
            ["host.cpu", "host.memory", "host.os"],
            [finding["check_id"] for finding in first.to_dict()["findings"]],
        )
        self.assertEqual(
            json.dumps(first.to_dict(), sort_keys=True, separators=(",", ":")),
            json.dumps(second.to_dict(), sort_keys=True, separators=(",", ":")),
        )

    def test_duplicate_check_ids_are_rejected(self):
        facts = HostFacts(None, None, "x86_64", 4, 1024)

        with self.assertRaisesRegex(ValueError, "duplicate finding check_id"):
            aggregate_report(
                facts,
                [Finding("host.os", "pass", "one"), Finding("host.os", "pass", "two")],
            )


class PolicyTests(unittest.TestCase):
    def test_policy_requires_a_supported_schema_and_explicit_host_values(self):
        invalid_policies = [
            {},
            {**POLICY_DATA, "schema_version": 2},
            {"schema_version": 1, "host": {"os_id": "ubuntu"}},
            {
                "schema_version": 1,
                "host": {
                    "os_id": "ubuntu",
                    "os_version_id": "24.04",
                    "architectures": [],
                },
            },
        ]

        for policy in invalid_policies:
            with self.subTest(policy=policy):
                with self.assertRaises(PolicyError):
                    PreflightPolicy.from_mapping(policy)

    def test_direct_construction_cannot_bypass_architecture_validation(self):
        with self.assertRaises(PolicyError):
            PreflightPolicy(1, "ubuntu", "24.04", [])

        supplied_architectures = ["x86_64"]
        policy = PreflightPolicy(1, "ubuntu", "24.04", supplied_architectures)
        supplied_architectures.append("aarch64")

        self.assertEqual(("x86_64",), policy.architectures)
        with self.assertRaises((AttributeError, TypeError)):
            policy.architectures[0] = "aarch64"


class BaseHostChecks(PreflightTestCase):
    def test_ubuntu_24_04_is_accepted(self):
        self.write_os_release('NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("pass", report.result)
        self.assertEqual("pass", report.finding("host.os").status)
        self.assertEqual("ubuntu", report.facts.os_id)
        self.assertEqual("24.04", report.facts.os_version_id)

    def test_unsupported_operating_system_is_refused(self):
        self.write_os_release('ID=debian\nVERSION_ID="12"\n')
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.result)
        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIn("ubuntu 24.04", report.finding("host.os").summary)

    def test_malformed_os_release_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID\n')
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.result)
        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)
        self.assertIsNone(report.facts.os_version_id)

    def test_concatenated_quote_fragments_in_os_release_are_refused(self):
        malformed_values = [
            'ID=u"bun"tu\nVERSION_ID="24.04"\n',
            'ID=ubuntu\nVERSION_ID="24"."04"\n',
        ]
        self.write_meminfo()

        for os_release in malformed_values:
            with self.subTest(os_release=os_release):
                self.write_os_release(os_release)
                report = self.preflight()

                self.assertEqual("refuse", report.result)
                self.assertEqual("refuse", report.finding("host.os").status)
                self.assertIsNone(report.facts.os_id)
                self.assertIsNone(report.facts.os_version_id)

    def test_missing_os_release_is_refused(self):
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.result)
        self.assertEqual("refuse", report.finding("host.os").status)

    def test_os_summaries_derive_from_policy(self):
        policy = PreflightPolicy.from_mapping(
            {
                "schema_version": 1,
                "host": {
                    "os_id": "debian",
                    "os_version_id": "12",
                    "architectures": ["x86_64"],
                },
            }
        )
        self.write_meminfo()
        self.write_os_release('ID=fedora\nVERSION_ID="41"\n')

        refused = run_preflight(
            policy,
            root=self.root,
            architecture="x86_64",
            cpu_count=4,
        )
        self.write_os_release('ID=debian\nVERSION_ID="12"\n')
        accepted = run_preflight(
            policy,
            root=self.root,
            architecture="x86_64",
            cpu_count=4,
        )

        self.assertIn("debian 12", refused.finding("host.os").summary)
        self.assertNotIn("Ubuntu", refused.finding("host.os").summary)
        self.assertIn("debian 12", accepted.finding("host.os").summary)

    def test_unavailable_cpu_is_a_warning(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

        report = self.preflight(cpu_count=None)

        self.assertEqual("warn", report.result)
        self.assertIsNone(report.facts.cpu_count)
        self.assertEqual("warn", report.finding("host.cpu").status)

    def test_malformed_memory_is_a_warning(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        (self.root / "proc" / "meminfo").write_text(
            "MemTotal: not-a-number kB\n", encoding="ascii"
        )

        report = self.preflight()

        self.assertEqual("warn", report.result)
        self.assertIsNone(report.facts.memory_bytes)
        self.assertEqual("warn", report.finding("host.memory").status)

    def test_x86_64_architecture_is_accepted(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

        report = self.preflight(architecture="x86_64")

        self.assertEqual("pass", report.finding("host.architecture").status)
        self.assertEqual("x86_64", report.facts.architecture)

    def test_unsupported_architecture_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

        report = self.preflight(architecture="aarch64")

        self.assertEqual("refuse", report.result)
        self.assertEqual("refuse", report.finding("host.architecture").status)
        self.assertIn("x86_64", report.finding("host.architecture").summary)

    def test_cpu_and_ram_are_collected_without_blocking_minima(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo(kibibytes=1)

        report = self.preflight(cpu_count=1)

        self.assertEqual("pass", report.result)
        self.assertEqual(1, report.facts.cpu_count)
        self.assertEqual(1024, report.facts.memory_bytes)
        self.assertEqual("pass", report.finding("host.cpu").status)
        self.assertEqual("pass", report.finding("host.memory").status)


if __name__ == "__main__":
    unittest.main()
