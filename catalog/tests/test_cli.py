from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from catalog.tests import test_publication as publication_tests
from catalog.tests import test_publication_git as publication_git_tests

HOST_ID = publication_tests.HOST_ID
ROOT = Path(__file__).resolve().parents[2]
REFUSAL = "catalog command refused\n"


class CatalogCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()
        self.known_hosts = self.fixture.root / "known-hosts.json"
        self.known_hosts.write_text(
            json.dumps({"schema_version": 1, "hosts": {HOST_ID: ["custom-app"]}}, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _request_arguments(self, command: str, request=None) -> list[str]:
        request = self.fixture._request() if request is None else request
        arguments = [
            sys.executable, "-m", "catalog", command,
            "--repo", str(request.repository_root),
            "--catalog", str(request.catalog_path),
            "--known-hosts", str(self.known_hosts),
            "--host", request.observing_host,
            "--project", request.project_name,
            "--private-root", str(request.transaction_root),
            "--source", str(request.source_directory),
            "--allowlist", str(request.allowlist),
            "--service-id", request.service_id,
            "--catalog-source-root", str(request.catalog_source_root),
        ]
        if request.catalog_ref is not None:
            arguments.extend([
                "--catalog-id", request.catalog_ref.id,
                "--catalog-version", request.catalog_ref.version,
                "--catalog-digest", request.catalog_ref.digest,
            ])
        return arguments

    def _status_arguments(self, request=None) -> list[str]:
        request = self.fixture._request() if request is None else request
        return [
            sys.executable, "-m", "catalog", "status",
            "--repo", str(request.repository_root),
            "--catalog", str(request.catalog_path),
            "--known-hosts", str(self.known_hosts),
            "--host", HOST_ID,
        ]

    def _run(self, arguments: list[str], **environment: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(environment)
        return subprocess.run(
            arguments, cwd=ROOT, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env,
        )

    def assert_refused(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, REFUSAL)

    def test_custom_prepare_publish_and_status_exact_contract(self) -> None:
        before = self.fixture._git("rev-parse", "HEAD").strip()
        prepared = self._run(self._request_arguments("prepare"))
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        prepared_document = json.loads(prepared.stdout)
        self.assertEqual(prepared_document["project"], "custom-app")
        self.assertEqual(prepared_document["result"], "prepared")
        self.assertEqual(
            prepared.stdout,
            json.dumps(prepared_document, sort_keys=True, separators=(",", ":")) + "\n",
        )
        self.assertEqual(prepared.stderr, "")
        self.assertEqual(self.fixture._git("rev-parse", "HEAD").strip(), before)
        self.assertEqual(list(self.fixture.transactions.iterdir()), [])

        published = self._run(self._request_arguments("publish"))
        self.assertEqual(published.returncode, 0, published.stderr)
        published_document = json.loads(published.stdout)
        self.assertEqual(published_document["result"], "published")
        self.assertEqual(published_document["state"], "custom")
        self.assertEqual(
            published.stdout,
            json.dumps(published_document, sort_keys=True, separators=(",", ":")) + "\n",
        )
        self.assertEqual(published.stderr, "")

        status = self._run(self._status_arguments())
        self.assertEqual(status.returncode, 0, status.stderr)
        status_document = json.loads(status.stdout)
        self.assertEqual(status_document["result"], "clean")
        self.assertEqual(status_document["projects"][0]["state"], "custom")

    def test_exact_managed_tuple_and_existing_customization_are_qualified(self) -> None:
        helper = publication_git_tests.PublicationGitTests()
        helper.fixture = self.fixture
        request = helper._managed_request()
        self.known_hosts.write_text(json.dumps({
            "schema_version": 1, "hosts": {HOST_ID: ["render-project"]},
        }, sort_keys=True) + "\n")

        managed = self._run(self._request_arguments("publish", request))
        self.assertEqual(managed.returncode, 0, managed.stderr)
        self.assertEqual(json.loads(managed.stdout)["state"], "managed")
        managed_status = self._run(self._status_arguments(request))
        self.assertEqual(managed_status.returncode, 0, managed_status.stderr)
        self.assertEqual(json.loads(managed_status.stdout)["projects"][0]["state"], "managed")

        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"reviewed"}\n')
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        metadata_path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text())
        definitions = [
            (path.name, False, path.read_bytes())
            for path in sorted(self.fixture.source.iterdir())
            if path.is_file() and path.name != "project.metadata.json"
        ]
        metadata["desired_configuration_sha256"] = publication_git_tests.canonical_project_digest(definitions)
        metadata_path.write_text(json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n")
        metadata_path.chmod(0o640)

        modified = self._run(self._request_arguments("publish", request))
        self.assertEqual(modified.returncode, 0, modified.stderr)
        self.assertEqual(json.loads(modified.stdout)["state"], "modified")
        modified_status = self._run(self._status_arguments(request))
        self.assertEqual(modified_status.returncode, 1, modified_status.stderr)
        self.assertEqual(json.loads(modified_status.stdout)["projects"][0]["state"], "modified")

        metadata = json.loads(metadata_path.read_text())
        metadata["catalog"] = None
        metadata_path.write_text(json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n")
        metadata_path.chmod(0o640)
        helper._refresh_source_desired()
        custom = replace(request, catalog_ref=None)
        self.assert_refused(self._run(self._request_arguments("publish", custom)))
        catalog_source = "catalog:" + ":".join((
            request.catalog_ref.id, request.catalog_ref.version, request.catalog_ref.digest,
        ))
        evidence = helper._adoption_evidence(custom, catalog_source, "custom")
        adopted_arguments = self._request_arguments("publish", custom) + [
            "--action", "adopt", "--adopt-source", "custom",
            "--diff-evidence", str(evidence.path), "--diff-sha256", evidence.sha256,
        ]
        adopted = self._run(adopted_arguments)
        self.assertEqual(adopted.returncode, 0, adopted.stderr)
        self.assertEqual(json.loads(adopted.stdout)["state"], "custom")

    def test_status_pending_dirty_and_host_mismatch_use_canonical_exit_codes(self) -> None:
        import shutil

        destination = self.fixture.repo / "projects" / "custom-app"
        shutil.copytree(self.fixture.source, destination)
        pending = self._run(self._status_arguments())
        self.assertEqual(pending.returncode, 1, pending.stderr)
        self.assertEqual(json.loads(pending.stdout)["projects"][0]["state"], "pending")
        shutil.rmtree(destination)

        published = self._run(self._request_arguments("publish"))
        self.assertEqual(published.returncode, 0, published.stderr)
        compose_path = destination / "compose.yaml"
        compose_path.chmod(0o640)
        compose_path.write_text("services: {}\n")
        dirty = self._run(self._status_arguments())
        self.assertEqual(dirty.returncode, 1, dirty.stderr)
        self.assertEqual(json.loads(dirty.stdout)["projects"][0]["state"], "dirty")
        destination.chmod(0o700)
        compose_path.chmod(0o600)
        self.fixture._git("checkout", "--", "projects/custom-app/compose.yaml")

        other_host = "host_" + "b" * 32
        self.known_hosts.write_text(json.dumps({
            "schema_version": 1,
            "hosts": {HOST_ID: ["custom-app"], other_host: []},
        }, sort_keys=True) + "\n")
        mismatch_arguments = self._status_arguments()
        mismatch_arguments[mismatch_arguments.index("--host") + 1] = other_host
        mismatch = self._run(mismatch_arguments)
        self.assertEqual(mismatch.returncode, 2)
        self.assertEqual(json.loads(mismatch.stdout)["result"], "invalid")
        self.assertEqual(mismatch.stderr, "ownership status invalid\n")

    def test_empty_production_catalog_refuses_a_complete_managed_reference(self) -> None:
        arguments = self._request_arguments("prepare") + [
            "--catalog-id", "example-app", "--catalog-version", "1",
            "--catalog-digest", "a" * 64,
        ]
        self.assert_refused(self._run(arguments))

    def test_every_partial_catalog_tuple_is_refused(self) -> None:
        tuple_options = (
            ("--catalog-id", "example-app"),
            ("--catalog-version", "1"),
            ("--catalog-digest", "a" * 64),
        )
        base = self._request_arguments("prepare")
        for count in (1, 2):
            for selection in itertools.combinations(tuple_options, count):
                with self.subTest(selection=selection):
                    result = self._run(base + [item for pair in selection for item in pair])
                    self.assert_refused(result)

    def test_closed_parser_rejects_missing_duplicate_malformed_and_injected_arguments(self) -> None:
        valid = self._request_arguments("prepare")
        cases = {
            "missing required": valid[:-2],
            "unknown option": valid + ["--unknown", "value"],
            "duplicate option": valid + ["--project", "custom-app"],
            "missing value": valid + ["--catalog-id"],
            "empty value": valid[:-1] + [""],
            "option as value": valid[:-1] + ["--push"],
            "double dash": valid + ["--", "--push"],
            "positional extra": valid + ["positional"],
        }
        for name, arguments in cases.items():
            with self.subTest(name=name):
                self.assert_refused(self._run(arguments))

        reordered = valid[:4] + valid[6:8] + valid[4:6] + valid[8:]
        result = self._run(reordered)
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assert_refused(self._run(valid + ["--action", "reset"]))
        self.assert_refused(self._run(valid + ["--action", "adopt"]))

    def test_commands_reject_foreign_and_mutation_arguments(self) -> None:
        command_lines = {
            "prepare": self._request_arguments("prepare"),
            "publish": self._request_arguments("publish"),
            "status": self._status_arguments(),
            "recover": [
                sys.executable, "-m", "catalog", "recover",
                "--repo", str(self.fixture.repo), "--catalog", str(self.fixture._request().catalog_path),
                "--known-hosts", str(self.known_hosts), "--host", HOST_ID,
                "--project", "custom-app", "--private-root", str(self.fixture.transactions),
            ],
        }
        foreign = ("--remote", "ssh://attacker", "--deploy", "yes", "--sync", "yes",
                   "--push", "yes", "--git-arg", "--force")
        for command, arguments in command_lines.items():
            own_option = "--source" if command in {"status", "recover"} else "--host-id"
            for option, value in ((own_option, "x"), *zip(foreign[::2], foreign[1::2])):
                with self.subTest(command=command, option=option):
                    self.assert_refused(self._run(arguments + [option, value]))

    def test_hostile_input_failures_are_fixed_and_redacted(self) -> None:
        secret = "credential-private-evidence"
        hostile = self.fixture.root / secret
        hostile.write_text('{"schema_version":1,"hosts":{"bad":"' + secret + '"}}')
        cases = []
        known_hosts = self._request_arguments("prepare")
        index = known_hosts.index("--known-hosts") + 1
        known_hosts[index] = str(hostile)
        cases.append(known_hosts)
        catalog = self._request_arguments("prepare")
        index = catalog.index("--catalog") + 1
        catalog[index] = str(hostile)
        cases.append(catalog)
        source = self._request_arguments("prepare")
        index = source.index("--source") + 1
        source[index] = str(hostile)
        cases.append(source)
        for arguments in cases:
            result = self._run(arguments)
            self.assert_refused(result)
            self.assertNotIn(secret, result.stdout + result.stderr)
            self.assertNotIn(str(self.fixture.transactions), result.stdout + result.stderr)

    def test_recover_without_journal_is_fixed_and_nonmutating(self) -> None:
        sentinel = self.fixture.transactions / "sentinel"
        sentinel.write_text("preserve\n")
        arguments = [
            sys.executable, "-m", "catalog", "recover",
            "--repo", str(self.fixture.repo), "--catalog", str(self.fixture._request().catalog_path),
            "--known-hosts", str(self.known_hosts), "--host", HOST_ID,
            "--project", "custom-app", "--private-root", str(self.fixture.transactions),
        ]
        result = self._run(arguments)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout,
            '{"project":"custom-app","result":"no-journal"}\n',
        )
        self.assertEqual(sentinel.read_text(), "preserve\n")

    def test_recover_cli_converges_precommit_journal(self) -> None:
        from catalog.publication import Publication, PublicationRecoveryRequired
        request = self.fixture._request()
        plan = Publication().prepare(request)

        def stop(phase, _plan) -> None:
            if phase == "after_phase_files-published":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop).publish(plan)
        arguments = [
            sys.executable, "-m", "catalog", "recover",
            "--repo", str(request.repository_root),
            "--catalog", str(request.catalog_path),
            "--known-hosts", str(self.known_hosts),
            "--host", HOST_ID,
            "--project", request.project_name,
            "--private-root", str(request.transaction_root),
        ]
        result = self._run(arguments)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            '{"project":"custom-app","result":"recovered-precommit"}\n',
            result.stdout,
        )
        self.assertEqual("", result.stderr)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())

    def test_status_delegates_exact_arguments_to_authoritative_classifier(self) -> None:
        import catalog.__main__ as cli

        with mock.patch.object(cli.publication_module.ownership, "main", return_value=1) as delegated:
            self.assertEqual(cli.main(self._status_arguments()[3:]), 1)
        delegated.assert_called_once_with([
            "status", "--repo", str(self.fixture.repo),
            "--catalog", str(self.fixture._request().catalog_path),
            "--known-hosts", str(self.known_hosts), "--host-id", HOST_ID,
        ])

    def test_prepare_cleanup_failure_overrides_success_without_success_output(self) -> None:
        import catalog.__main__ as cli

        plan = mock.Mock()
        plan.project_name = "custom-app"
        plan.desired_configuration_sha256 = "a" * 64
        plan.cleanup.side_effect = cli.PublicationRecoveryRequired("private-session-name")
        publication = mock.Mock()
        publication.prepare.return_value = plan
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Publication", return_value=publication), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(self._request_arguments("prepare")[3:])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), REFUSAL)

    def test_prepare_keyboard_interrupt_is_redacted_and_does_not_report_success(self) -> None:
        import catalog.__main__ as cli

        publication = mock.Mock()
        publication.prepare.side_effect = KeyboardInterrupt()
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Publication", return_value=publication), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(self._request_arguments("prepare")[3:])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), REFUSAL)

    def test_prepare_system_exit_payload_is_redacted(self) -> None:
        import catalog.__main__ as cli

        publication = mock.Mock()
        publication.prepare.side_effect = SystemExit("secret-evidence")
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Publication", return_value=publication), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(self._request_arguments("prepare")[3:])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), REFUSAL)

    def test_publish_arbitrary_base_exception_is_redacted_and_cleans_plan(self) -> None:
        import catalog.__main__ as cli

        class FatalEvidence(BaseException):
            pass

        plan = mock.Mock()
        publication = mock.Mock()
        publication.prepare.return_value = plan
        publication.publish.side_effect = FatalEvidence("secret-evidence")
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Publication", return_value=publication), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(self._request_arguments("publish")[3:])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), REFUSAL)
        plan.cleanup.assert_called_once_with()

    def test_cleanup_system_exit_payload_overrides_prepare_success(self) -> None:
        import catalog.__main__ as cli

        plan = mock.Mock()
        plan.project_name = "custom-app"
        plan.desired_configuration_sha256 = "a" * 64
        plan.cleanup.side_effect = SystemExit("secret-evidence")
        publication = mock.Mock()
        publication.prepare.return_value = plan
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Publication", return_value=publication), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(self._request_arguments("prepare")[3:])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), REFUSAL)
        plan.cleanup.assert_called_once_with()

    def test_status_system_exit_payload_is_redacted(self) -> None:
        import catalog.__main__ as cli

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(
            cli.publication_module.ownership, "main",
            side_effect=SystemExit("secret-evidence"),
        ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(self._status_arguments()[3:])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), REFUSAL)

    def test_subprocess_system_exit_payload_is_redacted(self) -> None:
        arguments = self._request_arguments("prepare")[3:]
        script = (
            "import catalog.__main__ as c,sys;"
            "from unittest import mock;"
            "p=mock.Mock();p.prepare.side_effect=SystemExit('secret-evidence');"
            "m=mock.patch.object(c,'Publication',return_value=p);m.start();"
            "raise SystemExit(c.main(sys.argv[1:]))"
        )
        result = self._run([sys.executable, "-c", script, *arguments])
        self.assert_refused(result)
        self.assertNotIn("secret-evidence", result.stdout + result.stderr)

    def test_subprocess_publish_base_exception_payload_is_redacted(self) -> None:
        arguments = self._request_arguments("publish")[3:]
        script = (
            "import catalog.__main__ as c,sys;"
            "from unittest import mock;"
            "X=type('FatalEvidence',(BaseException,),{});"
            "plan=mock.Mock();p=mock.Mock();p.prepare.return_value=plan;"
            "p.publish.side_effect=X('secret-evidence');"
            "m=mock.patch.object(c,'Publication',return_value=p);m.start();"
            "raise SystemExit(c.main(sys.argv[1:]))"
        )
        result = self._run([sys.executable, "-c", script, *arguments])
        self.assert_refused(result)
        self.assertNotIn("secret-evidence", result.stdout + result.stderr)

    def test_subprocess_status_system_exit_payload_is_redacted(self) -> None:
        arguments = self._status_arguments()[3:]
        script = (
            "import catalog.__main__ as c,sys;"
            "from unittest import mock;"
            "m=mock.patch.object(c.publication_module.ownership,'main',"
            "side_effect=SystemExit('secret-evidence'));m.start();"
            "raise SystemExit(c.main(sys.argv[1:]))"
        )
        result = self._run([sys.executable, "-c", script, *arguments])
        self.assert_refused(result)
        self.assertNotIn("secret-evidence", result.stdout + result.stderr)

    def test_publish_failure_cleans_prepared_plan_without_duplicate_or_success_record(self) -> None:
        import catalog.__main__ as cli

        plan = mock.Mock()
        publication = mock.Mock()
        publication.prepare.return_value = plan
        publication.publish.side_effect = KeyboardInterrupt()
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Publication", return_value=publication), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(self._request_arguments("publish")[3:])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), REFUSAL)
        plan.cleanup.assert_called_once_with()

    def test_success_output_is_deterministic_across_ambient_process_state(self) -> None:
        outputs = []
        for environment in (
            {"LC_ALL": "C", "TZ": "UTC", "HOME": str(self.fixture.root / "one")},
            {"LC_ALL": "C.UTF-8", "TZ": "Pacific/Honolulu", "HOME": str(self.fixture.root / "two")},
        ):
            result = self._run(self._request_arguments("prepare"), **environment)
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs.append(result.stdout)
        self.assertEqual(outputs[0], outputs[1])
        for evidence in (str(self.fixture.transactions), str(self.fixture.source), "credential", "secret"):
            self.assertNotIn(evidence, outputs[0])


if __name__ == "__main__":
    unittest.main()
