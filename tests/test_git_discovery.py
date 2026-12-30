"""Git workspace discovery skips invalid directories the way Git does."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from ignore_walk.discovery import WorkspaceDiscoveryError, discover_workspace, discover_workspaces
from ignore_walk.git import GitIgnoreError, GitNativePolicy, GitPortablePolicy
from ignore_walk.runtime import PolicyRuntime
from ignore_walk.selection import discover_policy
from tests.git_dirs import write_git_directory

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="Git is required to compare repository discovery",
)


def _git(
    cwd: Path, *arguments: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *arguments],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _git_accepts_worktree(cwd: Path) -> bool:
    return _git(cwd, "rev-parse", "--show-toplevel").returncode == 0


def _init_repo(path: Path, *arguments: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet", *arguments, str(path)], check=True)


def test_invalid_git_directory_in_project_matches_missing_marker(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    (project / "secret.txt").touch()
    (project / "keep.txt").touch()
    (project / ".git").mkdir()

    assert not _git_accepts_worktree(project)
    assert discover_workspaces(project) == []
    with pytest.raises(WorkspaceDiscoveryError, match="No workspace found"):
        discover_workspace(project)
    with pytest.raises(WorkspaceDiscoveryError, match="No workspace found"):
        discover_policy(project)

    policy = GitPortablePolicy(project)
    assert policy.is_ignored("secret.txt")
    assert not policy.is_ignored("keep.txt")


def test_invalid_git_directory_several_levels_up_is_skipped(tmp_path: Path) -> None:
    stray = tmp_path / "GIT"
    project = stray / "sheepfling" / "local_discovery"
    nested = project / "src"
    nested.mkdir(parents=True)
    (stray / ".git").mkdir()
    (project / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (nested / "drop.tmp").touch()
    (nested / "keep.py").touch()

    assert not _git_accepts_worktree(nested)
    assert discover_workspaces(nested) == []
    with pytest.raises(WorkspaceDiscoveryError):
        discover_policy(nested)
    files = list(GitPortablePolicy(nested).root.iterdir())
    assert {path.name for path in files} >= {"drop.tmp", "keep.py"}
    assert GitPortablePolicy(project).is_ignored("src/drop.tmp")


def test_invalid_git_directory_between_project_and_outer_repo(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    project = outer / "mid" / "project"
    project.mkdir(parents=True)
    _init_repo(outer)
    (outer / "mid" / ".git").mkdir()
    (outer / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (project / "drop.log").touch()
    (project / "keep.py").touch()

    git_toplevel = Path(_git(project, "rev-parse", "--show-toplevel").stdout.strip())
    assert git_toplevel == outer
    workspaces = discover_workspaces(project)
    assert [(item.scheme, item.root) for item in workspaces] == [("git", outer)]
    assert discover_workspace(project).root == outer

    portable = GitPortablePolicy(project)
    assert portable.is_ignored("drop.log")
    selected = discover_policy(project, execution="portable")
    assert selected.policy.is_ignored("drop.log")
    native = GitNativePolicy(project, allow_subdirectory=True)
    assert native.workspace_root == outer
    assert native.is_ignored("drop.log")


def test_discovery_matches_git_for_supported_repository_layouts(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    _init_repo(fresh, "-b", "master")
    assert _git_accepts_worktree(fresh)
    assert discover_workspace(fresh).root == fresh

    sha256 = tmp_path / "sha256"
    _init_repo(sha256, "--object-format=sha256")
    assert _git_accepts_worktree(sha256)
    assert discover_workspace(sha256).root == sha256

    separate = tmp_path / "separate"
    metadata = tmp_path / "separate-meta"
    separate.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", f"--separate-git-dir={metadata}", str(separate)],
        check=True,
    )
    assert (separate / ".git").is_file()
    assert _git_accepts_worktree(separate)
    assert discover_workspace(separate).marker == separate / ".git"
    assert GitPortablePolicy(separate).root == separate.resolve()

    main = tmp_path / "main"
    _init_repo(main)
    subprocess.run(
        ["git", "-C", str(main), "commit", "--allow-empty", "-qm", "fixture"],
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        },
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "--quiet", "--detach", str(linked)],
        check=True,
    )
    assert (linked / ".git").is_file()
    assert _git_accepts_worktree(linked)
    assert discover_workspace(linked).root == linked.resolve()

    submodule_parent = tmp_path / "sub-parent"
    _init_repo(submodule_parent)
    module = submodule_parent / "mod"
    module.mkdir()
    module_git = submodule_parent / ".git" / "modules" / "mod"
    module_git.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--quiet", f"--separate-git-dir={module_git}", str(module)],
        check=True,
    )
    assert (module / ".git").is_file()
    assert _git_accepts_worktree(module)
    assert discover_workspace(module).root == module.resolve()

    symlink_root = tmp_path / "symlink-root"
    symlink_root.mkdir()
    try:
        (symlink_root / ".git").symlink_to(fresh / ".git", target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")
    assert _git_accepts_worktree(symlink_root)
    assert discover_workspace(symlink_root).root == symlink_root.resolve()


def test_reftable_repository_is_discovered_when_git_supports_it(tmp_path: Path) -> None:
    root = tmp_path / "reftable"
    root.mkdir()
    created = subprocess.run(
        ["git", "init", "--quiet", "--ref-format=reftable", str(root)],
        capture_output=True,
        text=True,
        check=False,
    )
    if created.returncode != 0:
        pytest.skip("Git does not support the reftable ref format")
    assert _git_accepts_worktree(root)
    assert discover_workspace(root).root == root.resolve()
    assert GitNativePolicy(root).workspace_root == root.resolve()


def test_dangling_gitfile_remains_an_error(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").write_text("gitdir: missing-dir\n", encoding="utf-8")

    git_result = _git(project, "rev-parse", "--show-toplevel")
    assert git_result.returncode != 0
    assert discover_workspace(project).scheme == "git"
    with pytest.raises(GitIgnoreError, match="rev-parse"):
        discover_policy(project)
    with pytest.raises(GitIgnoreError, match="Git repository metadata"):
        GitPortablePolicy(project)


def test_dubious_ownership_is_still_a_git_workspace(tmp_path: Path) -> None:
    root = tmp_path / "owned"
    _init_repo(root)
    environment = {**os.environ, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
    probe = _git(root, "rev-parse", "--show-toplevel", env=environment)
    if probe.returncode == 0 or "dubious ownership" not in probe.stderr:
        pytest.skip("Git does not report dubious ownership for this fixture")

    assert discover_workspace(root).scheme == "git"
    runtime = PolicyRuntime(environment=environment)
    with pytest.raises(GitIgnoreError, match="rev-parse"):
        discover_policy(root, runtime=runtime)


def test_permission_errors_are_not_treated_as_invalid_repositories(tmp_path: Path) -> None:
    root = tmp_path / "restricted"
    _init_repo(root)
    git_dir = root / ".git"
    original = git_dir.stat().st_mode
    git_dir.chmod(0)
    try:
        try:
            next(git_dir.iterdir())
        except PermissionError:
            pass
        else:
            pytest.skip("filesystem does not enforce directory permission checks")
        with pytest.raises(PermissionError):
            discover_workspaces(root)
        with pytest.raises(GitIgnoreError):
            GitPortablePolicy(root)
    finally:
        git_dir.chmod(stat.S_IMODE(original))


def test_searchable_unreadable_metadata_directories_remain_git_workspaces(tmp_path: Path) -> None:
    root = tmp_path / "search-only"
    _init_repo(root)
    objects = root / ".git" / "objects"
    refs = root / ".git" / "refs"
    original_objects = objects.stat().st_mode
    original_refs = refs.stat().st_mode
    objects.chmod(0o111)
    refs.chmod(0o111)
    try:
        if os.access(objects, os.R_OK) or not os.access(objects, os.X_OK):
            pytest.skip("filesystem does not support search-only directory permissions")
        if not _git_accepts_worktree(root):
            pytest.skip("Git does not accept search-only metadata directories here")
        assert discover_workspace(root).scheme == "git"
        assert GitPortablePolicy(root).root == root.resolve()
    finally:
        objects.chmod(stat.S_IMODE(original_objects))
        refs.chmod(stat.S_IMODE(original_refs))


def test_minimal_valid_directory_matches_git(tmp_path: Path) -> None:
    root = tmp_path / "minimal"
    root.mkdir()
    write_git_directory(root / ".git")
    assert _git_accepts_worktree(root)
    assert discover_workspace(root).scheme == "git"


def test_gitignore_without_git_marker_is_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    root.mkdir()
    (root / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    (root / "drop.tmp").touch()
    assert discover_workspaces(root) == []
    assert GitPortablePolicy(root).is_ignored("drop.tmp")
    assert not _git_accepts_worktree(root)
