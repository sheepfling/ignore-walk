"""Offline checks for Git workspace markers.

Git skips a ``.git`` directory that is not a repository and continues searching
parent directories. A ``.git`` file is different: Git tries to use it and fails
instead of skipping it. These helpers follow that split without running Git.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import Final, Literal, TypeAlias

GitMarkerKind: TypeAlias = Literal["directory", "gitfile"]

_GITDIR_PREFIX: Final = "gitdir: "
_HEAD_READ_LIMIT: Final = 255
_GITFILE_SIZE_LIMIT: Final = 1 << 20
_SHA1_HEX_LENGTH: Final = 40
_SHA256_HEX_LENGTH: Final = 64
_HEX_DIGITS: Final = frozenset("0123456789abcdefABCDEF")


def git_workspace_marker(marker: Path) -> GitMarkerKind | None:
    """Classify a ``.git`` path as Git would during workspace discovery.

    Returns ``"directory"`` for a repository Git would accept, ``"gitfile"`` when
    ``.git`` is a file, and ``None`` when the path is absent or is a directory Git
    would skip. Filesystem errors other than a missing path propagate instead of
    looking like a missing repository.
    """
    kind = _existing_kind(marker)
    if kind is None:
        return None
    if kind == "gitfile":
        return "gitfile"
    if kind == "directory" and is_git_directory(marker):
        return "directory"
    return None


def is_git_directory(git_dir: Path) -> bool:
    """Return whether ``git_dir`` has the layout Git requires of a repository."""
    if not _valid_headref(git_dir / "HEAD"):
        return False
    common_dir = git_common_dir(git_dir)
    return _searchable_directory(common_dir / "objects") and _searchable_directory(
        common_dir / "refs"
    )


def git_common_dir(git_dir: Path) -> Path:
    """Return the common Git directory, following a worktree ``commondir`` file."""
    commondir_file = git_dir / "commondir"
    if _existing_kind(commondir_file) != "gitfile":
        return git_dir
    value = _read_text_file(commondir_file).strip()
    if not value:
        raise OSError(errno.EINVAL, "empty Git commondir file", os.fspath(commondir_file))
    common_dir = Path(value)
    if not common_dir.is_absolute():
        common_dir = git_dir / common_dir
    return _resolve(common_dir)


def read_gitfile_directory(marker: Path, worktree: Path) -> Path:
    """Return the Git directory named by a ``.git`` file.

    Raises:
        ValueError: The file is not a usable ``gitdir`` pointer.
        OSError: The file or its target cannot be read.
    """
    text = _read_gitfile(marker)
    lines = text.splitlines()
    line = lines[0] if lines else ""
    if not line.startswith(_GITDIR_PREFIX):
        raise ValueError(f"invalid gitfile format: {marker}")
    raw = line[len(_GITDIR_PREFIX) :]
    if not raw:
        raise ValueError(f"no path in gitfile: {marker}")
    git_dir = Path(raw)
    if not git_dir.is_absolute():
        git_dir = worktree / git_dir
    resolved = _resolve(git_dir)
    if not is_git_directory(resolved):
        raise ValueError(f"not a git repository: {resolved}")
    return resolved


def _existing_kind(path: Path) -> GitMarkerKind | Literal["other"] | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(status.st_mode):
        try:
            status = path.stat()
        except FileNotFoundError:
            return None
    if stat.S_ISREG(status.st_mode):
        return "gitfile"
    if stat.S_ISDIR(status.st_mode):
        return "directory"
    return "other"


def _valid_headref(path: Path) -> bool:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(status.st_mode):
        return os.readlink(path).startswith("refs/")
    if not stat.S_ISREG(status.st_mode):
        return False
    payload = _read_bytes(path, _HEAD_READ_LIMIT)
    if payload.startswith(b"ref:"):
        return payload[4:].lstrip().startswith(b"refs/")
    return _detached_head(payload)


def _detached_head(payload: bytes) -> bool:
    for length in (_SHA1_HEX_LENGTH, _SHA256_HEX_LENGTH):
        digest = payload[:length]
        if len(digest) == length and all(chr(byte) in _HEX_DIGITS for byte in digest):
            return True
    return False


def _searchable_directory(path: Path) -> bool:
    try:
        status = path.stat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(status.st_mode):
        return False
    # Git uses access(..., X_OK): search permission is enough, listing is not required.
    return os.access(path, os.X_OK)


def _read_gitfile(path: Path) -> str:
    size = path.stat().st_size
    if size > _GITFILE_SIZE_LIMIT:
        raise ValueError(f"too large to be a .git file: {path}")
    return _read_text_file(path)


def _read_text_file(path: Path) -> str:
    return _read_bytes(path, _GITFILE_SIZE_LIMIT).decode("utf-8")


def _read_bytes(path: Path, limit: int) -> bytes:
    with path.open("rb") as handle:
        return handle.read(limit)


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except RuntimeError as error:
        raise OSError(errno.ELOOP, str(error), os.fspath(path)) from error
