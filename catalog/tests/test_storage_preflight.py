"""Isolated read-only storage qualification; no Docker or mount mutation."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

from catalog.render import RenderBindings
from catalog.schema import InstallationBindingPolicy, InstallationPolicy


class StoragePreflightTests(unittest.TestCase):
    def setUp(self):
        # Ordinary scratch siblings may change directory contents concurrently.
        self.temporary = tempfile.TemporaryDirectory(prefix="storage-preflight-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "state"
        self.path.mkdir(mode=0o750)
        self.policy = InstallationPolicy((InstallationBindingPolicy(
            "state", "/state", "application-owned", False, "create-leaf",
            os.getuid(), os.getgid(), "0750", False, None, (), 0),))
        self.selections = RenderBindings("svc_" + "0" * 32, "host_" + "0" * 32,
                                        (("state", str(self.path)),), "UTC")
        # Every test/refusal runs under external mutator/network tripwires.
        from unittest.mock import patch
        self.tripwires = []
        for name in ("subprocess.Popen", "socket.socket", "socket.create_connection",
                     "catalog.publication.Publication.publish"):
            guard = patch(name, side_effect=AssertionError("forbidden external operation"))
            spy = guard.start()
            self.addCleanup(guard.stop)
            self.tripwires.append(spy)

    def tearDown(self):
        for spy in self.tripwires:
            spy.assert_not_called()

    def test_module_has_no_filesystem_or_application_mutator_dependency(self):
        import ast
        from catalog import storage_preflight as storage
        tree = ast.parse(Path(storage.__file__).read_bytes())
        allowed_os = {"open", "close", "dup", "fstat", "fstatvfs", "read", "lseek",
                      "getpid", "major", "minor"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
                    self.assertIn(node.func.attr, allowed_os)
        self.assertEqual({node.module for node in tree.body if isinstance(node, ast.ImportFrom)},
                         {"__future__", "dataclasses", "catalog.render", "catalog.schema"})

    def test_namespace_activity_keeps_directory_identity_and_revalidation(self):
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        # Real writes at each existing observation boundary; no forged stat data.
        for parent in (self.root, self.path):
            for phase in ("captured", "semantic", "reverse", "final"):
                with self.subTest(parent=parent.name, phase=phase):
                    before = parent.stat()
                    def activity(name):
                        if name == phase:
                            marker = parent / "ordinary-app-file"
                            marker.write_bytes(b"ordinary application data")
                            marker.unlink()
                    with patch.object(storage, "_phase", side_effect=activity):
                        snapshot = storage.inspect(self.policy, self.selections)
                        storage.revalidate(snapshot, self.policy, self.selections)
                    self.assertNotEqual(before.st_ctime_ns, parent.stat().st_ctime_ns)
                    # Ephemeral directory evidence has exactly the public stable fields.
                    for identity in snapshot.paths[0][2][1]:
                        self.assertEqual(len(identity), 5)
                    storage.revalidate(snapshot, self.policy, self.selections)
        # Absent create-leaf bindings also tolerate ordinary parent siblings.
        self.path.rmdir()
        snapshot = storage.inspect(self.policy, self.selections)
        marker = self.root / "sibling"
        marker.mkdir()
        marker.rmdir()
        storage.revalidate(snapshot, self.policy, self.selections)

    def test_public_storage_chain_keeps_gid_and_legacy_five_field_shape(self):
        from catalog.install_operation import _storage_evidence, _canonical, _sha
        result = _storage_evidence(self.policy, self.selections)
        # This is the old six-field internal identity's published [:5] projection.
        expected = []
        for path in (*reversed(self.path.parents), self.path):
            info = path.stat()
            expected.append([info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid])
        self.assertEqual(result[0]["chain"], expected)
        self.assertTrue(all(len(identity) == 5 for identity in result[0]["chain"]))
        legacy = [dict(result[0], chain=expected)]
        self.assertEqual(_canonical(result), _canonical(legacy))
        self.assertEqual(_sha(_canonical(result)), _sha(_canonical(legacy)))

    def test_owned_metadata_and_required_presence(self):
        from dataclasses import replace
        from catalog.storage_preflight import inspect, StorageRefusal
        for field, value in (("uid", (os.getuid() + 1) % 65536),
                             ("gid", (os.getgid() + 1) % 65536), ("mode", "0700")):
            policy = InstallationPolicy((replace(self.policy.bindings[0], **{field: value}),))
            with self.subTest(field=field), self.assertRaises(StorageRefusal):
                inspect(policy, self.selections)
        self.path.rmdir()
        snapshot = inspect(self.policy, self.selections)
        self.assertIsNotNone(snapshot)
        self.assertFalse(self.path.exists())
        external = replace(self.policy.bindings[0], kind="external", read_only=True,
                           create_policy="require-existing")
        with self.assertRaises(StorageRefusal):
            inspect(InstallationPolicy((external,)), self.selections)
        self.root.rmdir()
        with self.assertRaises(StorageRefusal):
            inspect(self.policy, self.selections)
        self.root.mkdir()  # fixture cleanup remains isolated

    def test_closed_complete_selections_use_production_validation(self):
        from dataclasses import replace
        from catalog.storage_preflight import inspect, StorageRefusal
        bad = ((), (("other", str(self.path)),),
               (("state", str(self.path)), ("state", str(self.path))),
               (("state", str(self.root) + "//state"),),
               (("state", str(self.root) + "/café"),))
        for sources in bad:
            with self.subTest(sources=sources), self.assertRaises(StorageRefusal):
                inspect(self.policy, replace(self.selections, binding_sources=sources))

    def mount_policy(self):
        from dataclasses import replace
        return InstallationPolicy((replace(
            self.policy.bindings[0], kind="external", read_only=True,
            create_policy="require-existing", mountpoint_required=True,
            expected_mount_source="/dev/reviewed", allowed_filesystems=("ext4",)),))

    def fake_mountinfo(self, *, target=None, source="/dev/reviewed", fs="ext4", options="rw", super_options="rw"):
        device = self.path.stat().st_dev
        return (f"123 1 {os.major(device)}:{os.minor(device)} / {target or self.path} "
                f"{options} - {fs} {source} {super_options}\n").encode("ascii")

    def test_owned_effective_read_only_refuses_existing_and_missing_leaf(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from catalog.storage_preflight import inspect, StorageRefusal
        device = self.path.stat().st_dev
        filesystem = os.statvfs(self.path)
        # Each independent source is sufficient; space and DAC remain valid.
        for missing in (False, True):
            if missing:
                self.path.rmdir()
            for mount_options, super_options, flags in (
                    ("ro", "rw", 0), ("rw", "ro", 0),
                    ("rw", "rw", os.ST_RDONLY), ("rw", "ro", os.ST_RDONLY)):
                raw = (f"123 1 {os.major(device)}:{os.minor(device)} / / {mount_options} "
                       f"- ext4 /dev/fixture {super_options}\n").encode("ascii")
                space = SimpleNamespace(f_bavail=100, f_frsize=4096,
                                        f_fsid=filesystem.f_fsid, f_flag=flags)
                with self.subTest(missing=missing, mount=mount_options,
                                  superblock=super_options, flags=flags), patch(
                        "catalog.storage_preflight._read_mountinfo", return_value=raw), patch(
                        "catalog.storage_preflight._descriptor_mount_id", return_value=123), patch(
                        "catalog.storage_preflight.os.fstatvfs", return_value=space):
                    with self.assertRaisesRegex(StorageRefusal, "storage: host filesystem not writable"):
                        inspect(self.policy, self.selections)
            self.assertEqual(self.path.exists(), not missing)

    def test_effective_access_change_refuses_revalidation(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from catalog.storage_preflight import inspect, revalidate, StorageRefusal
        real = os.statvfs(self.path)
        for source in ("mount", "superblock", "statvfs"):
            space = SimpleNamespace(f_bavail=100, f_frsize=4096, f_fsid=real.f_fsid, f_flag=0)
            raw = self.fake_mountinfo(target="/")
            with self.subTest(source=source), patch(
                    "catalog.storage_preflight._read_mountinfo", return_value=raw) as read, patch(
                    "catalog.storage_preflight._descriptor_mount_id", return_value=123), patch(
                    "catalog.storage_preflight.os.fstatvfs", return_value=space):
                snapshot = inspect(self.policy, self.selections)
                if source == "statvfs":
                    space.f_flag = os.ST_RDONLY
                else:
                    read.return_value = self.fake_mountinfo(target="/", **{
                        "options" if source == "mount" else "super_options": "ro"})
                with self.assertRaises(StorageRefusal):
                    revalidate(snapshot, self.policy, self.selections)

    def test_external_bind_accepts_host_ro_or_rw_but_binds_access_evidence(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from catalog.storage_preflight import inspect, revalidate, StorageRefusal
        real = os.statvfs(self.path)
        for mount_options, super_options, flags in (
                ("rw", "rw", 0), ("ro", "rw", os.ST_RDONLY),
                ("rw", "ro", os.ST_RDONLY), ("ro", "ro", os.ST_RDONLY),
                ("rw", "rw", os.ST_RDONLY)):
            raw = self.fake_mountinfo(options=mount_options, super_options=super_options)
            space = SimpleNamespace(f_bavail=100, f_frsize=4096, f_fsid=real.f_fsid, f_flag=flags)
            with self.subTest(mount=mount_options, superblock=super_options, flags=flags), patch(
                    "catalog.storage_preflight._read_mountinfo", return_value=raw), patch(
                    "catalog.storage_preflight._descriptor_mount_id", return_value=123), patch(
                    "catalog.storage_preflight.os.fstatvfs", return_value=space):
                snapshot = inspect(self.mount_policy(), self.selections)
                self.assertIsNone(revalidate(snapshot, self.mount_policy(), self.selections))
                space.f_flag ^= os.ST_RDONLY
                # Both observations are allowed, but an old snapshot is not current evidence.
                self.assertIsNotNone(inspect(self.mount_policy(), self.selections))
                with self.assertRaises(StorageRefusal):
                    revalidate(snapshot, self.mount_policy(), self.selections)

    def test_malformed_mount_or_superblock_access_options_refuse(self):
        from unittest.mock import patch
        from catalog.storage_preflight import inspect, StorageRefusal
        for field in ("options", "super_options"):
            for malformed in ("ro,rw", "rw,rw", "rw,,nosuid", "rw,", "nosuid", "rw,ro=1", "rw,rw=1"):
                raw = self.fake_mountinfo(**{field: malformed})
                with self.subTest(field=field, options=malformed), patch(
                        "catalog.storage_preflight._read_mountinfo", return_value=raw), patch(
                        "catalog.storage_preflight._descriptor_mount_id", return_value=123):
                    with self.assertRaisesRegex(StorageRefusal, "storage: malformed mount access"):
                        inspect(self.mount_policy(), self.selections)

    def test_exact_mount_policy_and_bind_read_only_is_not_host_ro(self):
        from unittest.mock import patch
        from catalog.storage_preflight import inspect, StorageRefusal
        policy = self.mount_policy()
        with self.assertRaises(StorageRefusal):
            inspect(policy, self.selections)  # actual ordinary directory
        for change in ({"target": "/"}, {"source": "/dev/wrong"}, {"fs": "nfs"}):
            with self.subTest(change=change), patch(
                    "catalog.storage_preflight._read_mountinfo", return_value=self.fake_mountinfo(**change)), patch(
                    "catalog.storage_preflight._descriptor_mount_id", return_value=123):
                with self.assertRaises(StorageRefusal):
                    inspect(policy, self.selections)
        with patch("catalog.storage_preflight._read_mountinfo", return_value=self.fake_mountinfo()), patch(
                "catalog.storage_preflight._descriptor_mount_id", return_value=123):
            self.assertIsNotNone(inspect(policy, self.selections))

    def test_mount_changes_refuse_stale_evidence(self):
        from unittest.mock import patch
        from catalog.storage_preflight import inspect, revalidate, StorageRefusal
        with patch("catalog.storage_preflight._read_mountinfo", return_value=self.fake_mountinfo()) as read, patch(
                "catalog.storage_preflight._descriptor_mount_id", return_value=123):
            snapshot = inspect(self.mount_policy(), self.selections)
            read.return_value = self.fake_mountinfo(options="ro")
            with self.assertRaises(StorageRefusal):
                revalidate(snapshot, self.mount_policy(), self.selections)

    def test_later_phase_mutation_matrix_including_restoration(self):
        from dataclasses import replace
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        self.assertTrue(hasattr(storage, "_phase"), "later phase validation is missing")
        required = {(phase, source) for phase in ("captured", "semantic", "reverse", "final")
                    for source in ("final", "parent", "metadata", "metadata-restored", "missing-appears",
                                   "missing-restored", "policy", "selection", "mount",
                                   "free-space", "filesystem")}
        executed = set()
        for phase, source in sorted(required):
            with self.subTest(phase=phase, source=source):
                # Independent fixtures keep real replacements/permission changes isolated.
                with tempfile.TemporaryDirectory(dir=self.root) as directory:
                    parent = Path(directory) / "parent"
                    parent.mkdir()
                    leaf = parent / "leaf"
                    absent = source.startswith("missing")
                    if not absent:
                        leaf.mkdir(mode=0o750)
                    policy = InstallationPolicy((replace(self.policy.bindings[0], minimum_free_bytes=100),))
                    selected = replace(self.selections, binding_sources=(("state", str(leaf)),))
                    mount_change = [False]
                    space_change = [False]
                    original_space = os.fstatvfs
                    def space(fd):
                        from types import SimpleNamespace
                        observed = original_space(fd)
                        return SimpleNamespace(
                            f_bavail=99 if space_change[0] and source == "free-space" else observed.f_bavail,
                            f_frsize=1 if space_change[0] and source == "free-space" else observed.f_frsize,
                            f_fsid=observed.f_fsid + (1 if space_change[0] and source == "filesystem" else 0),
                            f_flag=observed.f_flag)
                    original_read = storage._read_mountinfo
                    def mount_read(fd, budget):
                        raw = original_read(fd, budget)
                        return raw + b"999999 1 0:1 / /unrelated rw - tmpfs tmpfs rw\n" if mount_change[0] else raw
                    def mutate(observed):
                        if observed != phase:
                            return
                        if source == "final":
                            leaf.rename(parent / "old")
                            leaf.mkdir(mode=0o750)
                        elif source == "parent":
                            parent.rename(Path(directory) / "old-parent")
                            parent.mkdir()
                            leaf.mkdir(mode=0o750)
                        elif source in ("metadata", "metadata-restored"):
                            leaf.chmod(0o700)
                            if source == "metadata-restored":
                                leaf.chmod(0o750)
                        elif source == "missing-appears":
                            leaf.mkdir(mode=0o750)
                        elif source == "missing-restored":
                            leaf.mkdir(mode=0o750)
                            leaf.rmdir()
                        elif source == "policy":
                            object.__setattr__(policy, "bindings", (replace(policy.bindings[0], mode="0700"),))
                        elif source == "selection":
                            object.__setattr__(selected, "binding_sources", (("state", str(parent / "other")),))
                        elif source == "mount":
                            mount_change[0] = True
                        elif source in ("free-space", "filesystem"):
                            space_change[0] = True
                    with patch.object(storage, "_phase", side_effect=mutate), patch.object(
                            storage, "_read_mountinfo", side_effect=mount_read), patch.object(
                            storage.os, "fstatvfs", side_effect=space):
                        # Governing plan supersedes ctime-only directory history:
                        # restored permissions/absence are not attested. Persistent
                        # wrong mode and actual path/mount changes still refuse.
                        if source in ("metadata-restored", "missing-restored"):
                            self.assertIsNotNone(storage.inspect(policy, selected))
                        else:
                            with self.assertRaises(storage.StorageRefusal):
                                storage.inspect(policy, selected)
                    executed.add((phase, source))
        self.assertEqual(required, executed)

    def test_cumulative_work_and_deadline_limits(self):
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        for name, value in (("MAX_SYSCALLS", 3), ("MAX_ENTRIES", 3),
                            ("MAX_BYTES", 16), ("MAX_SECONDS", 0)):
            with self.subTest(limit=name), patch.object(storage, name, value, create=True):
                with self.assertRaises(storage.StorageRefusal):
                    storage.inspect(self.policy, self.selections)

    def test_mode_access_is_application_uid_not_current_root(self):
        from dataclasses import replace
        from catalog.storage_preflight import inspect, StorageRefusal
        self.path.chmod(0o040)
        policy = InstallationPolicy((replace(self.policy.bindings[0], mode="0040"),))
        with self.assertRaises(StorageRefusal):
            inspect(policy, self.selections)

    def test_hostile_evidence_does_not_execute_container_hooks(self):
        from catalog.storage_preflight import inspect, revalidate, StorageRefusal
        from dataclasses import replace
        class HostileTuple(tuple):
            def __eq__(self, other):
                raise AssertionError("hostile equality executed")
            def __iter__(self):
                raise AssertionError("hostile iteration executed")
        snapshot = inspect(self.policy, self.selections)
        hostile = replace(snapshot, paths=HostileTuple(snapshot.paths))
        with self.assertRaises(StorageRefusal):
            revalidate(hostile, self.policy, self.selections)

    def test_free_evidence_is_recorded_but_not_compared_as_exact_bytes(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from catalog.storage_preflight import inspect, revalidate, StorageRefusal
        real = os.statvfs(self.path)
        available = [100]
        def space(fd):
            return SimpleNamespace(f_bavail=available[0], f_frsize=1, f_fsid=real.f_fsid, f_flag=real.f_flag)
        with patch("catalog.storage_preflight.os.fstatvfs", side_effect=space):
            snapshot = inspect(self.policy, self.selections)
            self.assertEqual(snapshot.free_bytes, (("state", 100),))
            available[0] = 99
            self.assertIsNone(revalidate(snapshot, self.policy, self.selections))
            available[0] = -1
            with self.assertRaises(StorageRefusal):
                revalidate(snapshot, self.policy, self.selections)

    def test_all_component_symlinks_and_final_files_refuse(self):
        from dataclasses import replace
        from catalog.storage_preflight import inspect, StorageRefusal
        for index in range(len(self.path.parts) - 1):
            alias = self.root / "alias"
            alias.symlink_to(Path(*self.path.parts[:index + 2]), target_is_directory=True)
            selected = replace(self.selections, binding_sources=(("state", str(alias.joinpath(*self.path.parts[index + 2:]))),))
            with self.subTest(component=index), self.assertRaises(StorageRefusal):
                inspect(self.policy, selected)
            alias.unlink()
        self.path.rmdir()
        self.path.write_bytes(b"not a directory")
        with self.assertRaises(StorageRefusal):
            inspect(self.policy, self.selections)

    def test_stale_revalidation_and_policy_mismatch(self):
        from dataclasses import replace
        from catalog.storage_preflight import inspect, revalidate, StorageRefusal
        snapshot = inspect(self.policy, self.selections)
        changed = InstallationPolicy((replace(self.policy.bindings[0], minimum_free_bytes=1),))
        with self.assertRaises(StorageRefusal):
            revalidate(snapshot, changed, self.selections)
        self.path.chmod(0o700)
        with self.assertRaises(StorageRefusal):
            revalidate(snapshot, self.policy, self.selections)
        self.path.chmod(0o750)
        # Directory ctime history alone is superseded; no transient-restoration
        # attestation is promised when current identity/access match again.
        self.assertIsNone(revalidate(snapshot, self.policy, self.selections))
        self.path.rmdir()
        snapshot = inspect(self.policy, self.selections)
        self.path.mkdir(mode=0o750)
        self.path.rmdir()
        self.assertIsNone(revalidate(snapshot, self.policy, self.selections))

    def test_hostile_policy_and_selection_containers_never_execute(self):
        from dataclasses import replace
        from catalog.storage_preflight import inspect, StorageRefusal
        class Hostile(tuple):
            def __iter__(self):
                raise AssertionError("iteration executed")
            def __len__(self):
                raise AssertionError("length executed")
        class Policy(InstallationPolicy):
            def __getattribute__(self, name):
                raise AssertionError("attribute executed")
        class Selection(RenderBindings):
            def __getattribute__(self, name):
                raise AssertionError("attribute executed")
        cases = ((Policy(()), self.selections), (self.policy, Selection("", "")),
                 (InstallationPolicy(Hostile()), self.selections),
                 (self.policy, replace(self.selections, binding_sources=Hostile())),
                 (self.policy, replace(self.selections, binding_sources=(Hostile(),))),
                 (InstallationPolicy((replace(self.policy.bindings[0], allowed_filesystems=Hostile()),)), self.selections),
                 (InstallationPolicy((replace(self.policy.bindings[0], uid=True),)), self.selections))
        for policy, selected in cases:
            with self.assertRaises(StorageRefusal):
                inspect(policy, selected)

    def test_io_redaction_interrupts_and_no_descriptor_leaks(self):
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        before = len(os.listdir("/proc/self/fd"))
        for index in range(20):
            with patch.object(storage, "_descriptor_mount_id", side_effect=OSError("PRIVATE-HOST-PATH")):
                with self.assertRaises(storage.StorageRefusal) as error:
                    storage.inspect(self.policy, self.selections)
                self.assertNotIn("PRIVATE", str(error.exception))
            for interruption in (KeyboardInterrupt, SystemExit):
                with patch.object(storage, "_phase", side_effect=interruption):
                    with self.assertRaises(interruption):
                        storage.inspect(self.policy, self.selections)
            storage.inspect(self.policy, self.selections)
        self.assertEqual(before, len(os.listdir("/proc/self/fd")))

    def test_reviewed_audiobookshelf_and_future_entry_mount_fixture(self):
        import json
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import patch
        from catalog.schema import _parse_installation_policy
        from catalog.storage_preflight import inspect, StorageRefusal
        repo = Path(__file__).resolve().parents[2]
        document = json.loads((repo / "catalog/bundled/projects/audiobookshelf/project.metadata.json").read_bytes())
        policy = _parse_installation_policy(document["installation"])
        selected = replace(self.selections, binding_sources=tuple(
            (p.id, str(self.root / p.id)) for p in policy.bindings))
        with self.assertRaises(StorageRefusal):
            inspect(policy, selected)  # archives must not be manufactured
        self.assertEqual(list(self.root.iterdir()), [self.path])
        future = json.loads((repo / "catalog/fixtures/valid/future-installation-binding.json").read_bytes())
        future.update(uid=os.getuid(), gid=os.getgid())
        policy = _parse_installation_policy({"bindings": [future]})
        selected = replace(self.selections, binding_sources=((future["id"], str(self.path)),))
        raw = self.fake_mountinfo(source=future["expected_mount_source"])
        real = os.statvfs(self.path)
        minimum = future["minimum_free_bytes"]
        # Capacity, like mount identity, is synthetic: a 1 GiB tmpfs cannot
        # retain 1 GiB free after checkout. This does not qualify host storage.
        space = SimpleNamespace(f_bavail=minimum, f_frsize=1,
                                f_fsid=real.f_fsid, f_flag=real.f_flag)
        with patch("catalog.storage_preflight._read_mountinfo", return_value=raw), patch(
                "catalog.storage_preflight._descriptor_mount_id", return_value=123), patch(
                "catalog.storage_preflight.os.fstatvfs", return_value=space):
            with self.subTest(capacity="below-minimum"):
                space.f_bavail = minimum - 1
                with self.assertRaisesRegex(StorageRefusal, "storage: insufficient space"):
                    inspect(policy, selected)
            with self.subTest(capacity="at-minimum"):
                space.f_bavail = minimum
                snapshot = inspect(policy, selected)
                self.assertEqual(snapshot.free_bytes, ((future["id"], minimum),))

    def test_final_sweep_rechecks_earlier_component_and_mount_sources(self):
        from dataclasses import replace
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        second = self.root / "second"
        second.mkdir(mode=0o750)
        policy = InstallationPolicy((self.policy.bindings[0], replace(
            self.policy.bindings[0], id="second", target="/second")))
        selections = replace(self.selections, binding_sources=(
            ("state", str(self.path)), ("second", str(second))))
        original = storage._descriptor_mount_id
        final = [False]
        calls = [0]
        def phase(name):
            final[0] = name == "final"
        def identity(fd, budget):
            if final[0]:
                calls[0] += 1
                if calls[0] == 2:
                    # Replace an earlier selected path after its last reopen.
                    # Retained pathname checks must not rely on directory ctime.
                    self.path.rename(self.root / "old-state")
                    self.path.mkdir(mode=0o750)
            return original(fd, budget)
        with patch.object(storage, "_phase", side_effect=phase), patch.object(
                storage, "_descriptor_mount_id", side_effect=identity):
            with self.assertRaises(storage.StorageRefusal):
                storage.inspect(policy, selections)

    def test_cumulative_exact_budget_boundary_and_late_time_exhaustion(self):
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        budget = storage._Budget()
        with patch.object(storage, "_Budget", return_value=budget):
            storage.inspect(self.policy, self.selections)
        counts = {"MAX_BYTES": budget.bytes, "MAX_ENTRIES": budget.entries,
                  "MAX_SYSCALLS": budget.syscalls}
        for name, count in counts.items():
            with self.subTest(limit=name), patch.object(storage, name, count):
                self.assertIsNotNone(storage.inspect(self.policy, self.selections))
            with self.subTest(first_over_limit=name), patch.object(storage, name, count - 1):
                with self.assertRaises(storage.StorageRefusal):
                    storage.inspect(self.policy, self.selections)
        original = storage.time.monotonic
        expired = [False]
        def clock():
            return original() + (100 if expired[0] else 0)
        def phase(name):
            expired[0] = name == "final"
        with patch.object(storage.time, "monotonic", side_effect=clock), patch.object(
                storage, "_phase", side_effect=phase):
            with self.assertRaises(storage.StorageRefusal):
                storage.inspect(self.policy, self.selections)

    def test_inherited_production_validator_cost_is_charged(self):
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        from catalog.installation import _MAX_TZ_AUTHORITY_WORK
        budget = storage._Budget()
        with patch.object(storage, "_Budget", return_value=budget):
            storage.inspect(self.policy, self.selections)
        self.assertGreaterEqual(budget.bytes, _MAX_TZ_AUTHORITY_WORK)
        self.assertGreaterEqual(budget.syscalls, _MAX_TZ_AUTHORITY_WORK)

    def test_every_read_io_failure_is_redacted_and_closes_descriptors(self):
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        before = len(os.listdir("/proc/self/fd"))
        for name in ("open", "dup", "fstat", "fstatvfs", "read", "lseek"):
            original = getattr(os, name)
            with patch.object(os, name, wraps=original) as spy:
                storage.inspect(self.policy, self.selections)
                count = spy.call_count
            for fail_at in range(1, count + 1):
                calls = [0]
                def failing(*args, **kwargs):
                    calls[0] += 1
                    if calls[0] == fail_at:
                        raise OSError("PRIVATE-PATH-OR-VALUE")
                    return original(*args, **kwargs)
                with self.subTest(syscall=name, occurrence=fail_at), patch.object(os, name, side_effect=failing):
                    with self.assertRaises(storage.StorageRefusal) as caught:
                        storage.inspect(self.policy, self.selections)
                    self.assertNotIn("PRIVATE", str(caught.exception))
                self.assertEqual(before, len(os.listdir("/proc/self/fd")))

    def test_uninitialized_exact_evidence_is_redacted(self):
        from catalog import storage_preflight as storage
        with self.assertRaises(storage.StorageRefusal):
            storage.revalidate(object.__new__(storage._Evidence), self.policy, self.selections)

    def test_distinct_paths_cannot_alias_same_final_directory(self):
        from dataclasses import replace
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        second = self.root / "second"
        second.mkdir(mode=0o750)
        policy = InstallationPolicy((self.policy.bindings[0], replace(
            self.policy.bindings[0], id="second", target="/second")))
        selected = replace(self.selections, binding_sources=(
            ("state", str(self.path)), ("second", str(second))))
        original = storage._path
        def alias(path, p, mounts, budget, retained=None):
            # Model a bind alias without creating any host mount.
            return original(str(self.path), p, mounts, budget, retained)
        with patch.object(storage, "_path", side_effect=alias):
            with self.assertRaises(storage.StorageRefusal):
                storage.inspect(policy, selected)

    def test_close_errors_are_redacted_and_cleanup_continues(self):
        from unittest.mock import patch
        from catalog import storage_preflight as storage
        before = len(os.listdir("/proc/self/fd"))
        original = os.close
        storage.inspect(self.policy, self.selections)  # warm reviewed timezone cache
        with patch.object(os, "close", wraps=original) as spy:
            storage.inspect(self.policy, self.selections)
            count = spy.call_count
        for location in (1, count // 2, count):
            calls = [0]
            def close(fd):
                original(fd)
                calls[0] += 1
                if calls[0] == location:
                    raise OSError("PRIVATE-CLOSE-DIAGNOSTIC")
            with patch.object(os, "close", side_effect=close):
                with self.assertRaises(storage.StorageRefusal) as caught:
                    storage.inspect(self.policy, self.selections)
                self.assertNotIn("PRIVATE", str(caught.exception))
            self.assertEqual(before, len(os.listdir("/proc/self/fd")))

    def test_real_maximum_binding_count_is_bounded_and_does_not_create_leaves(self):
        from dataclasses import replace
        from catalog.storage_preflight import inspect, revalidate
        policies = tuple(replace(self.policy.bindings[0], id=f"leaf-{i}", target=f"/leaf-{i}")
                         for i in range(256))
        policy = InstallationPolicy(policies)
        selected = replace(self.selections, binding_sources=tuple(
            (p.id, str(self.root / p.id)) for p in policies))
        snapshot = inspect(policy, selected)
        self.assertEqual(len(snapshot.paths), 256)
        revalidate(snapshot, policy, selected)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_real_local_read_only_observation_and_revalidation(self):
        self.assertIsNotNone(importlib.util.find_spec("catalog.storage_preflight"),
                             "read-only storage inspection is not implemented")
        from catalog.storage_preflight import inspect, revalidate
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state"
            path.mkdir(mode=0o750)
            policy = InstallationPolicy((InstallationBindingPolicy(
                "state", "/state", "application-owned", False, "create-leaf",
                os.getuid(), os.getgid(), "0750", False, None, (), 0),))
            selections = RenderBindings("svc_" + "0" * 32, "host_" + "0" * 32,
                                        (("state", str(path)),), "UTC")
            snapshot = inspect(policy, selections)
            self.assertIsNone(revalidate(snapshot, policy, selections))
            self.assertEqual(list(Path(directory).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
