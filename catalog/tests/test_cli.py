from __future__ import annotations

import contextlib
import errno
import io
import itertools
import json
import multiprocessing
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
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

    def _reset_fixture(self):
        from catalog.publication import Publication

        request = self.fixture._request()
        helper = publication_git_tests.PublicationGitTests()
        helper.fixture = self.fixture
        publisher = Publication()
        publisher.publish(publisher.prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n', encoding="utf-8")
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a", encoding="utf-8") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        helper._refresh_source_desired()
        publisher.publish(publisher.prepare(request))
        current = self.fixture._git("rev-parse", "HEAD").strip()
        private = self.fixture.root / "private-reset-diffs"
        private.mkdir(mode=0o700)
        return request, reviewed, current, private

    def _reset_arguments(
        self, command: str, request, reviewed: str, private: Path,
        *, evidence: Path | None = None, digest: str | None = None,
    ) -> list[str]:
        arguments = [
            sys.executable, "-m", "catalog", command,
            "--repo", str(request.repository_root),
            "--catalog", str(request.catalog_path),
            "--known-hosts", str(self.known_hosts),
            "--host", request.observing_host,
            "--project", request.project_name,
            "--private-root", str(request.transaction_root),
            "--service-id", request.service_id,
            "--catalog-source-root", str(request.catalog_source_root),
            "--private-diff-root", str(private),
            "--reset-commit", reviewed,
        ]
        if evidence is not None and digest is not None:
            arguments.extend(("--diff-evidence", str(evidence), "--diff-sha256", digest))
        return arguments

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

    def test_root_and_subcommand_help_are_closed_deterministic_and_side_effect_free(self) -> None:
        expected = {
            (): "usage: python3 -m catalog <prepare-source|prepare|publish|reset-prepare|reset|recover|status> [exact options]\n",
            ("prepare-source",): "usage: python3 -m catalog prepare-source --repo PATH --source PATH --allowlist PATH --metadata-contract PATH --project NAME --service-id ID --host ID\n",
            ("prepare",): "usage: python3 -m catalog prepare --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --source PATH --allowlist PATH --service-id ID --catalog-source-root PATH; action: [--action publish] | --action adopt --adopt-source LABEL --diff-evidence PATH --diff-sha256 SHA256; optional catalog: --catalog-id ID --catalog-version VERSION --catalog-digest SHA256\n",
            ("publish",): "usage: python3 -m catalog publish --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --source PATH --allowlist PATH --service-id ID --catalog-source-root PATH; action: [--action publish] | --action adopt --adopt-source LABEL --diff-evidence PATH --diff-sha256 SHA256; optional catalog: --catalog-id ID --catalog-version VERSION --catalog-digest SHA256\n",
            ("reset-prepare",): "usage: python3 -m catalog reset-prepare --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --service-id ID --catalog-source-root PATH --private-diff-root PATH; source: --reset-commit OID | --catalog-id ID --catalog-version VERSION --catalog-digest SHA256\n",
            ("reset",): "usage: python3 -m catalog reset --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --service-id ID --catalog-source-root PATH --private-diff-root PATH; source: --reset-commit OID | --catalog-id ID --catalog-version VERSION --catalog-digest SHA256; review: --diff-evidence PATH --diff-sha256 SHA256\n",
            ("recover",): "usage: python3 -m catalog recover --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH\n",
            ("status",): "usage: python3 -m catalog status --repo PATH --catalog PATH --known-hosts PATH --host ID\n",
        }
        marker = self.fixture.root / "must-not-be-read"
        for command, output in expected.items():
            with self.subTest(command=command):
                result = self._run([
                    sys.executable, "-m", "catalog", *command, "--help",
                ], HOME=str(marker), CATALOG_SECRET="attacker-value")
                self.assertEqual(0, result.returncode)
                self.assertEqual(output, result.stdout)
                self.assertEqual("", result.stderr)
                self.assertLessEqual(len(result.stdout.encode()), 512)
                self.assertNotIn(str(marker), result.stdout + result.stderr)
                self.assertNotIn("attacker-value", result.stdout + result.stderr)

    def test_help_option_tokens_exactly_match_every_accepted_option_set(self) -> None:
        import catalog.__main__ as cli

        accepted = {
            "prepare-source": cli._PREPARE_SOURCE,
            "prepare": cli._PREPARE | cli._ADOPT | cli._CATALOG_TUPLE,
            "publish": cli._PREPARE | cli._ADOPT | cli._CATALOG_TUPLE,
            "reset-prepare": cli._RESET_BASE | cli._RESET_GIT | cli._CATALOG_TUPLE,
            "reset": cli._RESET_BASE | cli._RESET_GIT | cli._CATALOG_TUPLE | cli._RESET_REVIEW,
            "recover": cli._RECOVER,
            "status": cli._COMMON,
        }
        for command, options in accepted.items():
            with self.subTest(command=command):
                result = self._run([sys.executable, "-m", "catalog", command, "--help"])
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(options, set(re.findall(r"--[a-z0-9-]+", result.stdout)))

    def test_documented_custom_source_authoring_executes_through_prepare(self) -> None:
        readme = (ROOT / "catalog" / "README.md").read_text(encoding="utf-8")
        match = re.search(
            r"```bash\n# catalog-custom-source-authoring\n(.*?)```",
            readme, re.DOTALL,
        )
        self.assertIsNotNone(match)
        source = self.fixture.source
        metadata = json.loads((source / "project.metadata.json").read_text(encoding="utf-8"))
        metadata["desired_configuration_sha256"] = "$DESIRED_CONFIGURATION_SHA256"
        contract = self.fixture.root / "metadata-contract.json"
        contract.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        contract.chmod(0o600)
        (source / "compose.rendered.json").unlink()
        (source / "project.metadata.json").unlink()
        self.fixture.allowlist.unlink()
        arguments = [
            sys.executable, "-m", "catalog", "prepare-source",
            "--repo", str(self.fixture.repo), "--source", str(source),
            "--allowlist", str(self.fixture.allowlist),
            "--metadata-contract", str(contract),
            "--project", "custom-app", "--service-id", publication_tests.SERVICE_ID,
            "--host", HOST_ID,
        ]
        missing = arguments.copy()
        missing[missing.index("--metadata-contract") + 1] = str(self.fixture.root / "missing.json")
        self.assert_refused(self._run(missing))
        contract.write_text("{}\n", encoding="utf-8")
        self.assert_refused(self._run(arguments))
        metadata["desired_configuration_sha256"] = "$DESIRED_CONFIGURATION_SHA256"
        contract.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

        environment = os.environ.copy()
        environment.update({
            "REPOSITORY": str(self.fixture.repo), "SOURCE": str(source),
            "ALLOWLIST": str(self.fixture.allowlist), "METADATA_CONTRACT": str(contract),
            "PROJECT": "custom-app", "SERVICE_ID": publication_tests.SERVICE_ID,
            "WILDSTONE_HOST_ID": HOST_ID,
        })
        authored = subprocess.run(
            ["bash", "-Eeuo", "pipefail", "-c", match.group(1)],
            cwd=ROOT, text=True, capture_output=True, env=environment,
        )
        self.assertEqual(0, authored.returncode, authored.stderr)
        self.assertEqual(
            ["compose.rendered.json", "compose.yaml", "project.metadata.json"],
            self.fixture.allowlist.read_text(encoding="utf-8").splitlines(),
        )
        prepared = self._run([
            *self._request_arguments("prepare"), "--action", "publish",
        ])
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        self.assertEqual("prepared", json.loads(prepared.stdout)["result"])
        (source / "compose.rendered.json").unlink()
        self.assert_refused(self._run([
            *self._request_arguments("prepare"), "--action", "publish",
        ]))

    def _authoring_case(self, name: str) -> tuple[dict[str, str], Path, Path]:
        source = self.fixture.root / f"source-{name}"
        source.mkdir(mode=0o700)
        shutil.copyfile(self.fixture.source / "compose.yaml", source / "compose.yaml")
        (source / "compose.yaml").chmod(0o640)
        metadata = json.loads(
            (self.fixture.source / "project.metadata.json").read_text(encoding="utf-8")
        )
        metadata["desired_configuration_sha256"] = "$DESIRED_CONFIGURATION_SHA256"
        contract = self.fixture.root / f"contract-{name}.json"
        contract.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        contract.chmod(0o600)
        allowlist_parent = self.fixture.root / f"allowlists-{name}"
        allowlist_parent.mkdir(mode=0o700)
        allowlist = allowlist_parent / "allowlist.txt"
        return ({
            "--repo": str(self.fixture.repo), "--source": str(source),
            "--allowlist": str(allowlist), "--metadata-contract": str(contract),
            "--project": "custom-app", "--service-id": publication_tests.SERVICE_ID,
            "--host": HOST_ID,
        }, source, allowlist)

    def _assert_complete_authored_source(self, source: Path, allowlist: Path) -> None:
        self.assertEqual(
            ["compose.rendered.json", "compose.yaml", "project.metadata.json"],
            allowlist.read_text(encoding="utf-8").splitlines(),
        )
        self.assertGreater((source / "compose.rendered.json").stat().st_size, 0)
        self.assertGreater((source / "project.metadata.json").stat().st_size, 0)
        self.assertEqual([], list(source.glob(".wildstone-prepare-source.*.tmp")))
        self.assertEqual([], list(allowlist.parent.glob(f".{allowlist.name}.*.tmp")))

    def test_prepare_source_fault_boundaries_restart_to_one_exact_complete_set(self) -> None:
        from catalog import __main__ as cli

        class ProcessDeath(BaseException):
            pass

        expected = {
            f"{artifact}_{boundary}"
            for artifact in ("rendered", "metadata", "allowlist")
            for boundary in ("temp_write", "temp_fsync", "install", "dir_fsync")
        }
        self.assertEqual(expected, set(cli.SOURCE_PREPARATION_FAULT_BOUNDARIES))
        for index, phase in enumerate(sorted(expected)):
            with self.subTest(phase=phase):
                values, source, allowlist = self._authoring_case(str(index))

                def die(boundary: str, _context: object) -> None:
                    if boundary == phase:
                        raise ProcessDeath

                with self.assertRaises(ProcessDeath):
                    cli._prepare_source(values, _fault_injector=die)
                self.assertEqual(0, cli._prepare_source(values))
                self.assertEqual(0, cli._prepare_source(values))
                self._assert_complete_authored_source(source, allowlist)

    def test_prepare_source_process_death_releases_lock_and_retry_converges(self) -> None:
        from catalog import __main__ as cli

        context = multiprocessing.get_context("fork")
        for index, phase in enumerate(cli.SOURCE_PREPARATION_FAULT_BOUNDARIES):
            with self.subTest(phase=phase):
                values, source, allowlist = self._authoring_case(f"death-{index}")

                def leader() -> None:
                    def die(boundary: str, _details: object) -> None:
                        if boundary == phase:
                            os._exit(71)

                    cli._prepare_source(values, _fault_injector=die)

                process = context.Process(target=leader)
                process.start()
                process.join(timeout=15)
                self.assertFalse(process.is_alive())
                self.assertEqual(71, process.exitcode)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(0, cli._prepare_source(values))
                self._assert_complete_authored_source(source, allowlist)

    def test_prepare_source_revalidates_source_and_allowlist_ancestry_at_every_fault_hook(self) -> None:
        from catalog import __main__ as cli

        for index, (phase, ancestry) in enumerate(itertools.product(
            cli.SOURCE_PREPARATION_FAULT_BOUNDARIES, ("source", "allowlist"),
        )):
            with self.subTest(phase=phase, ancestry=ancestry):
                values, source, allowlist = self._authoring_case(f"ancestry-{index}")
                target = source if ancestry == "source" else allowlist.parent
                held = target.with_name(target.name + ".held")
                replacement_marker = target.with_name(target.name + ".replacement-marker")

                def detach(boundary: str, _context: object) -> None:
                    if boundary != phase:
                        return
                    target.rename(held)
                    target.mkdir(mode=0o700)
                    replacement_marker.write_text("foreign\n", encoding="utf-8")

                with self.assertRaises(cli.SourcePreparationRecoveryRequired):
                    with contextlib.redirect_stdout(io.StringIO()):
                        cli._prepare_source(values, _fault_injector=detach)
                self.assertEqual("foreign\n", replacement_marker.read_text(encoding="utf-8"))
                self.assertTrue(held.is_dir())
                self.assertTrue(target.is_dir())

    def test_prepare_source_detects_move_restore_and_same_inode_namespace_mutation(self) -> None:
        from catalog import __main__ as cli

        for index, mutation in enumerate(("move-restore", "same-inode")):
            with self.subTest(mutation=mutation):
                values, source, _allowlist = self._authoring_case(f"restore-{index}")
                held = source.with_name(source.name + ".held")

                def mutate(boundary: str, _context: object) -> None:
                    if boundary != "rendered_temp_fsync":
                        return
                    if mutation == "move-restore":
                        source.rename(held)
                        held.rename(source)
                    else:
                        marker = source / ".foreign-namespace-mutation"
                        marker.write_bytes(b"foreign")
                        marker.unlink()

                with self.assertRaises(cli.SourcePreparationRecoveryRequired):
                    with contextlib.redirect_stdout(io.StringIO()):
                        cli._prepare_source(values, _fault_injector=mutate)
                self.assertTrue(source.is_dir())
                self.assertFalse(held.exists())

    def test_prepare_source_io_failure_cleans_only_owned_temps_and_retry_converges(self) -> None:
        from catalog import __main__ as cli

        for index, primitive in enumerate(("_write_all", "_fsync_file", "_fsync_directory")):
            with self.subTest(primitive=primitive):
                values, source, allowlist = self._authoring_case(f"io-{index}")
                with mock.patch.object(cli, primitive, side_effect=OSError("injected")):
                    with self.assertRaises((OSError, cli.SourcePreparationRecoveryRequired)):
                        cli._prepare_source(values)
                self.assertEqual([], list(source.glob(".wildstone-prepare-source.*.tmp")))
                self.assertEqual(0, cli._prepare_source(values))
                self._assert_complete_authored_source(source, allowlist)

    def test_prepare_source_foreign_replacement_and_same_inode_mutation_are_retained(self) -> None:
        from catalog import __main__ as cli

        for mutation in ("replace", "same-inode"):
            with self.subTest(mutation=mutation):
                values, source, _allowlist = self._authoring_case(f"foreign-{mutation}")
                evidence: dict[str, object] = {}

                def mutate(phase: str, context: object) -> None:
                    if phase != "rendered_temp_fsync":
                        return
                    details = context
                    directory_fd = details["directory_fd"]
                    name = details["temp_name"]
                    if mutation == "replace":
                        os.unlink(name, dir_fd=directory_fd)
                        descriptor = os.open(
                            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                            dir_fd=directory_fd,
                        )
                    else:
                        descriptor = os.dup(details["descriptor"])
                        os.lseek(descriptor, 0, os.SEEK_SET)
                    os.write(descriptor, b"foreign")
                    os.ftruncate(descriptor, 7)
                    os.fsync(descriptor)
                    evidence["identity"] = os.fstat(descriptor).st_ino
                    os.close(descriptor)

                with self.assertRaises(cli.SourcePreparationRecoveryRequired):
                    cli._prepare_source(values, _fault_injector=mutate)
                retained = list(source.glob(".wildstone-prepare-source.*.tmp"))
                self.assertEqual(1, len(retained))
                self.assertEqual(evidence["identity"], retained[0].stat().st_ino)
                self.assertEqual(b"foreign", retained[0].read_bytes())

    def test_prepare_source_refuses_foreign_final_entries_without_deletion(self) -> None:
        from catalog import __main__ as cli

        for kind in ("mismatch", "symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind):
                values, source, _allowlist = self._authoring_case(f"entry-{kind}")
                final = source / "compose.rendered.json"
                foreign = self.fixture.root / f"foreign-{kind}"
                foreign.write_bytes(b"foreign")
                foreign.chmod(0o600)
                if kind == "mismatch":
                    final.write_bytes(b"foreign")
                    final.chmod(0o600)
                elif kind == "symlink":
                    final.symlink_to(foreign)
                elif kind == "hardlink":
                    os.link(foreign, final)
                else:
                    os.mkfifo(final, 0o600)
                with self.assertRaises((ValueError, cli.SourcePreparationRecoveryRequired)):
                    cli._prepare_source(values)
                self.assertTrue(final.exists() or final.is_symlink())
                self.assertEqual(b"foreign", foreign.read_bytes())

    def test_prepare_source_concurrent_writers_never_mix_artifacts(self) -> None:
        from catalog import __main__ as cli

        for iteration in range(50):
            with self.subTest(iteration=iteration):
                values, source, allowlist = self._authoring_case(f"concurrent-{iteration}")
                barrier = threading.Barrier(2)

                def run() -> object:
                    barrier.wait()
                    try:
                        return cli._prepare_source(values)
                    except (ValueError, cli.SourcePreparationRecoveryRequired) as exc:
                        return exc

                with ThreadPoolExecutor(max_workers=2) as executor:
                    outcomes = list(executor.map(lambda _index: run(), range(2)))
                self.assertEqual([0, 0], outcomes)
                self._assert_complete_authored_source(source, allowlist)

    def test_prepare_source_lock_errors_fail_closed_without_artifacts(self) -> None:
        from catalog import __main__ as cli

        values, source, allowlist = self._authoring_case("lock-error")
        with mock.patch.object(cli.fcntl, "flock", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            with self.assertRaises(cli.SourcePreparationRecoveryRequired):
                cli._prepare_source(values)
        self.assertFalse((source / "compose.rendered.json").exists())
        self.assertFalse((source / "project.metadata.json").exists())
        self.assertFalse(allowlist.exists())
        self.assertEqual([], list(source.glob(".wildstone-prepare-source.*.tmp")))

    def test_prepare_source_multi_process_writers_serialize_and_converge(self) -> None:
        for iteration in range(50):
            with self.subTest(iteration=iteration):
                values, source, allowlist = self._authoring_case(f"process-{iteration}")
                arguments = [sys.executable, "-m", "catalog", "prepare-source"]
                for option, value in values.items():
                    arguments.extend((option, value))
                processes = [subprocess.Popen(
                    arguments, cwd=ROOT, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ) for _index in range(4)]
                results = [process.communicate(timeout=30) for process in processes]
                self.assertEqual([0, 0, 0, 0], [process.returncode for process in processes], results)
                self._assert_complete_authored_source(source, allowlist)

    def test_documented_publish_command_transforms_to_closed_adoption_prepare(self) -> None:
        from catalog import __main__ as cli

        readme = (ROOT / "catalog" / "README.md").read_text(encoding="utf-8")
        self.assertIn(
            "replace `--action publish` with `--action adopt`",
            " ".join(readme.split()),
        )
        documented = re.search(
            r"python3 -m catalog publish \\\n(.*?\n  --action publish)",
            readme,
            re.DOTALL,
        )
        self.assertIsNotNone(documented)
        tokens = shlex.split(
            "python3 -m catalog publish "
            + documented.group(1).replace("\\\n", " ")
        )
        self.assertEqual(tokens[:4], ["python3", "-m", "catalog", "publish"])
        option_names = tokens[4::2]
        self.assertEqual(len(option_names), len(set(option_names)))
        self.assertEqual(option_names.count("--action"), 1)

        request = self.fixture._request()
        helper = publication_git_tests.PublicationGitTests()
        helper.fixture = self.fixture
        evidence = helper._adoption_evidence(request, "custom", "custom")
        values = {
            "--repo": str(request.repository_root),
            "--catalog": str(request.catalog_path),
            "--known-hosts": str(self.known_hosts),
            "--host": request.observing_host,
            "--project": request.project_name,
            "--private-root": str(request.transaction_root),
            "--source": str(request.source_directory),
            "--allowlist": str(request.allowlist),
            "--service-id": request.service_id,
            "--catalog-source-root": str(request.catalog_source_root),
            "--action": "adopt",
        }
        adoption: list[str] = []
        for option in option_names:
            adoption.extend((option, values[option]))
        adoption.extend((
            "--adopt-source", "custom",
            "--diff-evidence", str(evidence.path),
            "--diff-sha256", evidence.sha256,
        ))
        transformed_names = adoption[::2]
        self.assertEqual(len(transformed_names), len(set(transformed_names)))
        self.assertEqual(transformed_names.count("--action"), 1)

        publication_plan = mock.Mock(
            desired_configuration_sha256="a" * 64,
            project_name=request.project_name,
        )
        action_plan = mock.Mock(publication=publication_plan)
        with mock.patch.object(cli, "Publication") as publication_type:
            publication_type.return_value.prepare_action.return_value = action_plan
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                result = cli.main(["prepare", *adoption])
            self.assertEqual(result, 0, stderr.getvalue())
            self.assertEqual(json.loads(stdout.getvalue())["result"], "prepared")
            publication_type.return_value.prepare_action.assert_called_once()
            action_plan.cleanup.assert_called_once_with()

            publication_type.return_value.prepare_action.reset_mock()
            for malformed in (
                [item for index, item in enumerate(adoption) if index not in {
                    adoption.index("--action"), adoption.index("--action") + 1,
                }],
                [*adoption, "--action", "adopt"],
            ):
                with self.subTest(malformed=malformed[-2:]):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        result = cli.main(["prepare", *malformed])
                    self.assertEqual(result, 2)
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertEqual(stderr.getvalue(), REFUSAL)
                    publication_type.return_value.prepare_action.assert_not_called()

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

    def test_deliberate_reset_cli_requires_reviewed_private_diff_and_resets_exact_commit(self) -> None:
        request, reviewed, current, private = self._reset_fixture()
        sentinel = self.fixture.application_data / "sentinel"
        before_data = sentinel.read_bytes()

        prepared = self._run(self._reset_arguments("reset-prepare", request, reviewed, private))
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        preview = json.loads(prepared.stdout)
        self.assertEqual("reset-prepared", preview["result"])
        self.assertEqual(request.project_name, preview["project"])
        evidence = Path(preview["diff_evidence"])
        self.assertEqual(private, evidence.parent)
        self.assertTrue(evidence.is_file())
        self.assertEqual(0o600, evidence.stat().st_mode & 0o777)
        self.assertEqual(64, len(preview["diff_sha256"]))
        self.assertEqual(current, self.fixture._git("rev-parse", "HEAD").strip())

        reset = self._run(self._reset_arguments(
            "reset", request, reviewed, private,
            evidence=evidence, digest=preview["diff_sha256"],
        ))
        self.assertEqual(0, reset.returncode, reset.stderr)
        result = json.loads(reset.stdout)
        self.assertEqual("reset", result["result"])
        self.assertEqual(current, result["parent"])
        self.assertEqual(
            self.fixture._git("show", "-s", "--format=%T", reviewed).strip(),
            self.fixture._git("show", "-s", "--format=%T", "HEAD").strip(),
        )
        self.assertFalse((request.repository_root / "projects/custom-app/settings.json").exists())
        self.assertEqual(before_data, sentinel.read_bytes())

    def test_deliberate_reset_cli_refuses_missing_wrong_and_hostile_evidence_before_git_mutation(self) -> None:
        request, reviewed, current, private = self._reset_fixture()
        missing = self._reset_arguments("reset", request, reviewed, private)
        self.assert_refused(self._run(missing))
        self.assertEqual(current, self.fixture._git("rev-parse", "HEAD").strip())

        prepared = self._run(self._reset_arguments("reset-prepare", request, reviewed, private))
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        preview = json.loads(prepared.stdout)
        evidence = Path(preview["diff_evidence"])
        wrong = self._reset_arguments(
            "reset", request, reviewed, private,
            evidence=evidence, digest="0" * 64,
        )
        self.assert_refused(self._run(wrong))
        self.assertEqual(current, self.fixture._git("rev-parse", "HEAD").strip())

        hostile = self.fixture.root / "credential-reset-evidence"
        hostile.symlink_to(evidence)
        hostile_args = self._reset_arguments(
            "reset", request, reviewed, private,
            evidence=hostile, digest=preview["diff_sha256"],
        )
        refused = self._run(hostile_args)
        self.assert_refused(refused)
        self.assertNotIn("credential-reset-evidence", refused.stdout + refused.stderr)
        self.assertEqual(current, self.fixture._git("rev-parse", "HEAD").strip())

        app_root_args = self._reset_arguments(
            "reset-prepare", request, reviewed, self.fixture.application_data,
        )
        self.assert_refused(self._run(app_root_args))
        self.assertEqual(current, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual("unchanged\n", (self.fixture.application_data / "sentinel").read_text())

    def test_deliberate_reset_lost_response_recovers_postcommit_without_replaying_reset(self) -> None:
        import catalog.__main__ as cli
        from catalog.publication import Publication

        request, reviewed, current, private = self._reset_fixture()
        prepared = self._run(self._reset_arguments("reset-prepare", request, reviewed, private))
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        preview = json.loads(prepared.stdout)
        arguments = self._reset_arguments(
            "reset", request, reviewed, private,
            evidence=Path(preview["diff_evidence"]), digest=preview["diff_sha256"],
        )[3:]

        def stop(phase, _plan) -> None:
            if phase == "before_phase_commit-verified":
                raise KeyboardInterrupt()

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "Publication", return_value=Publication(_fault_injector=stop)), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(arguments)
        self.assertEqual(2, code)
        self.assertEqual("", stdout.getvalue())
        self.assertEqual(REFUSAL, stderr.getvalue())
        committed = self.fixture._git("rev-parse", "HEAD").strip()
        self.assertNotEqual(current, committed)

        recovered = self._run([
            sys.executable, "-m", "catalog", "recover",
            "--repo", str(request.repository_root), "--catalog", str(request.catalog_path),
            "--known-hosts", str(self.known_hosts), "--host", request.observing_host,
            "--project", request.project_name, "--private-root", str(request.transaction_root),
        ])
        self.assertEqual(0, recovered.returncode, recovered.stderr)
        self.assertEqual("recovered-postcommit", json.loads(recovered.stdout)["result"])
        self.assertEqual(committed, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual(
            self.fixture._git("show", "-s", "--format=%T", reviewed).strip(),
            self.fixture._git("show", "-s", "--format=%T", "HEAD").strip(),
        )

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
