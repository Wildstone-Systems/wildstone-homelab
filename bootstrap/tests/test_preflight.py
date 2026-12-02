import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bootstrap.preflight import (
    BoundedCommandRunner,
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
    "docker": {
        "minimum_engine_version": "26.0.0",
        "minimum_compose_version": "2.27.0",
    },
    "network": {"dns_probe": "wildstone.home.arpa"},
    "planned_ports": [
        {
            "protocol": "tcp",
            "port": 443,
            "expected_compose_project": "wildstone-foundation",
        },
        {
            "protocol": "udp",
            "port": 53,
            "expected_compose_project": "wildstone-foundation",
        },
    ],
}


HEALTHY_COMMANDS = {
    (
        "docker", "--host", "unix:///var/run/docker.sock", "version", "--format", "{{json .}}"
    ): subprocess.CompletedProcess(
        (), 0, '{"Client":{"Version":"27.1.1"},"Server":{"Version":"27.1.1"}}\n', ""
    ),
    (
        "docker",
        "--host",
        "unix:///var/run/docker.sock",
        "compose",
        "version",
        "--format",
        "json",
    ): subprocess.CompletedProcess(
        (), 0, '{"version":"v2.29.2"}\n', ""
    ),
    ("ip", "-json", "address", "show", "up"): subprocess.CompletedProcess(
        (), 0, '[{"ifname":"eth0","addr_info":[{"family":"inet","local":"192.168.1.20","scope":"global"}]}]\n', ""
    ),
    ("getent", "ahosts", "wildstone.home.arpa"): subprocess.CompletedProcess(
        (), 0, "192.168.1.20 STREAM wildstone.home.arpa\n", ""
    ),
    ("timedatectl", "show", "--property=NTPSynchronized", "--value"): subprocess.CompletedProcess(
        (), 0, "yes\n", ""
    ),
    ("ss", "-H", "-lntu", "-p"): subprocess.CompletedProcess((), 0, "", ""),
}


class FakeCommandRunner:
    def __init__(self, results=None):
        self.results = dict(HEALTHY_COMMANDS if results is None else results)
        self.calls = []

    def run(self, argv):
        command = tuple(argv)
        self.calls.append(command)
        result = self.results[command]
        if isinstance(result, BaseException):
            raise result
        return result


class PreflightTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        (self.root / "etc").mkdir()
        (self.root / "proc").mkdir()
        self.policy = PreflightPolicy.from_mapping(POLICY_DATA)
        self.command_runner = FakeCommandRunner()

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
            command_runner=self.command_runner,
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


class CommandRunnerTests(unittest.TestCase):
    def test_runner_uses_argument_array_c_locale_timeout_and_no_shell(self):
        completed = subprocess.CompletedProcess((), 0, "ok", "")
        with mock.patch("bootstrap.preflight.subprocess.run", return_value=completed) as run:
            result = BoundedCommandRunner(timeout_seconds=3).run(("docker", "version"))

        self.assertIs(completed, result)
        args, kwargs = run.call_args
        self.assertEqual(("docker", "version"), args[0])
        self.assertEqual("C", kwargs["env"]["LC_ALL"])
        self.assertEqual(3.0, kwargs["timeout"])
        self.assertFalse(kwargs["shell"])
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])

    def test_runner_rejects_non_finite_timeouts(self):
        for timeout in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(timeout=timeout):
                with self.assertRaisesRegex(
                    ValueError, "timeout_seconds must be a finite positive number"
                ):
                    BoundedCommandRunner(timeout_seconds=timeout)

    def test_runner_uses_minimal_fixed_environment(self):
        hostile = {
            "PATH": "/tmp/attacker-bin",
            "HOME": "/tmp/attacker-home",
            "LANG": "attacker-locale",
            "LD_PRELOAD": "/tmp/attacker.so",
            "LD_LIBRARY_PATH": "/tmp/attacker-libs",
            "XDG_CONFIG_HOME": "/tmp/attacker-xdg",
            "DOCKER_HOST": "tcp://attacker:2375",
            "DOCKER_CONTEXT": "attacker",
            "DOCKER_CONFIG": "/tmp/attacker-config",
            "DOCKER_TLS_VERIFY": "1",
            "DOCKER_CERT_PATH": "/tmp/attacker-certs",
            "DOCKER_API_VERSION": "1.20",
            "UNRELATED_SECRET": "must-not-survive",
        }
        completed = subprocess.CompletedProcess((), 0, "ok", "")
        with mock.patch.dict("bootstrap.preflight.os.environ", hostile, clear=True):
            with mock.patch(
                "bootstrap.preflight.subprocess.run", return_value=completed
            ) as run:
                BoundedCommandRunner().run(("docker", "version"))

        self.assertEqual(
            {
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                "LC_ALL": "C",
                "LANG": "C",
                "HOME": "/nonexistent",
                "DOCKER_CONFIG": "/nonexistent/.docker",
            },
            run.call_args.kwargs["env"],
        )


class PolicyTests(unittest.TestCase):
    def test_planned_port_requires_an_expected_compose_project(self):
        value = {
            **POLICY_DATA,
            "planned_ports": [
                {
                    "protocol": "tcp",
                    "port": 443,
                    "expected_compose_project": "wildstone-foundation",
                }
            ],
        }

        policy = PreflightPolicy.from_mapping(value)

        self.assertEqual(
            "wildstone-foundation", policy.planned_ports[0].expected_compose_project
        )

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
            PreflightPolicy(
                1, "ubuntu", "24.04", [],
                "26.0.0", "2.27.0", "example.test", (),
            )

        supplied_architectures = ["x86_64"]
        policy = PreflightPolicy(
            1, "ubuntu", "24.04", supplied_architectures,
            "26.0.0", "2.27.0", "example.test", (),
        )
        supplied_architectures.append("aarch64")

        self.assertEqual(("x86_64",), policy.architectures)
        with self.assertRaises((AttributeError, TypeError)):
            policy.architectures[0] = "aarch64"

    def test_policy_requires_explicit_valid_probe_versions_ports_and_projects(self):
        invalid = []
        for section in ("docker", "network", "planned_ports"):
            value = dict(POLICY_DATA)
            del value[section]
            invalid.append(value)
        invalid.extend(
            [
                {**POLICY_DATA, "docker": {"minimum_engine_version": "26", "minimum_compose_version": "2.27.0"}},
                {**POLICY_DATA, "network": {"dns_probe": ""}},
                {
                    **POLICY_DATA,
                    "planned_ports": [
                        {
                            "protocol": "tcp",
                            "port": 443,
                            "expected_compose_project": "",
                        }
                    ],
                },
            ]
        )

        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(PolicyError):
                    PreflightPolicy.from_mapping(value)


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
                **POLICY_DATA,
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
            command_runner=FakeCommandRunner(),
        )
        self.write_os_release('ID=debian\nVERSION_ID="12"\n')
        accepted = run_preflight(
            policy,
            root=self.root,
            architecture="x86_64",
            cpu_count=4,
            command_runner=FakeCommandRunner(),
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


class ServiceAndNetworkChecks(PreflightTestCase):
    def test_docker_probes_explicitly_use_the_local_rootful_socket(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

        self.preflight()

        self.assertIn(
            (
                "docker",
                "--host",
                "unix:///var/run/docker.sock",
                "version",
                "--format",
                "{{json .}}",
            ),
            self.command_runner.calls,
        )
        self.assertIn(
            (
                "docker",
                "--host",
                "unix:///var/run/docker.sock",
                "compose",
                "version",
                "--format",
                "json",
            ),
            self.command_runner.calls,
        )

    def test_supported_host_records_exact_versions_and_passes_all_probes(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("pass", report.result)
        self.assertEqual("27.1.1", report.facts.docker_engine_version)
        self.assertEqual("2.29.2", report.facts.compose_version)
        self.assertEqual(("192.168.1.20",), report.facts.lan_addresses)
        self.assertEqual("wildstone.home.arpa", report.facts.dns_probe)
        self.assertTrue(report.facts.time_synchronized)
        for check_id in (
            "docker.engine",
            "docker.daemon",
            "docker.compose",
            "network.lan",
            "network.dns",
            "host.time",
            "network.ports",
        ):
            self.assertEqual("pass", report.finding(check_id).status)

    def test_docker_probe_distinguishes_nonzero_timeout_and_malformed_output(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = (
        "docker", "--host", "unix:///var/run/docker.sock", "version", "--format", "{{json .}}"
    )
        failures = {
            "nonzero": subprocess.CompletedProcess((), 1, "", "daemon unavailable"),
            "timed out": subprocess.TimeoutExpired(command, 5),
            "malformed": subprocess.CompletedProcess((), 0, "not-json", ""),
        }

        for description, result in failures.items():
            with self.subTest(description=description):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = result
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("docker.engine").status)
                self.assertIn(description, report.finding("docker.engine").summary)
                self.assertIn(description, report.finding("docker.daemon").summary)
                self.assertIsNone(report.facts.docker_engine_version)

    def test_missing_or_below_minimum_docker_engine_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = (
        "docker", "--host", "unix:///var/run/docker.sock", "version", "--format", "{{json .}}"
    )
        cases = (
            (FileNotFoundError("docker"), None, "unavailable"),
            (
                subprocess.CompletedProcess(
                    (), 0,
                    '{"Client":{"Version":"25.0.5"},"Server":{"Version":"25.0.5"}}',
                    "",
                ),
                "25.0.5",
                "minimum is 26.0.0",
            ),
        )

        for result, version, summary in cases:
            with self.subTest(result=result):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = result
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("docker.engine").status)
                self.assertEqual(version, report.facts.docker_engine_version)
                self.assertIn(summary, report.finding("docker.engine").summary)

    def test_docker_version_accepts_distro_suffix_and_compares_numeric_release(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = (
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "version",
            "--format",
            "{{json .}}",
        )
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (),
            0,
            '{"Client":{"Version":"27.1.1+ubuntu.1"},"Server":{"Version":"27.1.1+ubuntu.1"}}',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        self.assertEqual("pass", report.finding("docker.engine").status)
        self.assertEqual("27.1.1+ubuntu.1", report.facts.docker_engine_version)

    def test_prerelease_docker_versions_do_not_satisfy_final_minimum(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = (
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "version",
            "--format",
            "{{json .}}",
        )

        for version in ("26.0.0-rc.1", "26.0.0~rc1"):
            with self.subTest(version=version):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    json.dumps(
                        {
                            "Client": {"Version": version},
                            "Server": {"Version": version},
                        }
                    ),
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("docker.engine").status)
                self.assertEqual(version, report.facts.docker_engine_version)

    def test_malformed_or_ambiguous_docker_versions_are_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = (
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "version",
            "--format",
            "{{json .}}",
        )

        for version in ("27.1", "27.1.1ubuntu.1", "27.1.1+", "27.1.1+ubuntu..1"):
            with self.subTest(version=version):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    json.dumps(
                        {
                            "Client": {"Version": version},
                            "Server": {"Version": version},
                        }
                    ),
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("docker.engine").status)
                self.assertIn("malformed", report.finding("docker.engine").summary)
                self.assertEqual(version, report.facts.docker_engine_version)

    def test_compose_missing_malformed_timeout_and_below_minimum_are_distinct_refusals(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = (
        "docker",
        "--host",
        "unix:///var/run/docker.sock",
        "compose",
        "version",
        "--format",
        "json",
    )
        cases = (
            (FileNotFoundError("docker"), None, "unavailable"),
            (subprocess.CompletedProcess((), 0, "not-json", ""), None, "malformed"),
            (subprocess.TimeoutExpired(command, 5), None, "timed out"),
            (
                subprocess.CompletedProcess((), 0, '{"version":"v2.26.1"}', ""),
                "2.26.1",
                "minimum is 2.27.0",
            ),
        )

        for result, version, summary in cases:
            with self.subTest(summary=summary):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = result
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("docker.compose").status)
                self.assertEqual(version, report.facts.compose_version)
                self.assertIn(summary, report.finding("docker.compose").summary)

    def test_host_without_a_usable_non_loopback_lan_address_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ip", "-json", "address", "show", "up")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (), 0,
            '[{"ifname":"lo","addr_info":[{"family":"inet","local":"127.0.0.1","scope":"host"}]}]',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        self.assertEqual("refuse", report.finding("network.lan").status)
        self.assertEqual((), report.facts.lan_addresses)
        self.assertIn("No usable", report.finding("network.lan").summary)

    def test_failed_dns_probe_is_refused_and_names_the_policy_target(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("getent", "ahosts", "wildstone.home.arpa")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess((), 2, "", "not found")
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        finding = report.finding("network.dns")
        self.assertEqual("refuse", finding.status)
        self.assertIn("wildstone.home.arpa", finding.summary)
        self.assertIn("nonzero", finding.summary)
        self.assertEqual("wildstone.home.arpa", report.facts.dns_probe)

    def test_unsynchronized_time_and_malformed_time_output_are_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("timedatectl", "show", "--property=NTPSynchronized", "--value")
        cases = (
            ("no\n", False, "not synchronized"),
            ("maybe\n", None, "malformed"),
        )

        for output, fact, summary in cases:
            with self.subTest(output=output):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess((), 0, output, "")
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                finding = report.finding("host.time")
                self.assertEqual("refuse", finding.status)
                self.assertEqual(fact, report.facts.time_synchronized)
                self.assertIn(summary, finding.summary)

    def test_verified_matching_compose_project_passes_for_rerun(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        container_id = "a" * 64
        cgroup = self.root / "proc" / "7" / "cgroup"
        cgroup.parent.mkdir()
        cgroup.write_text(
            f"0::/system.slice/docker-{container_id}.scope\n", encoding="utf-8"
        )
        command = ("ss", "-H", "-lntu", "-p")
        inspect_command = (
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "inspect",
            "--format",
            "{{json .Config.Labels}}",
            container_id,
        )
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (),
            0,
            'tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("nginx",pid=7,fd=3))\n',
            "",
        )
        commands[inspect_command] = subprocess.CompletedProcess(
            (),
            0,
            '{"com.docker.compose.project":"wildstone-foundation"}\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        finding = report.finding("network.ports")
        self.assertEqual("pass", finding.status)
        self.assertIn("owned by this installation", finding.summary)
        self.assertEqual(
            [
                {
                    "protocol": "tcp",
                    "port": 443,
                    "owners": ["nginx"],
                    "pids": [7],
                }
            ],
            report.facts.to_dict()["listeners"],
        )

    def test_mismatched_compose_project_listener_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        container_id = "b" * 64
        cgroup = self.root / "proc" / "7" / "cgroup"
        cgroup.parent.mkdir()
        cgroup.write_text(f"0::/docker/{container_id}\n", encoding="utf-8")
        listener_command = ("ss", "-H", "-lntu", "-p")
        inspect_command = (
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "inspect",
            "--format",
            "{{json .Config.Labels}}",
            container_id,
        )
        commands = dict(HEALTHY_COMMANDS)
        commands[listener_command] = subprocess.CompletedProcess(
            (),
            0,
            'tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("docker-proxy",pid=7,fd=3))\n',
            "",
        )
        commands[inspect_command] = subprocess.CompletedProcess(
            (), 0, '{"com.docker.compose.project":"foreign-project"}\n', ""
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        self.assertEqual("refuse", report.finding("network.ports").status)
        self.assertIn("tcp/443", report.finding("network.ports").summary)

    def test_spoofed_expected_process_name_without_container_identity_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (),
            0,
            'tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("wildstone-caddy",pid=7,fd=3))\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        finding = report.finding("network.ports")
        self.assertEqual("refuse", finding.status)
        self.assertIn("tcp/443", finding.summary)

    def test_mixed_verified_container_and_host_pids_are_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        container_id = "c" * 64
        cgroup = self.root / "proc" / "7" / "cgroup"
        cgroup.parent.mkdir()
        cgroup.write_text(f"0::/docker/{container_id}\n", encoding="utf-8")
        listener_command = ("ss", "-H", "-lntu", "-p")
        inspect_command = (
            "docker",
            "--host",
            "unix:///var/run/docker.sock",
            "inspect",
            "--format",
            "{{json .Config.Labels}}",
            container_id,
        )
        commands = dict(HEALTHY_COMMANDS)
        commands[listener_command] = subprocess.CompletedProcess(
            (),
            0,
            'tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("wildstone-caddy",pid=7,fd=3),("nginx",pid=8,fd=3))\n',
            "",
        )
        commands[inspect_command] = subprocess.CompletedProcess(
            (),
            0,
            '{"com.docker.compose.project":"wildstone-foundation"}\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        finding = report.finding("network.ports")
        self.assertEqual("refuse", finding.status)
        self.assertIn("tcp/443", finding.summary)
        self.assertEqual(
            [
                {
                    "protocol": "tcp",
                    "port": 443,
                    "owners": ["nginx", "wildstone-caddy"],
                    "pids": [7, 8],
                }
            ],
            report.facts.to_dict()["listeners"],
        )

    def test_ambiguous_listener_owner_syntax_fails_closed(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (),
            0,
            'tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("wildstone-caddy",pid=7,fd=3),("nginx",process=8,fd=3))\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        finding = report.finding("network.ports")
        self.assertEqual("refuse", finding.status)
        self.assertIn("malformed", finding.summary)
        self.assertEqual((), report.facts.listeners)

    def test_listener_ports_outside_valid_range_are_malformed(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")

        for port in (0, 70000):
            with self.subTest(port=port):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    f'tcp LISTEN 0 4096 0.0.0.0:{port} 0.0.0.0:* users:(("other",pid=9,fd=5))\n',
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                finding = report.finding("network.ports")
                self.assertEqual("refuse", finding.status)
                self.assertIn("malformed", finding.summary)
                self.assertEqual((), report.facts.listeners)

    def test_malformed_listener_address_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (),
            0,
            'tcp LISTEN 0 4096 0.0.0.0.0:9999 0.0.0.0:* users:(("other",pid=9,fd=5))\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        finding = report.finding("network.ports")
        self.assertEqual("refuse", finding.status)
        self.assertIn("malformed", finding.summary)
        self.assertEqual((), report.facts.listeners)

    def test_scoped_ipv4_wildcard_and_bracketed_ipv6_listener_addresses_pass(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        fixtures = (
            ("tcp", "127.0.0.53%lo:53", 53),
            ("tcp", "*%eth0:9999", 9999),
            ("udp", "[fe80::1]%enp6s18:546", 546),
            ("udp", "100.64.0.1%tailscale0:443", 443),
        )

        for protocol, endpoint, expected_port in fixtures:
            with self.subTest(endpoint=endpoint):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    f'{protocol} LISTEN 0 4096 {endpoint} *:* users:(("other",pid=9,fd=5))\n',
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("pass", report.finding("network.ports").status)
                self.assertEqual(expected_port, report.facts.listeners[0].port)

    def test_malformed_listener_scope_tokens_are_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")

        for endpoint in (
            "127.0.0.1%bad/scope:9999",
            "127.0.0.1%:9999",
            "[fe80::1]%interface-name-too-long:9999",
        ):
            with self.subTest(endpoint=endpoint):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    f'tcp LISTEN 0 4096 {endpoint} *:* users:(("other",pid=9,fd=5))\n',
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("network.ports").status)
                self.assertIn("malformed", report.finding("network.ports").summary)

    def test_foreign_udp_listener_on_a_planned_port_is_refused(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (), 0,
            'udp UNCONN 0 0 *:53 *:* users:(("dnsmasq",pid=8,fd=4))\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        finding = report.finding("network.ports")
        self.assertEqual("refuse", finding.status)
        self.assertIn("udp/53", finding.summary)

    def test_listener_probe_nonzero_timeout_and_malformed_output_fail_closed(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        failures = {
            "nonzero": subprocess.CompletedProcess((), 1, "", "denied"),
            "timed out": subprocess.TimeoutExpired(command, 5),
            "malformed": subprocess.CompletedProcess((), 0, "not ss output", ""),
        }

        for summary, result in failures.items():
            with self.subTest(summary=summary):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = result
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                finding = report.finding("network.ports")
                self.assertEqual("refuse", finding.status)
                self.assertIn(summary, finding.summary)
                self.assertEqual((), report.facts.listeners)

    def test_listener_serialization_is_deterministic_when_only_pids_differ(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        lines = (
            'tcp LISTEN 0 4096 127.0.0.1:9999 *:* users:(("same",pid=8,fd=3))',
            'tcp LISTEN 0 4096 127.0.0.1:9999 *:* users:(("same",pid=7,fd=3))',
        )
        reports = []

        for ordered_lines in (lines, tuple(reversed(lines))):
            commands = dict(HEALTHY_COMMANDS)
            commands[command] = subprocess.CompletedProcess(
                (), 0, "\n".join(ordered_lines) + "\n", ""
            )
            self.command_runner = FakeCommandRunner(commands)
            reports.append(self.preflight().to_dict())

        self.assertEqual(reports[0], reports[1])


if __name__ == "__main__":
    unittest.main()
