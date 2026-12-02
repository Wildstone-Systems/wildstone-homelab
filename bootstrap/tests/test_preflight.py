import inspect
import json
import multiprocessing
import os
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bootstrap.preflight as preflight_module
from bootstrap.preflight import (
    BoundedCommandRunner,
    Finding,
    HostFacts,
    PolicyError,
    PreflightPolicy,
    StoragePathPolicy,
    _strict_json_loads,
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
    "storage": {
        "root_minimum_free_bytes": 1024,
        "local_path": {
            "path": "/srv/wildstone",
            "minimum_free_bytes": 2048,
            "expected_uid": 1000,
            "expected_gid": 1000,
        },
        "required_mounts": [],
    },
    "installation": {
        "identity_path": "/srv/wildstone/.installation.json",
        "expected_identity": "household-alpha",
    },
}


def policy_data_for_fixture(metadata):
    policy_data = json.loads(json.dumps(POLICY_DATA))
    policy_data["storage"]["local_path"]["expected_uid"] = metadata.st_uid
    policy_data["storage"]["local_path"]["expected_gid"] = metadata.st_gid
    return policy_data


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
    ("ss", "-H", "-lntu", "-p"): subprocess.CompletedProcess((), 0, "", ""),
    ("df", "-B1", "--output=avail", "--", "/"): subprocess.CompletedProcess(
        (), 0, "Avail\n999999\n", ""
    ),
    ("stat", "--format=%u:%g", "--", "/"): subprocess.CompletedProcess(
        (), 0, "1000:1000\n", ""
    ),
}


class FakeCommandRunner:
    def __init__(self, results=None, hooks=None):
        self.results = dict(HEALTHY_COMMANDS if results is None else results)
        self.hooks = dict(hooks or {})
        self.calls = []

    def run(self, argv):
        command = tuple(argv)
        self.calls.append(command)
        hook = self.hooks.get(command)
        if hook is not None:
            hook()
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
        self.time_marker = self.root / "run" / "systemd" / "timesync" / "synchronized"
        self.time_marker.parent.mkdir(parents=True)
        self.time_marker.touch()
        self.policy = PreflightPolicy.from_mapping(
            policy_data_for_fixture(self.root.stat())
        )
        self.command_runner = FakeCommandRunner()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def write_os_release(self, content):
        (self.root / "etc" / "os-release").write_text(content, encoding="utf-8")

    def write_meminfo(self, kibibytes=8_388_608):
        (self.root / "proc" / "meminfo").write_text(
            f"MemTotal:       {kibibytes} kB\n", encoding="ascii"
        )

    def preflight(self, architecture="x86_64", cpu_count=4, **kwargs):
        return run_preflight(
            self.policy,
            root=self.root,
            architecture=architecture,
            cpu_count=cpu_count,
            command_runner=self.command_runner,
            **kwargs,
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
    def test_run_preflight_has_no_public_filesystem_race_hook(self):
        self.assertNotIn("filesystem_hook", inspect.signature(run_preflight).parameters)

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


class StrictJsonTests(unittest.TestCase):
    def test_non_finite_json_numbers_are_rejected(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                with self.assertRaisesRegex(ValueError, "non-finite"):
                    _strict_json_loads('{"value":' + constant + "}")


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
        local = StoragePathPolicy("/srv/wildstone", 1, 1000, 1000)
        with self.assertRaises(PolicyError):
            PreflightPolicy(
                1, "ubuntu", "24.04", [],
                "26.0.0", "2.27.0", "example.test", (),
                1, local, (), "/srv/wildstone/.installation.json", "alpha",
            )

        supplied_architectures = ["x86_64"]
        policy = PreflightPolicy(
            1, "ubuntu", "24.04", supplied_architectures,
            "26.0.0", "2.27.0", "example.test", (),
            1, local, (), "/srv/wildstone/.installation.json", "alpha",
        )
        supplied_architectures.append("aarch64")

        self.assertEqual(("x86_64",), policy.architectures)
        with self.assertRaises((AttributeError, TypeError)):
            policy.architectures[0] = "aarch64"

    def test_direct_construction_requires_storage_and_installation_contract(self):
        with self.assertRaises(PolicyError):
            PreflightPolicy(
                1, "ubuntu", "24.04", ("x86_64",),
                "26.0.0", "2.27.0", "example.test", (),
            )

    def test_installation_identity_path_must_be_inside_local_path(self):
        value = {
            **POLICY_DATA,
            "installation": {
                "identity_path": "/etc/install-id.json",
                "expected_identity": "household-alpha",
            },
        }

        with self.assertRaisesRegex(PolicyError, "within.*local_path"):
            PreflightPolicy.from_mapping(value)

    def test_installation_identity_path_rejects_lexical_traversal(self):
        value = {
            **POLICY_DATA,
            "installation": {
                "identity_path": "/srv/wildstone/../etc/install-id.json",
                "expected_identity": "household-alpha",
            },
        }

        with self.assertRaisesRegex(PolicyError, "normalized absolute path"):
            PreflightPolicy.from_mapping(value)

    def test_policy_paths_reject_control_and_format_characters(self):
        mount_template = {
            "path": "/srv/wildstone/media",
            "expected_source": "nas:/media",
            "filesystems": ["nfs4"],
            "access_mode": "ro",
            "expected_uid": 1000,
            "expected_gid": 1000,
            "minimum_free_bytes": 4096,
        }
        for character in ("\x00", "\n", "\u202e"):
            cases = (
                (
                    "local",
                    {
                        **POLICY_DATA,
                        "storage": {
                            **POLICY_DATA["storage"],
                            "local_path": {
                                **POLICY_DATA["storage"]["local_path"],
                                "path": f"/srv/wildstone{character}confusing",
                            },
                        },
                    },
                ),
                (
                    "identity",
                    {
                        **POLICY_DATA,
                        "installation": {
                            **POLICY_DATA["installation"],
                            "identity_path": f"/srv/wildstone/.install{character}id.json",
                        },
                    },
                ),
                (
                    "mount",
                    {
                        **POLICY_DATA,
                        "storage": {
                            **POLICY_DATA["storage"],
                            "required_mounts": [
                                {**mount_template, "path": f"/srv/wildstone/media{character}confusing"}
                            ],
                        },
                    },
                ),
            )
            for field, value in cases:
                with self.subTest(character=repr(character), field=field):
                    with self.assertRaisesRegex(PolicyError, "control or format"):
                        PreflightPolicy.from_mapping(value)

    def test_required_mount_expected_source_must_be_non_empty(self):
        for source in (None, ""):
            with self.subTest(source=source):
                mount = {
                    "path": "/srv/wildstone/media",
                    "expected_source": source,
                    "filesystems": ["nfs4"],
                    "access_mode": "ro",
                    "expected_uid": 1000,
                    "expected_gid": 1000,
                    "minimum_free_bytes": 4096,
                }
                value = {
                    **POLICY_DATA,
                    "storage": {
                        **POLICY_DATA["storage"],
                        "required_mounts": [mount],
                    },
                }
                with self.assertRaisesRegex(PolicyError, "expected_source"):
                    PreflightPolicy.from_mapping(value)

        with self.assertRaisesRegex(PolicyError, "expected_source"):
            StoragePathPolicy(
                "/srv/wildstone/media", 4096, 1000, 1000,
                None, ("nfs4",), "ro",
            )

        candidate = StoragePathPolicy(
            "/srv/wildstone/media", 4096, 1000, 1000,
        )
        local = StoragePathPolicy("/srv/wildstone", 4096, 1000, 1000)
        with self.assertRaisesRegex(PolicyError, "expected_source"):
            PreflightPolicy(
                1, "ubuntu", "24.04", ("x86_64",),
                "26.0.0", "2.27.0", "example.test", (),
                1024, local, (candidate,),
                "/srv/wildstone/.installation.json", "alpha",
            )

    def test_storage_filesystems_reject_string_and_bytes(self):
        for filesystems in ("nfs4", b"nfs4"):
            with self.subTest(filesystems=filesystems):
                with self.assertRaisesRegex(PolicyError, "non-string"):
                    StoragePathPolicy(
                        "/srv/wildstone/media", 4096, 1000, 1000,
                        "nas:/media", filesystems, "ro",
                    )

    def test_required_mount_filesystem_allowlist_must_not_be_empty(self):
        mount = {
            "path": "/srv/wildstone/media",
            "expected_source": "nas:/media",
            "filesystems": [],
            "access_mode": "ro",
            "expected_uid": 1000,
            "expected_gid": 1000,
            "minimum_free_bytes": 4096,
        }
        value = {
            **POLICY_DATA,
            "storage": {**POLICY_DATA["storage"], "required_mounts": [mount]},
        }

        with self.assertRaisesRegex(PolicyError, "filesystems.*non-empty"):
            PreflightPolicy.from_mapping(value)

    def test_policy_requires_explicit_storage_and_installation_contract(self):
        policy = PreflightPolicy.from_mapping(POLICY_DATA)

        self.assertEqual(1024, policy.root_minimum_free_bytes)
        self.assertEqual("/srv/wildstone", policy.local_path.path)
        self.assertEqual("household-alpha", policy.expected_installation_identity)

        for missing in ("storage", "installation"):
            value = dict(POLICY_DATA)
            del value[missing]
            with self.subTest(missing=missing):
                with self.assertRaises(PolicyError):
                    PreflightPolicy.from_mapping(value)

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
    def write_canonical_os_release(self):
        canonical = self.root / "usr" / "lib" / "os-release"
        canonical.parent.mkdir(parents=True)
        canonical.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
        return canonical

    def test_missing_etc_os_release_uses_canonical_fallback(self):
        self.write_canonical_os_release()
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("pass", report.finding("host.os").status)
        self.assertEqual("ubuntu", report.facts.os_id)
        self.assertEqual("24.04", report.facts.os_version_id)

    def test_missing_etc_and_missing_canonical_os_release_are_refused(self):
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)
        self.assertIsNone(report.facts.os_version_id)

    def test_external_etc_os_release_symlink_refuses_valid_canonical_fallback(self):
        self.write_canonical_os_release()
        outside = self.root.parent / f"outside-os-release-{self.root.name}"
        outside.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
        self.addCleanup(outside.unlink)
        (self.root / "etc" / "os-release").symlink_to(outside)
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_os_release_directory_fifo_and_socket_refuse_valid_canonical_fallback(self):
        self.write_canonical_os_release()
        entry = self.root / "etc" / "os-release"
        self.write_meminfo()

        entry.mkdir()
        report = self.preflight()
        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)
        entry.rmdir()

        os.mkfifo(entry)
        report = self.preflight()
        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)
        entry.unlink()

        unix_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            unix_socket.bind(str(entry))
            report = self.preflight()
            self.assertEqual("refuse", report.finding("host.os").status)
            self.assertIsNone(report.facts.os_id)
        finally:
            unix_socket.close()
            entry.unlink(missing_ok=True)

    def test_invalid_utf8_regular_os_release_refuses_valid_canonical_fallback(self):
        self.write_canonical_os_release()
        (self.root / "etc" / "os-release").write_bytes(
            b'ID=ubuntu\nVERSION_ID="24.04"\n\xff'
        )
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_regular_os_release_read_error_refuses_valid_canonical_fallback(self):
        self.write_canonical_os_release()
        entry = self.root / "etc" / "os-release"
        entry.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
        self.write_meminfo()
        entry_identity = (entry.stat().st_dev, entry.stat().st_ino)
        real_read = os.read

        def fail_entry_read(fd, count):
            metadata = os.fstat(fd)
            if (metadata.st_dev, metadata.st_ino) == entry_identity:
                raise PermissionError("injected os-release read failure")
            return real_read(fd, count)

        with mock.patch("bootstrap.preflight.os.read", side_effect=fail_entry_read):
            report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_malformed_regular_os_release_refuses_valid_canonical_fallback(self):
        self.write_canonical_os_release()
        self.write_os_release('ID=ubuntu\nVERSION_ID\n')
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_unexpected_relative_os_release_symlink_refuses_valid_canonical_fallback(self):
        self.write_canonical_os_release()
        (self.root / "etc" / "os-release").symlink_to("../usr/lib/./os-release")
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_unexpected_absolute_os_release_symlink_refuses_valid_canonical_fallback(self):
        self.write_canonical_os_release()
        (self.root / "etc" / "os-release").symlink_to("/usr/lib/os-release")
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_standard_os_release_symlink_race_is_refused(self):
        canonical = self.write_canonical_os_release()
        link = self.root / "etc" / "os-release"
        link.symlink_to("../usr/lib/os-release")
        self.write_meminfo()
        canonical_identity = (canonical.stat().st_dev, canonical.stat().st_ino)
        real_read = os.read
        raced = False

        def race_during_canonical_read(fd, count):
            nonlocal raced
            metadata = os.fstat(fd)
            if not raced and (metadata.st_dev, metadata.st_ino) == canonical_identity:
                raced = True
                link.unlink()
                link.symlink_to("../usr/lib/other-release")
            return real_read(fd, count)

        with mock.patch("bootstrap.preflight.os.read", side_effect=race_during_canonical_read):
            report = self.preflight()

        self.assertTrue(raced)
        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_standard_ubuntu_os_release_symlink_uses_canonical_fallback(self):
        canonical = self.root / "usr" / "lib" / "os-release"
        canonical.parent.mkdir(parents=True)
        canonical.write_text(
            'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8"
        )
        (self.root / "etc" / "os-release").symlink_to("../usr/lib/os-release")
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("pass", report.finding("host.os").status)
        self.assertEqual("ubuntu", report.facts.os_id)
        self.assertEqual("24.04", report.facts.os_version_id)

    def test_canonical_os_release_fallback_symlink_is_not_followed(self):
        outside = self.root.parent / f"outside-canonical-{self.root.name}"
        outside.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
        self.addCleanup(outside.unlink)
        canonical = self.root / "usr" / "lib" / "os-release"
        canonical.parent.mkdir(parents=True)
        canonical.symlink_to(outside)
        self.write_meminfo()
        outside_identity = (outside.stat().st_dev, outside.stat().st_ino)
        outside_reads = []
        real_read = os.read

        def guarded_read(fd, count):
            metadata = os.fstat(fd)
            if (metadata.st_dev, metadata.st_ino) == outside_identity:
                outside_reads.append(fd)
            return real_read(fd, count)

        with mock.patch("bootstrap.preflight.os.read", side_effect=guarded_read):
            report = self.preflight()

        self.assertEqual([], outside_reads)
        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)

    def test_malformed_canonical_os_release_fallback_is_refused(self):
        canonical = self.root / "usr" / "lib" / "os-release"
        canonical.parent.mkdir(parents=True)
        canonical.write_text('ID=ubuntu\nVERSION_ID\n', encoding="utf-8")
        self.write_meminfo()

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertIsNone(report.facts.os_id)
        self.assertIsNone(report.facts.os_version_id)

    def test_alternate_root_os_release_and_meminfo_symlinks_are_not_followed(self):
        outside = self.root.parent / f"outside-{self.root.name}"
        outside.mkdir()
        self.addCleanup(lambda: outside.rmdir())
        outside_os = outside / "os-release"
        outside_memory = outside / "meminfo"
        outside_os.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
        outside_memory.write_text("MemTotal:       8388608 kB\n", encoding="ascii")
        self.addCleanup(outside_os.unlink)
        self.addCleanup(outside_memory.unlink)
        (self.root / "etc" / "os-release").symlink_to(outside_os)
        (self.root / "proc" / "meminfo").symlink_to(outside_memory)

        report = self.preflight()

        self.assertEqual("refuse", report.finding("host.os").status)
        self.assertEqual("warn", report.finding("host.memory").status)
        self.assertIsNone(report.facts.os_id)
        self.assertIsNone(report.facts.memory_bytes)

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
    def docker_proxy_commands(self, container_ports, labels=None):
        list_command = (
            "docker", "--host", "unix:///var/run/docker.sock", "container", "ls",
            "--no-trunc", "--filter", "publish=443/tcp", "--format", "{{json .ID}}",
        )
        commands = dict(HEALTHY_COMMANDS)
        container_ids = sorted(container_ports)
        commands[list_command] = subprocess.CompletedProcess(
            (), 0, "".join(json.dumps(container_id) + "\n" for container_id in container_ids), ""
        )
        for container_id, ports in container_ports.items():
            commands[(
                "docker", "--host", "unix:///var/run/docker.sock", "inspect",
                "--format", "{{json .NetworkSettings.Ports}}", container_id,
            )] = subprocess.CompletedProcess((), 0, ports, "")
            commands[(
                "docker", "--host", "unix:///var/run/docker.sock", "inspect",
                "--format", "{{json .Config.Labels}}", container_id,
            )] = subprocess.CompletedProcess(
                (), 0, json.dumps((labels or {}).get(
                    container_id,
                    {"com.docker.compose.project": "wildstone-foundation"},
                )) + "\n", ""
            )
        return commands

    def prepare_docker_proxy_listener(
        self,
        commands,
        owners='("docker-proxy",pid=7,fd=3)',
        endpoint="0.0.0.0:443",
        cgroup="0::/system.slice/docker.service\n",
    ):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        cgroup_path = self.root / "proc" / "7" / "cgroup"
        cgroup_path.parent.mkdir(parents=True, exist_ok=True)
        cgroup_path.write_text(cgroup, encoding="utf-8")
        commands[("ss", "-H", "-lntu", "-p")] = subprocess.CompletedProcess(
            (), 0,
            f'tcp LISTEN 0 4096 {endpoint} 0.0.0.0:* users:({owners})\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

    def test_time_sync_uses_anchored_marker_without_invoking_timedatectl(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

        report = self.preflight()

        self.assertTrue(report.facts.time_synchronized)
        self.assertEqual("pass", report.finding("host.time").status)
        self.assertFalse(
            any(command and command[0] == "timedatectl" for command in self.command_runner.calls)
        )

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

    def test_dns_accepts_two_and_three_field_ahosts_rows(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("getent", "ahosts", "wildstone.home.arpa")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (),
            0,
            "127.0.0.1 STREAM localhost\n"
            "127.0.0.1 DGRAM\n"
            "127.0.0.1 RAW\n",
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        self.assertEqual("pass", report.finding("network.dns").status)

    def test_dns_rejects_unknown_types_extra_fields_and_malformed_rows(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("getent", "ahosts", "wildstone.home.arpa")
        cases = (
            "127.0.0.1 SEQPACKET localhost\n",
            "127.0.0.1 STREAM localhost extra\n",
            "127.0.0.1\n",
            "not-an-ip STREAM localhost\n",
            "１２７.０.０.１ STREAM localhost\n",
            "127.0.0.1 STREAM localhost\n\n127.0.0.1 DGRAM\n",
            "",
        )

        for output in cases:
            with self.subTest(output=output):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess((), 0, output, "")
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("network.dns").status)
                self.assertIn("malformed", report.finding("network.dns").summary)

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

    def test_missing_time_sync_marker_is_refused_with_stable_fact(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        self.time_marker.unlink()

        report = self.preflight()

        finding = report.finding("host.time")
        self.assertEqual("refuse", finding.status)
        self.assertFalse(report.facts.time_synchronized)
        self.assertEqual(
            "System time is not synchronized; synchronization marker is absent or unsafe",
            finding.summary,
        )

    def test_time_sync_marker_wrong_type_is_refused_with_stable_fact(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        self.time_marker.unlink()
        self.time_marker.mkdir()

        report = self.preflight()

        self.assertFalse(report.facts.time_synchronized)
        self.assertEqual("refuse", report.finding("host.time").status)

    def test_time_sync_marker_symlink_is_not_followed_outside_alternate_root(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        outside = self.root.parent / f"outside-time-marker-{self.root.name}"
        outside.touch()
        self.addCleanup(outside.unlink)
        self.time_marker.unlink()
        self.time_marker.symlink_to(outside)
        outside_identity = (outside.stat().st_dev, outside.stat().st_ino)
        outside_reads = []
        real_read = os.read

        def guarded_read(fd, count):
            metadata = os.fstat(fd)
            if (metadata.st_dev, metadata.st_ino) == outside_identity:
                outside_reads.append(fd)
            return real_read(fd, count)

        with mock.patch("bootstrap.preflight.os.read", side_effect=guarded_read):
            report = self.preflight()

        self.assertEqual([], outside_reads)
        self.assertFalse(report.facts.time_synchronized)
        self.assertEqual("refuse", report.finding("host.time").status)

    def test_time_sync_marker_parent_symlink_is_not_traversed(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        outside = self.root.parent / f"outside-timesync-{self.root.name}"
        outside.mkdir()
        (outside / "synchronized").touch()
        self.addCleanup(outside.rmdir)
        self.addCleanup(lambda: (outside / "synchronized").unlink())
        self.time_marker.unlink()
        self.time_marker.parent.rmdir()
        self.time_marker.parent.symlink_to(outside, target_is_directory=True)

        report = self.preflight()

        self.assertFalse(report.facts.time_synchronized)
        self.assertEqual("refuse", report.finding("host.time").status)

    def test_time_sync_marker_read_error_is_refused_with_stable_fact(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        marker_identity = (self.time_marker.stat().st_dev, self.time_marker.stat().st_ino)
        real_read = os.read

        def fail_marker_read(fd, count):
            metadata = os.fstat(fd)
            if (metadata.st_dev, metadata.st_ino) == marker_identity:
                raise PermissionError("injected marker read failure")
            return real_read(fd, count)

        with mock.patch("bootstrap.preflight.os.read", side_effect=fail_marker_read):
            report = self.preflight()

        self.assertFalse(report.facts.time_synchronized)
        finding = report.finding("host.time")
        self.assertEqual("refuse", finding.status)
        self.assertEqual(
            "System time is not synchronized; synchronization marker is absent or unsafe",
            finding.summary,
        )

    def test_time_sync_marker_traversal_error_is_refused_with_stable_fact(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        real_descriptor_path = preflight_module._descriptor_path

        def fail_marker_traversal(root_fd, logical_path, **kwargs):
            if logical_path == "/run/systemd/timesync/synchronized":
                raise OSError("injected marker traversal failure")
            return real_descriptor_path(root_fd, logical_path, **kwargs)

        with mock.patch(
            "bootstrap.preflight._descriptor_path", side_effect=fail_marker_traversal
        ):
            report = self.preflight()

        self.assertFalse(report.facts.time_synchronized)
        finding = report.finding("host.time")
        self.assertEqual("refuse", finding.status)
        self.assertEqual(
            "System time is not synchronized; synchronization marker is absent or unsafe",
            finding.summary,
        )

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

    def test_docker_proxy_binding_is_resolved_from_read_only_docker_metadata(self):
        container_id = "d" * 64
        commands = self.docker_proxy_commands({
            container_id: '{"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n'
        })
        self.prepare_docker_proxy_listener(commands)

        finding = self.preflight().finding("network.ports")

        self.assertEqual("pass", finding.status)
        self.assertIn("owned by this installation", finding.summary)

    def test_docker_proxy_multiple_matching_containers_are_refused_as_ambiguous(self):
        binding = '{"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n'
        commands = self.docker_proxy_commands({"d" * 64: binding, "e" * 64: binding})
        self.prepare_docker_proxy_listener(commands)

        finding = self.preflight().finding("network.ports")

        self.assertEqual("refuse", finding.status)
        self.assertIn("tcp/443", finding.summary)

    def test_docker_proxy_malformed_metadata_is_refused(self):
        container_id = "d" * 64
        commands = self.docker_proxy_commands({
            container_id: '{"443/tcp":[],"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n'
        })
        self.prepare_docker_proxy_listener(commands)

        finding = self.preflight().finding("network.ports")

        self.assertEqual("refuse", finding.status)
        self.assertIn("tcp/443", finding.summary)

    def test_docker_proxy_foreign_compose_project_is_refused(self):
        container_id = "d" * 64
        commands = self.docker_proxy_commands(
            {container_id: '{"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n'},
            {container_id: {"com.docker.compose.project": "foreign"}},
        )
        self.prepare_docker_proxy_listener(commands)

        finding = self.preflight().finding("network.ports")

        self.assertEqual("refuse", finding.status)
        self.assertIn("tcp/443", finding.summary)

    def test_docker_proxy_binding_requires_exact_protocol_address_and_port(self):
        mismatches = (
            '{"443/udp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n',
            '{"443/tcp":[{"HostIp":"127.0.0.1","HostPort":"443"}]}\n',
            '{"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"444"}]}\n',
        )
        for ports in mismatches:
            with self.subTest(ports=ports):
                commands = self.docker_proxy_commands({"d" * 64: ports})
                self.prepare_docker_proxy_listener(commands)

                finding = self.preflight().finding("network.ports")

                self.assertEqual("refuse", finding.status)
                self.assertIn("tcp/443", finding.summary)

    def test_docker_proxy_mixed_listener_ownership_is_refused(self):
        container_id = "d" * 64
        commands = self.docker_proxy_commands({
            container_id: '{"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n'
        })
        self.prepare_docker_proxy_listener(
            commands,
            '("docker-proxy",pid=7,fd=3),("foreign",pid=8,fd=4)',
        )

        finding = self.preflight().finding("network.ports")

        self.assertEqual("refuse", finding.status)
        self.assertIn("tcp/443", finding.summary)

    def test_listener_with_two_verified_expected_project_container_pids_is_refused(self):
        first_id = "d" * 64
        second_id = "e" * 64
        commands = dict(HEALTHY_COMMANDS)
        commands[("ss", "-H", "-lntu", "-p")] = subprocess.CompletedProcess(
            (), 0,
            'tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* '
            'users:(("first",pid=7,fd=3),("second",pid=8,fd=4))\n',
            "",
        )
        for pid, container_id in ((7, first_id), (8, second_id)):
            cgroup = self.root / "proc" / str(pid) / "cgroup"
            cgroup.parent.mkdir(parents=True)
            cgroup.write_text(f"0::/docker/{container_id}\n", encoding="utf-8")
            commands[(
                "docker", "--host", "unix:///var/run/docker.sock", "inspect",
                "--format", "{{json .Config.Labels}}", container_id,
            )] = subprocess.CompletedProcess(
                (), 0, '{"com.docker.compose.project":"wildstone-foundation"}\n', ""
            )
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        self.command_runner = FakeCommandRunner(commands)

        finding = self.preflight().finding("network.ports")

        self.assertEqual("refuse", finding.status)
        self.assertIn("tcp/443", finding.summary)

    def test_docker_service_cgroup_requires_exact_unified_v2_shape(self):
        cgroup_path = self.root / "proc" / "7" / "cgroup"
        cgroup_path.parent.mkdir(parents=True)
        root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            cgroup_path.write_text(
                "0::/system.slice/docker.service\n", encoding="utf-8"
            )
            self.assertTrue(preflight_module._pid_is_in_docker_service(root_fd, 7))

            invalid = (
                "0::/system.slice/docker.service\n1:name=systemd:/user.slice/foreign.service\n",
                "0::/system.slice/docker.service\n0::/user.slice/foreign.service\n",
                "1:name=systemd:/system.slice/docker.service\n",
                "0::/system.slice/docker.service/child\n",
            )
            for content in invalid:
                with self.subTest(content=content):
                    cgroup_path.write_text(content, encoding="utf-8")
                    self.assertFalse(
                        preflight_module._pid_is_in_docker_service(root_fd, 7)
                    )
        finally:
            os.close(root_fd)

    def test_docker_wildcard_bindings_match_generic_listener_wildcard(self):
        for host_ip in ("0.0.0.0", "::"):
            with self.subTest(host_ip=host_ip):
                container_id = "d" * 64
                ports = json.dumps({
                    "443/tcp": [{"HostIp": host_ip, "HostPort": "443"}]
                }) + "\n"
                commands = self.docker_proxy_commands({container_id: ports})
                self.prepare_docker_proxy_listener(commands, endpoint="*:443")

                finding = self.preflight().finding("network.ports")

                self.assertEqual("pass", finding.status)

    def test_listener_and_docker_ipv6_addresses_are_canonicalized(self):
        container_id = "d" * 64
        commands = self.docker_proxy_commands({
            container_id: '{"443/tcp":[{"HostIp":"2001:db8::1","HostPort":"443"}]}\n'
        })
        self.prepare_docker_proxy_listener(
            commands, endpoint="[2001:0db8:0:0:0:0:0:1]:443"
        )

        finding = self.preflight().finding("network.ports")

        self.assertEqual("pass", finding.status)

    def test_specific_docker_address_does_not_own_different_listener_address(self):
        container_id = "d" * 64
        commands = self.docker_proxy_commands({
            container_id: '{"443/tcp":[{"HostIp":"192.168.1.21","HostPort":"443"}]}\n'
        })
        self.prepare_docker_proxy_listener(
            commands, endpoint="192.168.1.20:443"
        )

        finding = self.preflight().finding("network.ports")

        self.assertEqual("refuse", finding.status)

    def test_dual_stack_docker_bindings_own_both_family_wildcard_listeners(self):
        container_id = "d" * 64
        ports = (
            '{"443/tcp":['
            '{"HostIp":"0.0.0.0","HostPort":"443"},'
            '{"HostIp":"::","HostPort":"443"}]}\n'
        )
        commands = self.docker_proxy_commands({container_id: ports})
        commands[("ss", "-H", "-lntu", "-p")] = subprocess.CompletedProcess(
            (), 0,
            'tcp LISTEN 0 4096 0.0.0.0:443 0.0.0.0:* users:(("docker-proxy",pid=7,fd=3))\n'
            'tcp LISTEN 0 4096 [::]:443 [::]:* users:(("docker-proxy",pid=7,fd=4))\n',
            "",
        )
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        cgroup = self.root / "proc" / "7" / "cgroup"
        cgroup.parent.mkdir(parents=True)
        cgroup.write_text("0::/system.slice/docker.service\n", encoding="utf-8")
        self.command_runner = FakeCommandRunner(commands)

        finding = self.preflight().finding("network.ports")

        self.assertEqual("pass", finding.status)

    def test_published_listener_empty_candidate_list_is_refused(self):
        runner = FakeCommandRunner(self.docker_proxy_commands({}))

        result = preflight_module._published_listener_container(
            runner, "tcp", "0.0.0.0", 443
        )

        self.assertIsNone(result)

    def test_published_listener_duplicate_candidate_ids_are_refused(self):
        list_command = (
            "docker", "--host", "unix:///var/run/docker.sock", "container", "ls",
            "--no-trunc", "--filter", "publish=443/tcp", "--format", "{{json .ID}}",
        )
        container_id = "d" * 64
        commands = self.docker_proxy_commands({
            container_id: '{"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n'
        })
        commands[list_command] = subprocess.CompletedProcess(
            (), 0, json.dumps(container_id) + "\n" + json.dumps(container_id) + "\n", ""
        )
        runner = FakeCommandRunner(commands)

        result = preflight_module._published_listener_container(
            runner, "tcp", "0.0.0.0", 443
        )

        self.assertIsNone(result)

    def test_published_listener_candidate_ids_must_be_full_length(self):
        list_command = (
            "docker", "--host", "unix:///var/run/docker.sock", "container", "ls",
            "--no-trunc", "--filter", "publish=443/tcp", "--format", "{{json .ID}}",
        )
        commands = self.docker_proxy_commands({})
        commands[list_command] = subprocess.CompletedProcess((), 0, '"abc123"\n', "")
        runner = FakeCommandRunner(commands)

        result = preflight_module._published_listener_container(
            runner, "tcp", "0.0.0.0", 443
        )

        self.assertIsNone(result)

    def test_published_listener_exactly_64_candidates_are_inspected(self):
        nonmatching = '{"443/tcp":[{"HostIp":"127.0.0.1","HostPort":"443"}]}\n'
        container_ports = {f"{index:064x}": nonmatching for index in range(64)}
        expected_id = f"{1:064x}"
        container_ports[expected_id] = (
            '{"443/tcp":[{"HostIp":"0.0.0.0","HostPort":"443"}]}\n'
        )
        runner = FakeCommandRunner(self.docker_proxy_commands(container_ports))

        result = preflight_module._published_listener_container(
            runner, "tcp", "0.0.0.0", 443
        )

        self.assertEqual(expected_id, result)
        self.assertEqual(64, sum(
            command[3:5] == ("inspect", "--format") for command in runner.calls
        ))

    def test_published_listener_65_candidates_are_refused_before_inspect(self):
        binding = '{"443/tcp":[{"HostIp":"127.0.0.1","HostPort":"443"}]}\n'
        container_ports = {f"{index:064x}": binding for index in range(65)}
        runner = FakeCommandRunner(self.docker_proxy_commands(container_ports))

        result = preflight_module._published_listener_container(
            runner, "tcp", "0.0.0.0", 443
        )

        self.assertIsNone(result)
        self.assertFalse(any(
            command[3:5] == ("inspect", "--format") for command in runner.calls
        ))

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

    def test_listener_owner_field_accepts_real_ss_ascii_padding(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        commands = dict(HEALTHY_COMMANDS)
        commands[command] = subprocess.CompletedProcess(
            (),
            0,
            'udp UNCONN 0 0 127.0.0.53%lo:5353 0.0.0.0:*    users:(("systemd-resolve",pid=734,fd=16))   \t\n',
            "",
        )
        self.command_runner = FakeCommandRunner(commands)

        report = self.preflight()

        self.assertEqual("pass", report.finding("network.ports").status)
        self.assertEqual(("systemd-resolve",), report.facts.listeners[0].owners)
        self.assertEqual((734,), report.facts.listeners[0].pids)

    def test_listener_owner_field_rejects_internal_or_non_ascii_padding(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")
        owner_fields = (
            'users: (("service",pid=7,fd=3))',
            'users:(("service", pid=7,fd=3))',
            'users:(("service",pid=7,fd=3))\u00a0',
        )

        for owner_field in owner_fields:
            with self.subTest(owner_field=owner_field):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    f"tcp LISTEN 0 4096 127.0.0.1:9999 0.0.0.0:* {owner_field}\n",
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("refuse", report.finding("network.ports").status)
                self.assertIn("malformed", report.finding("network.ports").summary)
                self.assertEqual((), report.facts.listeners)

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

    def test_listener_ports_require_canonical_ascii_decimal_syntax(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")

        for raw_port in ("+123", "-123", "١٢٣", "１２３", "\u00a0123"):
            with self.subTest(raw_port=raw_port):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    f'tcp LISTEN 0 4096 0.0.0.0:{raw_port} 0.0.0.0:* users:(("other",pid=9,fd=5))\n',
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                finding = report.finding("network.ports")
                self.assertEqual("refuse", finding.status)
                self.assertIn("malformed", finding.summary)
                self.assertEqual((), report.facts.listeners)

    def test_listener_ports_accept_canonical_ascii_decimal_boundaries(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()
        command = ("ss", "-H", "-lntu", "-p")

        for raw_port in ("1", "65535"):
            with self.subTest(raw_port=raw_port):
                commands = dict(HEALTHY_COMMANDS)
                commands[command] = subprocess.CompletedProcess(
                    (),
                    0,
                    f'tcp LISTEN 0 4096 0.0.0.0:{raw_port} 0.0.0.0:* users:(("other",pid=9,fd=5))\n',
                    "",
                )
                self.command_runner = FakeCommandRunner(commands)

                report = self.preflight()

                self.assertEqual("pass", report.finding("network.ports").status)
                self.assertEqual(int(raw_port), report.facts.listeners[0].port)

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


class StorageAndInstallationChecks(PreflightTestCase):
    def test_fixture_policy_derives_non_default_ownership_from_metadata(self):
        metadata = mock.Mock(st_uid=1001, st_gid=1002)

        policy = PreflightPolicy.from_mapping(policy_data_for_fixture(metadata))

        self.assertEqual(1001, policy.local_path.expected_uid)
        self.assertEqual(1002, policy.local_path.expected_gid)

    def prepare_host(self):
        self.write_os_release('ID=ubuntu\nVERSION_ID="24.04"\n')
        self.write_meminfo()

    def policy_with_mount(self, **overrides):
        fixture_metadata = self.root.stat()
        mount = {
            "path": "/srv/wildstone/media",
            "expected_source": "nas:/media",
            "filesystems": ["nfs4"],
            "access_mode": "ro",
            "expected_uid": fixture_metadata.st_uid,
            "expected_gid": fixture_metadata.st_gid,
            "minimum_free_bytes": 4096,
        }
        mount.update(overrides)
        local_path = {
            **POLICY_DATA["storage"]["local_path"],
            "expected_uid": fixture_metadata.st_uid,
            "expected_gid": fixture_metadata.st_gid,
        }
        value = {
            **POLICY_DATA,
            "storage": {
                **POLICY_DATA["storage"],
                "local_path": local_path,
                "required_mounts": [mount],
            },
        }
        return PreflightPolicy.from_mapping(value)

    def prepare_existing_install(self):
        (self.root / "srv" / "wildstone").mkdir(parents=True)
        (self.root / "srv" / "wildstone" / ".installation.json").write_text(
            '{"identity":"household-alpha"}\n', encoding="utf-8"
        )
        self.command_runner.results.update({
            ("df", "-B1", "--output=avail", "--", "/srv/wildstone"): subprocess.CompletedProcess((), 0, "Avail\n999999\n", ""),
            ("stat", "--format=%u:%g", "--", "/srv/wildstone"): subprocess.CompletedProcess((), 0, "1000:1000\n", ""),
        })

    def assert_identity_refused_without_hanging(self):
        context = multiprocessing.get_context("fork")
        queue = context.Queue()

        def child():
            try:
                finding = self.preflight().finding("installation.identity")
                queue.put((finding.status, finding.summary))
            except BaseException as error:
                queue.put(("error", repr(error)))

        process = context.Process(target=child)
        process.start()
        process.join(1.0)
        if process.is_alive():
            process.terminate()
            process.join()
            self.fail("identity special-file probe hung")
        self.assertEqual(0, process.exitcode)
        status, summary = queue.get(timeout=1.0)
        self.assertEqual("refuse", status, summary)
        self.assertIn("identity", summary.lower())

    def test_identity_fifo_socket_and_available_device_are_bounded_refusals(self):
        self.prepare_host()
        self.prepare_existing_install()
        marker = self.root / "srv" / "wildstone" / ".installation.json"

        marker.unlink()
        os.mkfifo(marker)
        self.assert_identity_refused_without_hanging()
        marker.unlink()

        unix_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            unix_socket.bind(str(marker))
            self.assert_identity_refused_without_hanging()
        finally:
            unix_socket.close()
            marker.unlink(missing_ok=True)

        try:
            os.mknod(marker, stat.S_IFCHR | 0o600, os.makedev(1, 3))
        except PermissionError:
            pass
        else:
            try:
                self.assert_identity_refused_without_hanging()
            finally:
                marker.unlink(missing_ok=True)

    def test_regular_identity_read_remains_supported(self):
        self.prepare_host()
        self.prepare_existing_install()

        finding = self.preflight().finding("installation.identity")

        self.assertEqual("pass", finding.status)

    def test_identity_read_helper_exception_is_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        with mock.patch(
            "bootstrap.preflight._read_identity_descriptor",
            side_effect=RuntimeError("injected failure"),
        ):
            finding = self.preflight().finding("installation.identity")

        self.assertEqual("refuse", finding.status)
        self.assertIn("read safely", finding.summary)

    def test_identity_path_swap_after_open_is_refused_without_following_symlink(self):
        self.prepare_host()
        self.prepare_existing_install()
        directory = self.root / "srv" / "wildstone"
        marker = directory / ".installation.json"
        target = directory / "target.json"
        target.write_text('{"identity":"household-alpha"}', encoding="utf-8")
        invoked = []

        def swap(fd, logical_path):
            invoked.append(("identity_read_helper", logical_path))
            marker.rename(directory / ".installation.original")
            marker.symlink_to("target.json")
            return real_identity_read(fd, logical_path)

        target_identity = (target.stat().st_dev, target.stat().st_ino)
        target_reads = []
        real_read = os.read
        real_identity_read = preflight_module._read_identity_descriptor

        def guarded_read(fd, count):
            metadata = os.fstat(fd)
            if (metadata.st_dev, metadata.st_ino) == target_identity:
                target_reads.append(fd)
            return real_read(fd, count)

        with mock.patch("bootstrap.preflight.os.read", side_effect=guarded_read):
            with mock.patch(
                "bootstrap.preflight._read_identity_descriptor",
                side_effect=swap,
            ):
                report = self.preflight()

        self.assertEqual([], target_reads)
        self.assertEqual(
            [("identity_read_helper", "/srv/wildstone/.installation.json")],
            invoked,
        )
        finding = report.finding("installation.identity")
        self.assertEqual("refuse", finding.status)
        self.assertIn("race", finding.summary)

    def test_directory_swap_during_external_probe_is_refused_as_race(self):
        self.prepare_host()
        self.prepare_existing_install()
        local = self.root / "srv" / "wildstone"
        command = ("df", "-B1", "--output=avail", "--", "/srv/wildstone")

        def swap_local_directory():
            local.rename(self.root / "srv" / "wildstone.original")
            local.symlink_to("../etc", target_is_directory=True)

        self.command_runner.hooks[command] = swap_local_directory

        finding = self.preflight().finding("storage.local")

        self.assertEqual("refuse", finding.status)
        self.assertIn("race", finding.summary)

    def test_mount_target_swap_during_findmnt_is_refused_as_race(self):
        self.prepare_host()
        self.prepare_existing_install()
        target = self.root / "srv" / "wildstone" / "media"
        target.mkdir()
        self.policy = self.policy_with_mount()
        entry = {
            "target": "/srv/wildstone/media",
            "source": "nas:/media",
            "fstype": "nfs4",
            "options": "ro",
        }
        self.command_runner.results.update(self.mount_probe_commands(entry))
        command = ("findmnt", "--json", "--target", "/srv/wildstone/media", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS")

        def swap_mount_target():
            target.rename(self.root / "srv" / "wildstone" / "media.original")
            target.symlink_to(".", target_is_directory=True)

        self.command_runner.hooks[command] = swap_mount_target

        finding = self.preflight().finding("storage.mount./srv/wildstone/media")

        self.assertEqual("refuse", finding.status)
        self.assertIn("race", finding.summary)

    def test_duplicate_installation_identity_key_is_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        marker = self.root / "srv" / "wildstone" / ".installation.json"
        marker.write_text(
            '{"identity":"household-alpha","identity":"household-alpha"}',
            encoding="utf-8",
        )

        finding = self.preflight().finding("installation.identity")

        self.assertEqual("refuse", finding.status)
        self.assertIn("duplicate", finding.summary)

    def test_duplicate_findmnt_source_key_is_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        self.command_runner.results.update(self.mount_probe_commands(
            {"target": "/srv/wildstone/media", "source": "nas:/media", "fstype": "nfs4", "options": "ro"}
        ))
        command = ("findmnt", "--json", "--target", "/srv/wildstone/media", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS")
        self.command_runner.results[command] = subprocess.CompletedProcess(
            (), 0,
            '{"filesystems":[{"target":"/srv/wildstone/media","source":"nas:/media","source":"nas:/media","fstype":"nfs4","options":"ro"}]}',
            "",
        )

        finding = self.preflight().finding("storage.mount./srv/wildstone/media")

        self.assertEqual("refuse", finding.status)
        self.assertIn("duplicate", finding.summary)

    def test_findmnt_reserved_access_mode_assignments_are_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        for options in ("ro,ro=value", "rw,rw=value"):
            with self.subTest(options=options):
                entry = {
                    "target": "/srv/wildstone/media",
                    "source": "nas:/media",
                    "fstype": "nfs4",
                    "options": options,
                }
                self.command_runner = FakeCommandRunner()
                self.prepare_existing_install_commands()
                self.command_runner.results.update(self.mount_probe_commands(entry))

                finding = self.preflight().finding("storage.mount./srv/wildstone/media")

                self.assertEqual("refuse", finding.status)
                self.assertIn("malformed", finding.summary)

    def test_findmnt_other_key_value_option_is_valid(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        entry = {
            "target": "/srv/wildstone/media",
            "source": "nas:/media",
            "fstype": "nfs4",
            "options": "ro,vers=4.2",
        }
        self.command_runner.results.update(self.mount_probe_commands(entry))

        finding = self.preflight().finding("storage.mount./srv/wildstone/media")

        self.assertEqual("pass", finding.status)

    def test_findmnt_malformed_option_tokens_are_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        for options in ("ro, rw", "ro,ro", "ro,,relatime", "ro,rw"):
            with self.subTest(options=options):
                entry = {
                    "target": "/srv/wildstone/media",
                    "source": "nas:/media",
                    "fstype": "nfs4",
                    "options": options,
                }
                self.command_runner = FakeCommandRunner()
                self.prepare_existing_install_commands()
                self.command_runner.results.update(self.mount_probe_commands(entry))

                finding = self.preflight().finding("storage.mount./srv/wildstone/media")

                self.assertEqual("refuse", finding.status)
                self.assertIn("malformed", finding.summary)

    def test_findmnt_unexpected_top_level_key_is_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        command = ("findmnt", "--json", "--target", "/srv/wildstone/media", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS")
        self.command_runner.results.update(self.mount_probe_commands(
            {"target": "/srv/wildstone/media", "source": "nas:/media", "fstype": "nfs4", "options": "ro"}
        ))
        self.command_runner.results[command] = subprocess.CompletedProcess(
            (), 0,
            '{"filesystems":[{"target":"/srv/wildstone/media","source":"nas:/media","fstype":"nfs4","options":"ro"}],"ignored":true}',
            "",
        )

        finding = self.preflight().finding("storage.mount./srv/wildstone/media")

        self.assertEqual("refuse", finding.status)
        self.assertIn("malformed", finding.summary)

    def test_unicode_decode_failure_from_df_is_refused_as_malformed(self):
        self.prepare_host()
        command = ("df", "-B1", "--output=avail", "--", "/")
        self.command_runner.results[command] = UnicodeDecodeError(
            "utf-8", b"\xff", 0, 1, "invalid start byte"
        )

        finding = self.preflight().finding("storage.root")

        self.assertEqual("refuse", finding.status)
        self.assertIn("malformed", finding.summary)

    def test_absent_required_mount_is_refused_without_probing_or_creating_it(self):
        self.prepare_host()
        self.prepare_existing_install()
        self.policy = self.policy_with_mount()

        finding = self.preflight().finding("storage.mount./srv/wildstone/media")

        self.assertEqual("refuse", finding.status)
        self.assertIn("absent", finding.summary)
        self.assertFalse((self.root / "srv" / "wildstone" / "media").exists())
        self.assertNotIn("findmnt", [command[0] for command in self.command_runner.calls])

    def test_ordinary_directory_with_covering_root_mount_is_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        entry = {"target": "/", "source": "/dev/root", "fstype": "ext4", "options": "rw"}
        self.command_runner.results.update(self.mount_probe_commands(entry))

        finding = self.preflight().finding("storage.mount./srv/wildstone/media")

        self.assertEqual("refuse", finding.status)
        self.assertIn("exact target", finding.summary)

    def test_required_mount_symlink_and_wrong_path_type_are_refused(self):
        self.prepare_host()
        self.prepare_existing_install()
        self.policy = self.policy_with_mount()
        target = self.root / "srv" / "wildstone" / "media"
        for kind in ("symlink", "file"):
            with self.subTest(kind=kind):
                target.unlink(missing_ok=True)
                if kind == "symlink":
                    target.symlink_to(".")
                else:
                    target.write_text("not a directory", encoding="utf-8")
                finding = self.preflight().finding("storage.mount./srv/wildstone/media")
                self.assertEqual("refuse", finding.status)
                self.assertIn("symlink" if kind == "symlink" else "wrong type", finding.summary)

    def test_root_df_failures_are_distinct_refusals(self):
        self.prepare_host()
        command = ("df", "-B1", "--output=avail", "--", "/")
        cases = (
            (subprocess.CompletedProcess((), 1, "", "denied"), "nonzero"),
            (subprocess.TimeoutExpired(command, 5), "timed out"),
            (subprocess.CompletedProcess((), 0, "garbage", ""), "malformed"),
        )
        for result, expected in cases:
            with self.subTest(expected=expected):
                self.command_runner = FakeCommandRunner()
                self.command_runner.results[command] = result
                finding = self.preflight().finding("storage.root")
                self.assertEqual("refuse", finding.status)
                self.assertIn(expected, finding.summary)

    def test_local_df_failures_are_distinct_refusals(self):
        self.prepare_host()
        self.prepare_existing_install()
        command = ("df", "-B1", "--output=avail", "--", "/srv/wildstone")
        cases = (
            (subprocess.CompletedProcess((), 1, "", "denied"), "nonzero"),
            (subprocess.TimeoutExpired(command, 5), "timed out"),
            (subprocess.CompletedProcess((), 0, "Avail\nnot-a-number\n", ""), "malformed"),
        )
        for result, expected in cases:
            with self.subTest(expected=expected):
                self.command_runner.results[command] = result
                finding = self.preflight().finding("storage.local")
                self.assertEqual("refuse", finding.status)
                self.assertIn(expected, finding.summary)

    def test_findmnt_failures_are_distinct_refusals(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        command = ("findmnt", "--json", "--target", "/srv/wildstone/media", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS")
        cases = (
            (FileNotFoundError("findmnt"), "unavailable"),
            (subprocess.CompletedProcess((), 1, "", "not mounted"), "nonzero"),
            (subprocess.TimeoutExpired(command, 5), "timed out"),
            (subprocess.CompletedProcess((), 0, "not-json", ""), "malformed"),
        )
        for result, expected in cases:
            with self.subTest(expected=expected):
                self.command_runner = FakeCommandRunner()
                self.prepare_existing_install_commands()
                self.command_runner.results[command] = result
                finding = self.preflight().finding("storage.mount./srv/wildstone/media")
                self.assertEqual("refuse", finding.status)
                self.assertIn(expected, finding.summary)

    def test_required_mount_matching_exact_contract_passes(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        self.command_runner.results.update({
            ("findmnt", "--json", "--target", "/srv/wildstone/media", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"): subprocess.CompletedProcess(
                (), 0, '{"filesystems":[{"target":"/srv/wildstone/media","source":"nas:/media","fstype":"nfs4","options":"ro,relatime"}]}\n', ""
            ),
            ("df", "-B1", "--output=avail", "--", "/srv/wildstone/media"): subprocess.CompletedProcess((), 0, "Avail\n999999\n", ""),
            ("stat", "--format=%u:%g", "--", "/srv/wildstone/media"): subprocess.CompletedProcess((), 0, "1000:1000\n", ""),
        })

        report = self.preflight()

        self.assertEqual("pass", report.finding("storage.mount./srv/wildstone/media").status)
        mount = next(fact for fact in report.facts.storage_paths if fact.path.endswith("/media"))
        self.assertTrue(mount.mounted)
        self.assertEqual("nas:/media", mount.source)
        self.assertEqual("nfs4", mount.filesystem)
        self.assertEqual("ro", mount.access_mode)
        self.assertNotIn("stat", [command[0] for command in self.command_runner.calls])

    def test_required_mount_refuses_covering_mount_and_contract_mismatches(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        self.policy = self.policy_with_mount()
        base = {"target": "/srv/wildstone/media", "source": "nas:/media", "fstype": "nfs4", "options": "ro"}
        cases = (
            ({**base, "target": "/"}, "exact target"),
            ({**base, "source": "nas:/other"}, "source"),
            ({**base, "fstype": "ext4"}, "filesystem"),
            ({**base, "options": "rw"}, "access mode"),
        )
        for entry, expected in cases:
            with self.subTest(expected=expected):
                self.command_runner = FakeCommandRunner()
                self.prepare_existing_install_commands()
                self.command_runner.results.update(self.mount_probe_commands(entry))
                report = self.preflight()
                finding = report.finding("storage.mount./srv/wildstone/media")
                self.assertEqual("refuse", finding.status)
                self.assertIn(expected, finding.summary)

    def prepare_existing_install_commands(self):
        self.command_runner.results.update({
            ("df", "-B1", "--output=avail", "--", "/srv/wildstone"): subprocess.CompletedProcess((), 0, "Avail\n999999\n", ""),
            ("stat", "--format=%u:%g", "--", "/srv/wildstone"): subprocess.CompletedProcess((), 0, "1000:1000\n", ""),
        })

    def mount_probe_commands(self, entry):
        return {
            ("findmnt", "--json", "--target", "/srv/wildstone/media", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"): subprocess.CompletedProcess((), 0, json.dumps({"filesystems": [entry]}) + "\n", ""),
            ("df", "-B1", "--output=avail", "--", "/srv/wildstone/media"): subprocess.CompletedProcess((), 0, "Avail\n999999\n", ""),
            ("stat", "--format=%u:%g", "--", "/srv/wildstone/media"): subprocess.CompletedProcess((), 0, "1000:1000\n", ""),
        }

    def test_required_mount_refuses_wrong_ownership_low_space_and_probe_failures(self):
        self.prepare_host()
        self.prepare_existing_install()
        (self.root / "srv" / "wildstone" / "media").mkdir()
        base = {"target": "/srv/wildstone/media", "source": "nas:/media", "fstype": "nfs4", "options": "ro"}
        commands = self.mount_probe_commands(base)

        self.policy = self.policy_with_mount(expected_uid=self.root.stat().st_uid + 1)
        self.command_runner.results.update(commands)
        ownership = self.preflight().finding("storage.mount./srv/wildstone/media")
        self.assertEqual("refuse", ownership.status)
        self.assertIn("ownership", ownership.summary)

        self.policy = self.policy_with_mount()
        cases = (
            (("df", "-B1", "--output=avail", "--", "/srv/wildstone/media"), subprocess.CompletedProcess((), 0, "Avail\n1\n", ""), "minimum"),
            (("findmnt", "--json", "--target", "/srv/wildstone/media", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"), subprocess.CompletedProcess((), 0, "bad-json", ""), "malformed"),
            (("df", "-B1", "--output=avail", "--", "/srv/wildstone/media"), subprocess.CompletedProcess((), 1, "", "denied"), "nonzero"),
        )
        for command, result, expected in cases:
            with self.subTest(expected=expected):
                self.command_runner = FakeCommandRunner()
                self.prepare_existing_install_commands()
                self.command_runner.results.update(commands)
                self.command_runner.results[command] = result
                finding = self.preflight().finding("storage.mount./srv/wildstone/media")
                self.assertEqual("refuse", finding.status)
                self.assertIn(expected, finding.summary)

    def test_local_wrong_type_symlink_and_low_headroom_are_refused(self):
        self.prepare_host()
        cases = ("wrong-type", "symlink", "low-space")
        for case in cases:
            with self.subTest(case=case):
                if (self.root / "srv").exists() or (self.root / "srv").is_symlink():
                    if (self.root / "srv").is_symlink() or (self.root / "srv").is_file():
                        (self.root / "srv").unlink()
                    else:
                        import shutil
                        shutil.rmtree(self.root / "srv")
                self.command_runner = FakeCommandRunner()
                if case == "wrong-type":
                    (self.root / "srv").write_text("not a directory", encoding="utf-8")
                elif case == "symlink":
                    (self.root / "srv").symlink_to("etc")
                else:
                    self.command_runner.results[("df", "-B1", "--output=avail", "--", "/")] = subprocess.CompletedProcess((), 0, "Avail\n1\n", "")
                report = self.preflight()
                self.assertEqual("refuse", report.finding("storage.local").status if case != "low-space" else report.finding("storage.root").status)

    def test_existing_installation_identity_matches_and_foreign_or_ambiguous_refuses(self):
        self.prepare_host()
        self.prepare_existing_install()
        self.assertEqual("pass", self.preflight().finding("installation.identity").status)
        self.assertEqual("household-alpha", self.preflight().facts.installation_identity)

        marker = self.root / "srv" / "wildstone" / ".installation.json"
        for content, expected in ((None, "no installation identity"), ('{"identity":"foreign"}', "Foreign"), ('{"identity":"a","extra":1}', "ambiguous")):
            with self.subTest(expected=expected):
                if content is None:
                    marker.unlink(missing_ok=True)
                else:
                    marker.write_text(content, encoding="utf-8")
                finding = self.preflight().finding("installation.identity")
                self.assertEqual("refuse", finding.status)
                self.assertIn(expected, finding.summary)

    def test_running_twice_is_byte_identical_and_read_only(self):
        self.prepare_host()
        before_files = {str(path.relative_to(self.root)): ("L:" + str(path.readlink()) if path.is_symlink() else "D" if path.is_dir() else "F:" + path.read_bytes().hex()) for path in self.root.rglob("*")}
        results_before = dict(self.command_runner.results)

        first = self.preflight()
        split = len(self.command_runner.calls)
        second = self.preflight()

        encoded_first = json.dumps(first.to_dict(), sort_keys=True, separators=(",", ":")).encode()
        encoded_second = json.dumps(second.to_dict(), sort_keys=True, separators=(",", ":")).encode()
        after_files = {str(path.relative_to(self.root)): ("L:" + str(path.readlink()) if path.is_symlink() else "D" if path.is_dir() else "F:" + path.read_bytes().hex()) for path in self.root.rglob("*")}
        self.assertEqual(encoded_first, encoded_second)
        self.assertEqual(before_files, after_files)
        self.assertEqual(results_before, self.command_runner.results)
        self.assertEqual(self.command_runner.calls[:split], self.command_runner.calls[split:])
        forbidden = {"mkdir", "touch", "mount", "umount", "chmod", "chown", "systemctl", "install", "rm", "mv", "cp"}
        self.assertTrue(forbidden.isdisjoint(command[0] for command in self.command_runner.calls))

    def test_clean_install_uses_nearest_existing_ancestor_without_creation(self):
        self.prepare_host()
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))

        report = self.preflight()

        after = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))
        self.assertEqual(before, after)
        self.assertEqual("pass", report.finding("storage.local").status)
        self.assertIn("planned absent", report.finding("storage.local").summary)
        self.assertEqual("pass", report.finding("installation.identity").status)
        local = next(fact for fact in report.facts.storage_paths if fact.path == "/srv/wildstone")
        self.assertFalse(local.exists)
        self.assertEqual("/", local.probe_path)
        self.assertEqual(999999, local.free_bytes)


if __name__ == "__main__":
    unittest.main()
