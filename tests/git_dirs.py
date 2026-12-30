"""Minimal Git directory layouts for tests that should not require a full client."""

from pathlib import Path


def write_git_directory(git_dir: Path) -> Path:
    """Create the HEAD, objects and refs entries Git requires of a repository."""
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (git_dir / "objects").mkdir(exist_ok=True)
    (git_dir / "refs").mkdir(exist_ok=True)
    return git_dir
