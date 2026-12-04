#!/usr/bin/env python3
"""Durable two-file Arcane image-pin publication and recovery."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import NoReturn

IMAGE = re.compile(r"^ghcr\.io/getarcaneapp/manager:v3\.2\.1@sha256:[0-9a-f]{64}$")
JOURNAL_KEYS = {"schema_version", "prior_ref", "candidate_ref", "files"}
STATE_KEYS = {"prior_sha256", "candidate_sha256", "mode"}
FILE_NAMES = ("compose", "lock")
MAX_JOURNAL = 4096


class TransactionError(RuntimeError):
    pass


def _fail(message: str) -> NoReturn:
    raise TransactionError(message)


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directories(paths: tuple[Path, ...]) -> None:
    for parent in sorted({path.parent for path in paths}, key=str):
        descriptor = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _stage(path: Path, content: bytes, staged: Path | None = None) -> Path:
    if staged is None:
        descriptor, name = tempfile.mkstemp(prefix=".arcane-pin-", dir=path.parent)
        staged = Path(name)
    else:
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    return staged


def _publish(staged: Path, destination: Path, mode: int) -> None:
    os.replace(staged, destination)
    os.chmod(destination, mode)
    _fsync_file(destination)


def _cleanup_artifacts(paths: tuple[Path, ...], journal: Path, artifacts: tuple[Path, ...], *, remove_journal: bool) -> None:
    for artifact in artifacts:
        if artifact.exists() and artifact.is_file() and not artifact.is_symlink():
            artifact.unlink()
    if remove_journal:
        journal.unlink(missing_ok=True)
    _fsync_directories((*paths, journal))


def _transaction_artifacts(document: dict, paths: tuple[Path, Path], journal: Path) -> tuple[Path, ...]:
    identity = hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]
    roles = ("candidate-compose", "candidate-lock", "repair-compose", "repair-lock", "journal")
    parents = (paths[0].parent, paths[1].parent, paths[0].parent, paths[1].parent, journal.parent)
    return tuple(parent / f".arcane-pin-{identity}-{role}" for parent, role in zip(parents, roles))


def _strict_journal(journal: Path) -> dict:
    metadata = journal.lstat()
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_size > MAX_JOURNAL:
        _fail("unsafe Arcane pin journal")
    raw = journal.read_bytes()
    document = json.loads(raw)
    if not isinstance(document, dict) or set(document) != JOURNAL_KEYS or document.get("schema_version") != 1:
        _fail("invalid Arcane pin journal schema")
    prior, candidate, files = document.get("prior_ref"), document.get("candidate_ref"), document.get("files")
    if not isinstance(prior, str) or not isinstance(candidate, str) or prior == candidate or not IMAGE.fullmatch(prior) or not IMAGE.fullmatch(candidate):
        _fail("invalid Arcane pin journal references")
    if not isinstance(files, dict) or set(files) != set(FILE_NAMES):
        _fail("invalid Arcane pin journal file set")
    for state in files.values():
        if not isinstance(state, dict) or set(state) != STATE_KEYS:
            _fail("invalid Arcane pin journal state")
        if not all(isinstance(state[key], str) and re.fullmatch(r"[0-9a-f]{64}", state[key]) for key in ("prior_sha256", "candidate_sha256")):
            _fail("invalid Arcane pin journal hash")
        if not isinstance(state["mode"], int) or not 0 <= state["mode"] <= 0o777:
            _fail("invalid Arcane pin journal mode")
    return document


def recover(compose: Path, lock: Path, journal: Path) -> None:
    paths = (compose, lock)
    if not journal.exists():
        return
    document = _strict_journal(journal)
    artifacts = _transaction_artifacts(document, paths, journal)
    _cleanup_artifacts(paths, journal, artifacts, remove_journal=False)
    prior, candidate = document["prior_ref"], document["candidate_ref"]
    repairs: list[tuple[Path, bytes, int]] = []
    for name, path in zip(FILE_NAMES, paths):
        content = path.read_bytes()
        state = document["files"][name]
        digest = _sha(content)
        if digest == state["prior_sha256"]:
            prior_content = content
        elif digest == state["candidate_sha256"]:
            text = content.decode("utf-8")
            if text.count(candidate) != 1 or text.count(prior) != 0:
                _fail("journaled candidate state is ambiguous")
            prior_content = text.replace(candidate, prior).encode("utf-8")
            if _sha(prior_content) != state["prior_sha256"]:
                _fail("journaled prior hash mismatch")
        else:
            _fail("pin file is outside journaled prior/candidate states")
        repairs.append((path, prior_content, state["mode"]))
    staged = [(_stage(path, content, artifacts[index + 2]), path, mode) for index, (path, content, mode) in enumerate(repairs)]
    _fsync_directories(paths)
    for temporary, path, mode in staged:
        _publish(temporary, path, mode)
    _fsync_directories(paths)
    _cleanup_artifacts(paths, journal, artifacts, remove_journal=True)


def _states(paths: tuple[Path, Path], prior: str, candidate: str) -> tuple[dict, dict[Path, tuple[bytes, bytes, int]]]:
    file_states = {}
    contents = {}
    for name, path in zip(FILE_NAMES, paths):
        current = path.read_bytes()
        text = current.decode("utf-8")
        prior_count, candidate_count = text.count(prior), text.count(candidate)
        if (prior_count, candidate_count) == (1, 0):
            prior_content = current
            candidate_content = text.replace(prior, candidate).encode("utf-8")
        elif (prior_count, candidate_count) == (0, 1):
            candidate_content = current
            prior_content = text.replace(candidate, prior).encode("utf-8")
        else:
            _fail("pin file is neither unambiguous prior nor candidate state")
        mode = stat.S_IMODE(path.stat().st_mode)
        file_states[name] = {"prior_sha256": _sha(prior_content), "candidate_sha256": _sha(candidate_content), "mode": mode}
        contents[path] = (prior_content, candidate_content, mode)
    return file_states, contents


def _write_journal(journal: Path, document: dict, paths: tuple[Path, Path], temporary: Path) -> None:
    payload = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    temporary = _stage(journal, payload, temporary)
    os.chmod(temporary, 0o600)
    _publish(temporary, journal, 0o600)
    _fsync_directories((*paths, journal))


def transition(compose: Path, lock: Path, journal: Path, prior: str, candidate: str, target: str, fault: str) -> None:
    paths = (compose, lock)
    recover(compose, lock, journal)
    if prior == candidate or not IMAGE.fullmatch(prior) or not IMAGE.fullmatch(candidate):
        _fail("invalid qualified Arcane image transition")
    states, contents = _states(paths, prior, candidate)
    document = {"schema_version": 1, "prior_ref": prior, "candidate_ref": candidate, "files": states}
    artifacts = _transaction_artifacts(document, paths, journal)
    try:
        _write_journal(journal, document, paths, artifacts[4])
    except BaseException:
        _cleanup_artifacts(paths, journal, artifacts, remove_journal=False)
        raise
    desired_index = 1 if target == "candidate" else 0
    staged = [(_stage(path, contents[path][desired_index], artifacts[index]), path, contents[path][2]) for index, path in enumerate(paths)]
    _fsync_directories(paths)
    try:
        for index, (temporary, path, mode) in enumerate(staged):
            _publish(temporary, path, mode)
            if fault == "exit-after-first-publish" and index == 0:
                os._exit(91)
        _fsync_directories(paths)
        _cleanup_artifacts(paths, journal, artifacts, remove_journal=True)
    except BaseException:
        recover(compose, lock, journal)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("action", choices=("recover", "transition"))
    parser.add_argument("--compose", required=True, type=Path)
    parser.add_argument("--lock", required=True, type=Path)
    parser.add_argument("--journal", required=True, type=Path)
    parser.add_argument("--prior")
    parser.add_argument("--candidate")
    parser.add_argument("--target", choices=("prior", "candidate"))
    parser.add_argument("--fault", choices=("", "exit-after-first-publish"), default="")
    arguments = parser.parse_args(argv)
    try:
        if arguments.action == "recover":
            if arguments.prior is not None or arguments.candidate is not None or arguments.target is not None or arguments.fault:
                _fail("recovery accepts no transition arguments")
            recover(arguments.compose, arguments.lock, arguments.journal)
        else:
            if arguments.prior is None or arguments.candidate is None or arguments.target is None:
                _fail("transition requires prior, candidate, and target")
            transition(arguments.compose, arguments.lock, arguments.journal, arguments.prior, arguments.candidate, arguments.target, arguments.fault)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError, TransactionError):
        print("arcane pin transaction refused", file=os.sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
