"""Disposable observations only; no package command reaches the test host."""
import hashlib
import json
from dataclasses import replace
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from bootstrap import host_packages as hp
from bootstrap.preflight import PreflightPolicy


class FixtureRunner:
    def __init__(self):
        self.calls = []
        self.packages = {}
        self.runtime = False
        self.overrides = {}
        self.after_install = None

    def run(self, argv):
        argv = tuple(argv)
        self.calls.append(argv)
        if argv in self.overrides:
            result = self.overrides[argv]
            if isinstance(result, BaseException):
                raise result
            return result
        output = ""
        if argv[0] == "dpkg-query":
            output = "".join(f"{name}\tii \t{version}\n" for name, version in sorted(self.packages.items()))
        elif argv[0] == "docker":
            if not self.runtime:
                raise FileNotFoundError()
            output = (json.dumps({"version": "v2.29.2"}) if "compose" in argv else
                      json.dumps({"Client": {"Version": "27.1.1"}, "Server": {"Version": "27.1.1"}}))
        elif argv[0] == "apt-get":
            if "--simulate" in argv:
                output = "".join(f"Inst {name} ({version} Docker:stable [amd64])\n"
                                 for name, version in self.install_packages.items())
            elif "install" in argv:
                self.packages.update(self.install_packages)
                self.runtime = True
                if self.after_install is not None:
                    self.after_install()
        elif argv[0] == "ip":
            output = '[{"ifname":"eth0","addr_info":[{"local":"192.0.2.10","scope":"global"}]}]'
        elif argv[0] == "getent":
            output = "192.0.2.10 STREAM fixture.example\n"
        elif argv[0] == "df":
            output = "Avail\n999999999\n"
        elif argv[0] != "ss":
            raise AssertionError(f"unexpected command {argv}")
        return subprocess.CompletedProcess(argv, 0, output, "")


class HostPackagesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for path, content in {
            "etc/os-release": 'ID=ubuntu\nVERSION_ID="24.04"\n',
            "proc/meminfo": "MemTotal: 8388608 kB\n",
            "run/systemd/timesync/synchronized": "",
        }.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self.preflight_policy = PreflightPolicy.from_mapping({
            "schema_version": 1,
            "host": {"os_id": "ubuntu", "os_version_id": "24.04", "architectures": ["x86_64"]},
            "docker": {"minimum_engine_version": "26.0.0", "minimum_compose_version": "2.27.0"},
            "network": {"dns_probe": "fixture.example"}, "planned_ports": [],
            "storage": {"root_minimum_free_bytes": 0, "local_path": {
                "path": "/srv/example", "minimum_free_bytes": 0,
                "expected_uid": self.root.stat().st_uid, "expected_gid": self.root.stat().st_gid,
            }, "required_mounts": []},
            "installation": {"identity_path": "/srv/example/identity.json", "expected_identity": "fixture"},
        })
        self.runner = FixtureRunner()

    def inspect(self, **kwargs):
        return hp.inspect(self.preflight_policy, root=self.root, command_runner=self.runner,
                          architecture="x86_64", **kwargs)

    def package_policy(self):
        # These synthetic package/key values exercise mechanics, not qualification.
        key = "-----BEGIN PGP PUBLIC KEY BLOCK-----\nREPLACED-fixture\n-----END PGP PUBLIC KEY BLOCK-----\n"
        return hp.PackagePolicy(
            qualification="fixture-only-not-release-qualified",
            key=key, key_sha256=hashlib.sha256(key.encode()).hexdigest(),
            packages=(("containerd.io", "1.7.22-1"), ("docker-ce", "5:27.1.1-1~ubuntu.24.04~noble"),
                      ("docker-ce-cli", "5:27.1.1-1~ubuntu.24.04~noble"),
                      ("docker-buildx-plugin", "0.16.2-1~ubuntu.24.04~noble"),
                      ("docker-compose-plugin", "2.29.2-1~ubuntu.24.04~noble")),
            engine_version="27.1.1", compose_version="2.29.2", apt_sources=(),
        )

    def plan(self):
        return hp.propose(self.inspect(), self.package_policy(), root=self.root)

    def test_no_approval_means_zero_mutation(self):
        plan = self.plan()
        before = list(self.root.rglob("*"))
        with self.assertRaisesRegex(hp.PackageError, "approval"):
            hp.execute(plan, self.preflight_policy, approval=None, root=self.root,
                       command_runner=self.runner, architecture="x86_64")
        self.assertEqual(before, list(self.root.rglob("*")))
        self.assertFalse(any(call[0] == "apt-get" for call in self.runner.calls))
        with self.assertRaisesRegex(hp.PackageError, "approval"):
            hp.execute(plan, self.preflight_policy, approval="another-operation", root=self.root,
                       command_runner=self.runner, architecture="x86_64")

    def test_invalid_policy_or_platform_refused_before_mutation(self):
        policy = self.package_policy()
        for changes in (
            {"qualification": ""}, {"key_sha256": "0" * 64}, {"key": "not-a-key"},
            {"engine_version": "latest"}, {"compose_version": "2.29"},
            {"packages": policy.packages[:-1]},
            {"packages": policy.packages + (("docker-ce", "latest"),)},
            {"packages": (("docker-ce", "-unsafe"),) + policy.packages[1:]},
            {"apt_sources": (("/etc/other", "0" * 64),)},
        ):
            with self.subTest(changes=tuple(changes)):
                with self.assertRaises(hp.PackageError):
                    replace(policy, **changes)
        observed = self.inspect()
        for facts in (replace(observed.preflight.facts, architecture="aarch64"),
                      replace(observed.preflight.facts, os_version_id="22.04")):
            invalid = replace(observed, preflight=replace(observed.preflight, facts=facts))
            with self.assertRaisesRegex(hp.PackageError, "platform"):
                hp.propose(invalid, policy, root=self.root)
        with self.assertRaisesRegex(hp.PackageError, "source"):
            hp.propose(observed, replace(policy, apt_sources=(("/etc/apt/sources.list", "0" * 64),)),
                       root=self.root)
        self.assertFalse((self.root / "etc/apt").exists())

    def test_exact_approved_acquisition_and_strict_post_readback(self):
        plan = self.plan()
        self.runner.install_packages = dict(plan.policy.packages)
        self.assertEqual(("apt-get", "-o", "APT::Update::Error-Mode=any", "update"), plan.commands[0])
        self.assertEqual(("apt-get", "--yes", "--no-remove", "--no-upgrade", "--no-install-recommends",
                          "install", *(f"{n}={v}" for n, v in plan.policy.packages)), plan.commands[1])
        result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                            command_runner=self.runner, architecture="x86_64")
        self.assertEqual("ready", result.status)
        self.assertEqual("pass", result.inspection.preflight.result)
        self.assertEqual("27.1.1", result.inspection.preflight.facts.docker_engine_version)
        self.assertEqual("2.29.2", result.inspection.preflight.facts.compose_version)
        self.assertEqual(hp.SOURCE, (self.root / hp.SOURCE_PATH.lstrip("/")).read_text())
        self.assertEqual(plan.policy.key, (self.root / hp.KEY_PATH.lstrip("/")).read_text())
        self.assertEqual(0o644, (self.root / hp.KEY_PATH.lstrip("/")).stat().st_mode & 0o777)
        apt_calls = [c for c in self.runner.calls if c[0] == "apt-get"]
        self.assertEqual([plan.commands[0], ("apt-get", "--simulate", *plan.commands[1][1:]),
                          plan.commands[1]], apt_calls)
        self.assertEqual("dpkg-query", self.runner.calls[-1][0])

    def test_existing_foreign_broken_and_residual_runtime_never_acquired(self):
        self.runner.packages = {"base-files": "13ubuntu10"}
        self.assertEqual("absent", self.inspect().state)
        self.runner.runtime = True
        self.runner.packages["docker.io"] = "27.1.1-0ubuntu1"
        observed = self.inspect()
        self.assertEqual("existing", observed.state)
        with self.assertRaisesRegex(hp.PackageError, "runtime"):
            hp.propose(observed, self.package_policy(), root=self.root)
        self.runner.runtime = False
        for name in ("docker.io", "docker-ce", "containerd", "runc", "podman-docker"):
            self.runner.packages = {name: "1.0-1"}
            with self.subTest(name=name):
                self.assertEqual("refuse", self.inspect().state)
        self.runner.packages = {}
        for logical in ("var/lib/docker", "var/lib/containerd", "etc/docker", "var/snap/docker",
                        "run/docker.sock", "snap/docker"):
            target = self.root / logical
            target.mkdir(parents=True)
            with self.subTest(path=logical):
                self.assertEqual("refuse", self.inspect().state)
            target.rmdir()
        self.assertFalse(any(call[0] == "apt-get" for call in self.runner.calls))

    def test_failed_update_is_uncertain_redacted_and_reinspected_not_retried(self):
        plan = self.plan()
        self.runner.install_packages = dict(plan.policy.packages)
        for failure in (subprocess.CompletedProcess((), 100, "REPLACED-private", "REPLACED-private"),
                        subprocess.TimeoutExpired("REPLACED-private", 1),
                        OSError("REPLACED-private"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                self.runner.calls.clear()
                self.runner.packages.clear()
                self.runner.runtime = False
                self.runner.overrides[plan.commands[0]] = failure
                result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                                    command_runner=self.runner, architecture="x86_64")
                self.assertEqual("uncertain", result.status)
                self.assertEqual("absent", result.inspection.state)
                self.assertNotIn("REPLACED-private", repr(result))
                self.assertEqual([plan.commands[0]], [c for c in self.runner.calls if c[0] == "apt-get"])
                self.assertEqual("dpkg-query", self.runner.calls[-1][0])

    def test_changed_observation_or_operation_invalidates_approval_before_writes(self):
        plan = self.plan()
        self.runner.packages = {"base-files": "13ubuntu10"}
        with self.assertRaisesRegex(hp.PackageError, "changed"):
            hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                       command_runner=self.runner, architecture="x86_64")
        self.runner.packages = {}
        altered = replace(plan, commands=(("apt-get", "update"), ("apt-get", "remove", "docker-ce")))
        with self.assertRaisesRegex(hp.PackageError, "changed"):
            hp.execute(altered, self.preflight_policy, approval=altered.operation_id, root=self.root,
                       command_runner=self.runner, architecture="x86_64")
        with self.assertRaisesRegex(hp.PackageError, "root"):
            hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root / "other",
                       command_runner=self.runner, architecture="x86_64")
        with self.assertRaisesRegex(hp.PackageError, "fixture"):
            hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root)
        self.assertFalse((self.root / "etc/apt").exists())
        self.assertFalse(any(c[0] == "apt-get" for c in self.runner.calls))

    def test_simulation_must_equal_reviewed_new_package_closure(self):
        plan = self.plan()
        expected = "".join(f"Inst {n} ({v} Docker:stable [amd64])\n" for n, v in plan.policy.packages)
        simulation = ("apt-get", "--simulate", *plan.commands[1][1:])
        for output in (expected + "Remv base-files [1.0]\n",
                       expected + "Inst surprise (1.0 Ubuntu:noble [amd64])\n",
                       expected.replace("Inst docker-ce (", "Inst docker-ce [26.0.0] ("),
                       expected.replace("27.1.1", "27.1.2"), "", "Inst malformed\n"):
            with self.subTest(output=output[:30]):
                self.runner.calls.clear()
                self.runner.packages = {}
                self.runner.runtime = False
                self.runner.overrides[simulation] = subprocess.CompletedProcess((), 0, output, "")
                result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                                    command_runner=self.runner, architecture="x86_64")
                self.assertEqual("uncertain", result.status)
                self.assertNotIn(plan.commands[1], self.runner.calls)
                self.assertEqual("dpkg-query", self.runner.calls[-1][0])

    def test_package_process_boundary_is_bounded_noninteractive_no_workload_restarts(self):
        with mock.patch("bootstrap.host_packages.subprocess.run", return_value=
                        subprocess.CompletedProcess((), 0, "", "")) as run:
            hp.PackageCommandRunner().run(("apt-get", "update"))
        args, options = run.call_args
        self.assertEqual(("apt-get", "update"), args[0])
        self.assertEqual(300, options["timeout"])
        self.assertFalse(options["shell"])
        self.assertEqual(subprocess.DEVNULL, options["stdin"])
        self.assertEqual({"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent",
                          "LC_ALL": "C", "LANG": "C", "DEBIAN_FRONTEND": "noninteractive",
                          "NEEDRESTART_MODE": "l"}, options["env"])
        plan = self.plan()
        self.assertEqual(((hp.KEY_PATH, plan.policy.key), (hp.SOURCE_PATH, hp.SOURCE)), plan.file_writes)
        self.assertEqual(("apt-get", "-o", "APT::Update::Error-Mode=any", "update"), plan.commands[0])

    def test_reviewed_dependency_cannot_upgrade_an_existing_package(self):
        self.runner.packages = {"iptables": "1.8.10-1"}
        policy = replace(self.package_policy(), packages=self.package_policy().packages + (("iptables", "1.8.10-2"),))
        with self.assertRaisesRegex(hp.PackageError, "existing package"):
            hp.propose(self.inspect(), policy, root=self.root)
        self.assertFalse((self.root / "etc/apt").exists())

    def test_untrustworthy_final_readback_is_uncertain_not_exception_details(self):
        plan = self.plan()
        self.runner.install_packages = dict(plan.policy.packages)
        query = next(c for c in self.runner.calls if c[0] == "dpkg-query")
        def break_readback():
            self.runner.overrides[query] = ValueError("REPLACED-private")
        self.runner.after_install = break_readback
        result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                            command_runner=self.runner, architecture="x86_64")
        self.assertEqual("uncertain", result.status)
        self.assertIsNone(result.inspection)
        self.assertNotIn("REPLACED-private", repr(result))

    def test_dpkg_uses_package_name_not_binary_multiarch_alias(self):
        self.inspect()
        query = next(c for c in self.runner.calls if c[0] == "dpkg-query")
        self.assertEqual("-f=${Package}\t${db:Status-Abbrev}\t${Version}\\n", query[2])

    def test_post_readback_mismatch_or_strict_preflight_refusal_never_reports_ready(self):
        plan = self.plan()
        self.runner.install_packages = dict(plan.policy.packages)
        def wrong_package():
            self.runner.packages["docker-ce"] = "5:27.1.2-1~ubuntu.24.04~noble"
        def wrong_engine():
            self.runner.overrides[("docker", "--host", "unix:///var/run/docker.sock", "version", "--format", "{{json .}}")]= subprocess.CompletedProcess(
                (), 0, '{"Client":{"Version":"27.1.2"},"Server":{"Version":"27.1.2"}}', "")
        def wrong_compose():
            self.runner.overrides[("docker", "--host", "unix:///var/run/docker.sock", "compose", "version", "--format", "json")]= subprocess.CompletedProcess(
                (), 0, '{"version":"v2.29.3"}', "")
        def daemon_absent():
            self.runner.runtime = False
        def dns_refuses():
            self.runner.overrides[("getent", "ahosts", "fixture.example")] = subprocess.CompletedProcess((), 2, "", "")
        for hook in (wrong_package, wrong_engine, wrong_compose, daemon_absent, dns_refuses):
            with self.subTest(hook=hook.__name__):
                self.runner.packages = {}
                self.runner.runtime = False
                self.runner.overrides.clear()
                self.runner.after_install = hook
                result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                                    command_runner=self.runner, architecture="x86_64")
                self.assertEqual("refuse", result.status)

    def test_partial_install_failure_preserves_state_and_retry_reinspects(self):
        plan = self.plan()
        self.runner.install_packages = dict(plan.policy.packages)
        def interrupted_install():
            self.runner.runtime = False
            self.runner.packages = {"containerd.io": "1.7.22-1"}
            raise subprocess.TimeoutExpired("REPLACED-private", 1)
        self.runner.after_install = interrupted_install
        result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                            command_runner=self.runner, architecture="x86_64")
        self.assertEqual("uncertain", result.status)
        self.assertEqual("refuse", result.inspection.state)
        self.assertEqual({"containerd.io": "1.7.22-1"}, self.runner.packages)
        self.runner.calls.clear()
        with self.assertRaisesRegex(hp.PackageError, "runtime"):
            hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                       command_runner=self.runner, architecture="x86_64")
        self.assertFalse(any(c[0] == "apt-get" for c in self.runner.calls))

    def test_source_collisions_and_links_refuse_before_package_mutation(self):
        policy = self.package_policy()
        source = self.root / hp.SOURCE_PATH.lstrip("/")
        source.parent.mkdir(parents=True)
        source.write_text("REPLACED-other-source")
        with self.assertRaisesRegex(hp.PackageError, "source"):
            hp.propose(self.inspect(), policy, root=self.root)
        self.assertEqual("REPLACED-other-source", source.read_text())
        source.unlink()
        source.symlink_to(self.root / "etc/os-release")
        with self.assertRaisesRegex(hp.PackageError, "source"):
            hp.propose(self.inspect(), policy, root=self.root)
        self.assertFalse(any(c[0] == "apt-get" for c in self.runner.calls))

    def test_incomplete_or_malformed_package_database_is_not_clean_absence(self):
        self.inspect()
        query = next(c for c in self.runner.calls if c[0] == "dpkg-query")
        for value in (subprocess.CompletedProcess((), 1, "", "REPLACED-private"),
                      subprocess.CompletedProcess((), 0, "broken", ""),
                      subprocess.CompletedProcess((), 0, "docker-ce\trc \t1.0\n", ""),
                      subprocess.CompletedProcess((), 0, "base-files\tiU \t1.0\n", ""),
                      subprocess.CompletedProcess((), 0, "base-files\tii \t1.0\nbase-files\tii \t1.0\n", "")):
            with self.subTest(output=value.stdout):
                self.runner.overrides[query] = value
                self.assertEqual("refuse", self.inspect().state)

    def test_volatile_free_space_does_not_invalidate_unchanged_package_operation(self):
        plan = self.plan()
        self.runner.install_packages = dict(plan.policy.packages)
        self.runner.overrides[("df", "-B1", "--output=avail", "--", "/")] = subprocess.CompletedProcess(
            (), 0, "Avail\n888888888\n", "")
        result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                            command_runner=self.runner, architecture="x86_64")
        self.assertEqual("ready", result.status)
        self.assertEqual(888888888, result.inspection.preflight.facts.storage_paths[0].free_bytes)

    def test_refused_package_readback_cannot_report_ready_despite_healthy_daemon(self):
        plan = self.plan()
        self.runner.install_packages = dict(plan.policy.packages)
        query = next(c for c in self.runner.calls if c[0] == "dpkg-query")
        def incomplete_database():
            rows = "".join(f"{n}\tii \t{v}\n" for n, v in plan.policy.packages)
            self.runner.overrides[query] = subprocess.CompletedProcess((), 0, rows + "base-files\tiU \t1.0\n", "")
        self.runner.after_install = incomplete_database
        result = hp.execute(plan, self.preflight_policy, approval=plan.operation_id, root=self.root,
                            command_runner=self.runner, architecture="x86_64")
        self.assertEqual("refuse", result.inspection.state)
        self.assertEqual("refuse", result.status)

    def test_initial_inspection_errors_are_redacted_before_mutation(self):
        with mock.patch("bootstrap.host_packages.pf.run_preflight", side_effect=OSError("REPLACED-private")):
            with self.assertRaisesRegex(hp.PackageError, "inspection unavailable") as raised:
                self.inspect()
        self.assertNotIn("REPLACED-private", str(raised.exception))
        self.assertFalse((self.root / "etc/apt").exists())

    def test_absent_docker_is_installable_not_passed_preflight(self):
        observed = self.inspect()
        self.assertEqual("absent", observed.state)
        self.assertEqual("refuse", observed.preflight.result)
        self.assertFalse(any(call[0] == "apt-get" for call in self.runner.calls))
        self.assertFalse((self.root / "etc/apt").exists())
